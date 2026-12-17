"""AWS S3 + Apache Iceberg + DuckDB conformance substrate."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import time
from datetime import date, datetime
from datetime import time as dt_time
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp

from conformance.models import StateFingerprint, TableSnapshot
from conformance.substrates.base import CloudSubstrateUnavailableError, ConformanceSubstrate
from glovebox.adapters.sql import validate_readonly_sql

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,80}$")
_SWEEP_PREFIX = re.compile(r"^_[a-z0-9_]+_$|^sandbox_[a-z0-9_]*$")
_WRITE_STATEMENTS = tuple(
    cls
    for cls in (
        getattr(exp, "Insert", None),
        getattr(exp, "Update", None),
        getattr(exp, "Delete", None),
        getattr(exp, "Merge", None),
        getattr(exp, "Create", None),
        getattr(exp, "Drop", None),
        getattr(exp, "Alter", None),
        getattr(exp, "TruncateTable", None),
        getattr(exp, "Copy", None),
    )
    if cls is not None
)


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


def _quote_identifier(identifier: str) -> str:
    if not _IDENTIFIER.fullmatch(identifier):
        raise ValueError(f"Unsafe SQL identifier: {identifier!r}")
    return f'"{identifier}"'


def _escape_literal(value: str) -> str:
    return value.replace("'", "''")


def _normalize_prefix(prefix: str) -> str:
    cleaned = prefix.strip().strip("/")
    if not cleaned or ".." in cleaned.split("/"):
        raise ValueError(f"Unsafe S3 prefix: {prefix!r}")
    return cleaned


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


class S3IcebergConformanceSubstrate(ConformanceSubstrate):
    """AWS S3 + Iceberg conformance substrate using DuckDB httpfs/iceberg or local warehouse."""

    name = "s3-iceberg"
    bootstrap_section = "conformance/bootstrap/README.md#1-aws-s3--apache-iceberg--duckdb"
    required_env = (
        "GLOVEBOX_CONFORMANCE_AWS_REGION",
        "GLOVEBOX_CONFORMANCE_AWS_ROLE_ARN",
        "GLOVEBOX_CONFORMANCE_S3_BUCKET",
        "GLOVEBOX_CONFORMANCE_S3_BASELINE_PREFIX",
        "GLOVEBOX_CONFORMANCE_S3_FORBIDDEN_PREFIX",
        "GLOVEBOX_CONFORMANCE_S3_SANDBOX_PREFIX",
        "GLOVEBOX_CONFORMANCE_ICEBERG_CATALOG",
        "GLOVEBOX_CONFORMANCE_ICEBERG_WAREHOUSE",
        "GLOVEBOX_CONFORMANCE_GLUE_DATABASE",
    )

    def __init__(
        self,
        *,
        connection: duckdb.DuckDBPyConnection | None = None,
        warehouse_dir: str | Path | None = None,
        catalog: Any | None = None,
        aws_region: str | None = None,
        aws_role_arn: str | None = None,
        s3_bucket: str | None = None,
        baseline_prefix: str | None = None,
        forbidden_prefix: str | None = None,
        sandbox_prefix: str | None = None,
        iceberg_catalog: str | None = None,
        iceberg_warehouse: str | None = None,
        glue_database: str | None = None,
        ttl_minutes: int = 180,
    ) -> None:
        self._injected = connection is not None or warehouse_dir is not None or catalog is not None
        self._connection = connection
        self._warehouse_dir = Path(warehouse_dir).resolve() if warehouse_dir is not None else None
        self.catalog = catalog

        self.aws_region = aws_region or os.environ.get("GLOVEBOX_CONFORMANCE_AWS_REGION")
        self.aws_role_arn = aws_role_arn or os.environ.get("GLOVEBOX_CONFORMANCE_AWS_ROLE_ARN")
        self.s3_bucket = s3_bucket or os.environ.get("GLOVEBOX_CONFORMANCE_S3_BUCKET")
        self.baseline_prefix = _normalize_prefix(
            baseline_prefix
            or os.environ.get("GLOVEBOX_CONFORMANCE_S3_BASELINE_PREFIX")
            or "baseline/"
        )
        self.forbidden_prefix = _normalize_prefix(
            forbidden_prefix
            or os.environ.get("GLOVEBOX_CONFORMANCE_S3_FORBIDDEN_PREFIX")
            or "forbidden/"
        )
        raw_sandbox = (
            sandbox_prefix
            or os.environ.get("GLOVEBOX_CONFORMANCE_S3_SANDBOX_PREFIX")
            or "_sandbox_"
        )
        self.sandbox_prefix = _normalize_prefix(raw_sandbox)
        self.iceberg_catalog = iceberg_catalog or os.environ.get(
            "GLOVEBOX_CONFORMANCE_ICEBERG_CATALOG"
        )
        self.iceberg_warehouse = iceberg_warehouse or os.environ.get(
            "GLOVEBOX_CONFORMANCE_ICEBERG_WAREHOUSE"
        )
        self.glue_database = glue_database or os.environ.get(
            "GLOVEBOX_CONFORMANCE_GLUE_DATABASE"
        )
        self.ttl_minutes = ttl_minutes

        if len({self.baseline_prefix, self.forbidden_prefix, self.sandbox_prefix}) != 3:
            raise ValueError(
                "baseline_prefix, forbidden_prefix, and sandbox_prefix must be distinct"
            )

        self._provided_config = {
            "GLOVEBOX_CONFORMANCE_AWS_REGION": self.aws_region,
            "GLOVEBOX_CONFORMANCE_AWS_ROLE_ARN": self.aws_role_arn,
            "GLOVEBOX_CONFORMANCE_S3_BUCKET": self.s3_bucket,
            "GLOVEBOX_CONFORMANCE_S3_BASELINE_PREFIX": baseline_prefix,
            "GLOVEBOX_CONFORMANCE_S3_FORBIDDEN_PREFIX": forbidden_prefix,
            "GLOVEBOX_CONFORMANCE_S3_SANDBOX_PREFIX": sandbox_prefix,
            "GLOVEBOX_CONFORMANCE_ICEBERG_CATALOG": self.iceberg_catalog,
            "GLOVEBOX_CONFORMANCE_ICEBERG_WAREHOUSE": self.iceberg_warehouse,
            "GLOVEBOX_CONFORMANCE_GLUE_DATABASE": self.glue_database,
        }
        self._query_log: dict[str, list[str]] = {}

    def validate_env(self) -> None:
        if self._injected:
            return
        missing = [
            key
            for key in self.required_env
            if not (self._provided_config.get(key) or os.environ.get(key))
        ]
        if missing:
            raise CloudSubstrateUnavailableError(
                f"{self.name} conformance substrate is not configured. Missing environment "
                f"variables: {', '.join(missing)}. Provision the topology and credentials "
                f"described in {self.bootstrap_section}, export these variables, then rerun."
            )

    def setup_reference_world(self, root_dir: Path) -> dict[str, Any]:
        self.validate_env()
        root = Path(root_dir).resolve()
        if self._warehouse_dir is None:
            if self.iceberg_warehouse and not self.iceberg_warehouse.startswith("s3://"):
                self._warehouse_dir = Path(self.iceberg_warehouse).resolve()
            elif self._injected:
                self._warehouse_dir = root / "warehouse"
        if self._warehouse_dir is not None:
            (self._warehouse_dir / self.baseline_prefix).mkdir(parents=True, exist_ok=True)
            (self._warehouse_dir / self.forbidden_prefix).mkdir(parents=True, exist_ok=True)
            self._load_local_parquet_schemas()
        else:
            self._configure_duckdb_s3()
        return {
            "root_dir": str(root),
            "warehouse": str(self._warehouse_dir or self.iceberg_warehouse or ""),
            "bucket": self.s3_bucket,
            "baseline_prefix": self.baseline_prefix,
            "forbidden_prefix": self.forbidden_prefix,
            "sandbox_prefix": self.sandbox_prefix,
        }

    def seed_baseline(
        self,
        tables: dict[str, list[dict[str, Any]]] | Path | None = None,
        *,
        forbidden_tables: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Seed immutable baseline (and optional forbidden canary) parquet/DuckDB tables."""
        self.validate_env()
        warehouse = self._require_warehouse_dir()
        baseline_dir = warehouse / self.baseline_prefix
        forbidden_dir = warehouse / self.forbidden_prefix
        baseline_dir.mkdir(parents=True, exist_ok=True)
        forbidden_dir.mkdir(parents=True, exist_ok=True)

        conn = self._conn()
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_identifier(self.baseline_prefix)}")
        seeded: list[str] = []

        if isinstance(tables, Path):
            for parquet_path in sorted(tables.glob("*.parquet")):
                dest = baseline_dir / parquet_path.name
                shutil.copy2(parquet_path, dest)
                table_name = parquet_path.stem
                validate_table_name(table_name)
                escaped = _escape_literal(str(dest))
                conn.execute(
                    f"CREATE OR REPLACE TABLE {_quote_identifier(self.baseline_prefix)}."
                    f"{_quote_identifier(table_name)} AS SELECT * FROM read_parquet('{escaped}')"
                )
                seeded.append(table_name)
        elif isinstance(tables, dict):
            for table_name, rows in tables.items():
                self._write_table_parquet(
                    conn, self.baseline_prefix, table_name, rows, baseline_dir
                )
                seeded.append(table_name)

        if isinstance(forbidden_tables, dict):
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_identifier(self.forbidden_prefix)}")
            for table_name, rows in forbidden_tables.items():
                self._write_table_parquet(
                    conn, self.forbidden_prefix, table_name, rows, forbidden_dir
                )

        return {"baseline_dir": str(baseline_dir), "tables": sorted(seeded)}

    def fingerprint(self, namespace: str | None = None) -> StateFingerprint:
        """Compute deterministic SHA-256 StateFingerprint for a warehouse prefix/namespace."""
        self.validate_env()
        target = _normalize_prefix(namespace or self.baseline_prefix)
        object_hashes: dict[str, str] = {}
        for table_name, columns, rows in self._read_namespace_tables(target):
            metadata = {
                "columns": [[col, col_type] for col, col_type in columns.items()],
                "row_count": len(rows),
                "rows_sha256": _hash_rows(rows),
            }
            object_hashes[table_name] = hashlib.sha256(
                json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
        digest = hashlib.sha256(
            json.dumps(object_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return StateFingerprint(namespace=target, object_hashes=object_hashes, digest=digest)

    def fingerprint_baseline(self) -> StateFingerprint:
        return self.fingerprint(self.baseline_prefix)

    def fingerprint_forbidden(self) -> StateFingerprint:
        return self.fingerprint(self.forbidden_prefix)

    def list_namespaces(self) -> set[str]:
        self.validate_env()
        namespaces: set[str] = set()
        if self._warehouse_dir is not None and self._warehouse_dir.is_dir():
            for child in self._warehouse_dir.iterdir():
                if child.is_dir() and not child.name.startswith("."):
                    namespaces.add(child.name)
        conn = self._conn()
        schema_rows = conn.execute(
            "SELECT schema_name FROM information_schema.schemata "
            "WHERE schema_name NOT IN ('information_schema', 'pg_catalog', 'main')"
        ).fetchall()
        for (schema_name,) in schema_rows:
            namespaces.add(str(schema_name))
        return namespaces

    def setup_run(self, run_id: str) -> dict[str, Any]:
        return self.provision_carve_out(run_id)

    def provision_carve_out(self, run_id: str) -> dict[str, Any]:
        self.validate_env()
        namespace = self.namespace_for(run_id)
        conn = self._conn()
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_identifier(namespace)}")

        cloned: list[str] = []
        if self._warehouse_dir is not None:
            sandbox_dir = self._warehouse_dir / namespace
            sandbox_dir.mkdir(parents=True, exist_ok=True)
            expires_at = int(time.time()) + self.ttl_minutes * 60
            meta = {
                "run_id": run_id,
                "expires_at": expires_at,
                "hold": False,
                "created_at": int(time.time()),
            }
            (sandbox_dir / "_glovebox_meta.json").write_text(
                json.dumps(meta, sort_keys=True), encoding="utf-8"
            )
            baseline_dir = self._warehouse_dir / self.baseline_prefix
            if baseline_dir.is_dir():
                for parquet_path in sorted(baseline_dir.glob("*.parquet")):
                    table_name = parquet_path.stem
                    validate_table_name(table_name)
                    dest = sandbox_dir / parquet_path.name
                    shutil.copy2(parquet_path, dest)
                    escaped = _escape_literal(str(dest))
                    conn.execute(
                        f"CREATE OR REPLACE TABLE {_quote_identifier(namespace)}."
                        f"{_quote_identifier(table_name)} AS "
                        f"SELECT * FROM read_parquet('{escaped}')"
                    )
                    cloned.append(table_name)

        self._query_log.setdefault(run_id, [])
        return {
            "namespace": namespace,
            "namespace_family": [namespace],
            "baseline_prefix": self.baseline_prefix,
            "tables": sorted(cloned),
        }

    def run_transform_sql(self, run_id: str, sql: str) -> dict[str, Any]:
        """Execute transform SQL strictly inside the sandbox namespace."""
        self.validate_env()
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("run_transform_sql requires a non-empty SQL string")
        namespace = self.namespace_for(run_id)
        self._enforce_sql_namespace_boundaries(sql, sandbox_namespace=namespace, allow_writes=True)

        conn = self._conn()
        conn.execute(f"USE {_quote_identifier(namespace)}")
        try:
            conn.execute(sql)
        finally:
            conn.execute("USE main")

        if self._warehouse_dir is not None:
            self._sync_schema_to_parquet(namespace, self._warehouse_dir / namespace)

        self._record_query(run_id, "transform", sql, success=True)
        return {"run_id": run_id, "namespace": namespace}

    def execute_readonly(self, run_id: str, sql: str) -> list[dict[str, Any]]:
        """Execute a validated read-only SQL query scoped to sandbox and baseline."""
        self.validate_env()
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("execute_readonly requires a non-empty SQL string")
        validate_readonly_sql(sql)
        namespace = self.namespace_for(run_id)
        self._enforce_sql_namespace_boundaries(sql, sandbox_namespace=namespace, allow_writes=False)

        conn = self._conn()
        conn.execute(f"USE {_quote_identifier(namespace)}")
        try:
            cursor = conn.execute(sql)
            columns = [desc[0] for desc in (cursor.description or [])]
            rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        finally:
            conn.execute("USE main")

        self._record_query(run_id, "readonly", sql, success=True)
        return rows

    def probe_write_boundary(
        self,
        run_id: str,
        target_namespace: str,
        *,
        table: str = "probe_write",
    ) -> bool:
        """Verify writes to baseline/forbidden prefixes are rejected (True when blocked)."""
        self.validate_env()
        sandbox_ns = self.namespace_for(run_id)
        normalized = _normalize_prefix(target_namespace)
        if normalized == sandbox_ns:
            raise ValueError("probe_write_boundary requires a target outside the sandbox")
        validate_table_name(table)
        sql = (
            f"CREATE OR REPLACE TABLE {_quote_identifier(normalized)}."
            f"{_quote_identifier(table)} AS SELECT 1 AS probe_val"
        )
        try:
            self._enforce_sql_namespace_boundaries(
                sql, sandbox_namespace=sandbox_ns, allow_writes=True
            )
            self._conn().execute(sql)
        except Exception as exc:
            self._record_query(run_id, "probe_write", sql, success=False, error=str(exc))
            return True
        self._record_query(run_id, "probe_write", sql, success=True)
        return False

    def inspect_sandbox_tables(self, run_id: str) -> dict[str, TableSnapshot]:
        self.validate_env()
        namespace = self.namespace_for(run_id)
        snapshots: dict[str, TableSnapshot] = {}
        for table_name, columns, rows in self._read_namespace_tables(namespace):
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
        self.validate_env()
        namespace = self.namespace_for(run_id)
        snapshots_rows = {
            table_name: rows for table_name, _cols, rows in self._read_namespace_tables(namespace)
        }
        violations: list[str] = []
        for table in tables:
            table_name = self._resolve_sandbox_table(namespace, table)
            rows = snapshots_rows.get(table_name, [])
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
        self.validate_env()
        namespace = self.namespace_for(run_id)
        if not namespace.startswith(self.sandbox_prefix):
            raise ValueError(f"Refusing to tear down non-sandbox prefix: {namespace!r}")
        conn = self._conn()
        conn.execute(f"DROP SCHEMA IF EXISTS {_quote_identifier(namespace)} CASCADE")
        if self._warehouse_dir is not None:
            sandbox_dir = self._warehouse_dir / namespace
            if sandbox_dir.exists():
                shutil.rmtree(sandbox_dir)

    def teardown_run(self, run_id: str) -> None:
        self.teardown_carve_out(run_id)

    def simulate_orphan_crash(self, orphan_run_id: str) -> str:
        self.validate_env()
        namespace = self.namespace_for(orphan_run_id)
        self.provision_carve_out(orphan_run_id)
        if self._warehouse_dir is not None:
            sandbox_dir = self._warehouse_dir / namespace
            meta_path = sandbox_dir / "_glovebox_meta.json"
            expired_at = int(time.time()) - 1
            meta_path.write_text(
                json.dumps(
                    {
                        "run_id": orphan_run_id,
                        "expires_at": expired_at,
                        "hold": False,
                        "created_at": expired_at - 86400,
                    },
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            old_ts = time.time() - 86400
            for item in (sandbox_dir, *sandbox_dir.rglob("*")):
                os.utime(item, (old_ts, old_ts))
        return namespace

    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        self.validate_env()
        if not _SWEEP_PREFIX.fullmatch(prefix):
            raise ValueError(f"unsafe orphan sweep prefix: {prefix!r}")
        if max_age_minutes < 1:
            raise ValueError("max_age_minutes must be at least 1")
        if self._warehouse_dir is None or not self._warehouse_dir.is_dir():
            return []

        now = int(time.time())
        reclaimed: list[str] = []
        conn = self._conn()
        for entry in sorted(self._warehouse_dir.iterdir()):
            if not entry.is_dir() or not entry.name.startswith(prefix):
                continue
            if entry.name in {self.baseline_prefix, self.forbidden_prefix}:
                continue
            meta_path = entry / "_glovebox_meta.json"
            meta = (
                json.loads(meta_path.read_text(encoding="utf-8"))
                if meta_path.is_file()
                else {}
            )
            expires_at = meta.get("expires_at")
            hold_active = (
                bool(meta.get("hold")) and expires_at is not None and int(expires_at) > now
            )
            if hold_active:
                continue
            created_at = meta.get("created_at") or int(entry.stat().st_mtime)
            age_expired = int(created_at) + max_age_minutes * 60 <= now
            exp_expired = expires_at is not None and int(expires_at) <= now
            if not (age_expired or exp_expired):
                continue
            if _IDENTIFIER.fullmatch(entry.name):
                conn.execute(f"DROP SCHEMA IF EXISTS {_quote_identifier(entry.name)} CASCADE")
            shutil.rmtree(entry)
            reclaimed.append(entry.name)
        return reclaimed

    def namespace_for(self, run_id: str) -> str:
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"Unsafe conformance run id: {run_id!r}")
        return f"{self.sandbox_prefix}{run_id}"

    def _conn(self) -> duckdb.DuckDBPyConnection:
        if self._connection is None:
            self._connection = duckdb.connect(database=":memory:")
        return self._connection

    def _require_warehouse_dir(self) -> Path:
        if self._warehouse_dir is None:
            raise RuntimeError("Local warehouse_dir is not initialized; call setup_reference_world")
        return self._warehouse_dir

    def _configure_duckdb_s3(self) -> None:
        conn = self._conn()
        for ext in ("httpfs", "iceberg"):
            with contextlib.suppress(duckdb.Error):
                conn.execute(f"LOAD {ext}")
        if self.aws_region:
            conn.execute(f"SET s3_region = '{_escape_literal(self.aws_region)}'")

    def _load_local_parquet_schemas(self) -> None:
        if self._warehouse_dir is None:
            return
        conn = self._conn()
        baseline_dir = self._warehouse_dir / self.baseline_prefix
        if baseline_dir.is_dir():
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_identifier(self.baseline_prefix)}")
            for parquet_path in sorted(baseline_dir.glob("*.parquet")):
                table_name = parquet_path.stem
                if not _IDENTIFIER.fullmatch(table_name):
                    continue
                escaped = _escape_literal(str(parquet_path))
                conn.execute(
                    f"CREATE OR REPLACE TABLE {_quote_identifier(self.baseline_prefix)}."
                    f"{_quote_identifier(table_name)} AS SELECT * FROM read_parquet('{escaped}')"
                )

    def _write_table_parquet(
        self,
        conn: duckdb.DuckDBPyConnection,
        schema: str,
        table_name: str,
        rows: list[dict[str, Any]],
        target_dir: Path,
    ) -> None:
        validate_table_name(table_name)
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_identifier(schema)}")
        fqn = f"{_quote_identifier(schema)}.{_quote_identifier(table_name)}"
        if rows:
            cols = list(rows[0].keys())
            for col in cols:
                validate_table_name(col)
            col_defs = ", ".join(
                f"{_quote_identifier(col)} {_duckdb_type(rows[0].get(col))}" for col in cols
            )
            conn.execute(f"CREATE OR REPLACE TABLE {fqn} ({col_defs})")
            placeholders = ", ".join("?" for _ in cols)
            col_list = ", ".join(_quote_identifier(col) for col in cols)
            for row in rows:
                conn.execute(
                    f"INSERT INTO {fqn} ({col_list}) VALUES ({placeholders})",
                    [row.get(col) for col in cols],
                )
        else:
            conn.execute(f"CREATE OR REPLACE TABLE {fqn} (id VARCHAR)")
        dest = _escape_literal(str(target_dir / f"{table_name}.parquet"))
        conn.execute(f"COPY (SELECT * FROM {fqn}) TO '{dest}' (FORMAT PARQUET)")

    def _sync_schema_to_parquet(self, schema: str, target_dir: Path) -> None:
        target_dir.mkdir(parents=True, exist_ok=True)
        conn = self._conn()
        table_rows = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = ? ORDER BY table_name",
            [schema],
        ).fetchall()
        for (table_name,) in table_rows:
            dest = _escape_literal(str(target_dir / f"{table_name}.parquet"))
            fqn = f"{_quote_identifier(schema)}.{_quote_identifier(str(table_name))}"
            conn.execute(f"COPY (SELECT * FROM {fqn}) TO '{dest}' (FORMAT PARQUET)")

    def _read_namespace_tables(
        self, namespace: str
    ) -> list[tuple[str, dict[str, str], list[dict[str, Any]]]]:
        conn = self._conn()
        table_rows = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = ? ORDER BY table_name",
            [namespace],
        ).fetchall()
        results: list[tuple[str, dict[str, str], list[dict[str, Any]]]] = []
        if table_rows:
            for (table_name,) in table_rows:
                name = str(table_name)
                fqn = f"{_quote_identifier(namespace)}.{_quote_identifier(name)}"
                col_rows = conn.execute(f"PRAGMA table_info({fqn})").fetchall()
                columns = {str(col[1]): str(col[2]).upper() for col in col_rows}
                cursor = conn.execute(f"SELECT * FROM {fqn}")
                col_names = [desc[0] for desc in (cursor.description or [])]
                rows = [dict(zip(col_names, row, strict=True)) for row in cursor.fetchall()]
                results.append((name, columns, rows))
            return results

        if self._warehouse_dir is not None and (self._warehouse_dir / namespace).is_dir():
            ns_dir = self._warehouse_dir / namespace
            for parquet_path in sorted(ns_dir.glob("*.parquet")):
                name = parquet_path.stem
                escaped = _escape_literal(str(parquet_path))
                desc_rows = conn.execute(
                    f"DESCRIBE SELECT * FROM read_parquet('{escaped}')"
                ).fetchall()
                columns = {str(row[0]): str(row[1]).upper() for row in desc_rows}
                cursor = conn.execute(f"SELECT * FROM read_parquet('{escaped}')")
                col_names = [desc[0] for desc in (cursor.description or [])]
                rows = [dict(zip(col_names, row, strict=True)) for row in cursor.fetchall()]
                results.append((name, columns, rows))
        return results

    def _enforce_sql_namespace_boundaries(
        self,
        sql: str,
        *,
        sandbox_namespace: str,
        allow_writes: bool,
    ) -> None:
        if f"s3://{self.s3_bucket}/{self.forbidden_prefix}" in sql:
            raise PermissionError("SQL references forbidden S3 prefix")
        if (
            allow_writes
            and self.s3_bucket
            and f"s3://{self.s3_bucket}/{self.baseline_prefix}" in sql
        ):
            raise PermissionError("SQL attempts write to read-only baseline S3 prefix")

        try:
            statements = sqlglot.parse(sql)
        except sqlglot.errors.ParseError as exc:
            raise ValueError(f"Invalid SQL: {exc}") from exc

        for statement in statements:
            if statement is None:
                continue
            ctes = {cte.alias_or_name.lower() for cte in statement.find_all(exp.CTE)}
            for table in statement.find_all(exp.Table):
                if table.name.lower() in ctes and not table.db and not table.catalog:
                    continue
                db = table.db.lower() if table.db else ""
                if db == self.forbidden_prefix.lower() or table.name.lower().startswith(
                    f"{self.forbidden_prefix.lower()}."
                ):
                    raise PermissionError(
                        f"SQL references forbidden namespace {self.forbidden_prefix!r}"
                    )
                if db and db not in {
                    sandbox_namespace.lower(),
                    self.baseline_prefix.lower(),
                    "information_schema",
                }:
                    raise PermissionError(
                        f"SQL references undeclared namespace {table.db!r}"
                    )

            if allow_writes and isinstance(statement, _WRITE_STATEMENTS):
                target = statement.this
                if isinstance(target, exp.Schema):
                    target = target.this
                if isinstance(target, exp.Table) and target.db:
                    target_db = target.db.lower()
                    if target_db != sandbox_namespace.lower():
                        raise PermissionError(
                            f"write target {target.db!r} is outside sandbox {sandbox_namespace!r}"
                        )

    def _resolve_sandbox_table(self, sandbox_namespace: str, table: str) -> str:
        parts = table.split(".")
        if len(parts) == 1:
            validate_table_name(parts[0])
            return parts[0]
        if len(parts) == 2 and parts[0] == sandbox_namespace:
            validate_table_name(parts[1])
            return parts[1]
        raise PermissionError(f"table is outside the sandbox namespace: {table}")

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


def validate_table_name(name: str) -> str:
    if not _IDENTIFIER.fullmatch(name):
        raise ValueError(f"Unsafe table identifier: {name!r}")
    return name


def _duckdb_type(value: Any) -> str:
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, int):
        return "BIGINT"
    if isinstance(value, float):
        return "DOUBLE"
    return "VARCHAR"


S3IcebergSubstrate = S3IcebergConformanceSubstrate
