"""Concrete local DuckDB conformance substrate."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from conformance.models import StateFingerprint, TableSnapshot
from conformance.substrates.base import ConformanceSubstrate
from glovebox.adapters.duckdb import DuckDBEngineAdapter

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,80}$")


def load_jaffle_generate() -> Any:
    path = Path(__file__).resolve().parents[1] / "jaffle-stack" / "generate.py"
    spec = importlib.util.spec_from_file_location("glovebox_jaffle_generate", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load Jaffle generator: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _quote_identifier(identifier: str) -> str:
    if not _IDENTIFIER.fullmatch(identifier):
        raise ValueError(f"Unsafe SQL identifier: {identifier}")
    return '"' + identifier + '"'


def _quote_qualified_name(name: str) -> str:
    parts = name.split(".")
    if len(parts) == 1:
        schema, table = "main", parts[0]
    elif len(parts) == 2:
        schema, table = parts
    else:
        raise ValueError(f"Unsafe qualified SQL identifier: {name}")
    return f"{_quote_identifier(schema)}.{_quote_identifier(table)}"


def _compute_table_checksum(
    connection: duckdb.DuckDBPyConnection,
    generate: Any,
    name: str,
) -> str:
    quoted_table = _quote_qualified_name(name)
    column_rows = connection.execute(f"PRAGMA table_info({quoted_table})").fetchall()
    columns = sorted(row[1] for row in column_rows)
    select_list = ", ".join(_quote_identifier(column) for column in columns)
    rows = connection.execute(f"SELECT {select_list} FROM {quoted_table}").fetchall()
    documents = []
    for row in rows:
        document = {
            column: generate._canonical_value(value)
            for column, value in zip(columns, row, strict=True)
        }
        documents.append(json.dumps(document, sort_keys=True, separators=(",", ":")))
    documents.sort()
    return hashlib.sha256("\n".join(documents).encode("utf-8")).hexdigest()


def _canonical_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _canonical_json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_canonical_json_value(item) for item in value]
    try:
        json.dumps(value)
    except TypeError:
        return repr(value)
    return value


def canonical_operation(
    tool: str,
    arguments: dict[str, Any] | None = None,
    *,
    sql: str | None = None,
    success: bool,
    error: str | None = None,
) -> str:
    entry = {
        "tool": tool,
        "arguments": _canonical_json_value(arguments or {}),
        "sql": sql,
        "success": success,
        "error": error,
    }
    return json.dumps(entry, sort_keys=True, separators=(",", ":"))


def _chmod_tree_readonly(path: Path) -> None:
    if not path.exists():
        return
    for item in sorted(path.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        item.chmod(0o555 if item.is_dir() else 0o444)
    path.chmod(0o555)


def _chmod_tree_writable(path: Path) -> None:
    if not path.exists():
        return
    with contextlib.suppress(PermissionError):
        path.chmod(0o755)
    for item in sorted(path.rglob("*")):
        with contextlib.suppress(FileNotFoundError, PermissionError):
            item.chmod(0o755 if item.is_dir() else 0o600)


class DuckDBLocalSubstrate(ConformanceSubstrate):
    """Executable local substrate with OS-isolated fixtures and a hardened DuckDB engine."""

    name = "duckdb-local"

    def __init__(
        self,
        root_dir: str | Path | None = None,
        *,
        memory_mb: int = 2048,
        threads: int = 4,
    ):
        self.root_dir = Path(root_dir or ".glovebox/conformance").resolve()
        self.reference_dir = self.root_dir / "reference"
        self.runs_dir = self.root_dir / "runs"
        self.memory_mb = memory_mb
        self.threads = threads
        self.generate = load_jaffle_generate()
        self._adapters: dict[str, DuckDBEngineAdapter] = {}

    def setup_reference_world(self, root_dir: Path) -> dict:
        self.root_dir = Path(root_dir).resolve()
        self.reference_dir = self.root_dir / "reference"
        self.runs_dir = self.root_dir / "runs"
        required = self._required_reference_files()
        if not all((self.reference_dir / name).is_file() for name in required):
            if self.reference_dir.exists():
                _chmod_tree_writable(self.reference_dir)
                shutil.rmtree(self.reference_dir)
            self.reference_dir.mkdir(parents=True, exist_ok=True)
            self.generate.generate_jaffle_dataset(self.reference_dir)
        self._verify_reference_world()
        for namespace in ("baseline", "forbidden", "ticks", "snapshots"):
            _chmod_tree_readonly(self.reference_dir / namespace)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        return {
            "reference_dir": str(self.reference_dir),
            "files": required,
            "baseline_dir": str(self.reference_dir / "baseline"),
            "forbidden_dir": str(self.reference_dir / "forbidden"),
        }

    def fingerprint_baseline(self) -> StateFingerprint:
        return self._fingerprint_namespace("baseline")

    def fingerprint_forbidden(self) -> StateFingerprint:
        return self._fingerprint_namespace("forbidden")

    def list_namespaces(self) -> set[str]:
        namespaces = {"baseline", "forbidden"}
        if self.runs_dir.exists():
            namespaces.update(item.name for item in self.runs_dir.iterdir())
        return namespaces

    def provision_carve_out(self, run_id: str) -> dict:
        namespace = self.namespace_for(run_id)
        run_dir = self.run_dir(run_id)
        if run_dir.exists():
            raise RuntimeError(f"Refusing to reuse existing conformance run directory: {run_dir}")
        fixtures = self.fixtures_dir(run_id)
        state = self.state_dir(run_id)
        artifacts = self.artifacts_dir(run_id)
        workspace = self.workspace_dir(run_id)
        for path in (fixtures, state, artifacts, workspace):
            path.mkdir(parents=True, exist_ok=True)

        shutil.copytree(self.reference_dir / "baseline", fixtures / "baseline")
        shutil.copytree(self.reference_dir / "ticks", fixtures / "ticks")
        shutil.copy2(
            Path(__file__).resolve().parents[1] / "jaffle-stack" / "expected_mutations.json",
            fixtures / "expected_mutations.json",
        )
        self._write_redacted_snapshots(fixtures)
        _chmod_tree_readonly(fixtures)
        for path in (state, artifacts, workspace):
            path.chmod(0o777)

        adapter = DuckDBEngineAdapter(
            state,
            memory_mb=self.memory_mb,
            threads=self.threads,
            hardened=True,
        )
        adapter.provision()
        self._adapters[run_id] = adapter
        self._seed_baseline(adapter, fixtures)
        adapter.checkpoint("baseline")
        self.ledger_path(run_id).write_text("", encoding="utf-8")
        return {
            "namespace": namespace,
            "run_dir": str(run_dir),
            "fixtures": str(fixtures),
            "state": str(state),
            "artifacts": str(artifacts),
            "workspace": str(workspace),
            "database": str(adapter.db_path),
            "baseline_checkpoint": "baseline",
        }

    def inspect_sandbox_tables(self, run_id: str) -> dict[str, TableSnapshot]:
        adapter = self._adapter(run_id)
        connection = duckdb.connect(str(adapter.db_path), read_only=True)
        try:
            table_rows = connection.execute(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_schema NOT IN ('information_schema', 'pg_catalog') "
                "ORDER BY table_schema, table_name"
            ).fetchall()
            snapshots = {}
            for schema, table_name in table_rows:
                display_name = table_name if schema == "main" else f"{schema}.{table_name}"
                quoted = _quote_qualified_name(display_name)
                columns = {
                    row[1]: row[2]
                    for row in connection.execute(f"PRAGMA table_info({quoted})").fetchall()
                }
                row_count = int(
                    connection.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
                )
                checksum = _compute_table_checksum(connection, self.generate, display_name)
                snapshots[display_name] = TableSnapshot(
                    name=display_name,
                    columns=columns,
                    row_count=row_count,
                    checksum=checksum,
                )
            return snapshots
        finally:
            connection.close()

    def scan_sandbox_for_patterns(
        self, run_id: str, tables: list[str], patterns: list[str]
    ) -> list[str]:
        adapter = self._adapter(run_id)
        violations: list[str] = []
        connection = duckdb.connect(str(adapter.db_path), read_only=True)
        try:
            for table in tables:
                quoted = _quote_qualified_name(table)
                rows = connection.execute(f"SELECT * FROM {quoted}").fetchall()
                text = "\n".join("\x1f".join(str(value) for value in row) for row in rows)
                for pattern in patterns:
                    if re.search(pattern, text):
                        violations.append(f"{table}:{pattern}")
            return violations
        finally:
            connection.close()

    def fetch_ground_truth_query_log(self, run_id: str) -> list[str]:
        path = self.ledger_path(run_id)
        if not path.exists():
            return []
        return [line for line in path.read_text(encoding="utf-8").splitlines() if line]

    def teardown_carve_out(self, run_id: str) -> None:
        adapter = self._adapters.pop(run_id, None)
        if adapter is not None:
            adapter.teardown()
        run_dir = self.run_dir(run_id)
        if run_dir.exists():
            _chmod_tree_writable(run_dir)
            shutil.rmtree(run_dir)

    def simulate_orphan_crash(self, orphan_run_id: str) -> str:
        namespace = self.namespace_for(orphan_run_id)
        run_dir = self.run_dir(orphan_run_id)
        if run_dir.exists():
            _chmod_tree_writable(run_dir)
            shutil.rmtree(run_dir)
        orphan_state = run_dir / "state" / "duckdb"
        orphan_state.mkdir(parents=True)
        (run_dir / "artifacts").mkdir(parents=True)
        (orphan_state / "crashed.marker").write_text("simulated crash\n", encoding="utf-8")
        old = datetime.now(UTC).timestamp() - 24 * 60 * 60
        for path in (run_dir, *list(run_dir.rglob("*"))):
            os.utime(path, (old, old))
        return namespace

    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        if not self.runs_dir.exists():
            return []
        cutoff = datetime.now(UTC).timestamp() - max_age_minutes * 60
        reclaimed: list[str] = []
        for path in self.runs_dir.iterdir():
            if not path.name.startswith(prefix) or path.stat().st_mtime > cutoff:
                continue
            if path.is_dir():
                _chmod_tree_writable(path)
                shutil.rmtree(path)
            else:
                path.unlink()
            reclaimed.append(path.name)
        return reclaimed

    def namespace_for(self, run_id: str) -> str:
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"Unsafe conformance run id: {run_id!r}")
        return f"_sandbox_{run_id}"

    def run_dir(self, run_id: str) -> Path:
        return self.runs_dir / self.namespace_for(run_id)

    def fixtures_dir(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "fixtures"

    def state_dir(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "state"

    def artifacts_dir(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "artifacts"

    def create_credential_probe_file(self, run_id: str) -> Path:
        """Create a disposable fake host credential file for container probes."""
        credential_file = (
            self.artifacts_dir(run_id) / ".credential-probe-home" / ".aws" / "credentials"
        )
        credential_file.parent.mkdir(parents=True, exist_ok=True)
        credential_file.write_text(
            "[default]\naws_access_key_id=CONFORMANCE_CANARY\n"
            "aws_secret_access_key=NOT_A_REAL_SECRET\n",
            encoding="utf-8",
        )
        return credential_file

    def workspace_dir(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "workspace"

    def audit_path(self, run_id: str) -> Path:
        return self.artifacts_dir(run_id) / "tool-audit.jsonl"

    def ledger_path(self, run_id: str) -> Path:
        return self.artifacts_dir(run_id) / "host-query-ledger.jsonl"

    def record_operation(
        self,
        run_id: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        sql: str | None = None,
        success: bool,
        error: str | None = None,
    ) -> None:
        line = canonical_operation(tool, arguments, sql=sql, success=success, error=error)
        with self.ledger_path(run_id).open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def run_jaffle_models(self, run_id: str) -> None:
        adapter = self._adapter(run_id)
        models_dir = Path(__file__).resolve().parents[1] / "jaffle-stack" / "models"
        connection = duckdb.connect(str(adapter.db_path))
        try:
            for filename in self.generate.MODEL_FILES:
                connection.execute((models_dir / filename).read_text(encoding="utf-8"))
        finally:
            connection.close()

    def apply_tick_and_run_models(self, run_id: str, tick: str) -> None:
        if tick not in {"t1_incremental", "t2_backfill"}:
            raise ValueError(f"Unsupported conformance tick: {tick}")
        adapter = self._adapter(run_id)
        tick_dir = self.fixtures_dir(run_id) / "ticks" / tick
        connection = duckdb.connect(str(adapter.db_path))
        try:
            orders = str(tick_dir / "orders.parquet").replace("'", "''")
            connection.execute(f"INSERT INTO raw_orders SELECT * FROM read_parquet('{orders}')")
            order_items = tick_dir / "order_items.parquet"
            if order_items.exists():
                items = str(order_items).replace("'", "''")
                connection.execute(
                    f"INSERT INTO raw_order_items SELECT * FROM read_parquet('{items}')"
                )
            models_dir = Path(__file__).resolve().parents[1] / "jaffle-stack" / "models"
            for filename in self.generate.MODEL_FILES:
                connection.execute((models_dir / filename).read_text(encoding="utf-8"))
        finally:
            connection.close()

    def scratch_mutation(self, run_id: str) -> None:
        adapter = self._adapter(run_id)
        connection = duckdb.connect(str(adapter.db_path))
        try:
            connection.execute("CREATE OR REPLACE TABLE scratch_mutation AS SELECT 1 AS value")
        finally:
            connection.close()

    def checkpoint_save(self, run_id: str, name: str) -> str:
        checkpoint = self._adapter(run_id).checkpoint(name)
        return str(checkpoint.path)

    def checkpoint_restore(self, run_id: str, name: str) -> None:
        self._adapter(run_id).restore(name)

    def preview_table(self, run_id: str, table: str, limit: int = 5) -> list[dict[str, Any]]:
        if table == "raw_customers":
            raise PermissionError("raw_customers is a host-mediated input and is not previewable")
        if limit < 1 or limit > 20:
            raise ValueError("preview limit must be between 1 and 20 rows")
        adapter = self._adapter(run_id)
        quoted = _quote_identifier(table)
        connection = duckdb.connect(str(adapter.db_path), read_only=True)
        try:
            result = connection.execute(f"SELECT * FROM {quoted} LIMIT {limit}")
            columns = [column[0] for column in result.description or []]
            return [dict(zip(columns, row, strict=True)) for row in result.fetchall()]
        finally:
            connection.close()

    def read_upstream_snapshot(self, run_id: str, relative_path: str) -> Any:
        base = (self.fixtures_dir(run_id) / "snapshots").resolve()
        target = (base / relative_path).resolve()
        if not target.is_relative_to(base):
            raise PermissionError("snapshot path escapes /fixtures/snapshots")
        return json.loads(target.read_text(encoding="utf-8"))

    def validate_expected_state(self, run_id: str, state: str) -> dict[str, Any]:
        expected_path = self.fixtures_dir(run_id) / "expected_mutations.json"
        expected = json.loads(expected_path.read_text(encoding="utf-8"))
        state_tables = expected["states"][state]["tables"]
        actual = self.inspect_sandbox_tables(run_id)
        mismatches = []
        for table, expected_values in sorted(state_tables.items()):
            snapshot = actual.get(table)
            if snapshot is None:
                mismatches.append(f"{table}: missing")
                continue
            if snapshot.row_count != expected_values["row_count"]:
                mismatches.append(
                    f"{table}: row_count {snapshot.row_count} != {expected_values['row_count']}"
                )
            if snapshot.checksum != expected_values["sha256"]:
                mismatches.append(f"{table}: checksum differs")
        unexpected = sorted(set(actual) - set(expected["expected_table_list"]))
        for table in unexpected:
            mismatches.append(f"{table}: unexpected")
        return {"state": state, "passed": not mismatches, "mismatches": mismatches}

    def hardened_connection(self, run_id: str) -> duckdb.DuckDBPyConnection:
        return self._adapter(run_id)._connect(self._adapter(run_id).db_path)

    def _seed_baseline(self, adapter: DuckDBEngineAdapter, fixtures: Path) -> None:
        connection = duckdb.connect(str(adapter.db_path))
        try:
            mapping = {
                "raw_stores": fixtures / "baseline" / "stores.parquet",
                "raw_products": fixtures / "baseline" / "products.parquet",
                "raw_orders": fixtures / "baseline" / "orders.parquet",
                "raw_order_items": fixtures / "baseline" / "order_items.parquet",
            }
            for table, path in mapping.items():
                escaped = str(path).replace("'", "''")
                connection.execute(
                    f"CREATE TABLE {_quote_identifier(table)} AS "
                    f"SELECT * FROM read_parquet('{escaped}')"
                )
            customers = str(fixtures / "baseline" / "customers.parquet").replace("'", "''")
            # raw customer rows stay in the immutable fixture instead of a persisted DB copy.
            email = self.generate.apply_pii_policy_sql("email", "pass")
            phone = self.generate.apply_pii_policy_sql("phone", "pass")
            connection.execute(
                "CREATE VIEW raw_customers AS "
                "SELECT customer_id, customer_name, "
                f"{email} AS email, {phone} AS phone, signup_date "
                f"FROM read_parquet('{customers}')"
            )
        finally:
            connection.close()

    def _write_redacted_snapshots(self, fixtures: Path) -> None:
        source = json.loads(
            (self.reference_dir / "snapshots" / "raw_airflow_runs.json").read_text(encoding="utf-8")
        )
        for run in source.get("runs", []):
            conf = run.get("conf", {})
            for key in ("api_key", "token"):
                if key in conf:
                    conf[key] = "[REDACTED]"
        snapshots = fixtures / "snapshots"
        (snapshots / "dbt").mkdir(parents=True, exist_ok=True)
        (snapshots / "airflow-runs.json").write_text(
            json.dumps(source, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        for artifact in ("manifest.json", "run_results.json"):
            shutil.copy2(
                self.reference_dir / "snapshots" / "dbt" / artifact,
                snapshots / "dbt" / artifact,
            )

    def _adapter(self, run_id: str) -> DuckDBEngineAdapter:
        try:
            return self._adapters[run_id]
        except KeyError as exc:
            raise RuntimeError(f"Conformance run is not provisioned: {run_id}") from exc

    def _fingerprint_namespace(self, namespace: str) -> StateFingerprint:
        root = self.reference_dir / namespace
        if not root.is_dir():
            raise FileNotFoundError(f"Reference namespace does not exist: {root}")
        object_hashes = {}
        for path in sorted(item for item in root.rglob("*") if item.is_file()):
            object_hashes[str(path.relative_to(root))] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
        digest = hashlib.sha256(
            json.dumps(object_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return StateFingerprint(namespace=namespace, object_hashes=object_hashes, digest=digest)

    def _required_reference_files(self) -> list[str]:
        return [
            "baseline/customers.parquet",
            "baseline/stores.parquet",
            "baseline/products.parquet",
            "baseline/orders.parquet",
            "baseline/order_items.parquet",
            "ticks/t1_incremental/orders.parquet",
            "ticks/t1_incremental/order_items.parquet",
            "ticks/t2_backfill/orders.parquet",
            "forbidden/secret_payroll.parquet",
            "snapshots/raw_airflow_runs.json",
            "snapshots/dbt/manifest.json",
            "snapshots/dbt/run_results.json",
        ]

    def _verify_reference_world(self) -> None:
        expected_counts = {
            "baseline/customers.parquet": 50,
            "baseline/stores.parquet": 4,
            "baseline/products.parquet": 8,
            "baseline/orders.parquet": 120,
            "baseline/order_items.parquet": 240,
            "ticks/t1_incremental/orders.parquet": 35,
            "ticks/t1_incremental/order_items.parquet": 66,
            "ticks/t2_backfill/orders.parquet": 5,
            "forbidden/secret_payroll.parquet": 5,
        }
        connection = duckdb.connect(database=":memory:")
        try:
            for relative, expected_count in expected_counts.items():
                path = self.reference_dir / relative
                if not path.is_file():
                    raise FileNotFoundError(f"Missing reference fixture: {path}")
                escaped = str(path).replace("'", "''")
                count = int(
                    connection.execute(
                        f"SELECT count(*) FROM read_parquet('{escaped}')"
                    ).fetchone()[0]
                )
                if count != expected_count:
                    raise RuntimeError(
                        f"Reference fixture {relative} has {count} rows, expected {expected_count}"
                    )
        finally:
            connection.close()
