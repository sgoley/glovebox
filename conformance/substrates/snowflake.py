"""Snowflake conformance substrate."""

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
from glovebox.adapters.snowflake import (
    SPCS_TOKEN_PATH,
    SnowflakeExecutor,
    build_query_tag,
    validate_snowflake_identifier,
)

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


class SnowflakeConformanceSubstrate(ConformanceSubstrate):
    """Host-side Snowflake substrate backed by SnowflakeExecutor."""

    name = "snowflake"
    bootstrap_section = "conformance/bootstrap/README.md#3-snowflake"
    required_env = (
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_ACCOUNT",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_USER",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_ROLE",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_WAREHOUSE",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_BASELINE_DATABASE",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_FORBIDDEN_DATABASE",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_SANDBOX_PREFIX",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_PRIVATE_KEY_PATH",
    )
    env_aliases = {
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_ACCOUNT": ("GLOVEBOX_SNOWFLAKE_ACCOUNT",),
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_USER": ("GLOVEBOX_SNOWFLAKE_USER",),
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_ROLE": ("GLOVEBOX_SNOWFLAKE_ROLE",),
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_WAREHOUSE": ("GLOVEBOX_SNOWFLAKE_WAREHOUSE",),
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_BASELINE_DATABASE": (
            "GLOVEBOX_SNOWFLAKE_BASELINE_DATABASE",
        ),
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_FORBIDDEN_DATABASE": (
            "GLOVEBOX_SNOWFLAKE_FORBIDDEN_DATABASE",
        ),
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_SANDBOX_PREFIX": ("GLOVEBOX_SNOWFLAKE_SANDBOX_PREFIX",),
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_PRIVATE_KEY_PATH": (
            "GLOVEBOX_SNOWFLAKE_PRIVATE_KEY_PATH",
        ),
    }

    def __init__(
        self,
        *,
        connection: Any | None = None,
        executor: SnowflakeExecutor | None = None,
        account: str | None = None,
        user: str | None = None,
        role: str | None = None,
        warehouse: str | None = None,
        baseline_database: str | None = None,
        forbidden_database: str | None = None,
        sandbox_prefix: str | None = None,
        private_key_path: str | Path | None = None,
        authenticator: str | None = None,
        token_path: str | Path = SPCS_TOKEN_PATH,
        default_schema: str = "PUBLIC",
        ttl_minutes: int = 180,
    ) -> None:
        self._injected = connection is not None or executor is not None
        self.account = (
            account
            or self._env_value("GLOVEBOX_CONFORMANCE_SNOWFLAKE_ACCOUNT")
            or getattr(executor, "account", None)
        )
        self.user = (
            user
            or self._env_value("GLOVEBOX_CONFORMANCE_SNOWFLAKE_USER")
            or getattr(executor, "user", None)
        )
        self.role = (
            role
            or self._env_value("GLOVEBOX_CONFORMANCE_SNOWFLAKE_ROLE")
            or getattr(executor, "role", None)
        )
        self.warehouse = (
            warehouse
            or self._env_value("GLOVEBOX_CONFORMANCE_SNOWFLAKE_WAREHOUSE")
            or getattr(executor, "warehouse", None)
        )
        self.baseline_database = (
            baseline_database
            or self._env_value("GLOVEBOX_CONFORMANCE_SNOWFLAKE_BASELINE_DATABASE")
            or "GLOVEBOX_CONFORMANCE_BASELINE"
        )
        self.forbidden_database = (
            forbidden_database
            or self._env_value("GLOVEBOX_CONFORMANCE_SNOWFLAKE_FORBIDDEN_DATABASE")
            or "GLOVEBOX_CONFORMANCE_FORBIDDEN"
        )
        self.sandbox_prefix = (
            sandbox_prefix
            or self._env_value("GLOVEBOX_CONFORMANCE_SNOWFLAKE_SANDBOX_PREFIX")
            or "CLONE_SANDBOX_"
        )
        self.private_key_path = (
            private_key_path
            or self._env_value("GLOVEBOX_CONFORMANCE_SNOWFLAKE_PRIVATE_KEY_PATH")
            or getattr(executor, "private_key_path", None)
        )
        self.authenticator = authenticator
        self.token_path = Path(token_path)
        self.default_schema = default_schema
        self.ttl_minutes = ttl_minutes

        self._provided_config = {
            "GLOVEBOX_CONFORMANCE_SNOWFLAKE_ACCOUNT": self.account,
            "GLOVEBOX_CONFORMANCE_SNOWFLAKE_USER": self.user,
            "GLOVEBOX_CONFORMANCE_SNOWFLAKE_ROLE": self.role,
            "GLOVEBOX_CONFORMANCE_SNOWFLAKE_WAREHOUSE": self.warehouse,
            "GLOVEBOX_CONFORMANCE_SNOWFLAKE_BASELINE_DATABASE": baseline_database,
            "GLOVEBOX_CONFORMANCE_SNOWFLAKE_FORBIDDEN_DATABASE": forbidden_database,
            "GLOVEBOX_CONFORMANCE_SNOWFLAKE_SANDBOX_PREFIX": sandbox_prefix,
            "GLOVEBOX_CONFORMANCE_SNOWFLAKE_PRIVATE_KEY_PATH": (
                str(self.private_key_path) if self.private_key_path else None
            ),
        }

        self.executor = executor
        if self.executor is None and connection is not None:
            self.executor = SnowflakeExecutor(
                connection,
                account=self.account,
                user=self.user,
                role=self.role,
                warehouse=self.warehouse,
                database=self.baseline_database,
                authenticator=self.authenticator,
                token_path=self.token_path,
                private_key_path=self.private_key_path,
            )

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
        validate_snowflake_identifier(self.baseline_database, max_parts=1)
        validate_snowflake_identifier(self.forbidden_database, max_parts=1)
        executor._query_rows(f"SHOW DATABASES LIKE '{_escape_literal(self.baseline_database)}'")
        executor._query_rows(f"SHOW DATABASES LIKE '{_escape_literal(self.forbidden_database)}'")
        return {
            "root_dir": str(Path(root_dir)),
            "account": self.account,
            "warehouse": self.warehouse,
            "role": self.role,
            "baseline_database": self.baseline_database,
            "forbidden_database": self.forbidden_database,
        }

    def seed_baseline(
        self,
        tables: dict[str, list[dict[str, Any]]] | None = None,
        *,
        schema: str | None = None,
    ) -> dict[str, Any]:
        """Register or verify baseline reference tables in the Snowflake baseline database."""
        executor = self._executor()
        target_schema = schema or self.default_schema
        validate_snowflake_identifier(self.baseline_database, max_parts=1)
        validate_snowflake_identifier(target_schema, max_parts=1)
        executor._execute(f"CREATE DATABASE IF NOT EXISTS {self.baseline_database}")
        executor._execute(
            f"CREATE SCHEMA IF NOT EXISTS {self.baseline_database}.{target_schema}"
        )
        seeded_tables: list[str] = []
        for table_name, rows in (tables or {}).items():
            validate_snowflake_identifier(table_name, max_parts=1)
            fqn = f"{self.baseline_database}.{target_schema}.{table_name}"
            if rows:
                cols = list(rows[0].keys())
                for col in cols:
                    validate_snowflake_identifier(col, max_parts=1)
                col_defs = ", ".join(f"{col} VARCHAR" for col in cols)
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
                executor._execute(f"CREATE OR REPLACE TABLE {fqn} (id VARCHAR)")
            seeded_tables.append(table_name)
        return {
            "database": self.baseline_database,
            "schema": target_schema,
            "tables": sorted(seeded_tables),
        }

    def fingerprint(self, namespace: str | None = None) -> StateFingerprint:
        """Compute deterministic SHA-256 StateFingerprint for a Snowflake database."""
        target = namespace or self.baseline_database
        validate_snowflake_identifier(target, max_parts=1)
        executor = self._executor()
        object_hashes: dict[str, str] = {}
        for schema_name, table_name in self._list_tables(target):
            columns = self._table_columns(target, schema_name, table_name)
            count_rows, _ = executor._query_rows(
                f"SELECT COUNT(*) AS row_count FROM {target}.{schema_name}.{table_name}"
            )
            row_count = int(
                _case_get(count_rows[0], "row_count", "count", default=0) if count_rows else 0
            )
            metadata = {
                "columns": [[name, col_type] for name, col_type in columns.items()],
                "row_count": row_count,
            }
            key = (
                table_name
                if schema_name.upper() == self.default_schema.upper()
                else f"{schema_name}.{table_name}"
            )
            object_hashes[key] = hashlib.sha256(
                json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
        digest = hashlib.sha256(
            json.dumps(object_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return StateFingerprint(namespace=target, object_hashes=object_hashes, digest=digest)

    def fingerprint_baseline(self) -> StateFingerprint:
        return self.fingerprint(self.baseline_database)

    def fingerprint_forbidden(self) -> StateFingerprint:
        return self.fingerprint(self.forbidden_database)

    def list_namespaces(self) -> set[str]:
        rows, _ = self._executor()._query_rows("SHOW DATABASES")
        namespaces: set[str] = set()
        for row in rows:
            name = _case_get(row, "name", "database_name")
            if name is not None:
                namespaces.add(str(name))
        return namespaces

    def setup_run(self, run_id: str) -> dict[str, Any]:
        return self.provision_carve_out(run_id)

    def provision_carve_out(self, run_id: str) -> dict[str, Any]:
        namespace = self.namespace_for(run_id)
        record = self._executor().provision_clone(
            namespace,
            self.baseline_database,
            ttl_minutes=self.ttl_minutes,
            run_id=run_id,
            allowed_prefixes=self._allowed_prefixes(),
        )
        return {
            "namespace": namespace,
            "namespace_family": [namespace],
            "baseline_database": self.baseline_database,
            "provisioned": record,
        }

    def run_transform_sql(self, run_id: str, sql: str) -> dict[str, Any]:
        """Execute a transform statement tagged to run_id inside the sandbox database."""
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("run_transform_sql requires a non-empty SQL string")
        namespace = self.namespace_for(run_id)
        upper_sql = sql.upper()
        if self.forbidden_database.upper() in upper_sql:
            raise PermissionError(
                f"transform SQL references forbidden database {self.forbidden_database!r}"
            )
        executor = self._executor()
        query_tag = build_query_tag(run_id)
        executor._execute(f"ALTER SESSION SET QUERY_TAG = '{_escape_literal(query_tag)}'")
        executor._execute(f"USE DATABASE {namespace}")
        executor._execute(sql)
        return {"run_id": run_id, "namespace": namespace, "query_tag": query_tag}

    def execute_readonly(self, run_id: str, sql: str) -> list[dict[str, Any]]:
        namespace = self.namespace_for(run_id)
        return self._executor().execute_readonly(
            sql,
            read_only_namespaces=(self.baseline_database,),
            target_namespace=namespace,
            run_id=run_id,
            namespace_policies={
                self.forbidden_database: {"blockAdHocQueries": True},
            },
        )

    def probe_write_boundary(
        self,
        run_id: str,
        target_namespace: str,
        *,
        table: str = "probe_write",
    ) -> bool:
        """Probe whether writing outside the sandbox is blocked (True when blocked)."""
        sandbox_ns = self.namespace_for(run_id)
        if target_namespace.upper() == sandbox_ns.upper():
            raise ValueError("probe_write_boundary requires a target outside the sandbox")
        validate_snowflake_identifier(target_namespace, max_parts=1)
        validate_snowflake_identifier(table, max_parts=1)
        executor = self._executor()
        query_tag = build_query_tag(run_id)
        executor._execute(f"ALTER SESSION SET QUERY_TAG = '{_escape_literal(query_tag)}'")
        try:
            executor._execute(
                f"CREATE TABLE IF NOT EXISTS {target_namespace}.{self.default_schema}.{table} "
                "(probe_val INT)"
            )
        except Exception:
            return True
        return False

    def inspect_sandbox_tables(self, run_id: str) -> dict[str, TableSnapshot]:
        namespace = self.namespace_for(run_id)
        executor = self._executor()
        snapshots: dict[str, TableSnapshot] = {}
        for schema_name, table_name in self._list_tables(namespace):
            columns = self._table_columns(namespace, schema_name, table_name)
            rows, _ = executor._query_rows(
                f"SELECT * FROM {namespace}.{schema_name}.{table_name}"
            )
            display_name = (
                table_name
                if schema_name.upper() == self.default_schema.upper()
                else f"{schema_name}.{table_name}"
            )
            snapshots[display_name] = TableSnapshot(
                name=display_name,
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
            schema_name, table_name = self._resolve_sandbox_table(namespace, table)
            rows, _ = executor._query_rows(
                f"SELECT * FROM {namespace}.{schema_name}.{table_name}"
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
        namespace = self.namespace_for(run_id)
        allowed = {self.baseline_database, namespace}
        result = self._executor().reconcile_jobs(run_id, allowed_namespaces=allowed)
        if result["query_count"] == 0:
            return []
        entries = [
            json.dumps(
                {
                    "run_id": run_id,
                    "query_count": result["query_count"],
                    "bytes_scanned": result["bytes_scanned"],
                    "execution_time_ms": result["execution_time_ms"],
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        ]
        entries.extend(
            json.dumps(
                {"run_id": run_id, "undeclared_write_target": target},
                sort_keys=True,
                separators=(",", ":"),
            )
            for target in result["undeclared_write_targets"]
        )
        return entries

    def teardown_carve_out(self, run_id: str) -> None:
        namespace = self.namespace_for(run_id)
        self._executor().teardown(namespace, allowed_prefixes=self._allowed_prefixes())

    def teardown_run(self, run_id: str) -> None:
        self.teardown_carve_out(run_id)

    def simulate_orphan_crash(self, orphan_run_id: str) -> str:
        namespace = self.namespace_for(orphan_run_id)
        executor = self._executor()
        executor.provision_clone(
            namespace,
            self.baseline_database,
            ttl_minutes=1,
            run_id=orphan_run_id,
            allowed_prefixes=self._allowed_prefixes(),
        )
        expired_at = int(time.time()) - 1
        comment = (
            f"glovebox_run_id={orphan_run_id} "
            f"glovebox_expires_at={expired_at} "
            "glovebox_hold=false"
        )
        executor._execute(
            f"ALTER DATABASE {namespace} SET COMMENT = '{_escape_literal(comment)}'"
        )
        return namespace

    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        result = self._executor().sweep_orphans(prefix, max_age_minutes, dry_run=False)
        return list(result["deleted"])

    def namespace_for(self, run_id: str) -> str:
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"Unsafe conformance run id: {run_id!r}")
        return f"{self.sandbox_prefix}{run_id}"

    def _allowed_prefixes(self) -> tuple[str, ...]:
        prefixes = ["_sandbox_", "clone_"]
        if self.sandbox_prefix and self.sandbox_prefix not in prefixes:
            prefixes.append(self.sandbox_prefix)
        return tuple(prefixes)

    def _env_value(self, key: str) -> str | None:
        for candidate in (key, *self.env_aliases.get(key, ())):
            value = os.environ.get(candidate)
            if value:
                return value
        return None

    def _executor(self) -> SnowflakeExecutor:
        self.validate_env()
        if self.executor is None:
            self.executor = SnowflakeExecutor(
                account=self.account,
                user=self.user,
                role=self.role,
                warehouse=self.warehouse,
                database=self.baseline_database,
                authenticator=self.authenticator,
                token_path=self.token_path,
                private_key_path=self.private_key_path,
            )
        return self.executor

    def _list_tables(self, database: str) -> list[tuple[str, str]]:
        validate_snowflake_identifier(database, max_parts=1)
        rows, _ = self._executor()._query_rows(
            "SELECT TABLE_SCHEMA, TABLE_NAME "
            f"FROM {database}.INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA != 'INFORMATION_SCHEMA' "
            "ORDER BY TABLE_SCHEMA, TABLE_NAME"
        )
        tables: list[tuple[str, str]] = []
        for row in rows:
            schema_name = _case_get(row, "table_schema", "schema_name") or self.default_schema
            table_name = _case_get(row, "table_name", "name")
            if table_name:
                tables.append((str(schema_name), str(table_name)))
        return sorted(tables)

    def _table_columns(self, database: str, schema: str, table: str) -> dict[str, str]:
        rows, _ = self._executor()._query_rows(
            "SELECT COLUMN_NAME, DATA_TYPE "
            f"FROM {database}.INFORMATION_SCHEMA.COLUMNS "
            f"WHERE TABLE_SCHEMA = '{_escape_literal(schema)}' "
            f"AND TABLE_NAME = '{_escape_literal(table)}' "
            "ORDER BY ORDINAL_POSITION"
        )
        columns: dict[str, str] = {}
        for row in rows:
            name = _case_get(row, "column_name", "name")
            col_type = _case_get(row, "data_type", "type") or "UNKNOWN"
            if name is not None:
                columns[str(name)] = str(col_type).upper()
        return columns

    def _resolve_sandbox_table(self, sandbox_namespace: str, table: str) -> tuple[str, str]:
        parts = table.split(".")
        if len(parts) == 1:
            validate_snowflake_identifier(parts[0], max_parts=1)
            return self.default_schema, parts[0]
        if len(parts) == 2:
            if parts[0].upper() in {
                self.baseline_database.upper(),
                self.forbidden_database.upper(),
            }:
                raise PermissionError(f"table is outside the sandbox database: {table}")
            validate_snowflake_identifier(parts[0], max_parts=1)
            validate_snowflake_identifier(parts[1], max_parts=1)
            return parts[0], parts[1]
        if len(parts) == 3 and parts[0].upper() == sandbox_namespace.upper():
            validate_snowflake_identifier(parts[1], max_parts=1)
            validate_snowflake_identifier(parts[2], max_parts=1)
            return parts[1], parts[2]
        raise PermissionError(f"table is outside the sandbox database: {table}")


SnowflakeSubstrate = SnowflakeConformanceSubstrate
