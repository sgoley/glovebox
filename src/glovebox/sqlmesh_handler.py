"""Host-side SQLMesh operations exposed through the governed broker."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from glovebox.manifest import GloveboxManifest, Profile, TransformConfig
from glovebox.protocols.tooling import ToolResult

_FORBIDDEN_TOKEN_CHARS = frozenset(
    {";", "|", "&", "$", "`", "\n", "\r", "(", ")", "<", ">", "\x00"}
)
_LINE_STATUS = re.compile(
    r"(?:^|\s)(?P<name>[A-Za-z0-9_.:-]+)(?:\s+|\s*\.\.\.\s*)"
    r"(?P<status>PASS|PASSED|WARN|WARNING|FAIL|FAILED|ERROR)(?:\s|$)",
    re.IGNORECASE,
)


class SqlmeshHostHandler:
    """Run constrained SQLMesh commands on the trusted host."""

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
        sqlmesh_executable: str = "sqlmesh",
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.manifest = manifest
        self.profile = profile
        self.workspace_dir = Path(workspace_dir).expanduser().resolve()
        self.fixtures_dir = Path(fixtures_dir).expanduser().resolve()
        self.artifacts_dir = Path(artifacts_dir).expanduser().resolve()
        self.run_id = run_id
        self.engine_adapter = engine_adapter
        self.sqlmesh_executable = sqlmesh_executable
        self.runner = runner or subprocess.run
        self.transform: TransformConfig | None = manifest.transform

    def run_transform(self, arguments: Mapping[str, Any]) -> ToolResult:
        self._validate_tokens(arguments)
        command = self._token(arguments.get("command", "plan"), "command")
        if command not in {"plan", "run"}:
            raise ValueError("command must be one of: plan, run")
        project_dir = self._project_dir()
        target_env = self._target_environment(arguments, check_write=True)
        argv = self._base_argv(project_dir, arguments)
        argv.extend([command, target_env])
        if command == "plan":
            argv.extend(["--auto-apply", "--no-prompts"])
            include_unmodified = arguments.get(
                "include_unmodified",
                self.transform.include_unmodified if self.transform else False,
            )
            if not isinstance(include_unmodified, bool):
                raise ValueError("include_unmodified must be a boolean")
            if include_unmodified:
                argv.append("--include-unmodified")
        skip_backfill = arguments.get("skip_backfill", False)
        if not isinstance(skip_backfill, bool):
            raise ValueError("skip_backfill must be a boolean")
        if skip_backfill:
            argv.append("--skip-backfill")
        argv.extend(self._date_args(arguments))
        for model in self._selection_models(arguments):
            argv.extend(["--select-model", model])
        return self._execute("run_transform", argv, project_dir, target_env, command)

    def run_tests(self, arguments: Mapping[str, Any]) -> ToolResult:
        self._validate_tokens(arguments)
        mode = self._token(arguments.get("mode", "all"), "mode")
        if mode not in {"all", "unit", "audit"}:
            raise ValueError("mode must be one of: all, unit, audit")
        project_dir = self._project_dir()
        target_env = self._target_environment(arguments, check_write=False)
        base = self._base_argv(project_dir, arguments)
        commands: list[tuple[list[str], str]] = []
        if mode in {"all", "unit"}:
            test_argv = [*base, "test"]
            pattern = arguments.get("pattern")
            if pattern is not None:
                test_argv.extend(["-k", self._token(pattern, "pattern")])
            commands.append((test_argv, "unit_tests"))
        if mode in {"all", "audit"}:
            audit_argv = [*base, "audit"]
            audit_argv.extend(self._date_args(arguments))
            model = arguments.get("model", arguments.get("table"))
            if model is not None:
                audit_argv.extend(["--model", self._token(model, "model")])
            commands.append((audit_argv, "audits"))

        outputs: list[dict[str, Any]] = []
        node_results: dict[str, str] = {}
        success = True
        for argv, command_name in commands:
            try:
                completed = self._run(argv, project_dir, target_env)
            except OSError as exc:
                outputs.append({"argv": argv, "stdout": "", "stderr": str(exc), "returncode": None})
                node_results[f"sqlmesh:{command_name}"] = "fail"
                success = False
                continue
            output = f"{completed.stdout}\n{completed.stderr}"
            node_results[f"sqlmesh:{command_name}"] = (
                "pass" if completed.returncode == 0 else "fail"
            )
            line_results = self._parse_line_results(output, command_name)
            node_results.update(line_results)
            success = success and completed.returncode == 0 and not any(
                status == "fail" for status in line_results.values()
            )
            outputs.append(
                {
                    "argv": argv,
                    "stdout": completed.stdout,
                    "stderr": completed.stderr,
                    "returncode": completed.returncode,
                }
            )
        cost_summary = self._reconcile_costs()
        metadata = {
            "argv": [item["argv"] for item in outputs],
            "returncode": 0 if success else 1,
            "node_results": node_results,
            "cost_summary": cost_summary,
            "artifact_paths": [],
        }
        return ToolResult(
            "run_tests",
            success,
            output={"commands": outputs},
            error=None if success else "one or more SQLMesh tests or audits failed",
            metadata=metadata,
        )

    def diff_schema(self, arguments: Mapping[str, Any]) -> ToolResult:
        return self._table_diff(arguments, schema_only=True)

    def diff_data(self, arguments: Mapping[str, Any]) -> ToolResult:
        return self._table_diff(arguments, schema_only=False)

    def _table_diff(self, arguments: Mapping[str, Any], *, schema_only: bool) -> ToolResult:
        self._validate_tokens(arguments)
        project_dir = self._project_dir()
        target_env = self._target_environment(arguments, check_write=False)
        baseline = self._token(
            arguments.get(
                "baseline_environment",
                self.transform.baseline_environment if self.transform else "prod",
            ),
            "baseline_environment",
        )
        model = arguments.get("model", arguments.get("table"))
        if model is None:
            raise ValueError("table_diff requires a model or table")
        model = self._token(model, "model")
        argv = self._base_argv(project_dir, arguments)
        argv.extend(["table_diff", f"{baseline}:{target_env}", model])
        if schema_only:
            argv.append("--schema-only")
        else:
            argv.append("--show-sample")
            limit = arguments.get("limit", self.manifest.effective_tool_policy.max_preview_rows)
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                raise ValueError("limit must be a positive integer")
            limit = min(limit, self.manifest.effective_tool_policy.max_preview_rows)
            argv.extend(["--limit", str(limit)])
        return self._execute(
            "diff_schema" if schema_only else "diff_data", argv, project_dir, target_env
        )

    def _base_argv(self, project_dir: Path, arguments: Mapping[str, Any]) -> list[str]:
        executable = self.sqlmesh_executable
        if executable == "sqlmesh" and self.transform and self.transform.executable:
            executable = self.transform.executable
        argv = [executable, "-p", str(project_dir)]
        gateway = arguments.get("gateway", self.transform.gateway if self.transform else None)
        if gateway is not None:
            argv.extend(["--gateway", self._token(gateway, "gateway")])
        return argv

    def _project_dir(self) -> Path:
        configured = self.transform.project_dir if self.transform else "/workspace"
        path = Path(configured)
        if path.is_absolute() and (
            path == Path("/workspace") or Path("/workspace") in path.parents
        ):
            resolved = (self.workspace_dir / path.relative_to("/workspace")).resolve()
        elif path.is_absolute():
            resolved = path.resolve()
        else:
            resolved = (self.workspace_dir / path).resolve()
        if not self._inside(resolved, self.workspace_dir):
            raise ValueError("transform project_dir must resolve inside workspace_dir")
        return resolved

    def _target_environment(self, arguments: Mapping[str, Any], *, check_write: bool) -> str:
        target = arguments.get("environment")
        if target is None:
            target = getattr(self.engine_adapter, "target_namespace", None)
        if target is None:
            target = self.profile.target_namespace
        if target is None:
            target = f"_sandbox_{self.run_id}"
        target = self._token(target, "environment")
        if check_write:
            baseline = self.transform.baseline_environment if self.transform else "prod"
            protected = {
                "prod",
                "production",
                self._token(baseline, "baseline_environment").lower(),
            }
            if target.lower() in protected:
                raise ValueError(f"refusing SQLMesh writes to protected environment: {target}")
        return target

    def _selection_models(self, arguments: Mapping[str, Any]) -> list[str]:
        for key in ("select_models", "selector", "select", "models"):
            if arguments.get(key) is not None:
                return self._tokens(arguments[key], key)
        return []

    def _validate_tokens(self, arguments: Mapping[str, Any]) -> None:
        for key in (
            "environment",
            "gateway",
            "pattern",
            "start",
            "end",
            "table",
            "model",
            "command",
        ):
            if arguments.get(key) is not None:
                self._token(arguments[key], key)
        for key in ("select_models", "selector", "select", "models"):
            if arguments.get(key) is not None:
                self._tokens(arguments[key], key)

    def _tokens(self, value: Any, label: str) -> list[str]:
        values = (
            list(value) if isinstance(value, Sequence) and not isinstance(value, str) else [value]
        )
        return [self._token(item, label) for item in values]

    def _date_args(self, arguments: Mapping[str, Any]) -> list[str]:
        start = arguments.get("start")
        end = arguments.get("end")
        use_logical_clock = arguments.get("use_logical_clock", False)
        if not isinstance(use_logical_clock, bool):
            raise ValueError("use_logical_clock must be a boolean")
        if end is None and self.manifest.time and self.manifest.time.as_of and (
            use_logical_clock or start is not None
        ):
            end = self.manifest.time.as_of.isoformat()
        result: list[str] = []
        if start is not None:
            result.extend(["--start", self._token(start, "start")])
        if end is not None:
            result.extend(["--end", self._token(end, "end")])
        return result

    def _execute(
        self,
        tool_name: str,
        argv: list[str],
        project_dir: Path,
        target_env: str,
        node_name: str | None = None,
    ) -> ToolResult:
        try:
            completed = self._run(argv, project_dir, target_env)
        except OSError as exc:
            return ToolResult(
                tool_name,
                False,
                output={"stdout": "", "stderr": str(exc)},
                error=str(exc),
                metadata={
                    "argv": argv,
                    "returncode": None,
                    "node_results": {f"sqlmesh:{node_name}": "fail"} if node_name else {},
                    "cost_summary": self._reconcile_costs(),
                    "artifact_paths": [],
                },
            )
        node_results = (
            {f"sqlmesh:{node_name}": "pass" if completed.returncode == 0 else "fail"}
            if node_name
            else {}
        )
        cost_summary = self._reconcile_costs()
        metadata = {
            "argv": argv,
            "returncode": completed.returncode,
            "node_results": node_results,
            "cost_summary": cost_summary,
            "artifact_paths": [],
        }
        output = {"stdout": completed.stdout, "stderr": completed.stderr}
        error = None if completed.returncode == 0 else (
            completed.stderr.strip() or f"sqlmesh exited with code {completed.returncode}"
        )
        return ToolResult(tool_name, completed.returncode == 0, output, error, metadata)

    def _run(
        self, argv: list[str], project_dir: Path, target_env: str
    ) -> subprocess.CompletedProcess[str]:
        environment = dict(os.environ)
        environment["GLOVEBOX_RUN_ID"] = self.run_id
        environment["GLOVEBOX_TARGET_NAMESPACE"] = target_env
        return self.runner(
            argv,
            cwd=str(project_dir),
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def _reconcile_costs(self) -> dict[str, Any]:
        executor = getattr(self.engine_adapter, "executor", None)
        reconcile = getattr(executor, "reconcile_jobs", None)
        if not callable(reconcile):
            return {}
        namespaces = getattr(self.engine_adapter, "namespace_family", None)
        if not namespaces:
            namespaces = [getattr(self.engine_adapter, "target_namespace", "")]
        allowed = {str(item) for item in namespaces if item}
        allowed.update(str(item) for item in (self.profile.read_only_namespaces or []) if item)
        try:
            result = reconcile(self.run_id, allowed_namespaces=allowed)
        except Exception:
            return {}
        return dict(result) if isinstance(result, Mapping) else {}

    @staticmethod
    def _parse_line_results(output: str, kind: str) -> dict[str, str]:
        results: dict[str, str] = {}
        for line in output.splitlines():
            match = _LINE_STATUS.search(line.strip())
            if match:
                status = match.group("status").lower()
                value = (
                    "pass"
                    if status in {"pass", "passed"}
                    else "warn"
                    if status in {"warn", "warning"}
                    else "fail"
                )
                results[f"sqlmesh:{kind}:{match.group('name')}"] = value
        return results

    @staticmethod
    def _token(value: Any, label: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError(f"{label} must be a non-empty string")
        if value.startswith("-") or any(char in _FORBIDDEN_TOKEN_CHARS for char in value):
            raise ValueError(f"unsafe {label} token")
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError(f"unsafe {label} token")
        return value

    @staticmethod
    def _inside(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False


__all__ = ["SqlmeshHostHandler"]
