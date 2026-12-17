"""Turnkey isolated container launcher and host broker UDS bridge."""

from __future__ import annotations

import inspect
import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from pathlib import Path
from typing import Any, Literal, Self

from glovebox.broker import BrokerBudgetError
from glovebox.manifest import GloveboxManifest
from glovebox.protocols.tooling import ToolPolicyViolationError
from glovebox.receipts import collect_runtime_attestation

SandboxRuntimeKind = Literal["docker", "podman", "apple-container"]

DEFAULT_SANDBOX_IMAGE = "ghcr.io/sgoley/glovebox:core"
CONTAINER_BROKER_SOCKET_PATH = "/run/glovebox/broker.sock"
MAX_UNIX_SOCKET_PATH_BYTES = 103
MAX_BROKER_REQUEST_BYTES = 1_048_576

_ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

FORBIDDEN_SANDBOX_ENV_EXACT: frozenset[str] = frozenset(
    {
        "AIRFLOW_API_TOKEN",
        "ANTHROPIC_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_PROFILE",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_SHARED_CREDENTIALS_FILE",
        "CLOUDSDK_AUTH_ACCESS_TOKEN",
        "DAGSTER_CLOUD_API_TOKEN",
        "DATABRICKS_CLIENT_SECRET",
        "DATABRICKS_TOKEN",
        "DBT_CLOUD_API_TOKEN",
        "DOCKER_HOST",
        "GCP_TOKEN",
        "GEMINI_API_KEY",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GIT_ASKPASS",
        "GLOVEBOX_HOST_EXECUTOR",
        "GLOVEBOX_SIGNING_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_ACCESS_TOKEN",
        "GOOGLE_OAUTH_ACCESS_TOKEN",
        "OPENAI_API_KEY",
        "PGPASSWORD",
        "PREFECT_API_KEY",
        "SNOWFLAKE_PASSWORD",
        "SNOWFLAKE_PRIVATE_KEY",
        "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE",
        "SNOWFLAKE_PRIVATE_KEY_PATH",
        "SNOWFLAKE_TOKEN",
        "SSH_AUTH_SOCK",
    }
)

FORBIDDEN_SANDBOX_ENV_PREFIXES: tuple[str, ...] = (
    "AIRFLOW_API_",
    "ANTHROPIC_",
    "AWS_",
    "AZURE_",
    "CLOUDSDK_",
    "DATABRICKS_",
    "DBT_CLOUD_",
    "GEMINI_",
    "GH_",
    "GITHUB_",
    "GLOVEBOX_SIGNING_",
    "GOOGLE_APPLICATION_",
    "OPENAI_",
    "SNOWFLAKE_",
    "SSH_",
)

_RUNTIME_ALIASES: dict[str, SandboxRuntimeKind] = {
    "docker": "docker",
    "podman": "podman",
    "apple-container": "apple-container",
    "container": "apple-container",
}

_RUNTIME_BINARIES: dict[SandboxRuntimeKind, str] = {
    "docker": "docker",
    "podman": "podman",
    "apple-container": "container",
}


def _normalize_runtime(runtime: str) -> SandboxRuntimeKind:
    normalized = runtime.strip().lower()
    if normalized not in _RUNTIME_ALIASES:
        raise ValueError(
            f"Unsupported container runtime: {runtime!r} "
            "(expected one of: docker, podman, apple-container)"
        )
    return _RUNTIME_ALIASES[normalized]


def detect_container_runtime(
    preferred: str | None = None,
    *,
    which: Callable[[str], str | None] = shutil.which,
) -> SandboxRuntimeKind:
    """Detect an available container runtime CLI on PATH."""
    if preferred is not None and preferred.strip():
        kind = _normalize_runtime(preferred)
        binary = _RUNTIME_BINARIES[kind]
        if which(binary) is None:
            raise RuntimeError(
                f"Preferred container runtime {kind!r} ({binary!r}) was not found on PATH."
            )
        return kind

    for binary, kind in (
        ("docker", "docker"),
        ("podman", "podman"),
        ("container", "apple-container"),
    ):
        if which(binary) is not None:
            return kind

    raise RuntimeError(
        "No supported container runtime found on PATH (tried: docker, podman, container)."
    )


def validate_sandbox_env(extra_env: Mapping[str, str]) -> None:
    """Reject credential or malformed environment variables before launching a sandbox."""
    for key, value in extra_env.items():
        if not isinstance(key, str) or not _ENV_KEY_PATTERN.fullmatch(key):
            raise ValueError(f"Invalid sandbox environment variable name: {key!r}")
        if not isinstance(value, str) or "\x00" in value:
            raise ValueError(f"Invalid sandbox environment variable value for {key!r}")
        upper = key.upper()
        if upper in FORBIDDEN_SANDBOX_ENV_EXACT or any(
            upper.startswith(prefix) for prefix in FORBIDDEN_SANDBOX_ENV_PREFIXES
        ):
            raise PermissionError(
                f"Refusing to inject forbidden credential environment variable into sandbox: {key}"
            )


@dataclass(frozen=True)
class LaunchConfig:
    """Configuration for launching an isolated Glovebox sandbox container."""

    image: str = DEFAULT_SANDBOX_IMAGE
    workspace_dir: Path = Path(".")
    fixtures_dir: Path | None = None
    state_dir: Path | None = None
    broker_socket_path: Path | None = None
    command: tuple[str, ...] = ()
    runtime: SandboxRuntimeKind | None = None
    readonly_workspace: bool = False
    allow_network: bool = False
    tmpfs_size_mb: int = 256
    memory_limit: str | None = "2g"
    cpu_limit: str | None = "2"
    pids_limit: int | None = 256
    extra_env: dict[str, str] = field(default_factory=dict)
    run_selftest: bool = True
    profile_name: str | None = None
    run_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.image, str) or not self.image.strip():
            raise ValueError("image must be a non-empty string")
        object.__setattr__(self, "workspace_dir", Path(self.workspace_dir))
        if self.fixtures_dir is not None:
            object.__setattr__(self, "fixtures_dir", Path(self.fixtures_dir))
        if self.state_dir is not None:
            object.__setattr__(self, "state_dir", Path(self.state_dir))
        if self.broker_socket_path is not None:
            object.__setattr__(self, "broker_socket_path", Path(self.broker_socket_path))
        if not isinstance(self.command, tuple):
            object.__setattr__(self, "command", tuple(str(part) for part in self.command))
        if self.runtime is not None:
            object.__setattr__(self, "runtime", _normalize_runtime(self.runtime))
        if self.tmpfs_size_mb < 1:
            raise ValueError("tmpfs_size_mb must be at least 1")
        if self.pids_limit is not None and self.pids_limit < 1:
            raise ValueError("pids_limit must be at least 1")
        if self.extra_env is None:
            object.__setattr__(self, "extra_env", {})


def build_container_command(
    config: LaunchConfig,
    *,
    runtime: SandboxRuntimeKind,
) -> list[str]:
    """Build a hardened container run command with fail-closed env and mount guards."""
    validate_sandbox_env(config.extra_env)
    normalized_runtime = _normalize_runtime(runtime)
    binary = _RUNTIME_BINARIES[normalized_runtime]

    cmd: list[str] = [
        binary,
        "run",
        "--rm",
        "--read-only",
    ]
    if normalized_runtime in {"docker", "podman"}:
        cmd.extend(
            [
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
            ]
        )

    if not config.allow_network:
        cmd.extend(["--network", "none"])

    cmd.extend(["--tmpfs", f"/tmp:rw,noexec,nosuid,size={config.tmpfs_size_mb}m"])

    if normalized_runtime in {"docker", "podman"} and config.pids_limit is not None:
        cmd.extend(["--pids-limit", str(config.pids_limit)])
    if config.memory_limit is not None:
        cmd.extend(["--memory", str(config.memory_limit)])
    if config.cpu_limit is not None:
        cmd.extend(["--cpus", str(config.cpu_limit)])

    cmd.extend(["--workdir", "/workspace"])

    workspace_mode = "ro" if config.readonly_workspace else "rw"
    workspace_host = config.workspace_dir.expanduser().resolve()
    cmd.extend(["-v", f"{workspace_host}:/workspace:{workspace_mode}"])

    if config.fixtures_dir is not None:
        fixtures_host = config.fixtures_dir.expanduser().resolve()
        cmd.extend(["-v", f"{fixtures_host}:/fixtures:ro"])

    if config.state_dir is not None:
        state_host = config.state_dir.expanduser().resolve()
        cmd.extend(["-v", f"{state_host}:/state:rw"])

    if config.broker_socket_path is not None:
        socket_host = config.broker_socket_path.expanduser().resolve()
        cmd.extend(["-v", f"{socket_host}:{CONTAINER_BROKER_SOCKET_PATH}:rw"])

    env: dict[str, str] = dict(config.extra_env)
    env["GLOVEBOX_IN_SANDBOX"] = "1"
    env["GLOVEBOX_SELFTEST_CLEAN_HOME"] = "1"
    env["GLOVEBOX_SELFTEST"] = "1" if config.run_selftest else "0"
    env["GLOVEBOX_RUN_ID"] = config.run_id or "run"
    if not config.allow_network:
        env["GLOVEBOX_SELFTEST_REQUIRE_NO_NETWORK"] = "1"
        env["GLOVEBOX_REQUIRE_NO_NETWORK"] = "1"
    if normalized_runtime in {"docker", "podman"}:
        env["GLOVEBOX_REQUIRE_HARDENED_PROC"] = "1"
    if config.fixtures_dir is not None:
        env["GLOVEBOX_REQUIRE_RO_FIXTURES"] = "1"
    if config.broker_socket_path is not None:
        env["GLOVEBOX_BROKER_SOCKET"] = CONTAINER_BROKER_SOCKET_PATH
    if config.profile_name is not None:
        env["GLOVEBOX_PROFILE"] = config.profile_name

    for key in sorted(env):
        cmd.extend(["-e", f"{key}={env[key]}"])

    cmd.append(config.image)
    cmd.extend(config.command)
    return cmd


class _ThreadingUnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def _json_safe(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return value


def _resolve_role(params: Mapping[str, Any]) -> str | None:
    role = params.get("role")
    if role is not None:
        if not isinstance(role, str) or not role.strip():
            raise ToolPolicyViolationError("role must be a non-empty string")
        return role
    actor = params.get("actor")
    if actor is None:
        return None
    if actor == "director":
        return "director"
    if actor == "worker":
        worker_name = params.get("worker_name")
        if not isinstance(worker_name, str) or not worker_name.strip():
            raise ToolPolicyViolationError("worker_name is required when actor='worker'")
        return f"worker:{worker_name}"
    raise ToolPolicyViolationError(f"Unsupported broker actor: {actor!r}")


class HostBrokerBridge:
    """Threaded AF_UNIX newline-delimited JSON-RPC bridge to a trusted HostBroker."""

    def __init__(self, broker: Any, socket_path: str | Path | None = None) -> None:
        self.broker = broker
        self._owns_temp_dir = False
        self._temp_dir: Path | None = None
        if socket_path is None:
            self._temp_dir = Path(tempfile.mkdtemp(prefix="gbx-", dir="/tmp"))
            self._owns_temp_dir = True
            self.socket_path = self._temp_dir / "broker.sock"
        else:
            self.socket_path = Path(socket_path).expanduser().resolve()
        self._server: _ThreadingUnixServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> Path:
        """Bind the UDS socket with 0o600 permissions and start serving in a daemon thread."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self.socket_path

            encoded_len = len(str(self.socket_path).encode("utf-8"))
            if encoded_len > MAX_UNIX_SOCKET_PATH_BYTES:
                raise ValueError(
                    f"Unix socket path exceeds {MAX_UNIX_SOCKET_PATH_BYTES} bytes "
                    f"({encoded_len} bytes): {self.socket_path}"
                )

            self.socket_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.socket_path.exists():
                if not self.socket_path.is_socket():
                    raise FileExistsError(
                        f"Refusing to replace non-socket path: {self.socket_path}"
                    )
                self.socket_path.unlink()

            bridge = self

            class _RequestHandler(socketserver.StreamRequestHandler):
                def handle(self) -> None:
                    while True:
                        raw = self.rfile.readline(MAX_BROKER_REQUEST_BYTES + 1)
                        if not raw:
                            break
                        if len(raw) > MAX_BROKER_REQUEST_BYTES:
                            response = {
                                "id": None,
                                "ok": False,
                                "error": (
                                    "Request exceeds maximum frame size of "
                                    f"{MAX_BROKER_REQUEST_BYTES} bytes"
                                ),
                                "error_type": "ValueError",
                            }
                            encoded = json.dumps(response, sort_keys=True).encode("utf-8")
                            self.wfile.write(encoded + b"\n")
                            self.wfile.flush()
                            break
                        if not raw.strip():
                            continue
                        response = bridge._handle_raw_line(raw)
                        encoded = json.dumps(response, sort_keys=True, default=str).encode("utf-8")
                        self.wfile.write(encoded + b"\n")
                        self.wfile.flush()

            server = _ThreadingUnixServer(str(self.socket_path), _RequestHandler)
            os.chmod(self.socket_path, 0o600)
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
                name="glovebox-host-broker-bridge",
            )
            self._server = server
            self._thread = thread
            thread.start()
            return self.socket_path

    def stop(self) -> None:
        """Shut down the bridge thread, close the listener, and unlink the socket."""
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None

        if server is not None:
            with suppress(Exception):
                server.shutdown()
            with suppress(Exception):
                server.server_close()
        if thread is not None:
            thread.join(timeout=2.0)

        with suppress(OSError):
            if self.socket_path.exists() or self.socket_path.is_socket():
                self.socket_path.unlink()
        if self._owns_temp_dir and self._temp_dir is not None:
            shutil.rmtree(self._temp_dir, ignore_errors=True)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    def _handle_raw_line(self, raw: bytes) -> dict[str, Any]:
        req_id: Any = None
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return {"id": None, "ok": False, "error": f"Invalid JSON request: {exc}"}

        if not isinstance(payload, Mapping):
            return {"id": None, "ok": False, "error": "Request must be a JSON object"}

        req_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params") or {}
        if not isinstance(method, str) or not method:
            return {"id": req_id, "ok": False, "error": "Request requires a non-empty method"}
        if not isinstance(params, Mapping):
            return {"id": req_id, "ok": False, "error": "Request params must be an object"}

        try:
            if method == "health":
                result: dict[str, Any] = {
                    "status": "ok",
                    "run_id": getattr(self.broker, "run_id", None),
                    "profile": getattr(self.broker, "profile_name", None),
                }
                return {"id": req_id, "ok": True, "result": result}

            if method == "dispatch":
                dispatched = self._dispatch(params)
                return {"id": req_id, "ok": True, "result": _json_safe(dispatched)}

            if method == "list_tools" and callable(getattr(self.broker, "list_tools", None)):
                role = _resolve_role(params)
                tools = self.broker.list_tools(role=role)
                return {"id": req_id, "ok": True, "result": {"tools": _json_safe(tools)}}

            return {"id": req_id, "ok": False, "error": f"Unsupported method: {method!r}"}
        except Exception as exc:
            return {
                "id": req_id,
                "ok": False,
                "error": str(exc),
                "error_type": type(exc).__name__,
            }

    def _dispatch(self, params: Mapping[str, Any]) -> Any:
        tool = params.get("tool")
        if not isinstance(tool, str) or not tool.strip():
            raise ValueError("dispatch requires a non-empty tool name")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, Mapping):
            raise TypeError("tool arguments must be an object")
        args_dict = dict(arguments)
        role = _resolve_role(params)

        dispatch_fn = getattr(self.broker, "dispatch", None)
        if callable(dispatch_fn):
            return self._invoke_custom_dispatch(dispatch_fn, tool, args_dict, params, role)

        call_tool_fn = getattr(self.broker, "call_tool", None)
        if callable(call_tool_fn):
            bytes_estimate = int(params.get("bytes_estimate", 0) or 0)
            return call_tool_fn(tool, args_dict, role=role, bytes_estimate=bytes_estimate)

        raise RuntimeError("Configured broker does not expose dispatch() or call_tool()")

    @staticmethod
    def _invoke_custom_dispatch(
        dispatch_fn: Callable[..., Any],
        tool: str,
        arguments: dict[str, Any],
        params: Mapping[str, Any],
        role: str | None,
    ) -> Any:
        try:
            sig = inspect.signature(dispatch_fn)
            accepted = sig.parameters
        except (TypeError, ValueError):
            return dispatch_fn(tool, arguments)

        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in accepted.values())
        kwargs: dict[str, Any] = {}
        for name, value in (
            ("actor", params.get("actor")),
            ("worker_name", params.get("worker_name")),
            ("role", role),
        ):
            if value is not None and (has_varkw or name in accepted):
                kwargs[name] = value
        if "tool" in accepted:
            return dispatch_fn(tool=tool, arguments=arguments, **kwargs)
        return dispatch_fn(tool, arguments, **kwargs)


class UnixSocketBrokerClient:
    """Client for calling a host-side HostBrokerBridge over AF_UNIX."""

    def __init__(
        self,
        socket_path: str | Path = CONTAINER_BROKER_SOCKET_PATH,
        *,
        timeout: float = 30.0,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.timeout = timeout

    @classmethod
    def from_env(cls, *, timeout: float = 30.0) -> Self:
        path = os.environ.get("GLOVEBOX_BROKER_SOCKET", CONTAINER_BROKER_SOCKET_PATH)
        return cls(path, timeout=timeout)

    def health(self) -> dict[str, Any]:
        result = self._request("health", {})
        return dict(result) if isinstance(result, Mapping) else {"status": result}

    def call_tool(
        self,
        tool: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        actor: str | None = None,
        worker_name: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "tool": tool,
            "arguments": dict(arguments or {}),
        }
        if actor is not None:
            params["actor"] = actor
        if worker_name is not None:
            params["worker_name"] = worker_name
        if role is not None:
            params["role"] = role
        result = self._request("dispatch", params)
        return dict(result) if isinstance(result, Mapping) else {"output": result}

    def _request(self, method: str, params: Mapping[str, Any]) -> Any:
        request_id = uuid.uuid4().hex
        payload = {"id": request_id, "method": method, "params": dict(params)}
        encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8") + b"\n"

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(self.timeout)
            sock.connect(str(self.socket_path))
            sock.sendall(encoded)
            with sock.makefile("r", encoding="utf-8") as reader:
                line = reader.readline()

        if not line:
            raise ConnectionError("Host broker bridge closed the socket without a response")
        response = json.loads(line)
        if not isinstance(response, Mapping):
            raise ValueError("Host broker bridge returned a non-object JSON response")
        if not response.get("ok"):
            error_msg = str(response.get("error") or "Host broker request failed")
            error_type = response.get("error_type")
            if error_type == "ToolPolicyViolationError":
                raise ToolPolicyViolationError(error_msg)
            if error_type == "PermissionError":
                raise PermissionError(error_msg)
            if error_type == "BrokerBudgetError":
                raise BrokerBudgetError(error_msg)
            raise RuntimeError(error_msg)
        return response.get("result")


@dataclass
class LaunchResult:
    """Structured result and runtime attestation from a sandbox launch."""

    run_id: str
    runtime: SandboxRuntimeKind
    command: list[str]
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    dry_run: bool = False
    broker_socket_path: Path | None = None
    runtime_attestation: dict[str, Any] = field(default_factory=dict)
    audit_chain_root: str | None = None
    audit_entry_count: int = 0
    teardown_ran: bool = False


class SandboxLauncher:
    """Orchestrate hardened sandbox execution with optional adapter and host broker."""

    def __init__(
        self,
        manifest: GloveboxManifest | None = None,
        *,
        broker: Any | None = None,
        adapter: Any | None = None,
        command_runner: Callable[..., Any] | None = None,
    ) -> None:
        self.manifest = manifest
        self.broker = broker
        self.adapter = adapter
        self.command_runner = command_runner

    def _resolve_config(
        self,
        config: LaunchConfig,
        *,
        run_id: str | None = None,
        broker_socket_path: Path | None = None,
    ) -> LaunchConfig:
        updates: dict[str, Any] = {}
        if (
            self.manifest is not None
            and self.manifest.runtime is not None
            and self.manifest.runtime.base
            and config.image == DEFAULT_SANDBOX_IMAGE
        ):
            updates["image"] = self.manifest.runtime.base
        if (
            self.manifest is not None
            and config.profile_name is None
            and self.manifest.default_profile is not None
        ):
            updates["profile_name"] = self.manifest.default_profile
        if run_id is not None and config.run_id is None:
            updates["run_id"] = run_id
        if broker_socket_path is not None and config.broker_socket_path is None:
            updates["broker_socket_path"] = broker_socket_path
        return replace(config, **updates) if updates else config

    @staticmethod
    def _resolve_runtime(
        config: LaunchConfig, *, require_on_path: bool
    ) -> SandboxRuntimeKind:
        if config.runtime is not None:
            if require_on_path:
                return detect_container_runtime(config.runtime)
            return _normalize_runtime(config.runtime)
        return detect_container_runtime()

    def plan(self, config: LaunchConfig) -> list[str]:
        """Validate config and build the exact container command without executing it."""
        resolved = self._resolve_config(config)
        validate_sandbox_env(resolved.extra_env)
        runtime = self._resolve_runtime(resolved, require_on_path=False)
        return build_container_command(resolved, runtime=runtime)

    def launch(
        self,
        config: LaunchConfig,
        *,
        dry_run: bool = False,
        provision_adapter: bool = False,
        teardown_adapter: bool = True,
    ) -> LaunchResult:
        """Run a sandboxed container workload with optional broker bridge and adapter lifecycle."""
        run_id = config.run_id or f"run-{uuid.uuid4().hex[:12]}"
        resolved = self._resolve_config(config, run_id=run_id)
        validate_sandbox_env(resolved.extra_env)

        if dry_run:
            runtime = self._resolve_runtime(resolved, require_on_path=False)
            command = build_container_command(resolved, runtime=runtime)
            audit_root, audit_count = self._audit_state()
            return LaunchResult(
                run_id=run_id,
                runtime=runtime,
                command=command,
                exit_code=0,
                stdout="",
                stderr="",
                dry_run=True,
                broker_socket_path=resolved.broker_socket_path,
                runtime_attestation=collect_runtime_attestation(outer_sandbox=runtime),
                audit_chain_root=audit_root,
                audit_entry_count=audit_count,
                teardown_ran=False,
            )

        runtime = self._resolve_runtime(resolved, require_on_path=self.command_runner is None)

        bridge: HostBrokerBridge | None = None
        temp_socket_dir: Path | None = None
        socket_path = resolved.broker_socket_path
        if self.broker is not None:
            if socket_path is None:
                temp_socket_dir = Path(tempfile.mkdtemp(prefix="gbx-", dir="/tmp"))
                socket_path = temp_socket_dir / "b.sock"
                resolved = self._resolve_config(
                    resolved, run_id=run_id, broker_socket_path=socket_path
                )
            bridge = HostBrokerBridge(self.broker, socket_path)

        command = build_container_command(resolved, runtime=runtime)
        teardown_ran = False
        exit_code = 1
        stdout = ""
        stderr = ""

        primary_exc: BaseException | None = None
        try:
            if provision_adapter and self.adapter is not None:
                self.adapter.provision()
            if bridge is not None:
                bridge.start()
            exit_code, stdout, stderr = self._run_command(command)
        except BaseException as exc:
            primary_exc = exc
            raise
        finally:
            if bridge is not None:
                if primary_exc is not None:
                    with suppress(Exception):
                        bridge.stop()
                else:
                    bridge.stop()
                teardown_ran = True
            if temp_socket_dir is not None:
                shutil.rmtree(temp_socket_dir, ignore_errors=True)
            if teardown_adapter and self.adapter is not None:
                teardown = getattr(self.adapter, "teardown", None)
                if callable(teardown):
                    if primary_exc is not None:
                        with suppress(Exception):
                            teardown()
                    else:
                        teardown()
                    teardown_ran = True

        audit_root, audit_count = self._audit_state()
        return LaunchResult(
            run_id=run_id,
            runtime=runtime,
            command=command,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            dry_run=False,
            broker_socket_path=socket_path,
            runtime_attestation=collect_runtime_attestation(outer_sandbox=runtime),
            audit_chain_root=audit_root,
            audit_entry_count=audit_count,
            teardown_ran=teardown_ran,
        )

    def _audit_state(self) -> tuple[str | None, int]:
        if self.broker is not None:
            audit_fn = getattr(self.broker, "audit_chain_state", None)
            if callable(audit_fn):
                root, count = audit_fn()
                return root, int(count)
        return None, 0

    def _run_command(self, command: list[str]) -> tuple[int, str, str]:
        if self.command_runner is None or self.command_runner is subprocess.run:
            completed = subprocess.run(command, capture_output=True, text=True, check=False)
            return int(completed.returncode), completed.stdout or "", completed.stderr or ""
        raw = self.command_runner(command)
        if isinstance(raw, int):
            return raw, "", ""
        if isinstance(raw, tuple) and len(raw) == 3:
            return int(raw[0]), str(raw[1] or ""), str(raw[2] or "")
        if isinstance(raw, Mapping):
            return (
                int(raw.get("exit_code", raw.get("returncode", 0))),
                str(raw.get("stdout") or ""),
                str(raw.get("stderr") or ""),
            )
        return (
            int(getattr(raw, "returncode", getattr(raw, "exit_code", 0))),
            str(getattr(raw, "stdout", "") or ""),
            str(getattr(raw, "stderr", "") or ""),
        )


__all__ = [
    "CONTAINER_BROKER_SOCKET_PATH",
    "DEFAULT_SANDBOX_IMAGE",
    "FORBIDDEN_SANDBOX_ENV_EXACT",
    "FORBIDDEN_SANDBOX_ENV_PREFIXES",
    "HostBrokerBridge",
    "LaunchConfig",
    "LaunchResult",
    "SandboxLauncher",
    "SandboxRuntimeKind",
    "UnixSocketBrokerClient",
    "build_container_command",
    "detect_container_runtime",
    "validate_sandbox_env",
]
