"""Host-side dbt operations exposed through the governed broker."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from glovebox.manifest import GloveboxManifest, Profile, TransformConfig, UpstreamSnapshot
from glovebox.protocols.tooling import ToolResult

_FORBIDDEN_TOKEN_CHARS = frozenset(
    {";", "|", "&", "$", "`", "\n", "\r", "(", ")", "<", ">", "\x00"}
)
_STATUS_MAP = {
    "success": "pass",
    "pass": "pass",
    "warn": "warn",
    "error": "fail",
    "fail": "fail",
}


class DbtHostHandler:
    """Run constrained dbt commands on the trusted host, outside the agent sandbox."""

    def __init__(
        self,
        manifest: GloveboxManifest,
        profile: Profile,
        *,
        workspace_dir: str | Path = ".",
        fixtures_dir: str | Path = ".glovebox/fixtures",
        artifacts_dir: str | Path = ".glovebox/artifacts",
        run_id: str = "run",
        engine_adapter: Any | None = None,
        dbt_executable: str = "dbt",
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.manifest = manifest
        self.profile = profile
        self.workspace_dir = Path(workspace_dir).expanduser().resolve()
        self.fixtures_dir = Path(fixtures_dir).expanduser().resolve()
        self.artifacts_dir = Path(artifacts_dir).expanduser().resolve()
        self.run_id = run_id
        self.engine_adapter = engine_adapter
        self.dbt_executable = dbt_executable
        self.runner = runner or subprocess.run
        self.transform: TransformConfig | None = manifest.transform

    def run_transform(self, arguments: Mapping[str, Any]) -> ToolResult:
        command = arguments.get("command", "build")
        command = self._token(command, "command")
        if command not in {"build", "run", "compile"}:
            raise ValueError("command must be one of: build, run, compile")
        argv = self._build_argv(command, arguments)
        return self._execute("run_transform", argv, arguments)

    def run_tests(self, arguments: Mapping[str, Any]) -> ToolResult:
        if "command" in arguments and self._token(arguments["command"], "command") != "test":
            raise ValueError("run_tests only supports the dbt test command")
        argv = self._build_argv("test", arguments)
        return self._execute("run_tests", argv, arguments)

    def diff_schema(self, arguments: Mapping[str, Any]) -> ToolResult:
        self._static_analysis(arguments)
        if "command" in arguments and self._token(arguments["command"], "command") != "ls":
            raise ValueError("diff_schema only supports the dbt ls command")
        project_dir = self._project_dir()
        state_dir = self._state_dir(arguments)
        argv = [self._executable(), "ls", "--output", "json", "--project-dir", str(project_dir)]
        argv.extend(self._state_args(state_dir, arguments))
        argv.extend(self._selector_args(arguments))
        argv.extend(self._exclude_args(arguments))
        argv.extend(self._vars_args(arguments))
        target = arguments.get("target")
        if target is not None:
            argv.extend(["--target", self._token(target, "target")])

        try:
            completed = self._run(argv, project_dir, arguments)
        except OSError as exc:
            return self._failure("diff_schema", argv, str(exc))
        current_path = project_dir / "target" / "manifest.json"
        baseline_path = state_dir / "manifest.json" if state_dir else None
        current = self._read_manifest(current_path)
        baseline = self._read_manifest(baseline_path) if baseline_path else None
        listed = self._parse_ls(completed.stdout)
        if current is None:
            current = {
                "nodes": {
                    item.get("unique_id", str(index)): item for index, item in enumerate(listed)
                }
            }

        if baseline is None:
            output: dict[str, Any] = {
                "nodes": sorted((current.get("nodes") or {}).keys()),
                "node_count": len(current.get("nodes") or {}),
                "baseline_available": False,
            }
        else:
            output = self._schema_diff(baseline, current)
            output["baseline_available"] = True
        artifact_paths = [
            str(path) for path in (current_path, baseline_path) if path and path.is_file()
        ]
        metadata = {
            "argv": argv,
            "returncode": completed.returncode,
            "node_results": {},
            "cost_summary": {},
            "artifact_paths": artifact_paths,
        }
        if completed.returncode != 0:
            return ToolResult(
                "diff_schema",
                False,
                output=output,
                error=completed.stderr.strip() or f"dbt exited with code {completed.returncode}",
                metadata=metadata,
            )
        return ToolResult("diff_schema", True, output=output, metadata=metadata)

    def _build_argv(self, command: str, arguments: Mapping[str, Any]) -> list[str]:
        project_dir = self._project_dir()
        state_dir = self._state_dir(arguments)
        static_analysis = self._static_analysis(arguments)
        argv = [self._executable(), command, "--project-dir", str(project_dir)]
        argv.extend(self._state_args(state_dir, arguments))
        if self._is_fusion() and static_analysis is not None and command in {
            "build",
            "run",
            "compile",
            "test",
        }:
            argv.extend(["--static-analysis", static_analysis])
        defer_state_dir = self._defer_state_dir() if self._is_fusion() else None
        defer = arguments.get("defer", self.transform.defer if self.transform else False)
        if not isinstance(defer, bool):
            raise ValueError("defer must be a boolean")
        if defer and defer_state_dir is not None and defer_state_dir != state_dir:
            argv.extend(["--defer-state", str(defer_state_dir)])
        argv.extend(self._selector_args(arguments))
        argv.extend(self._exclude_args(arguments))
        argv.extend(self._vars_args(arguments))
        target = arguments.get("target")
        if target is not None:
            argv.extend(["--target", self._token(target, "target")])
        full_refresh = arguments.get("full_refresh", False)
        if not isinstance(full_refresh, bool):
            raise ValueError("full_refresh must be a boolean")
        if full_refresh and command in {"run", "build"}:
            argv.append("--full-refresh")
        return argv

    def _is_fusion(self) -> bool:
        if self.transform is not None:
            return self.transform.engine == "dbt-fusion"
        features = self.manifest.runtime.features if self.manifest.runtime else []
        return "dbt-fusion" in features

    def _executable(self) -> str:
        if self.dbt_executable == "dbt" and self.transform and self.transform.executable:
            return self.transform.executable
        return self.dbt_executable

    def _static_analysis(self, arguments: Mapping[str, Any]) -> str | None:
        value = arguments.get("static_analysis")
        if value is None and self._is_fusion():
            value = (self.transform.static_analysis if self.transform else None) or "baseline"
        if value is not None:
            value = self._token(value, "static_analysis")
            if value not in {"baseline", "strict", "off"}:
                raise ValueError("static_analysis must be baseline, strict, or off")
        return value

    def _project_dir(self) -> Path:
        configured = self.transform.project_dir if self.transform else "/workspace"
        path = Path(configured)
        if path.is_absolute() and (
            path == Path("/workspace") or Path("/workspace") in path.parents
        ):
            relative = path.relative_to("/workspace")
            resolved = (self.workspace_dir / relative).resolve()
        elif path.is_absolute():
            resolved = path.resolve()
        else:
            resolved = (self.workspace_dir / path).resolve()
        if not self._inside(resolved, self.workspace_dir):
            raise ValueError("transform project_dir must resolve inside workspace_dir")
        return resolved

    def _state_dir(self, arguments: Mapping[str, Any]) -> Path | None:
        explicit = arguments.get("state")
        configured_id = self.transform.state_snapshot_id if self.transform else None
        if explicit is not None:
            if configured_id:
                snapshot = self._snapshot(configured_id)
                configured_dir = self._snapshot_mount(snapshot)
                candidate = self._resolve_fixture_state(explicit)
                if candidate != configured_dir:
                    raise ValueError("state must use the configured state snapshot mount")
            else:
                candidate = self._resolve_fixture_state(explicit)
            return candidate if candidate.is_dir() else None
        if not configured_id:
            return None
        snapshot = self._snapshot(configured_id)
        candidate = self._snapshot_mount(snapshot)
        return candidate if candidate.is_dir() else None

    def _snapshot(self, snapshot_id: str) -> UpstreamSnapshot:
        snapshot = next(
            (item for item in self.manifest.upstream_snapshots if item.id == snapshot_id), None
        )
        if snapshot is None:
            raise ValueError(f"Unknown dbt state snapshot: {snapshot_id}")
        return snapshot

    def _defer_state_dir(self) -> Path | None:
        snapshot_id = self.transform.defer_state_snapshot_id if self.transform else None
        if not snapshot_id:
            return None
        candidate = self._snapshot_mount(self._snapshot(snapshot_id))
        return candidate if candidate.is_dir() else None

    def _snapshot_mount(self, snapshot: UpstreamSnapshot) -> Path:
        mount = Path(snapshot.mount_path)
        if mount.is_absolute():
            parts = mount.parts
            if "fixtures" in parts:
                candidate = self.fixtures_dir.joinpath(*parts[parts.index("fixtures") + 1 :])
            else:
                candidate = self.fixtures_dir / mount.name
        else:
            candidate = self.fixtures_dir / mount
        resolved = candidate.resolve()
        if not self._inside(resolved, self.fixtures_dir):
            raise ValueError("configured state snapshot mount escapes fixtures_dir")
        return resolved

    def _resolve_fixture_state(self, value: Any) -> Path:
        if not isinstance(value, str) or not value:
            raise ValueError("state must be a non-empty fixture-relative path")
        path = Path(value).expanduser()
        candidate = path.resolve() if path.is_absolute() else (self.fixtures_dir / path).resolve()
        if not self._inside(candidate, self.fixtures_dir):
            raise ValueError("state must resolve inside fixtures_dir")
        return candidate

    def _state_args(self, state_dir: Path | None, arguments: Mapping[str, Any]) -> list[str]:
        defer = arguments.get("defer", self.transform.defer if self.transform else False)
        favor_state = arguments.get(
            "favor_state", self.transform.favor_state if self.transform else False
        )
        if not isinstance(defer, bool) or not isinstance(favor_state, bool):
            raise ValueError("defer and favor_state must be booleans")
        if state_dir is None:
            return []
        result = ["--state", str(state_dir)]
        if defer:
            result.append("--defer")
        if favor_state:
            result.append("--favor-state")
        return result

    def _selector_args(self, arguments: Mapping[str, Any]) -> list[str]:
        value = arguments.get("selector")
        if value is None:
            value = arguments.get("select")
        if value is None:
            value = self.transform.selection if self.transform else None
        values = self._tokens(value, "selector")
        return ["--select", *values] if values else []

    def _exclude_args(self, arguments: Mapping[str, Any]) -> list[str]:
        values = self._tokens(arguments.get("exclude"), "exclude")
        tags = self._tokens(arguments.get("exclude_tags"), "exclude_tags")
        if self.transform:
            tags.extend(self._tokens(self.transform.exclude_tags, "exclude_tags"))
        values.extend(f"tag:{tag}" for tag in tags)
        return ["--exclude", *values] if values else []

    def _vars_args(self, arguments: Mapping[str, Any]) -> list[str]:
        if "vars" not in arguments:
            return []
        values = arguments["vars"]
        if not isinstance(values, dict):
            raise ValueError("vars must be an object")
        for key in values:
            if (
                not isinstance(key, str)
                or not key.isidentifier()
                or any(ord(character) < 32 or ord(character) == 127 for character in key)
            ):
                raise ValueError("vars keys must be safe identifiers without control characters")
        try:
            payload = json.dumps(values, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"vars must be JSON serializable: {exc}") from exc
        return ["--vars", payload]

    @staticmethod
    def _token(value: Any, label: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError(f"{label} must be a non-empty string")
        if value.startswith("-") or any(char in _FORBIDDEN_TOKEN_CHARS for char in value):
            raise ValueError(f"unsafe {label} token")
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError(f"unsafe {label} token")
        return value

    def _tokens(self, value: Any, label: str) -> list[str]:
        if value is None:
            return []
        values = (
            list(value) if isinstance(value, Sequence) and not isinstance(value, str) else [value]
        )
        return [self._token(item, label) for item in values]

    def _run(
        self,
        argv: list[str],
        project_dir: Path,
        arguments: Mapping[str, Any] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        environment = dict(os.environ)
        target_namespace = getattr(self.engine_adapter, "target_namespace", None)
        environment["GLOVEBOX_RUN_ID"] = self.run_id
        environment["GLOVEBOX_TARGET_NAMESPACE"] = str(
            target_namespace or self.profile.target_namespace or ""
        )
        if self._is_fusion():
            values = arguments or {}
            state_dir = self._state_dir(values)
            defer_state_dir = self._defer_state_dir()
            defer = values.get("defer", self.transform.defer if self.transform else False)
            if not isinstance(defer, bool):
                raise ValueError("defer must be a boolean")
            environment["DBT_ENGINE_PROJECT_DIR"] = str(project_dir)
            if state_dir is not None:
                environment["DBT_ENGINE_STATE"] = str(state_dir)
            environment["DBT_ENGINE_DEFER"] = "true" if defer else "false"
            if defer_state_dir is not None:
                environment["DBT_ENGINE_DEFER_STATE"] = str(defer_state_dir)
        return self.runner(
            argv,
            cwd=str(project_dir),
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def _execute(
        self, tool_name: str, argv: list[str], arguments: Mapping[str, Any] | None = None
    ) -> ToolResult:
        project_dir = self._project_dir()
        try:
            completed = self._run(argv, project_dir, arguments)
        except OSError as exc:
            return self._failure(tool_name, argv, str(exc))
        node_results, cost_summary, artifact_paths = self._execution_artifacts(project_dir)
        metadata = {
            "argv": argv,
            "returncode": completed.returncode,
            "node_results": node_results,
            "cost_summary": cost_summary,
            "artifact_paths": artifact_paths,
        }
        output = {"stdout": completed.stdout, "stderr": completed.stderr}
        error = None
        if completed.returncode != 0:
            error = completed.stderr.strip() or f"dbt exited with code {completed.returncode}"
        return ToolResult(tool_name, completed.returncode == 0, output, error, metadata)

    @staticmethod
    def _failure(tool_name: str, argv: list[str], error: str) -> ToolResult:
        return ToolResult(
            tool_name,
            False,
            output={"stdout": "", "stderr": error},
            error=error,
            metadata={
                "argv": argv,
                "returncode": None,
                "node_results": {},
                "cost_summary": {},
                "artifact_paths": [],
            },
        )

    def _execution_artifacts(
        self, project_dir: Path
    ) -> tuple[dict[str, str], dict[str, Any], list[str]]:
        target_dir = project_dir / "target"
        results_path = target_dir / "run_results.json"
        manifest_path = target_dir / "manifest.json"
        node_results: dict[str, str] = {}
        cost_summary: dict[str, Any] = {}
        if results_path.is_file():
            try:
                payload = json.loads(results_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = {}
            for item in payload.get("results", []) if isinstance(payload, dict) else []:
                if not isinstance(item, Mapping):
                    continue
                status = _STATUS_MAP.get(str(item.get("status", "")).lower())
                unique_id = item.get("unique_id")
                if unique_id and status:
                    node_results[str(unique_id)] = status
                response = item.get("adapter_response")
                if isinstance(response, Mapping):
                    for output_key, keys in (
                        ("total_bytes_billed", ("total_bytes_billed", "bytes_billed")),
                        (
                            "total_bytes_processed",
                            ("total_bytes_processed", "bytes_processed"),
                        ),
                    ):
                        value = next(
                            (response[key] for key in keys if response.get(key) is not None), None
                        )
                        if value is not None:
                            try:
                                cost_summary[output_key] = cost_summary.get(output_key, 0) + int(
                                    value
                                )
                            except (TypeError, ValueError):
                                continue
        executor = getattr(self.engine_adapter, "executor", None)
        reconcile = getattr(executor, "reconcile_jobs", None)
        if callable(reconcile):
            namespaces = getattr(self.engine_adapter, "namespace_family", None)
            if not namespaces:
                namespaces = [getattr(self.engine_adapter, "target_namespace", "")]
            allowed = {str(item) for item in namespaces if item}
            allowed.update(
                str(item) for item in (self.profile.read_only_namespaces or []) if item
            )
            try:
                reconciled = reconcile(self.run_id, allowed_namespaces=allowed)
                if isinstance(reconciled, Mapping):
                    cost_summary.update(reconciled)
            except Exception:
                # Local dbt runs and test doubles must remain usable when cloud
                # job reconciliation is unavailable.
                pass
        artifact_paths = [str(path) for path in (results_path, manifest_path) if path.is_file()]
        return node_results, cost_summary, artifact_paths

    @staticmethod
    def _read_manifest(path: Path | None) -> dict[str, Any] | None:
        if path is None or not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _parse_ls(stdout: str) -> list[dict[str, Any]]:
        result = []
        for line in stdout.splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                result.append(item)
        return result

    @staticmethod
    def _schema_diff(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, Any]:
        before = baseline.get("nodes") if isinstance(baseline.get("nodes"), Mapping) else {}
        after = current.get("nodes") if isinstance(current.get("nodes"), Mapping) else {}
        before_ids, after_ids = set(before), set(after)
        added = sorted(after_ids - before_ids)
        removed = sorted(before_ids - after_ids)
        changed = []
        for unique_id in sorted(before_ids & after_ids):
            old_columns = (before[unique_id] or {}).get("columns", {})
            new_columns = (after[unique_id] or {}).get("columns", {})
            if old_columns != new_columns:
                changed.append(
                    {
                        "unique_id": unique_id,
                        "before_columns": old_columns,
                        "after_columns": new_columns,
                    }
                )
        return {"added": added, "removed": removed, "changed": changed}

    @staticmethod
    def _inside(path: Path, root: Path) -> bool:
        return path == root or root in path.parents


__all__ = ["DbtHostHandler"]
