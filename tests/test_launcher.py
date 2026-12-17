from __future__ import annotations

import json
import shutil
import socket
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from glovebox.broker import HostBroker
from glovebox.launcher import (
    CONTAINER_BROKER_SOCKET_PATH,
    DEFAULT_SANDBOX_IMAGE,
    FORBIDDEN_SANDBOX_ENV_EXACT,
    HostBrokerBridge,
    LaunchConfig,
    SandboxLauncher,
    UnixSocketBrokerClient,
    build_container_command,
    detect_container_runtime,
)
from glovebox.manifest import GloveboxManifest
from glovebox.protocols.tooling import ToolPolicyViolationError


@pytest.fixture
def short_socket_path() -> Iterator[Path]:
    """Provide a short AF_UNIX socket path safe under macOS's 104-byte sun_path limit."""
    temp_dir = Path(tempfile.mkdtemp(prefix="gbx-t-", dir="/tmp"))
    try:
        yield temp_dir / "b.sock"
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _sample_manifest_data(*, base_image: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "specVersion": "v1alpha1",
        "name": "launcher-test",
        "defaultProfile": "local",
        "toolPolicy": {
            "mode": "bounded-sql",
            "allowRawSql": False,
            "allowedAgentTools": [
                "inspect_upstream_snapshot",
                "bounded_readonly_query",
                "run_tests",
            ],
        },
        "upstreamSnapshots": [
            {
                "id": "ops",
                "source": "custom",
                "mountPath": "/fixtures/snapshots/ops",
                "artifacts": ["status.json"],
            }
        ],
        "agents": {
            "director": {
                "model": "host-test",
                "allowedTools": ["bounded_readonly_query", "run_tests"],
            },
            "workers": {
                "retriever": {
                    "model": "host-test",
                    "operations": ["read", "retrieve"],
                    "allowedTools": ["inspect_upstream_snapshot"],
                },
            },
        },
        "profiles": {
            "local": {
                "engine": "duckdb",
                "mode": "hermetic",
                "auth": "none",
            }
        },
    }
    if base_image is not None:
        data["runtime"] = {"base": base_image}
    return data


class FakeEngineAdapter:
    def __init__(self) -> None:
        self.provisioned = False
        self.torn_down = False
        self.queries: list[str] = []

    def provision(self) -> None:
        self.provisioned = True

    def teardown(self) -> None:
        self.torn_down = True

    def execute_readonly(self, sql: str) -> list[dict[str, Any]]:
        self.queries.append(sql)
        return [{"ok": 1, "sql": sql}]


def _make_broker(tmp_path: Path, adapter: FakeEngineAdapter | None = None) -> HostBroker:
    fixtures_dir = tmp_path / "fixtures"
    snapshot_dir = fixtures_dir / "snapshots" / "ops"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    (snapshot_dir / "status.json").write_text('{"healthy": true}', encoding="utf-8")

    manifest = GloveboxManifest.model_validate(_sample_manifest_data())
    return HostBroker(
        manifest,
        workspace_dir=tmp_path / "workspace",
        fixtures_dir=fixtures_dir,
        artifacts_dir=tmp_path / "artifacts",
        run_id="run-broker-1",
        signing_key="test-secret",
        engine_adapter=adapter or FakeEngineAdapter(),
    )


def test_detect_container_runtime_priority_and_preferences() -> None:
    def which_all(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in {"docker", "podman", "container"} else None

    assert detect_container_runtime(which=which_all) == "docker"
    assert detect_container_runtime("podman", which=which_all) == "podman"
    assert detect_container_runtime("apple-container", which=which_all) == "apple-container"
    assert detect_container_runtime("container", which=which_all) == "apple-container"

    assert (
        detect_container_runtime(which=lambda n: "/usr/bin/podman" if n == "podman" else None)
        == "podman"
    )
    assert (
        detect_container_runtime(which=lambda n: "/usr/bin/container" if n == "container" else None)
        == "apple-container"
    )


def test_detect_container_runtime_errors() -> None:
    with pytest.raises(RuntimeError, match="No supported container runtime"):
        detect_container_runtime(which=lambda _n: None)

    with pytest.raises(RuntimeError, match="Preferred container runtime 'podman'"):
        detect_container_runtime(
            "podman",
            which=lambda n: "/usr/bin/docker" if n == "docker" else None,
        )

    with pytest.raises(ValueError, match="Unsupported container runtime"):
        detect_container_runtime("rkt", which=lambda n: f"/usr/bin/{n}")


def test_build_container_command_hardening_and_mounts(
    tmp_path: Path, short_socket_path: Path
) -> None:
    workspace = tmp_path / "ws"
    fixtures = tmp_path / "fx"
    state = tmp_path / "st"
    config = LaunchConfig(
        workspace_dir=workspace,
        fixtures_dir=fixtures,
        state_dir=state,
        broker_socket_path=short_socket_path,
        command=("glovebox", "verify"),
        readonly_workspace=True,
        tmpfs_size_mb=512,
        memory_limit="4g",
        cpu_limit="4",
        pids_limit=128,
        extra_env={"CUSTOM_FLAG": "yes"},
        profile_name="local",
        run_id="run-123",
    )

    cmd = build_container_command(config, runtime="docker")

    assert cmd[:2] == ["docker", "run"]
    assert "--rm" in cmd
    assert "--read-only" in cmd
    assert cmd[cmd.index("--cap-drop") : cmd.index("--cap-drop") + 2] == ["--cap-drop", "ALL"]
    assert cmd[
        cmd.index("--security-opt") : cmd.index("--security-opt") + 2
    ] == ["--security-opt", "no-new-privileges"]
    assert cmd[cmd.index("--network") : cmd.index("--network") + 2] == ["--network", "none"]
    assert cmd[
        cmd.index("--tmpfs") : cmd.index("--tmpfs") + 2
    ] == ["--tmpfs", "/tmp:rw,noexec,nosuid,size=512m"]
    assert cmd[cmd.index("--pids-limit") : cmd.index("--pids-limit") + 2] == ["--pids-limit", "128"]
    assert cmd[cmd.index("--memory") : cmd.index("--memory") + 2] == ["--memory", "4g"]
    assert cmd[cmd.index("--cpus") : cmd.index("--cpus") + 2] == ["--cpus", "4"]

    volumes = [cmd[idx + 1] for idx, tok in enumerate(cmd) if tok == "-v"]
    assert f"{workspace.resolve()}:/workspace:ro" in volumes
    assert f"{fixtures.resolve()}:/fixtures:ro" in volumes
    assert f"{state.resolve()}:/state:rw" in volumes
    assert f"{short_socket_path.resolve()}:{CONTAINER_BROKER_SOCKET_PATH}:rw" in volumes

    envs = [cmd[idx + 1] for idx, tok in enumerate(cmd) if tok == "-e"]
    assert "GLOVEBOX_IN_SANDBOX=1" in envs
    assert "GLOVEBOX_SELFTEST_CLEAN_HOME=1" in envs
    assert "GLOVEBOX_SELFTEST_REQUIRE_NO_NETWORK=1" in envs
    assert "GLOVEBOX_REQUIRE_NO_NETWORK=1" in envs
    assert "GLOVEBOX_REQUIRE_RO_FIXTURES=1" in envs
    assert f"GLOVEBOX_BROKER_SOCKET={CONTAINER_BROKER_SOCKET_PATH}" in envs
    assert "GLOVEBOX_RUN_ID=run-123" in envs
    assert "GLOVEBOX_PROFILE=local" in envs
    assert "CUSTOM_FLAG=yes" in envs
    assert cmd[-3:] == [DEFAULT_SANDBOX_IMAGE, "glovebox", "verify"]


def test_build_container_command_apple_container_and_network_opt_in(tmp_path: Path) -> None:
    config = LaunchConfig(
        image="custom/glovebox:dev",
        workspace_dir=tmp_path,
        allow_network=True,
        run_selftest=False,
    )
    cmd = build_container_command(config, runtime="apple-container")

    assert cmd[:4] == ["container", "run", "--rm", "--read-only"]
    assert "--cap-drop" not in cmd
    assert "--security-opt" not in cmd
    assert "--pids-limit" not in cmd
    assert "--network" not in cmd
    envs = [cmd[idx + 1] for idx, tok in enumerate(cmd) if tok == "-e"]
    assert "GLOVEBOX_SELFTEST=0" in envs
    assert "GLOVEBOX_SELFTEST_REQUIRE_NO_NETWORK=1" not in envs
    assert "GLOVEBOX_IN_SANDBOX=1" in envs


@pytest.mark.parametrize(
    "forbidden_key",
    [
        *sorted(FORBIDDEN_SANDBOX_ENV_EXACT),
        "aws_secret_access_key",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "SNOWFLAKE_ACCOUNT_SECRET",
        "ANTHROPIC_CUSTOM_TOKEN",
        "OPENAI_ORG_KEY",
        "GEMINI_TOKEN",
        "GITHUB_APP_KEY",
        "GH_ENTERPRISE_TOKEN",
        "SSH_PRIVATE_KEY",
        "GLOVEBOX_SIGNING_SECRET",
    ],
)
def test_build_container_command_blocks_forbidden_env(tmp_path: Path, forbidden_key: str) -> None:
    config = LaunchConfig(
        workspace_dir=tmp_path,
        extra_env={forbidden_key: "secret-value"},
    )
    with pytest.raises(PermissionError, match="forbidden credential"):
        build_container_command(config, runtime="docker")


def test_build_container_command_cannot_override_sandbox_guards(tmp_path: Path) -> None:
    config = LaunchConfig(
        workspace_dir=tmp_path,
        extra_env={"GLOVEBOX_IN_SANDBOX": "0", "GLOVEBOX_SELFTEST_CLEAN_HOME": "0"},
    )
    cmd = build_container_command(config, runtime="podman")
    envs = [cmd[idx + 1] for idx, tok in enumerate(cmd) if tok == "-e"]
    assert "GLOVEBOX_IN_SANDBOX=1" in envs
    assert "GLOVEBOX_IN_SANDBOX=0" not in envs
    assert "GLOVEBOX_SELFTEST_CLEAN_HOME=1" in envs
    assert "GLOVEBOX_SELFTEST_CLEAN_HOME=0" not in envs


def test_launch_config_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="image"):
        LaunchConfig(image="  ", workspace_dir=tmp_path)
    with pytest.raises(ValueError, match="tmpfs_size_mb"):
        LaunchConfig(workspace_dir=tmp_path, tmpfs_size_mb=0)
    with pytest.raises(ValueError, match="pids_limit"):
        LaunchConfig(workspace_dir=tmp_path, pids_limit=0)


def test_host_broker_bridge_and_unix_client_with_real_host_broker(
    tmp_path: Path, short_socket_path: Path
) -> None:
    adapter = FakeEngineAdapter()
    broker = _make_broker(tmp_path, adapter=adapter)

    with HostBrokerBridge(broker, short_socket_path) as bridge:
        assert bridge.socket_path.exists()
        assert bridge.socket_path.is_socket()
        assert stat.S_IMODE(bridge.socket_path.stat().st_mode) == 0o600

        client = UnixSocketBrokerClient(bridge.socket_path)
        health = client.health()
        assert health["status"] == "ok"
        assert health["run_id"] == "run-broker-1"

        query_res = client.call_tool(
            "bounded_readonly_query",
            {"sql": "SELECT 1 AS val"},
            actor="director",
        )
        assert query_res["success"] is True
        assert query_res["output"]["rows"] == [{"ok": 1, "sql": "SELECT 1 AS val"}]
        assert adapter.queries == ["SELECT 1 AS val"]

        snap_res = client.call_tool(
            "inspect_upstream_snapshot",
            {"snapshot_id": "ops"},
            actor="worker",
            worker_name="retriever",
        )
        assert snap_res["success"] is True
        assert snap_res["output"]["snapshot_id"] == "ops"

        with pytest.raises(ToolPolicyViolationError):
            client.call_tool(
                "run_tests",
                {},
                actor="worker",
                worker_name="retriever",
            )

        with pytest.raises(ToolPolicyViolationError, match="worker_name"):
            client.call_tool("inspect_upstream_snapshot", {}, actor="worker")

        # Malformed JSON on raw socket must return structured error without crashing bridge.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as raw_sock:
            raw_sock.connect(str(bridge.socket_path))
            raw_sock.sendall(b"{not-json\n")
            with raw_sock.makefile("r", encoding="utf-8") as reader:
                err_resp = json.loads(reader.readline())
        assert err_resp["ok"] is False
        assert "Invalid JSON" in err_resp["error"]

        # Bridge remains healthy after malformed input.
        assert client.health()["status"] == "ok"

    assert not short_socket_path.exists()
    root, count = broker.audit_chain_state()
    assert root is not None
    assert count >= 2


def test_host_broker_bridge_supports_custom_dispatch_broker_and_default_short_path() -> None:
    calls: list[tuple[str, dict[str, Any], str | None, str | None]] = []

    class CustomDispatchBroker:
        def dispatch(
            self,
            tool: str,
            arguments: dict[str, Any],
            *,
            actor: str | None = None,
            worker_name: str | None = None,
        ) -> dict[str, Any]:
            calls.append((tool, arguments, actor, worker_name))
            return {"tool": tool, "success": True, "output": {"echo": arguments}}

    bridge = HostBrokerBridge(CustomDispatchBroker())
    sock_path = bridge.start()
    try:
        assert len(str(sock_path).encode("utf-8")) <= 103
        client = UnixSocketBrokerClient(sock_path)
        res = client.call_tool("lint_sql", {"sql": "SELECT 1"}, actor="director")
        assert res["output"] == {"echo": {"sql": "SELECT 1"}}
        assert calls == [("lint_sql", {"sql": "SELECT 1"}, "director", None)]
    finally:
        bridge.stop()

    assert not sock_path.exists()
    assert not sock_path.parent.exists()


def test_host_broker_bridge_rejects_non_socket_and_overlong_path(
    tmp_path: Path, short_socket_path: Path
) -> None:
    short_socket_path.write_text("hi", encoding="utf-8")
    with pytest.raises(FileExistsError):
        HostBrokerBridge(object(), short_socket_path).start()

    overlong = tmp_path / ("a" * 120) / "b.sock"
    with pytest.raises(ValueError, match="103 bytes"):
        HostBrokerBridge(object(), overlong).start()


def test_sandbox_launcher_plan_and_dry_run(tmp_path: Path) -> None:
    manifest = GloveboxManifest.model_validate(_sample_manifest_data(base_image="glovebox:custom"))
    adapter = FakeEngineAdapter()
    broker = _make_broker(tmp_path, adapter=adapter)
    called: list[list[str]] = []

    def fail_if_called(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        called.append(cmd)
        raise AssertionError("command_runner should not be invoked during plan/dry_run")

    launcher = SandboxLauncher(
        manifest=manifest,
        broker=broker,
        adapter=adapter,
        command_runner=fail_if_called,
    )
    config = LaunchConfig(
        workspace_dir=tmp_path / "workspace",
        fixtures_dir=tmp_path / "fixtures",
        runtime="podman",
        run_id="dry-run-1",
    )

    planned = launcher.plan(config)
    assert planned[0] == "podman"
    assert "glovebox:custom" in planned
    assert any(item == "GLOVEBOX_PROFILE=local" for item in planned)

    result = launcher.launch(config, dry_run=True, provision_adapter=True, teardown_adapter=True)
    assert result.dry_run is True
    assert result.exit_code == 0
    assert result.runtime == "podman"
    assert result.run_id == "dry-run-1"
    assert result.teardown_ran is False
    assert result.runtime_attestation["outer_sandbox"] == "podman"
    assert not adapter.provisioned
    assert not adapter.torn_down
    assert called == []


def test_sandbox_launcher_end_to_end_with_broker_bridge_and_adapter(tmp_path: Path) -> None:
    adapter = FakeEngineAdapter()
    broker = _make_broker(tmp_path, adapter=adapter)
    observed_commands: list[list[str]] = []
    client_outputs: list[dict[str, Any]] = []

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        observed_commands.append(cmd)
        assert adapter.provisioned is True
        assert adapter.torn_down is False
        # Extract the host broker socket mounted into /run/glovebox/broker.sock.
        vol_entries = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-v"]
        host_socket = next(
            entry.split(":", 1)[0]
            for entry in vol_entries
            if f":{CONTAINER_BROKER_SOCKET_PATH}:" in entry
        )
        client = UnixSocketBrokerClient(host_socket)
        client_outputs.append(
            client.call_tool(
                "bounded_readonly_query",
                {"sql": "SELECT 42 AS answer"},
                actor="director",
            )
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="sandbox ok\n", stderr="")

    launcher = SandboxLauncher(
        manifest=broker.manifest,
        broker=broker,
        adapter=adapter,
        command_runner=fake_runner,
    )
    config = LaunchConfig(
        workspace_dir=tmp_path / "workspace",
        fixtures_dir=tmp_path / "fixtures",
        runtime="docker",
    )

    result = launcher.launch(config, provision_adapter=True, teardown_adapter=True)

    assert result.dry_run is False
    assert result.exit_code == 0
    assert result.stdout == "sandbox ok\n"
    assert result.runtime == "docker"
    assert result.teardown_ran is True
    assert adapter.provisioned is True
    assert adapter.torn_down is True
    assert result.broker_socket_path is not None
    assert not result.broker_socket_path.exists()
    assert len(observed_commands) == 1
    assert client_outputs[0]["success"] is True
    assert result.audit_chain_root is not None
    assert result.audit_entry_count == 1
    assert result.runtime_attestation["outer_sandbox"] == "docker"


def test_sandbox_launcher_teardown_runs_on_container_failure_and_exception(tmp_path: Path) -> None:
    adapter = FakeEngineAdapter()
    broker = _make_broker(tmp_path, adapter=adapter)

    launcher_nonzero = SandboxLauncher(
        broker=broker,
        adapter=adapter,
        command_runner=lambda cmd: subprocess.CompletedProcess(cmd, 2, stdout="", stderr="boom"),
    )
    config = LaunchConfig(workspace_dir=tmp_path / "workspace", runtime="docker")

    res = launcher_nonzero.launch(config, provision_adapter=True, teardown_adapter=True)
    assert res.exit_code == 2
    assert res.stderr == "boom"
    assert res.teardown_ran is True
    assert adapter.torn_down is True
    assert res.broker_socket_path is not None
    assert not res.broker_socket_path.exists()

    adapter_exc = FakeEngineAdapter()

    def exploding_runner(_cmd: list[str]) -> subprocess.CompletedProcess[str]:
        raise RuntimeError("runner crashed")

    launcher_exc = SandboxLauncher(
        broker=broker,
        adapter=adapter_exc,
        command_runner=exploding_runner,
    )
    with pytest.raises(RuntimeError, match="runner crashed"):
        launcher_exc.launch(config, provision_adapter=True, teardown_adapter=True)
    assert adapter_exc.provisioned is True
    assert adapter_exc.torn_down is True
