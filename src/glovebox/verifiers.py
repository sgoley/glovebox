"""Host-side executable verification gates and pinned data comparisons."""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import re
import shlex
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from glovebox.audit_chain import read_audit_chain_head
from glovebox.lockcheck import run_lock_check
from glovebox.manifest import GloveboxManifest, Profile, TransformConfig, VerifyGate
from glovebox.protocols.verifier import VerificationResult, VerificationStatus
from glovebox.receipts import ChangeBundle, ExecutionReceipt, sign_bundle

SubprocessRunner = Callable[..., Any]
StatsFetcher = Callable[..., Any]
Planner = Callable[..., Any]


@dataclass(frozen=True)
class TableComparison:
    """Comparable schema and content statistics for one table at a fixed pin."""

    table: str
    columns: list[tuple[str, str]]
    row_count: int
    canonical_sha256: str


@dataclass(frozen=True)
class ProdDiffResult:
    """Result of comparing a pinned baseline table with its sandbox counterpart."""

    passed: bool
    prod: TableComparison
    sandbox: TableComparison
    schema_matches: bool
    row_count_matches: bool
    content_matches: bool
    differences: list[str] = field(default_factory=list)
    pin_t: Any = None


def evaluate_slim_escalation(
    *,
    changed_files: list[str],
    removed_models: list[str] = (),
    removed_macros: list[str] = (),
    changed_external_sources: list[str] = (),
    lockfiles_changed: list[str] = (),
    vars_changed: bool = False,
    dbt_version_changed: bool = False,
    missing_baseline_coverage: list[str] = (),
    triggers: list[str] | None = None,
) -> tuple[Literal["slim", "full"], list[str]]:
    """Conservatively choose full execution when an enabled trigger is present.

    ``triggers`` is the resolved ``TransformConfig.requires_full_triggers`` list.
    The default list intentionally matches TransformConfig's defaults.
    """

    configured = set(triggers if triggers is not None else TransformConfig().requires_full_triggers)
    evidence: dict[str, tuple[bool, list[str]]] = {
        "removed_models": (bool(removed_models), removed_models),
        "removed_macros": (bool(removed_macros), removed_macros),
        "changed_external_sources": (
            bool(changed_external_sources),
            changed_external_sources,
        ),
        "package_lock_drift": (bool(lockfiles_changed), lockfiles_changed),
        "vars_drift": (vars_changed, ["vars changed"] if vars_changed else []),
        "dbt_version_drift": (
            dbt_version_changed,
            ["dbt version changed"] if dbt_version_changed else [],
        ),
        "missing_baseline_coverage": (
            bool(missing_baseline_coverage),
            missing_baseline_coverage,
        ),
    }
    reasons: list[str] = []
    for trigger in triggers if triggers is not None else TransformConfig().requires_full_triggers:
        if trigger not in configured:
            continue
        active, items = evidence.get(trigger, (True, [f"unrecognized trigger: {trigger}"]))
        if active:
            suffix = f": {', '.join(map(str, items))}" if items else ""
            reasons.append(f"{trigger}{suffix}")

    # File changes are retained as evidence and make unclassified changes safe to
    # execute slim only when none of the configured escalation signals apply.
    _ = changed_files
    return ("full", reasons) if reasons else ("slim", [])


def _quote_table(table: str) -> str:
    parts = table.split(".")
    if not parts or any(not part for part in parts):
        raise ValueError(f"Invalid table identifier: {table!r}")
    return ".".join('"' + part.replace('"', '""') + '"' for part in parts)


def _canonical_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return {"float": "nan"}
        if math.isinf(value):
            return {"float": "infinity" if value > 0 else "-infinity"}
        return value
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    if isinstance(value, datetime):
        return {"datetime": value.isoformat()}
    if isinstance(value, date):
        return {"date": value.isoformat()}
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    if isinstance(value, Mapping):
        return {str(key): _canonical_value(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    return {"type": type(value).__qualname__, "value": str(value)}


def _canonical_row(row: Sequence[Any]) -> bytes:
    return json.dumps(
        [_canonical_value(value) for value in row],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _comparison_from_connection(connection: Any, table: str) -> TableComparison:
    quoted = _quote_table(table)
    description = connection.execute(f"DESCRIBE SELECT * FROM {quoted}").fetchall()
    columns = [
        (str(row[0]), re.sub(r"\s+", " ", str(row[1]).strip()).upper()) for row in description
    ]
    rows = connection.execute(f"SELECT * FROM {quoted}").fetchall()
    canonical_rows = sorted(_canonical_row(row) for row in rows)
    digest = hashlib.sha256()
    for row in canonical_rows:
        digest.update(len(row).to_bytes(8, "big"))
        digest.update(row)
    return TableComparison(table, columns, len(rows), digest.hexdigest())


def _as_comparison(table: str, stats: Any) -> TableComparison:
    if isinstance(stats, TableComparison):
        return stats
    if not isinstance(stats, Mapping):
        raise TypeError("fetch_stats must return TableComparison or a mapping")
    columns_value = stats.get("columns", stats.get("schema", []))
    columns = []
    if isinstance(columns_value, Mapping):
        columns = [(str(name), str(kind)) for name, kind in columns_value.items()]
    else:
        for column in columns_value:
            if isinstance(column, Mapping):
                name = column.get("name", column.get("column_name"))
                kind = column.get("type", column.get("data_type", ""))
                columns.append((str(name), str(kind)))
            else:
                columns.append((str(column[0]), str(column[1])))
    row_count = stats.get("row_count", stats.get("rowCount", stats.get("count")))
    checksum = stats.get(
        "canonical_sha256",
        stats.get("sha256", stats.get("content_sha256", stats.get("hash"))),
    )
    if row_count is None or checksum is None:
        raise ValueError("fetch_stats results require columns, row_count, and canonical_sha256")
    return TableComparison(
        str(stats.get("table", table)),
        [(name, re.sub(r"\s+", " ", kind.strip()).upper()) for name, kind in columns],
        int(row_count),
        str(checksum),
    )


def _fetch_table_stats(fetch_stats: StatsFetcher, table: str, pin_t: Any) -> Any:
    """Call cloud stats providers using either keyword or positional pin conventions."""
    try:
        signature = inspect.signature(fetch_stats)
        params = signature.parameters
    except (TypeError, ValueError):
        params = {}
    if "pin_t" in params or any(p.kind == p.VAR_KEYWORD for p in params.values()):
        return fetch_stats(table, pin_t=pin_t)
    if "as_of" in params:
        return fetch_stats(table, as_of=pin_t)
    if len(params) >= 2:
        return fetch_stats(table, pin_t)
    return fetch_stats(table)


def compare_duckdb_tables(
    connection: Any,
    prod_table: str,
    sandbox_table: str,
    *,
    pin_t: Any = None,
) -> ProdDiffResult:
    """Compare table schema, exact row count, and deterministic row content."""
    prod = _comparison_from_connection(connection, prod_table)
    sandbox = _comparison_from_connection(connection, sandbox_table)
    schema_matches = prod.columns == sandbox.columns
    row_count_matches = prod.row_count == sandbox.row_count
    content_matches = prod.canonical_sha256 == sandbox.canonical_sha256
    differences = []
    if not schema_matches:
        differences.append("schema differs (column names or types)")
    if not row_count_matches:
        differences.append(
            f"row count differs ({prod.row_count} baseline, {sandbox.row_count} sandbox)"
        )
    if row_count_matches and not content_matches:
        differences.append("canonical row content hash differs")
    return ProdDiffResult(
        schema_matches and row_count_matches and content_matches,
        prod,
        sandbox,
        schema_matches,
        row_count_matches,
        content_matches,
        differences,
        pin_t,
    )


def run_prod_diff(
    connection: Any = None,
    prod_table: str | None = None,
    sandbox_table: str | None = None,
    *,
    fetch_stats: StatsFetcher | None = None,
    pin_t: Any = None,
) -> ProdDiffResult:
    """Run host-owned prod-diff against a local connection or pinned cloud stats.

    A cloud ``fetch_stats`` callable returns a schema (``columns`` or ``schema``),
    exact ``row_count``, and deterministic ``canonical_sha256`` for the requested
    table. Providers can implement the pin with syntax such as ``FOR SYSTEM_TIME
    AS OF`` or ``AT(TIMESTAMP => ...)``.
    """
    if not prod_table or not sandbox_table:
        raise ValueError("run_prod_diff requires prod_table and sandbox_table")
    if fetch_stats is not None:
        prod = _as_comparison(prod_table, _fetch_table_stats(fetch_stats, prod_table, pin_t))
        sandbox = _as_comparison(
            sandbox_table, _fetch_table_stats(fetch_stats, sandbox_table, None)
        )
        schema_matches = prod.columns == sandbox.columns
        row_count_matches = prod.row_count == sandbox.row_count
        content_matches = prod.canonical_sha256 == sandbox.canonical_sha256
        differences = []
        if not schema_matches:
            differences.append("schema differs (column names or types)")
        if not row_count_matches:
            differences.append(
                f"row count differs ({prod.row_count} baseline, {sandbox.row_count} sandbox)"
            )
        if row_count_matches and not content_matches:
            differences.append("canonical row content hash differs")
        return ProdDiffResult(
            schema_matches and row_count_matches and content_matches,
            prod,
            sandbox,
            schema_matches,
            row_count_matches,
            content_matches,
            differences,
            pin_t,
        )
    if connection is None:
        raise ValueError("run_prod_diff requires a DuckDB connection or fetch_stats callable")
    return compare_duckdb_tables(connection, prod_table, sandbox_table, pin_t=pin_t)


def _completed(
    command: Any, runner: SubprocessRunner, cwd: Path, *, shell: bool = False
) -> tuple[int, str, str]:
    try:
        result = runner(
            command,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
            shell=shell,
        )
    except TypeError:
        # Small test doubles and wrappers may expose the subprocess.run positional API.
        result = runner(command, cwd=str(cwd), capture_output=True, text=True)
    if isinstance(result, Mapping):
        code = int(result.get("returncode", result.get("exit_code", 0)))
        stdout = result.get("stdout", "")
        stderr = result.get("stderr", "")
    else:
        code = int(getattr(result, "returncode", 0))
        stdout = getattr(result, "stdout", "")
        stderr = getattr(result, "stderr", "")
    if isinstance(stdout, bytes):
        stdout = stdout.decode(errors="replace")
    if isinstance(stderr, bytes):
        stderr = stderr.decode(errors="replace")
    return code, str(stdout or ""), str(stderr or "")


def _command_value(command: str | Sequence[str], *, shell: bool = False) -> tuple[Any, bool]:
    if isinstance(command, str):
        return (command, True) if shell else (shlex.split(command), False)
    return list(command), False


def _get_config(gate: VerifyGate) -> dict[str, Any]:
    return dict(gate.config or {})


def _build_dbt_command(
    gate: VerifyGate,
    manifest: GloveboxManifest | None,
    workspace_dir: Path,
    config: dict[str, Any],
    *,
    command_name: str = "test",
) -> list[str]:
    transform = manifest.transform if manifest and manifest.transform else TransformConfig()
    executable = transform.executable or str(config.get("dbt", "dbt"))
    if transform.executable and not re.fullmatch(r"[A-Za-z0-9._-]+", transform.executable):
        raise ValueError("transform executable must be a safe basename")
    command = [executable, command_name]
    project_dir = config.get("project_dir", config.get("projectDir", transform.project_dir))
    if project_dir:
        command.extend(["--project-dir", str(project_dir)])
    selector = gate.selector or config.get("selector") or transform.selection
    if selector:
        command.extend(["--selector", str(selector)])
    variables = gate.vars or config.get("vars") or {}
    command.extend(["--vars", json.dumps(variables, sort_keys=True, separators=(",", ":"))])
    exclude = gate.exclude or config.get("exclude") or []
    if exclude:
        command.extend(["--exclude", *map(str, exclude)])
    if transform.defer:
        command.append("--defer")
        if transform.favor_state:
            command.append("--favor-state")
        state = config.get(
            "state",
            config.get("state_path", transform.state_snapshot_id or ".glovebox/state"),
        )
        state_path = Path(str(state))
        if not state_path.is_absolute():
            state_path = workspace_dir / state_path
        command.extend(["--state", str(state_path)])
    if transform.engine == "dbt-fusion":
        static_analysis = config.get("static_analysis")
        if static_analysis is None:
            static_analysis = (
                "strict"
                if gate.type == "dbt-dry-run"
                else transform.static_analysis or "baseline"
            )
        if static_analysis not in {"baseline", "strict", "off"}:
            raise ValueError("static_analysis must be baseline, strict, or off")
        command.extend(["--static-analysis", str(static_analysis)])
        if transform.defer_state_snapshot_id:
            snapshot = next(
                (
                    item
                    for item in (manifest.upstream_snapshots if manifest else [])
                    if item.id == transform.defer_state_snapshot_id
                ),
                None,
            )
            if snapshot is None:
                raise ValueError(
                    f"Unknown dbt defer state snapshot: {transform.defer_state_snapshot_id}"
                )
            defer_state = config.get("defer_state_path", snapshot.mount_path)
            defer_state_path = Path(str(defer_state))
            if not defer_state_path.is_absolute():
                defer_state_path = workspace_dir / defer_state_path
            command.extend(["--defer-state", str(defer_state_path)])
    command.extend(map(str, config.get("args", [])))
    return command


_dbt_command = _build_dbt_command


_SQLMESH_FORBIDDEN = frozenset({";", "|", "&", "$", "`", "\n", "\r", "(", ")", "<", ">", "\x00"})


def _sqlmesh_token(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string")
    if value.startswith("-") or any(character in _SQLMESH_FORBIDDEN for character in value):
        raise ValueError(f"unsafe {label} token")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"unsafe {label} token")
    return value


def _sqlmesh_project_dir(
    root: Path, transform: TransformConfig, config: Mapping[str, Any]
) -> Path:
    configured = config.get("project_dir", config.get("projectDir", transform.project_dir))
    path = Path(str(configured))
    if path.is_absolute() and (path == Path("/workspace") or Path("/workspace") in path.parents):
        path = root / path.relative_to("/workspace")
    elif not path.is_absolute():
        path = root / path
    resolved = path.resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("transform project_dir must resolve inside workspace_dir") from exc
    return resolved


def _build_sqlmesh_command(
    gate: VerifyGate,
    manifest: GloveboxManifest | None,
    profile: Profile | None,
    root: Path,
    config: dict[str, Any],
) -> tuple[list[str], dict[str, str]]:
    transform = (
        manifest.transform
        if manifest and manifest.transform
        else TransformConfig(engine="sqlmesh")
    )
    executable = transform.executable or str(config.get("sqlmesh", "sqlmesh"))
    project_dir = _sqlmesh_project_dir(root, transform, config)
    command = [executable, "-p", str(project_dir)]
    gateway = config.get("gateway", transform.gateway)
    if gateway is not None:
        command.extend(["--gateway", _sqlmesh_token(gateway, "gateway")])
    node_results: dict[str, str] = {}
    if gate.type == "sqlmesh-plan":
        target = config.get(
            "environment",
            config.get("target_environment", config.get("targetEnvironment")),
        )
        if target is None:
            target = (
                profile.target_namespace
                if profile and profile.target_namespace
                else "_sandbox_verify"
            )
        target = _sqlmesh_token(target, "environment")
        baseline = _sqlmesh_token(transform.baseline_environment, "baseline_environment")
        if target.lower() in {"prod", "production", baseline.lower()}:
            raise ValueError(
                f"refusing SQLMesh verification plan for protected environment: {target}"
            )
        command.extend(["plan", target, "--no-auto-apply", "--no-prompts"])
        node_results["sqlmesh:plan"] = "pass"
    elif gate.type == "sqlmesh-test":
        command.append("test")
        pattern = config.get("pattern", gate.selector)
        if pattern is not None:
            command.extend(["-k", _sqlmesh_token(pattern, "pattern")])
        node_results["sqlmesh:unit_tests"] = "pass"
    elif gate.type == "sqlmesh-audit":
        command.append("audit")
        for option, key in (("--start", "start"), ("--end", "end"), ("--model", "model")):
            value = config.get(key)
            if value is not None:
                command.extend([option, _sqlmesh_token(value, key)])
        node_results["sqlmesh:audits"] = "pass"
    else:
        raise ValueError(f"unsupported SQLMesh verification gate: {gate.type}")
    return command, node_results


def _sqlmesh_line_results(output: str, category: str) -> dict[str, str]:
    results: dict[str, str] = {}
    pattern = re.compile(
        r"(?:^|\s)(?P<name>[A-Za-z0-9_.:-]+)(?:\s+|\s*\.\.\.\s*)"
        r"(?P<status>PASS|PASSED|WARN|WARNING|FAIL|FAILED|ERROR)(?:\s|$)",
        re.IGNORECASE,
    )
    for line in output.splitlines():
        match = pattern.search(line.strip())
        if match:
            status = match.group("status").lower()
            result = (
                "pass"
                if status in {"pass", "passed"}
                else "warn"
                if status in {"warn", "warning"}
                else "fail"
            )
            results[f"sqlmesh:{category}:{match.group('name')}"] = result
    return results


def _parse_run_results(path: Path) -> tuple[dict[str, str], list[str]]:
    if not path.is_file():
        return {}, []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, []
    node_results: dict[str, str] = {}
    warnings = []
    for item in payload.get("results", []):
        if not isinstance(item, Mapping):
            continue
        node = str(item.get("unique_id", item.get("node", "unknown")))
        status = str(item.get("status", "unknown")).lower()
        normalized = (
            "pass"
            if status in {"pass", "success", "passed"}
            else (
                "warn"
                if status in {"warn", "warning"}
                else "fail"
                if status in {"error", "fail", "failed"}
                else "pass"
            )
        )
        node_results[node] = normalized
        if normalized == "warn":
            warnings.append(node)
    return node_results, warnings


def _run_lock_gate(
    config: dict[str, Any], manifest: GloveboxManifest | None, workspace_dir: Path
) -> tuple[bool, str, dict[str, Any]]:
    lock = manifest.lock_check if manifest and manifest.lock_check else None
    files = list(
        config.get("files", lock.files if lock else ["poetry.lock", "uv.lock", "package-lock.yml"])
    )
    base_ref = str(config.get("base_ref", config.get("baseRef", lock.base_ref if lock else "main")))
    mode = str(config.get("mode", lock.mode if lock else "strict"))
    report = run_lock_check(workspace_dir, files, base_ref=base_ref, mode=mode)  # type: ignore[arg-type]
    details = {
        "mode": report.mode,
        "base_ref": report.base_ref,
        "checked_files": [asdict(item) for item in report.checked_files],
    }
    return report.passed, report.summary, details


def _run_prod_diff_gate(
    gate: VerifyGate,
    config: dict[str, Any],
    *,
    connection: Any,
    fetch_stats: StatsFetcher | None,
    pin_t: Any,
) -> tuple[bool, str, dict[str, Any]]:
    prod_table = str(config.get("prod_table", config.get("baseline_table", gate.against or "")))
    sandbox_table = str(config.get("sandbox_table", config.get("table", "")))
    if not prod_table or not sandbox_table:
        raise ValueError("prod-diff/data-diff gate requires prod_table and sandbox_table")
    result = run_prod_diff(
        prod_table=prod_table,
        sandbox_table=sandbox_table,
        connection=connection,
        fetch_stats=config.get("fetch_stats", fetch_stats),
        pin_t=config.get("pin_t", pin_t),
    )
    return (
        result.passed,
        "tables match" if result.passed else "; ".join(result.differences),
        asdict(result),
    )


def _run_schema_contract_gate(
    gate: VerifyGate,
    config: dict[str, Any],
    *,
    connection: Any,
    fetch_stats: StatsFetcher | None,
) -> tuple[bool, str, dict[str, Any]]:
    table = str(config.get("table", gate.against or ""))
    expected = config.get("expected_schema", config.get("expectedSchema", config.get("columns")))
    if not table or expected is None:
        raise ValueError("schema-contract requires table and expected_schema")
    if connection is not None:
        actual = _comparison_from_connection(connection, table).columns
    elif fetch_stats is not None:
        actual = _as_comparison(table, _fetch_table_stats(fetch_stats, table, None)).columns
    else:
        raise ValueError("schema-contract requires a DuckDB connection or fetch_stats callable")
    if isinstance(expected, Mapping):
        expected_columns = [(str(name), str(kind)) for name, kind in expected.items()]
    else:
        expected_columns = []
        for item in expected:
            if isinstance(item, Mapping):
                expected_columns.append(
                    (
                        str(item.get("name", item.get("column_name"))),
                        str(item.get("type", item.get("data_type", ""))),
                    )
                )
            else:
                expected_columns.append((str(item[0]), str(item[1])))
    normalized_expected = [
        (name, re.sub(r"\s+", " ", kind.strip()).upper()) for name, kind in expected_columns
    ]
    passed = actual == normalized_expected
    details = {"table": table, "expected_columns": normalized_expected, "actual_columns": actual}
    message = "schema matches contract" if passed else "schema differs from contract"
    return passed, message, details


def run_verify_gate(
    gate: VerifyGate,
    *,
    workspace_dir: str | Path = ".",
    manifest: GloveboxManifest | None = None,
    profile: Profile | None = None,
    subprocess_runner: SubprocessRunner = subprocess.run,
    runner: SubprocessRunner | None = None,
    planner: Planner | None = None,
    connection: Any = None,
    fetch_stats: StatsFetcher | None = None,
    pin_t: Any = None,
) -> VerificationResult:
    """Execute one configured gate using harness-owned host processes."""
    root = Path(workspace_dir).expanduser().resolve()
    if runner is not None:
        subprocess_runner = runner
    config = _get_config(gate)
    gate_name = gate.name or gate.type
    node_results: dict[str, str] = {}
    cost_summary: dict[str, Any] = {}
    try:
        if gate.type == "lock-check":
            passed, message, details = _run_lock_gate(config, manifest, root)
        elif gate.type in {"prod-diff", "data-diff", "schema-contract"} and (
            gate.type != "schema-contract" or config.get("prod_table") or gate.against
        ):
            passed, message, details = _run_prod_diff_gate(
                gate,
                config,
                connection=connection,
                fetch_stats=fetch_stats,
                pin_t=pin_t,
            )
        elif gate.type == "cost-gate":
            metrics = dict(config.get("metrics", config))
            current = metrics.get("bytes_billed", metrics.get("bytesBilled"))
            current_metric = "bytes_billed"
            if current is None:
                current = metrics.get("bytes_processed", metrics.get("bytesProcessed"))
                current_metric = "bytes_processed"
            if current is None:
                raise ValueError("cost-gate requires bytes_billed or bytes_processed")
            current = int(current)
            limit = profile.limits.max_total_bytes_billed if profile and profile.limits else None
            limit = metrics.get("max_total_bytes_billed", metrics.get("maxTotalBytesBilled", limit))
            baseline = metrics.get("baseline_bytes", metrics.get("baselineBytes"))
            pct_limit = gate.max_bytes_delta_pct
            if pct_limit is None:
                pct_limit = metrics.get("max_bytes_delta_pct", metrics.get("maxBytesDeltaPct"))
            delta_pct = None
            if baseline is not None:
                baseline = int(baseline)
                delta_pct = (
                    0.0
                    if baseline == current
                    else (math.inf if baseline == 0 else (current - baseline) * 100.0 / baseline)
                )
            violations = []
            if limit is not None and current > int(limit):
                violations.append(f"{current} bytes exceeds limit {int(limit)}")
            if pct_limit is not None and delta_pct is not None and delta_pct > float(pct_limit):
                violations.append(
                    f"bytes increased {delta_pct:.2f}% (limit {float(pct_limit):.2f}%)"
                )
            passed = not violations
            message = "cost within configured limits" if passed else "; ".join(violations)
            cost_summary = {
                current_metric: current,
                "baseline_bytes": baseline,
                "delta_pct": delta_pct,
                "max_total_bytes_billed": limit,
            }
            details = dict(cost_summary)
        elif gate.type == "dbt-test":
            command = _build_dbt_command(gate, manifest, root, config, command_name="test")
            code, stdout, stderr = _completed(command, subprocess_runner, root)
            output = stdout + "\n" + stderr
            artifacts = Path(
                str(
                    config.get(
                        "target_path",
                        Path(
                            manifest.transform.project_dir
                            if manifest and manifest.transform
                            else root
                        )
                        / "target",
                    )
                )
            )
            if not artifacts.is_absolute():
                artifacts = root / artifacts
            node_results, warned_nodes = _parse_run_results(artifacts / "run_results.json")
            severity = gate.severity_policy
            fail_on_warn = bool(
                getattr(
                    severity,
                    "fail_on_warn",
                    config.get("fail_on_warn", config.get("failOnWarn", False)),
                )
            )
            warning_output = bool(re.search(r"\bWARN(?:ING)?\b", output, flags=re.IGNORECASE))
            warned = warning_output or bool(warned_nodes)
            failed_nodes = [name for name, status in node_results.items() if status == "fail"]
            passed = code == 0 and not failed_nodes and not (fail_on_warn and warned)
            message = f"dbt test exited {code}"
            if failed_nodes:
                message += f"; failed nodes: {', '.join(failed_nodes)}"
            if fail_on_warn and warned:
                message += "; warnings are disallowed by severity policy"
            details = {
                "command": command,
                "stdout": stdout,
                "stderr": stderr,
                "exit_code": code,
                "node_results": node_results,
                "warned_nodes": warned_nodes,
            }
        elif gate.type == "schema-contract":
            passed, message, details = _run_schema_contract_gate(
                gate,
                config,
                connection=connection,
                fetch_stats=config.get("fetch_stats", fetch_stats),
            )
        elif gate.type == "dbt-dry-run":
            planner_callback = planner or config.get("planner")
            if planner_callback is not None:
                artifacts = config.get("compiled_sql", config.get("artifacts", []))
                if isinstance(artifacts, (str, Path)):
                    candidate = Path(artifacts)
                    artifacts = (
                        sorted(candidate.rglob("*.sql")) if candidate.is_dir() else [candidate]
                    )
                if not artifacts:
                    compiled_dir = Path(str(config.get("compiled_sql_dir", "target/compiled")))
                    if not compiled_dir.is_absolute():
                        compiled_dir = root / compiled_dir
                    artifacts = sorted(compiled_dir.rglob("*.sql")) if compiled_dir.is_dir() else []
                if not artifacts:
                    raise ValueError("dbt-dry-run requires compiled SQL artifacts")
                plans = []
                for artifact in artifacts:
                    path = Path(artifact)
                    if not path.is_absolute():
                        path = root / path
                    sql = path.read_text(encoding="utf-8")
                    try:
                        outcome = planner_callback(sql, artifact_path=path, profile=profile)
                    except TypeError:
                        outcome = planner_callback(sql)
                    plans.append({"artifact": str(path), "result": outcome})

                def plan_passed(outcome: Any) -> bool:
                    if outcome is False:
                        return False
                    if isinstance(outcome, Mapping):
                        if outcome.get("passed") is False or outcome.get("success") is False:
                            return False
                        if str(outcome.get("status", "")).lower() in {"failed", "error", "fail"}:
                            return False
                    return True

                passed = all(plan_passed(item["result"]) for item in plans)
                message = (
                    f"planned {len(plans)} compiled SQL artifact(s)"
                    if passed
                    else "query planning failed"
                )
                details = {"plans": plans}
            else:
                command_value = config.get("dry_run_command", config.get("command", gate.command))
                if command_value:
                    command, shell = _command_value(
                        command_value, shell=bool(config.get("shell", False))
                    )
                    rendered = " ".join(command) if isinstance(command, list) else str(command)
                    if "dbt build" in rendered and "--empty" in rendered:
                        raise ValueError("dbt build --empty is not supported for dry-run planning")
                elif manifest and manifest.transform and manifest.transform.engine == "dbt-fusion":
                    command = _build_dbt_command(
                        gate, manifest, root, config, command_name="compile"
                    )
                    shell = False
                else:
                    raise ValueError("dbt-dry-run requires a planner callback or dry_run_command")
                code, stdout, stderr = _completed(command, subprocess_runner, root, shell=shell)
                passed = code == 0
                message = f"dry-run planner exited {code}"
                details = {
                    "command": command,
                    "stdout": stdout,
                    "stderr": stderr,
                    "exit_code": code,
                }
        elif gate.type in {"sqlmesh-plan", "sqlmesh-test", "sqlmesh-audit"}:
            command, node_results = _build_sqlmesh_command(gate, manifest, profile, root, config)
            code, stdout, stderr = _completed(command, subprocess_runner, root)
            category = {
                "sqlmesh-plan": "plan",
                "sqlmesh-test": "unit_tests",
                "sqlmesh-audit": "audits",
            }[gate.type]
            output = f"{stdout}\n{stderr}"
            node_results[f"sqlmesh:{category}"] = "pass" if code == 0 else "fail"
            node_results.update(_sqlmesh_line_results(output, category))
            passed = code == 0 and all(value != "fail" for value in node_results.values())
            message = f"{gate.type} exited {code}"
            details = {
                "command": command,
                "stdout": stdout,
                "stderr": stderr,
                "exit_code": code,
                "node_results": node_results,
            }
        elif gate.type == "sqlfluff":
            command_value = gate.command or config.get("command")
            command = [str(config.get("sqlfluff", "sqlfluff")), "lint"]
            dialect = config.get("dialect", profile.dialect_shim if profile else None)
            if dialect:
                command.extend(["--dialect", str(dialect)])
            command.extend(map(str, config.get("args", [])))
            command.extend(map(str, config.get("paths", ["."])))
            shell = False
            if command_value:
                command, shell = _command_value(
                    command_value, shell=bool(config.get("shell", False))
                )
            code, stdout, stderr = _completed(command, subprocess_runner, root, shell=shell)
            passed = code == 0
            message = f"sqlfluff lint exited {code}"
            details = {"command": command, "stdout": stdout, "stderr": stderr, "exit_code": code}
        elif gate.type == "pytest":
            command_value = gate.command or config.get("command")
            command = [str(config.get("python", os.sys.executable)), "-m", "pytest"]
            command.extend(map(str, config.get("args", [])))
            command.extend(map(str, config.get("paths", ["tests"])))
            shell = False
            if command_value:
                command, shell = _command_value(
                    command_value, shell=bool(config.get("shell", False))
                )
            code, stdout, stderr = _completed(command, subprocess_runner, root, shell=shell)
            passed = code == 0
            message = f"pytest exited {code}"
            details = {"command": command, "stdout": stdout, "stderr": stderr, "exit_code": code}
        elif gate.type == "command":
            command_value = gate.command or config.get("argv") or config.get("command")
            if not command_value:
                raise ValueError("command gate requires command or config.argv")
            command, shell = _command_value(
                command_value, shell=bool(config.get("shell", isinstance(command_value, str)))
            )
            code, stdout, stderr = _completed(command, subprocess_runner, root, shell=shell)
            passed = code == 0
            message = f"command exited {code}"
            details = {"command": command, "stdout": stdout, "stderr": stderr, "exit_code": code}
        elif gate.type == "idempotency":
            command_value = gate.command or config.get("argv") or config.get("command")
            if not command_value:
                raise ValueError("idempotency gate requires command or config.argv")
            command, shell = _command_value(
                command_value, shell=bool(config.get("shell", isinstance(command_value, str)))
            )
            first = _completed(command, subprocess_runner, root, shell=shell)
            second = _completed(command, subprocess_runner, root, shell=shell)
            passed = first == second and first[0] == 0
            message = (
                "command output is repeatable" if passed else "command output differs between runs"
            )
            details = {
                "command": command,
                "first": {"exit_code": first[0], "stdout": first[1], "stderr": first[2]},
                "second": {"exit_code": second[0], "stdout": second[1], "stderr": second[2]},
            }
        else:
            raise ValueError(f"unsupported verification gate type: {gate.type}")
        status = VerificationStatus.PASSED if passed else VerificationStatus.FAILED
        details["node_results"] = node_results or details.get("node_results", {})
        if cost_summary:
            details["cost_summary"] = cost_summary
        return VerificationResult(gate_name, status, message, details)
    except Exception as exc:
        return VerificationResult(
            gate_name,
            VerificationStatus.ERROR,
            str(exc),
            {
                "error": type(exc).__name__,
                "node_results": node_results,
                "cost_summary": cost_summary,
            },
        )


def _git_value(root: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _workspace_tree_sha(root: Path) -> str | None:
    """Hash the current tracked and untracked workspace without changing its index."""
    if _git_value(root, "rev-parse", "--show-toplevel") is None:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="glovebox-index-") as temp_dir:
            env = dict(os.environ)
            env["GIT_INDEX_FILE"] = str(Path(temp_dir) / "index")
            initialized = subprocess.run(
                ["git", "read-tree", "HEAD"],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if initialized.returncode:
                initialized = subprocess.run(
                    ["git", "read-tree", "--empty"],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
            if initialized.returncode:
                return None
            staged = subprocess.run(
                ["git", "add", "-A", "--", "."],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if staged.returncode:
                return None
            result = subprocess.run(
                ["git", "write-tree"],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
    except OSError:
        return None
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _git_changed_files(root: Path) -> list[str]:
    try:
        tracked = subprocess.run(
            ["git", "diff", "--name-only", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    names = tracked.stdout.splitlines() if tracked.returncode == 0 else []
    names.extend(untracked.stdout.splitlines() if untracked.returncode == 0 else [])
    return list(dict.fromkeys(line for line in names if line))


def run_verification_suite(
    manifest: GloveboxManifest,
    *,
    profile: Profile | None = None,
    workspace_dir: str | Path = ".",
    subprocess_runner: SubprocessRunner = subprocess.run,
    runner: SubprocessRunner | None = None,
    planner: Planner | None = None,
    connection: Any = None,
    fetch_stats: StatsFetcher | None = None,
    signing_key: str | bytes | None = None,
    key_id: str | None = None,
    changed_files: list[str] | None = None,
    removed_models: list[str] | None = None,
    removed_macros: list[str] | None = None,
    changed_external_sources: list[str] | None = None,
    lockfiles_changed: list[str] | None = None,
    vars_changed: bool = False,
    dbt_version_changed: bool = False,
    missing_baseline_coverage: list[str] | None = None,
    runtime_attestation: Mapping[str, Any] | None = None,
    audit_log_path: str | Path | None = None,
    snapshot_attestations: Sequence[Mapping[str, Any]] | None = None,
    changed_paths: Sequence[str] | None = None,
) -> tuple[ChangeBundle, list[VerificationResult]]:
    """Run all manifest gates and produce their machine-bound change bundle."""
    root = Path(workspace_dir).expanduser().resolve()
    if runner is not None:
        subprocess_runner = runner
    transform = manifest.transform or TransformConfig()
    changed = changed_files if changed_files is not None else _git_changed_files(root)
    lock_changes = (
        lockfiles_changed
        if lockfiles_changed is not None
        else [
            path
            for path in changed
            if Path(path).name
            in {
                "poetry.lock",
                "uv.lock",
                "Pipfile.lock",
                "package-lock.json",
                "pnpm-lock.yaml",
                "yarn.lock",
            }
        ]
    )
    mode, reasons = evaluate_slim_escalation(
        changed_files=changed,
        removed_models=removed_models or [],
        removed_macros=removed_macros or [],
        changed_external_sources=changed_external_sources or [],
        lockfiles_changed=lock_changes,
        vars_changed=vars_changed,
        dbt_version_changed=dbt_version_changed,
        missing_baseline_coverage=missing_baseline_coverage or [],
        triggers=transform.requires_full_triggers,
    )
    pin = manifest.pin.model_dump(by_alias=True, mode="json") if manifest.pin else {}
    pin_t = pin.get("timeTravelAt")
    if pin_t is None and profile and profile.time_travel_at:
        pin_t = profile.time_travel_at.isoformat()
    commit_sha = _git_value(root, "rev-parse", "HEAD")
    tree_sha = _workspace_tree_sha(root)
    baseline_sha = (
        (manifest.pin.git_commit_sha or manifest.pin.manifest_sha256) if manifest.pin else None
    )
    invocation_id = str(uuid.uuid4())
    results: list[VerificationResult] = []
    receipts: list[ExecutionReceipt] = []
    all_nodes: dict[str, str] = {}
    total_cost: dict[str, int | float] = {}
    targets: list[str] = []
    for gate in manifest.verify:
        result = run_verify_gate(
            gate,
            workspace_dir=root,
            manifest=manifest,
            profile=profile,
            subprocess_runner=subprocess_runner,
            planner=planner,
            connection=connection,
            fetch_stats=fetch_stats,
            pin_t=pin_t,
        )
        results.append(result)
        details = dict(result.details)
        node_map = details.get("node_results", {})
        if isinstance(node_map, Mapping):
            all_nodes.update({str(key): str(value) for key, value in node_map.items()})
        cost = details.get("cost_summary", {})
        if isinstance(cost, Mapping):
            for key in ("bytes_billed", "bytes_processed", "query_count"):
                value = cost.get(key)
                if isinstance(value, (int, float)) and math.isfinite(float(value)):
                    total_cost[key] = total_cost.get(key, 0) + value
        gate_config = _get_config(gate)
        assets = gate_config.get("target_assets", gate_config.get("targetAssets", []))
        targets.extend(map(str, assets if isinstance(assets, list) else []))
        status = (
            "passed"
            if result.status == VerificationStatus.PASSED
            else "failed"
            if result.status in {VerificationStatus.FAILED, VerificationStatus.ERROR}
            else "skipped"
        )
        receipt = ExecutionReceipt(
            receipt_id=str(uuid.uuid4()),
            invocation_id=invocation_id,
            tool_name="run-verification-gate",
            gate_type=gate.type,
            status=status,  # type: ignore[arg-type]
            target_assets=list(dict.fromkeys(map(str, assets if isinstance(assets, list) else []))),
            summary=result.message,
            artifact_paths=list(map(str, details.get("artifact_paths", []))),
            metrics={
                key: value
                for key, value in details.items()
                if key not in {"stdout", "stderr", "command"}
            },
            git_commit_sha=commit_sha,
            git_tree_sha=tree_sha,
            baseline_sha=baseline_sha,
            pin_t=pin,
            execution_mode=mode,
            requires_full_reasons=reasons,
            node_results={str(key): str(value) for key, value in node_map.items()}
            if isinstance(node_map, Mapping)
            else {},  # type: ignore[arg-type]
            cost_summary=dict(cost) if isinstance(cost, Mapping) else {},
        )
        receipts.append(receipt)
        details["receipt"] = asdict(receipt)
        results[-1] = VerificationResult(result.gate, result.status, result.message, details)
    resolved_changed_paths = sorted(
        {
            str(path).strip()
            for path in (changed_paths if changed_paths is not None else changed)
            if str(path).strip()
        }
    )
    audit_chain_root: str | None = None
    audit_entry_count = 0
    if audit_log_path is not None:
        audit_chain_root, audit_entry_count = read_audit_chain_head(audit_log_path)
    attestation_payload = dict(runtime_attestation) if runtime_attestation is not None else {}
    snapshot_payloads = (
        [dict(item) for item in snapshot_attestations] if snapshot_attestations else []
    )
    bundle = ChangeBundle(
        target_assets=list(dict.fromkeys(targets)),
        receipts=receipts,
        git_commit_sha=commit_sha,
        git_tree_sha=tree_sha,
        baseline_sha=baseline_sha,
        pin_t=pin,
        execution_mode=mode,
        requires_full_reasons=reasons,
        node_results=all_nodes,  # type: ignore[arg-type]
        cost_summary=total_cost,
        runtime_attestation=attestation_payload,
        audit_chain_root=audit_chain_root,
        audit_entry_count=audit_entry_count,
        snapshot_attestations=snapshot_payloads,
        changed_paths=resolved_changed_paths,
    )
    if signing_key is not None:
        sign_bundle(bundle, signing_key, key_id=key_id)
        # Keep each result's embedded receipt in sync with the signed bundle.
        by_id = {item.receipt_id: item for item in bundle.receipts}
        for index, result in enumerate(results):
            embedded = result.details.get("receipt", {})
            signed = by_id.get(embedded.get("receipt_id"))
            if signed is not None:
                details = dict(result.details)
                details["receipt"] = asdict(signed)
                results[index] = VerificationResult(
                    result.gate, result.status, result.message, details
                )
    return bundle, results


def format_verify_markdown(bundle: ChangeBundle, results: list[VerificationResult]) -> str:
    """Render a compact GitHub-ready verification summary."""
    passed = all(result.status == VerificationStatus.PASSED for result in results)
    overall = "PASS" if passed else "FAIL"
    lines = [
        f"## Glovebox verification: {overall}",
        "",
        f"- Git commit: `{bundle.git_commit_sha or 'unknown'}`",
        f"- Git tree: `{bundle.git_tree_sha or 'unknown'}`",
        f"- Execution mode: **{bundle.execution_mode or 'unknown'}**",
    ]
    if bundle.requires_full_reasons:
        lines.append("- Full execution reasons: " + "; ".join(bundle.requires_full_reasons))
    lines.extend(["", "| Gate | Status | Summary |", "| --- | --- | --- |"])
    for result in results:
        summary = result.message.replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {result.gate} | {result.status.value.upper()} | {summary} |")
    if bundle.cost_summary:
        lines.extend(["", "### Cost summary", ""])
        lines.extend(f"- {key}: `{value}`" for key, value in sorted(bundle.cost_summary.items()))
    receipts_signed = all(
        receipt.signature_alg == "hmac-sha256" and receipt.signature for receipt in bundle.receipts
    )
    signature = (
        "bundle and receipts signed (HMAC-SHA256)"
        if bundle.signature_alg == "hmac-sha256" and bundle.signature and receipts_signed
        else "bundle or receipts unsigned"
    )
    lines.extend(["", f"Receipt signature status: **{signature}**."])
    return "\n".join(lines) + "\n"
