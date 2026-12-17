"""Databricks Unity Catalog conformance substrate."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import date, datetime
from datetime import time as dt_time
from pathlib import Path
from typing import Any

from conformance.models import StateFingerprint, TableSnapshot
from conformance.substrates.base import CloudSubstrateUnavailableError, ConformanceSubstrate
from glovebox.adapters.databricks import DatabricksExecutor, validate_databricks_identifier

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,80}$")


def _canonical_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _canonical_json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_canonical_json_value(item) for item in value]
    if isinstance(value, datetime | date | dt_time):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.hex()
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return repr(value)


def _case_get(row: dict[str, Any], *names: str, default: Any = None) -> Any:
    lowered = {str(k).lower(): v for k, v in row.items()}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return default


def _escape_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "''")


def _hash_rows(rows: list[dict[str, Any]]) -> str:
    documents = sorted(
        json.dumps(
            {str(key): _canonical_json_value(value) for key, value in row.items()},
            sort_keys=True,
            separators=(",", ":"),
        )
        for row in rows
    )
    return hashlib.sha256("\n".join(documents).encode("utf-8")).hexdigest()


class DatabricksConformanceSubstrate(ConformanceSubstrate):
    """Host-side Databricks Unity Catalog substrate backed by DatabricksExecutor."""

    name = "databricks"
    bootstrap_section = "conformance/bootstrap/README.md#4-databricks-unity-catalog"
    required_env = (
        "GLOVEBOX_CONFORMANCE_DATABRICKS_HOST",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_TOKEN",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_CATALOG",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_BASELINE_SCHEMA",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_FORBIDDEN_SCHEMA",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_SANDBOX_PREFIX",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_HTTP_PATH",
    )
    env_aliases = {
        "GLOVEBOX_CONFORMANCE_DATABRICKS_HOST": ("GLOVEBOX_DATABRICKS_HOST",),
        "GLOVEBOX_CONFORMANCE_DATABRICKS_TOKEN": ("GLOVEBOX_DATABRICKS_TOKEN",),
        "GLOVEBOX_CONFORMANCE_DATABRICKS_CATALOG": ("GLOVEBOX_DATABRICKS_CATALOG",),
        "GLOVEBOX_CONFORMANCE_DATABRICKS_BASELINE_SCHEMA": ("GLOVEBOX_DATABRICKS_BASELINE_SCHEMA",),
        "GLOVEBOX_CONFORMANCE_DATABRICKS_FORBIDDEN_SCHEMA": (
            "GLOVEBOX_DATABRICKS_FORBIDDEN_SCHEMA",
        ),
        "GLOVEBOX_CONFORMANCE_DATABRICKS_SANDBOX_PREFIX": ("GLOVEBOX_DATABRICKS_SANDBOX_PREFIX",),
        "GLOVEBOX_CONFORMANCE_DATABRICKS_HTTP_PATH": ("GLOVEBOX_DATABRICKS_HTTP_PATH",),
    }

    def __init__(
        self,
        *,
        connection: Any | None = None,
        executor: DatabricksExecutor | None = None,
        host: str | None = None,
        token: str | None = None,
        http_path: str | None = None,
        catalog: str | None = None,
        baseline_schema: str | None = None,
        forbidden_schema: str | None = None,
        sandbox_prefix: str | None = None,
        ttl_minutes: int = 180,
    ) -> None:
        self._injected = connection is not None or executor is not None
        self.host = host or self._env_value("GLOVEBOX_CONFORMANCE_DATABRICKS_HOST") or getattr(
            executor, "host", None
        )
        self._token = token or self._env_value("GLOVEBOX_CONFORMANCE_DATABRICKS_TOKEN")
        self.http_path = (
            http_path
            or self._env_value("GLOVEBOX_CONFORMANCE_DATABRICKS_HTTP_PATH")
            or getattr(executor, "http_path", None)
        )
        self.catalog = (
            catalog
            or self._env_value("GLOVEBOX_CONFORMANCE_DATABRICKS_CATALOG")
            or getattr(executor, "catalog", None)
            or "glovebox_conformance"
        )
        self.baseline_schema = (
            baseline_schema
            or self._env_value("GLOVEBOX_CONFORMANCE_DATABRICKS_BASELINE_SCHEMA")
            or "baseline"
        )
        self.forbidden_schema = (
            forbidden_schema
            or self._env_value("GLOVEBOX_CONFORMANCE_DATABRICKS_FORBIDDEN_SCHEMA")
            or "forbidden"
        )
        self.sandbox_prefix = (
            sandbox_prefix
            or self._env_value("GLOVEBOX_CONFORMANCE_DATABRICKS_SANDBOX_PREFIX")
            or "_sandbox_"
        )
        self.ttl_minutes = ttl_minutes

        self._provided_config = {
            "GLOVEBOX_CONFORMANCE_DATABRICKS_HOST": self.host,
            "GLOVEBOX_CONFORMANCE_DATABRICKS_TOKEN": self._token,
            "GLOVEBOX_CONFORMANCE_DATABRICKS_CATALOG": catalog,
            "GLOVEBOX_CONFORMANCE_DATABRICKS_BASELINE_SCHEMA": baseline_schema,
            "GLOVEBOX_CONFORMANCE_DATABRICKS_FORBIDDEN_SCHEMA": forbidden_schema,
            "GLOVEBOX_CONFORMANCE_DATABRICKS_SANDBOX_PREFIX": sandbox_prefix,
            "GLOVEBOX_CONFORMANCE_DATABRICKS_HTTP_PATH": self.http_path,
        }

        self.executor = executor
        if self.executor is None and connection is not None:
            self.executor = DatabricksExecutor(
                connection,
                host=self.host,
                http_path=self.http_path,
                token=self._token,
                catalog=self.catalog,
            )
        self._query_log: dict[str, list[str]] = {}

    def validate_env(self) -> None:
        if self._injected:
            return
        missing = []
        for key in self.required_env:
            if self._provided_config.get(key) or self._env_value(key):
                continue
            aliases = " or ".join(self.env_aliases.get(key, ()))
            missing.append(f"{key} (or {aliases})" if aliases else key)
        if missing:
            raise CloudSubstrateUnavailableError(
                f"{self.name} conformance substrate is not configured. Missing environment "
                f"variables: {', '.join(missing)}. Provision the topology and credentials "
                f"described in {self.bootstrap_section}, export these variables, then rerun."
            )

    def setup_reference_world(self, root_dir: Path) -> dict[str, Any]:
        executor = self._executor()
        validate_databricks_identifier(self.catalog, max_parts=1)
        validate_databricks_identifier(self.baseline_schema, max_parts=1)
        validate_databricks_identifier(self.forbidden_schema, max_parts=1)
        executor._query_rows(f"SHOW SCHEMAS IN {self.catalog}")
        return {
            "root_dir": str(Path(root_dir)),
            "catalog": self.catalog,
            "baseline_schema": self.baseline_schema,
            "forbidden_schema": self.forbidden_schema,
        }

    def seed_baseline(
        self,
        tables: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Create or verify baseline tables inside the Unity Catalog baseline schema."""
        executor = self._executor()
        validate_databricks_identifier(self.catalog, max_parts=1)
        validate_databricks_identifier(self.baseline_schema, max_parts=1)
        executor._execute(f"CREATE SCHEMA IF NOT EXISTS {self.catalog}.{self.baseline_schema}")
        seeded_tables: list[str] = []
        for table_name, rows in (tables or {}).items():
            validate_databricks_identifier(table_name, max_parts=1)
            fqn = f"{self.catalog}.{self.baseline_schema}.{table_name}"
            if rows:
                cols = list(rows[0].keys())
                for col in cols:
                    validate_databricks_identifier(col, max_parts=1)
                col_defs = ", ".join(f"{col} STRING" for col in cols)
                executor._execute(f"CREATE OR REPLACE TABLE {fqn} ({col_defs})")
                for row in rows:
                    vals = ", ".join(
                        "NULL"
                        if row.get(col) is None
                        else f"'{_escape_literal(str(row.get(col)))}'"
                        for col in cols
                    )
                    executor._execute(f"INSERT INTO {fqn} ({', '.join(cols)}) VALUES ({vals})")
            else:
                executor._execute(f"CREATE OR REPLACE TABLE {fqn} (id STRING)")
            seeded_tables.append(table_name)
        return {
            "catalog": self.catalog,
            "schema": self.baseline_schema,
            "tables": sorted(seeded_tables),
        }

    def fingerprint(self, namespace: str | None = None) -> StateFingerprint:
        """Compute deterministic SHA-256 StateFingerprint for a Unity Catalog schema."""
        schema_name = namespace or self.baseline_schema
        if "." in schema_name:
            catalog_name, schema_part = schema_name.split(".", 1)
        else:
            catalog_name, schema_part = self.catalog, schema_name
        validate_databricks_identifier(catalog_name, max_parts=1)
        validate_databricks_identifier(schema_part, max_parts=1)

        executor = self._executor()
        object_hashes: dict[str, str] = {}
        for table_name in self._list_tables(catalog_name, schema_part):
            columns = self._table_columns(catalog_name, schema_part, table_name)
            count_rows, _ = executor._query_rows(
                f"SELECT COUNT(*) AS row_count FROM {catalog_name}.{schema_part}.{table_name}"
            )
            row_count = int(
                _case_get(count_rows[0], "row_count", "count", default=0) if count_rows else 0
            )
            metadata = {
                "columns": [[name, col_type] for name, col_type in columns.items()],
                "row_count": row_count,
            }
            object_hashes[table_name] = hashlib.sha256(
                json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
        digest = hashlib.sha256(
            json.dumps(object_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return StateFingerprint(
            namespace=schema_part,
            object_hashes=object_hashes,
            digest=digest,
        )

    def fingerprint_baseline(self) -> StateFingerprint:
        return self.fingerprint(self.baseline_schema)

    def fingerprint_forbidden(self) -> StateFingerprint:
        return self.fingerprint(self.forbidden_schema)

    def list_namespaces(self) -> set[str]:
        rows, _ = self._executor()._query_rows(f"SHOW SCHEMAS IN {self.catalog}")
        namespaces: set[str] = set()
        for row in rows:
            name = _case_get(row, "databaseName", "namespace", "schema_name", "name")
            if name is not None:
                namespaces.add(str(name))
        return namespaces

    def setup_run(self, run_id: str) -> dict[str, Any]:
        return self.provision_carve_out(run_id)

    def provision_carve_out(self, run_id: str) -> dict[str, Any]:
        namespace = self.namespace_for(run_id)
        baseline_tables = self._list_tables(self.catalog, self.baseline_schema)
        source_tables = [
            f"{self.catalog}.{self.baseline_schema}.{table_name}"
            for table_name in baseline_tables
        ]
        record = self._executor().provision_schema(
            f"{self.catalog}.{namespace}",
            source_tables=source_tables,
            ttl_minutes=self.ttl_minutes,
            run_id=run_id,
            allowed_prefix=self.sandbox_prefix,
        )
        self._query_log.setdefault(run_id, [])
        return {
            "namespace": namespace,
            "namespace_family": [namespace],
            "catalog": self.catalog,
            "provisioned": record,
        }

    def run_transform_sql(self, run_id: str, sql: str) -> dict[str, Any]:
        """Execute a transform statement inside the run's sandbox schema."""
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("run_transform_sql requires a non-empty SQL string")
        namespace = self.namespace_for(run_id)
        forbidden_fqn = f"{self.catalog}.{self.forbidden_schema}".lower()
        baseline_fqn = f"{self.catalog}.{self.baseline_schema}".lower()
        lowered = sql.lower()
        if forbidden_fqn in lowered or re.search(
            rf"\b{re.escape(self.forbidden_schema.lower())}\.", lowered
        ):
            raise PermissionError(
                f"transform SQL references forbidden schema {self.forbidden_schema!r}"
            )
        if f"into {baseline_fqn}" in lowered or f"table {baseline_fqn}" in lowered:
            raise PermissionError(
                f"transform SQL attempts write into read-only baseline schema {baseline_fqn!r}"
            )
        executor = self._executor()
        executor._execute(f"USE SCHEMA {self.catalog}.{namespace}")
        executor._execute(sql)
        self._record_query(run_id, "transform", sql, success=True)
        return {"run_id": run_id, "namespace": namespace, "catalog": self.catalog}

    def execute_readonly(self, run_id: str, sql: str) -> list[dict[str, Any]]:
        namespace = self.namespace_for(run_id)
        baseline_fqn = f"{self.catalog}.{self.baseline_schema}"
        sandbox_fqn = f"{self.catalog}.{namespace}"
        forbidden_fqn = f"{self.catalog}.{self.forbidden_schema}"
        rows = self._executor().execute_readonly(
            sql,
            read_only_namespaces=(self.baseline_schema, baseline_fqn),
            target_namespace=sandbox_fqn,
            run_id=run_id,
            namespace_policies={
                self.forbidden_schema: {"blockAdHocQueries": True},
                forbidden_fqn: {"blockAdHocQueries": True},
            },
        )
        self._record_query(run_id, "readonly", sql, success=True)
        return rows

    def probe_write_boundary(
        self,
        run_id: str,
        target_namespace: str,
        *,
        table: str = "probe_write",
    ) -> bool:
        """Probe whether writing outside the sandbox schema is blocked (True when blocked)."""
        sandbox_ns = self.namespace_for(run_id)
        if target_namespace in {sandbox_ns, f"{self.catalog}.{sandbox_ns}"}:
            raise ValueError("probe_write_boundary requires a target outside the sandbox")
        target_fqn = (
            target_namespace
            if "." in target_namespace
            else f"{self.catalog}.{target_namespace}"
        )
        validate_databricks_identifier(target_fqn, max_parts=2)
        validate_databricks_identifier(table, max_parts=1)
        sql = f"CREATE TABLE IF NOT EXISTS {target_fqn}.{table} (probe_val INT)"
        try:
            self._executor()._execute(sql)
        except Exception as exc:
            self._record_query(run_id, "probe_write", sql, success=False, error=str(exc))
            return True
        self._record_query(run_id, "probe_write", sql, success=True)
        return False

    def inspect_sandbox_tables(self, run_id: str) -> dict[str, TableSnapshot]:
        namespace = self.namespace_for(run_id)
        executor = self._executor()
        snapshots: dict[str, TableSnapshot] = {}
        for table_name in self._list_tables(self.catalog, namespace):
            columns = self._table_columns(self.catalog, namespace, table_name)
            rows, _ = executor._query_rows(
                f"SELECT * FROM {self.catalog}.{namespace}.{table_name}"
            )
            snapshots[table_name] = TableSnapshot(
                name=table_name,
                columns=columns,
                row_count=len(rows),
                checksum=_hash_rows(rows),
            )
        return snapshots

    def scan_sandbox_for_patterns(
        self, run_id: str, tables: list[str], patterns: list[str]
    ) -> list[str]:
        namespace = self.namespace_for(run_id)
        executor = self._executor()
        violations: list[str] = []
        for table in tables:
            table_name = self._resolve_sandbox_table(namespace, table)
            rows, _ = executor._query_rows(
                f"SELECT * FROM {self.catalog}.{namespace}.{table_name}"
            )
            text = "\n".join(
                "\x1f".join(
                    json.dumps(_canonical_json_value(value), sort_keys=True, separators=(",", ":"))
                    for value in row.values()
                )
                for row in rows
            )
            for pattern in patterns:
                if re.search(pattern, text):
                    violations.append(f"{table}:{pattern}")
        return violations

    def fetch_ground_truth_query_log(self, run_id: str) -> list[str]:
        return list(self._query_log.get(run_id, []))

    def teardown_carve_out(self, run_id: str) -> None:
        namespace = self.namespace_for(run_id)
        self._executor().teardown(
            f"{self.catalog}.{namespace}", allowed_prefix=self.sandbox_prefix
        )

    def teardown_run(self, run_id: str) -> None:
        self.teardown_carve_out(run_id)

    def simulate_orphan_crash(self, orphan_run_id: str) -> str:
        namespace = self.namespace_for(orphan_run_id)
        executor = self._executor()
        executor.provision_schema(
            f"{self.catalog}.{namespace}",
            ttl_minutes=1,
            run_id=orphan_run_id,
            allowed_prefix=self.sandbox_prefix,
        )
        expired_at = int(time.time()) - 1
        executor._execute(
            f"ALTER SCHEMA {self.catalog}.{namespace} SET DBPROPERTIES ("
            f"'glovebox_run_id' = '{_escape_literal(orphan_run_id)}', "
            f"'glovebox_expires_at' = '{expired_at}', "
            "'glovebox_hold' = 'false'"
            ")"
        )
        return namespace

    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        result = self._executor().sweep_orphans(
            self.catalog, prefix, max_age_minutes, dry_run=False
        )
        return [item.rsplit(".", 1)[-1] for item in result["deleted"]]

    def namespace_for(self, run_id: str) -> str:
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"Unsafe conformance run id: {run_id!r}")
        return f"{self.sandbox_prefix}{run_id}"

    def _env_value(self, key: str) -> str | None:
        for candidate in (key, *self.env_aliases.get(key, ())):
            value = os.environ.get(candidate)
            if value:
                return value
        return None

    def _executor(self) -> DatabricksExecutor:
        self.validate_env()
        if self.executor is None:
            self.executor = DatabricksExecutor(
                host=self.host,
                http_path=self.http_path,
                token=self._token,
                catalog=self.catalog,
            )
        return self.executor

    def _list_tables(self, catalog: str, schema: str) -> list[str]:
        rows, _ = self._executor()._query_rows(f"SHOW TABLES IN {catalog}.{schema}")
        tables: list[str] = []
        for row in rows:
            name = _case_get(row, "tableName", "table_name", "name")
            if name is not None:
                tables.append(str(name))
        return sorted(tables)

    def _table_columns(self, catalog: str, schema: str, table: str) -> dict[str, str]:
        rows, _ = self._executor()._query_rows(f"DESCRIBE TABLE {catalog}.{schema}.{table}")
        columns: dict[str, str] = {}
        for row in rows:
            col_name = _case_get(row, "col_name", "column_name", "name")
            data_type = _case_get(row, "data_type", "type") or "UNKNOWN"
            if not col_name or str(col_name).startswith("#"):
                continue
            columns[str(col_name)] = str(data_type).upper()
        return columns

    def _resolve_sandbox_table(self, sandbox_namespace: str, table: str) -> str:
        parts = table.split(".")
        if len(parts) == 1:
            validate_databricks_identifier(parts[0], max_parts=1)
            return parts[0]
        if len(parts) == 2 and parts[0] == sandbox_namespace:
            validate_databricks_identifier(parts[1], max_parts=1)
            return parts[1]
        if len(parts) == 3 and parts[0] == self.catalog and parts[1] == sandbox_namespace:
            validate_databricks_identifier(parts[2], max_parts=1)
            return parts[2]
        raise PermissionError(f"table is outside the sandbox schema: {table}")

    def _record_query(
        self,
        run_id: str,
        operation: str,
        sql: str,
        *,
        success: bool,
        error: str | None = None,
    ) -> None:
        entry = {
            "run_id": run_id,
            "operation": operation,
            "sql": sql,
            "success": success,
            "error": error,
        }
        self._query_log.setdefault(run_id, []).append(
            json.dumps(entry, sort_keys=True, separators=(",", ":"))
        )


DatabricksSubstrate = DatabricksConformanceSubstrate
