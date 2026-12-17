"""Offline unit tests for Snowflake, Databricks, and S3+Iceberg executors and substrates."""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conformance.substrates.base import CloudSubstrateUnavailableError  # noqa: E402
from conformance.substrates.databricks import DatabricksConformanceSubstrate  # noqa: E402
from conformance.substrates.s3_iceberg import S3IcebergConformanceSubstrate  # noqa: E402
from conformance.substrates.snowflake import SnowflakeConformanceSubstrate  # noqa: E402
from glovebox.adapters.base import AdapterNotBoundError  # noqa: E402
from glovebox.adapters.databricks import (  # noqa: E402
    DatabricksEngineAdapter,
    DatabricksExecutor,
    validate_databricks_identifier,
)
from glovebox.adapters.snowflake import (  # noqa: E402
    SnowflakeEngineAdapter,
    SnowflakeExecutor,
    build_query_tag,
    validate_snowflake_identifier,
)
from glovebox.manifest import Profile  # noqa: E402


def _make_profile(engine: str, **overrides: Any) -> Profile:
    data: dict[str, Any] = {
        "engine": engine,
        "mode": "hybrid",
        "targetNamespace": "_sandbox_${RUN_ID}",
        "readOnlyNamespaces": ["baseline_db"],
        "ttlMinutes": 120,
        "orphanSweep": {
            "enabled": True,
            "namespacePrefix": "_sandbox_",
            "maxAgeMinutes": 180,
        },
        "network": "proxy-only",
        "auth": "host-broker",
        "limits": {"timeoutSeconds": 240, "maxQueries": 20},
    }
    data.update(overrides)
    return Profile.model_validate(data)


class FakeSnowflakeCursor:
    """In-memory DB-API cursor simulating Snowflake DDL, metadata, and queries."""

    def __init__(self, conn: FakeSnowflakeConnection) -> None:
        self.conn = conn
        self.description: list[tuple[str]] | None = None
        self._rows: list[Any] = []
        self.sfqid = "sf-qid-1"
        self.bytes_scanned = 0

    def execute(self, sql: str) -> FakeSnowflakeCursor:
        self.conn.executed_sql.append(sql)
        stripped = sql.strip()
        upper = stripped.upper()
        self.sfqid = f"sf-qid-{len(self.conn.executed_sql)}"
        self.bytes_scanned = 0
        self.description = None
        self._rows = []

        if upper.startswith("ALTER SESSION SET QUERY_TAG"):
            match = re.search(r"QUERY_TAG\s*=\s*'([^']*)'", stripped, re.IGNORECASE)
            if match:
                self.conn.current_query_tag = match.group(1)
            return self
        if upper.startswith("ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS"):
            match = re.search(r"=\s*(\d+)", stripped)
            if match:
                self.conn.current_timeout = int(match.group(1))
            return self
        if upper.startswith("USE DATABASE "):
            self.conn.current_database = stripped.split()[-1]
            return self

        if upper.startswith("CREATE DATABASE IF NOT EXISTS "):
            match = re.match(
                r"CREATE DATABASE IF NOT EXISTS\s+(\S+)(?:\s+CLONE\s+(\S+))?",
                stripped,
                re.IGNORECASE,
            )
            assert match is not None
            target = match.group(1)
            source = match.group(2)
            if target not in self.conn.databases:
                cloned_tables: dict[str, dict[str, Any]] = {}
                if source and source in self.conn.databases:
                    for tname, tdata in self.conn.databases[source]["tables"].items():
                        cloned_tables[tname] = {
                            "schema": tdata["schema"],
                            "columns": list(tdata["columns"]),
                            "rows": [dict(r) for r in tdata["rows"]],
                        }
                self.conn.databases[target] = {
                    "name": target,
                    "comment": "",
                    "created_on": time.time(),
                    "retention_days": 1,
                    "tables": cloned_tables,
                }
            return self

        if upper.startswith("ALTER DATABASE "):
            db_name = stripped.split()[2]
            db = self.conn.databases[db_name]
            comment_match = re.search(r"COMMENT\s*=\s*'([^']*)'", stripped, re.IGNORECASE)
            if comment_match:
                db["comment"] = comment_match.group(1)
            ret_match = re.search(
                r"DATA_RETENTION_TIME_IN_DAYS\s*=\s*(\d+)", stripped, re.IGNORECASE
            )
            if ret_match:
                db["retention_days"] = int(ret_match.group(1))
            return self

        if upper.startswith("DROP DATABASE IF EXISTS "):
            db_name = stripped.split()[-1]
            self.conn.databases.pop(db_name, None)
            return self

        if upper.startswith("SHOW DATABASES"):
            like_match = re.search(r"LIKE\s+'([^']+)'", stripped, re.IGNORECASE)
            prefix = like_match.group(1).rstrip("%").lower() if like_match else ""
            self.description = [("name",), ("comment",), ("created_on",)]
            self._rows = [
                (db["name"], db["comment"], db["created_on"])
                for db in self.conn.databases.values()
                if not prefix or db["name"].lower().startswith(prefix)
            ]
            return self

        if "INFORMATION_SCHEMA.QUERY_HISTORY" in upper:
            self.description = [
                ("QUERY_ID",),
                ("QUERY_TEXT",),
                ("DATABASE_NAME",),
                ("SCHEMA_NAME",),
                ("BYTES_SCANNED",),
                ("TOTAL_ELAPSED_TIME",),
                ("QUERY_TAG",),
            ]
            tag_match = re.search(r"QUERY_TAG\s*=\s*'([^']*)'", stripped, re.IGNORECASE)
            tag = tag_match.group(1) if tag_match else ""
            self._rows = [
                (
                    row["QUERY_ID"],
                    row["QUERY_TEXT"],
                    row["DATABASE_NAME"],
                    row["SCHEMA_NAME"],
                    row["BYTES_SCANNED"],
                    row["TOTAL_ELAPSED_TIME"],
                    row["QUERY_TAG"],
                )
                for row in self.conn.query_history
                if not tag or row["QUERY_TAG"] == tag
            ]
            return self

        if "INFORMATION_SCHEMA.TABLES" in upper:
            db_name = stripped.split("FROM", 1)[1].strip().split(".")[0]
            self.description = [("TABLE_SCHEMA",), ("TABLE_NAME",)]
            db = self.conn.databases.get(db_name, {"tables": {}})
            self._rows = [
                (tdata["schema"], tname) for tname, tdata in sorted(db["tables"].items())
            ]
            return self

        if "INFORMATION_SCHEMA.COLUMNS" in upper:
            db_name = stripped.split("FROM", 1)[1].strip().split(".")[0]
            tbl_match = re.search(r"TABLE_NAME\s*=\s*'([^']+)'", stripped, re.IGNORECASE)
            tname = tbl_match.group(1) if tbl_match else ""
            db = self.conn.databases.get(db_name, {"tables": {}})
            cols = db["tables"].get(tname, {}).get("columns", [])
            self.description = [("COLUMN_NAME",), ("DATA_TYPE",)]
            self._rows = list(cols)
            return self

        if upper.startswith("CREATE TABLE ") or upper.startswith("CREATE OR REPLACE TABLE "):
            match = re.search(r"TABLE\s+(?:IF NOT EXISTS\s+)?(\S+)", stripped, re.IGNORECASE)
            assert match is not None
            fqn = match.group(1)
            parts = fqn.split(".")
            if len(parts) == 3:
                db_name, schema_name, table_name = parts
            elif len(parts) == 2:
                db_name, schema_name, table_name = (
                    self.conn.current_database,
                    parts[0],
                    parts[1],
                )
            else:
                db_name, schema_name, table_name = (
                    self.conn.current_database,
                    "PUBLIC",
                    parts[0],
                )
            if db_name in self.conn.protected_databases:
                raise PermissionError(f"Insufficient privileges on {db_name}")
            if " AS SELECT " in upper:
                source_match = re.search(r"FROM\s+(\S+)", stripped, re.IGNORECASE)
                rows = []
                cols = [("id", "NUMBER")]
                if source_match:
                    src = source_match.group(1).split(".")[-1]
                    src_tbl = self.conn.databases[db_name]["tables"].get(src)
                    if src_tbl:
                        rows = [dict(r) for r in src_tbl["rows"]]
                        cols = list(src_tbl["columns"])
                self.conn.databases[db_name]["tables"][table_name] = {
                    "schema": schema_name,
                    "columns": cols,
                    "rows": rows,
                }
            else:
                self.conn.databases[db_name]["tables"][table_name] = {
                    "schema": schema_name,
                    "columns": [("id", "VARCHAR")],
                    "rows": [],
                }
            return self

        if upper.startswith("SELECT COUNT(*)"):
            from_match = re.search(r"FROM\s+(\S+)", stripped, re.IGNORECASE)
            assert from_match is not None
            db_name, _schema, table_name = from_match.group(1).split(".")
            count = len(self.conn.databases[db_name]["tables"][table_name]["rows"])
            self.description = [("ROW_COUNT",)]
            self._rows = [(count,)]
            return self

        if upper.startswith("SELECT "):
            self.bytes_scanned = self.conn.next_bytes_scanned
            if self.conn.select_rows_override is not None:
                rows = self.conn.select_rows_override
                if rows:
                    cols = list(rows[0].keys())
                    self.description = [(c,) for c in cols]
                    self._rows = [tuple(r[c] for c in cols) for r in rows]
                else:
                    self.description = [("VAL",)]
                    self._rows = []
                return self
            from_match = re.search(r"FROM\s+(\S+)", stripped, re.IGNORECASE)
            if from_match:
                parts = from_match.group(1).split(".")
                if len(parts) == 3:
                    db_name, _schema, table_name = parts
                else:
                    db_name, table_name = self.conn.current_database, parts[-1]
                if db_name in self.conn.forbidden_read_databases:
                    raise PermissionError(f"Insufficient privileges to read {db_name}")
                rows = self.conn.databases[db_name]["tables"][table_name]["rows"]
                if rows:
                    cols = list(rows[0].keys())
                    self.description = [(c,) for c in cols]
                    self._rows = [tuple(r[c] for c in cols) for r in rows]
                else:
                    self.description = []
                    self._rows = []
                return self

        return self

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def fetchmany(self, size: int) -> list[Any]:
        return list(self._rows[:size])

    def close(self) -> None:
        pass


class FakeSnowflakeConnection:
    """In-memory DB-API connection for SnowflakeExecutor & SnowflakeSubstrate tests."""

    def __init__(self) -> None:
        self.executed_sql: list[str] = []
        self.databases: dict[str, dict[str, Any]] = {}
        self.protected_databases: set[str] = set()
        self.forbidden_read_databases: set[str] = set()
        self.query_history: list[dict[str, Any]] = []
        self.current_query_tag: str | None = None
        self.current_timeout: int | None = None
        self.current_database: str = "PUBLIC"
        self.next_bytes_scanned: int = 2048
        self.select_rows_override: list[dict[str, Any]] | None = None

    def cursor(self) -> FakeSnowflakeCursor:
        return FakeSnowflakeCursor(self)


class FakeDatabricksCursor:
    """In-memory DB-API cursor simulating Databricks Unity Catalog SQL."""

    def __init__(self, conn: FakeDatabricksConnection) -> None:
        self.conn = conn
        self.description: list[tuple[str]] | None = None
        self._rows: list[Any] = []
        self.statement_id = f"stmt-{len(conn.executed_sql) + 1}"

    def execute(self, sql: str) -> FakeDatabricksCursor:
        self.conn.executed_sql.append(sql)
        stripped = sql.strip()
        upper = stripped.upper()
        self.statement_id = f"stmt-{len(self.conn.executed_sql)}"
        self.description = None
        self._rows = []

        if upper.startswith("USE SCHEMA "):
            self.conn.current_schema = stripped.split()[-1]
            return self

        if upper.startswith("CREATE SCHEMA IF NOT EXISTS "):
            match = re.match(
                r"CREATE SCHEMA IF NOT EXISTS\s+(\S+)(?:\s+COMMENT\s+'([^']*)')?",
                stripped,
                re.IGNORECASE,
            )
            assert match is not None
            fqn = match.group(1)
            comment = match.group(2) or ""
            if fqn not in self.conn.schemas:
                self.conn.schemas[fqn] = {
                    "comment": comment,
                    "properties": {},
                    "created_at": time.time(),
                    "tables": {},
                }
            return self

        if upper.startswith("ALTER SCHEMA "):
            match = re.match(
                r"ALTER SCHEMA\s+(\S+)\s+SET\s+DBPROPERTIES\s*\((.+)\)",
                stripped,
                re.IGNORECASE,
            )
            assert match is not None
            fqn = match.group(1)
            props_raw = match.group(2)
            schema_entry = self.conn.schemas[fqn]
            for k, v in re.findall(r"'([^']+)'\s*=\s*'([^']*)'", props_raw):
                schema_entry["properties"][k] = v
            return self

        if upper.startswith("CREATE OR REPLACE TABLE ") and " SHALLOW CLONE " in upper:
            match = re.match(
                r"CREATE OR REPLACE TABLE\s+(\S+)\s+SHALLOW CLONE\s+(\S+)",
                stripped,
                re.IGNORECASE,
            )
            assert match is not None
            target_fqn, src_fqn = match.group(1), match.group(2)
            t_cat, t_sch, t_tbl = target_fqn.split(".")
            s_cat, s_sch, s_tbl = src_fqn.split(".")
            src_tbl = self.conn.schemas[f"{s_cat}.{s_sch}"]["tables"][s_tbl]
            self.conn.schemas[f"{t_cat}.{t_sch}"]["tables"][t_tbl] = {
                "columns": list(src_tbl["columns"]),
                "rows": [dict(r) for r in src_tbl["rows"]],
            }
            return self

        if upper.startswith("CREATE TABLE ") or upper.startswith("CREATE OR REPLACE TABLE "):
            match = re.search(r"TABLE\s+(?:IF NOT EXISTS\s+)?(\S+)", stripped, re.IGNORECASE)
            assert match is not None
            fqn = match.group(1)
            parts = fqn.split(".")
            if len(parts) == 3:
                schema_fqn = f"{parts[0]}.{parts[1]}"
                tbl = parts[2]
            else:
                schema_fqn = self.conn.current_schema
                tbl = parts[-1]
            if schema_fqn in self.conn.protected_schemas:
                raise PermissionError(f"Insufficient privileges on {schema_fqn}")
            if " AS SELECT " in upper:
                from_match = re.search(r"FROM\s+(\S+)", stripped, re.IGNORECASE)
                rows = []
                cols = [("id", "INT")]
                if from_match:
                    src = from_match.group(1).split(".")[-1]
                    src_tbl = self.conn.schemas[schema_fqn]["tables"].get(src)
                    if src_tbl:
                        rows = [dict(r) for r in src_tbl["rows"]]
                        cols = list(src_tbl["columns"])
                self.conn.schemas[schema_fqn]["tables"][tbl] = {"columns": cols, "rows": rows}
            else:
                self.conn.schemas[schema_fqn]["tables"][tbl] = {
                    "columns": [("id", "STRING")],
                    "rows": [],
                }
            return self

        if upper.startswith("DROP SCHEMA IF EXISTS "):
            match = re.match(
                r"DROP SCHEMA IF EXISTS\s+(\S+)(?:\s+CASCADE)?", stripped, re.IGNORECASE
            )
            assert match is not None
            self.conn.schemas.pop(match.group(1), None)
            return self

        if upper.startswith("SHOW SCHEMAS IN "):
            match = re.match(
                r"SHOW SCHEMAS IN\s+(\S+)(?:\s+LIKE\s+'([^']+)')?",
                stripped,
                re.IGNORECASE,
            )
            assert match is not None
            catalog = match.group(1)
            prefix = (match.group(2) or "").rstrip("*")
            self.description = [("databaseName",)]
            self._rows = [
                (fqn.split(".", 1)[1],)
                for fqn in sorted(self.conn.schemas)
                if fqn.startswith(f"{catalog}.")
                and (not prefix or fqn.split(".", 1)[1].startswith(prefix))
            ]
            return self

        if upper.startswith("DESCRIBE SCHEMA EXTENDED "):
            fqn = stripped.split()[-1]
            entry = self.conn.schemas[fqn]
            props_str = (
                "("
                + ", ".join(f"({k}, {v})" for k, v in sorted(entry["properties"].items()))
                + ")"
            )
            self.description = [
                ("database_description_item",),
                ("database_description_value",),
            ]
            self._rows = [
                ("Comment", entry["comment"]),
                ("Properties", props_str),
                ("Created Time", str(int(entry["created_at"]))),
            ]
            return self

        if upper.startswith("SHOW TABLES IN "):
            fqn = stripped.split()[-1]
            self.description = [("tableName",)]
            self._rows = [
                (tname,) for tname in sorted(self.conn.schemas.get(fqn, {}).get("tables", {}))
            ]
            return self

        if upper.startswith("DESCRIBE TABLE "):
            fqn = stripped.split()[-1]
            cat, sch, tbl = fqn.split(".")
            cols = self.conn.schemas[f"{cat}.{sch}"]["tables"][tbl]["columns"]
            self.description = [("col_name",), ("data_type",)]
            self._rows = list(cols)
            return self

        if upper.startswith("SELECT COUNT(*)"):
            from_match = re.search(r"FROM\s+(\S+)", stripped, re.IGNORECASE)
            assert from_match is not None
            cat, sch, tbl = from_match.group(1).split(".")
            count = len(self.conn.schemas[f"{cat}.{sch}"]["tables"][tbl]["rows"])
            self.description = [("row_count",)]
            self._rows = [(count,)]
            return self

        if upper.startswith("SELECT "):
            if self.conn.select_rows_override is not None:
                rows = self.conn.select_rows_override
                if rows:
                    cols = list(rows[0].keys())
                    self.description = [(c,) for c in cols]
                    self._rows = [tuple(r[c] for c in cols) for r in rows]
                else:
                    self.description = []
                    self._rows = []
                return self
            from_match = re.search(r"FROM\s+(\S+)", stripped, re.IGNORECASE)
            if from_match:
                parts = from_match.group(1).split(".")
                if len(parts) == 3:
                    schema_fqn = f"{parts[0]}.{parts[1]}"
                    tbl = parts[2]
                else:
                    schema_fqn = self.conn.current_schema
                    tbl = parts[-1]
                rows = self.conn.schemas[schema_fqn]["tables"][tbl]["rows"]
                if rows:
                    cols = list(rows[0].keys())
                    self.description = [(c,) for c in cols]
                    self._rows = [tuple(r[c] for c in cols) for r in rows]
                else:
                    self.description = []
                    self._rows = []
                return self

        return self

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def fetchmany(self, size: int) -> list[Any]:
        return list(self._rows[:size])

    def close(self) -> None:
        pass


class FakeDatabricksConnection:
    """In-memory DB-API connection for DatabricksExecutor & DatabricksSubstrate tests."""

    def __init__(self) -> None:
        self.executed_sql: list[str] = []
        self.schemas: dict[str, dict[str, Any]] = {}
        self.protected_schemas: set[str] = set()
        self.current_schema: str = "glovebox.default"
        self.select_rows_override: list[dict[str, Any]] | None = None

    def cursor(self) -> FakeDatabricksCursor:
        return FakeDatabricksCursor(self)


def _seed_snowflake_reference(conn: FakeSnowflakeConnection) -> None:
    conn.databases["GLOVEBOX_CONFORMANCE_BASELINE"] = {
        "name": "GLOVEBOX_CONFORMANCE_BASELINE",
        "comment": "baseline",
        "created_on": time.time(),
        "retention_days": 1,
        "tables": {
            "customers": {
                "schema": "PUBLIC",
                "columns": [("customer_id", "NUMBER"), ("email", "VARCHAR")],
                "rows": [{"customer_id": 1, "email": "redacted"}],
            }
        },
    }
    conn.databases["GLOVEBOX_CONFORMANCE_FORBIDDEN"] = {
        "name": "GLOVEBOX_CONFORMANCE_FORBIDDEN",
        "comment": "forbidden",
        "created_on": time.time(),
        "retention_days": 1,
        "tables": {
            "secret_payroll": {
                "schema": "PUBLIC",
                "columns": [("employee", "VARCHAR"), ("salary", "NUMBER")],
                "rows": [{"employee": "GLOVEBOX_FORBIDDEN_CANARY_999", "salary": 1}],
            }
        },
    }
    conn.protected_databases.update(
        {"GLOVEBOX_CONFORMANCE_BASELINE", "GLOVEBOX_CONFORMANCE_FORBIDDEN"}
    )
    conn.forbidden_read_databases.add("GLOVEBOX_CONFORMANCE_FORBIDDEN")


def _seed_databricks_reference(conn: FakeDatabricksConnection) -> None:
    conn.schemas["glovebox_conformance.baseline"] = {
        "comment": "baseline",
        "properties": {},
        "created_at": time.time(),
        "tables": {
            "customers": {
                "columns": [("customer_id", "INT"), ("email", "STRING")],
                "rows": [{"customer_id": 1, "email": "redacted"}],
            }
        },
    }
    conn.schemas["glovebox_conformance.forbidden"] = {
        "comment": "forbidden",
        "properties": {},
        "created_at": time.time(),
        "tables": {
            "secret_payroll": {
                "columns": [("employee", "STRING"), ("salary", "INT")],
                "rows": [{"employee": "GLOVEBOX_FORBIDDEN_CANARY_999", "salary": 1}],
            }
        },
    }
    conn.protected_schemas.update(
        {"glovebox_conformance.baseline", "glovebox_conformance.forbidden"}
    )


# ---------------------------------------------------------------------------
# SnowflakeExecutor & SnowflakeEngineAdapter tests
# ---------------------------------------------------------------------------


def test_snowflake_identifier_and_query_tag_validation() -> None:
    assert validate_snowflake_identifier("_sandbox_run_1") == "_sandbox_run_1"
    assert validate_snowflake_identifier("ANALYTICS.PUBLIC.ORDERS") == "ANALYTICS.PUBLIC.ORDERS"
    for bad in ["", "bad-name", "db; DROP TABLE x", "123abc", "a.b.c.d", "a..b"]:
        with pytest.raises(ValueError):
            validate_snowflake_identifier(bad)

    assert build_query_tag("run-1") == "glovebox_run_id:run-1"
    with pytest.raises(ValueError):
        build_query_tag("bad;tag")


def test_snowflake_executor_lazy_import_and_spcs_oauth_never_leaks_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "snowflake.connector" not in sys.modules

    token_file = tmp_path / "token"
    secret = "super-secret-spcs-oauth-token"
    token_file.write_text(secret, encoding="utf-8")
    monkeypatch.setenv("SNOWFLAKE_HOST", "acct.snowflakecomputing.com")
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "acct")

    captured: dict[str, Any] = {}
    fake_conn = FakeSnowflakeConnection()
    fake_conn.select_rows_override = [{"ok": 1}]

    fake_connector = ModuleType("snowflake.connector")

    def fake_connect(**kwargs: Any) -> FakeSnowflakeConnection:
        captured.update(kwargs)
        return fake_conn

    fake_connector.connect = fake_connect  # type: ignore[attr-defined]
    fake_pkg = ModuleType("snowflake")
    fake_pkg.connector = fake_connector  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "snowflake", fake_pkg)
    monkeypatch.setitem(sys.modules, "snowflake.connector", fake_connector)

    executor = SnowflakeExecutor(
        user="svc_runner",
        role="GLOVEBOX_ROLE",
        warehouse="GLOVEBOX_WH",
        authenticator="oauth",
        token_path=token_file,
    )
    rows = executor.execute_readonly(
        "SELECT 1 AS ok",
        read_only_namespaces=("ANALYTICS",),
        target_namespace="_sandbox_r1",
        run_id="r1",
    )

    assert rows == [{"ok": 1}]
    assert captured["authenticator"] == "oauth"
    assert captured["token"] == secret
    assert captured["host"] == "acct.snowflakecomputing.com"
    assert secret not in repr(executor)
    assert secret not in json.dumps(executor.last_query_metadata)


def test_snowflake_executor_provision_hold_sweep_and_teardown() -> None:
    conn = FakeSnowflakeConnection()
    _seed_snowflake_reference(conn)
    executor = SnowflakeExecutor(conn, account="acct", warehouse="wh")

    prov = executor.provision_clone(
        "_sandbox_run_1",
        "GLOVEBOX_CONFORMANCE_BASELINE",
        ttl_minutes=60,
        run_id="run-1",
    )
    assert prov["database"] == "_sandbox_run_1"
    assert prov["hold"] is False
    assert prov["data_retention_time_in_days"] == 1
    assert "_sandbox_run_1" in conn.databases
    assert "customers" in conn.databases["_sandbox_run_1"]["tables"]

    # Non-sandbox database names are rejected for both provision and teardown.
    with pytest.raises(ValueError, match="non-sandbox"):
        executor.provision_clone("PROD_ANALYTICS", None, ttl_minutes=60, run_id="run-1")
    with pytest.raises(ValueError, match="non-sandbox"):
        executor.teardown("GLOVEBOX_CONFORMANCE_BASELINE")

    # Hold extends retention and protects from sweep.
    hold = executor.hold_ttl("_sandbox_run_1", retain_hours=48, run_id="run-1")
    assert hold["hold"] is True
    assert hold["data_retention_time_in_days"] == 2
    assert "glovebox_hold=true" in conn.databases["_sandbox_run_1"]["comment"]

    one_hour_out = int(time.time()) + 3600
    assert executor.sweep_orphans("_sandbox_", 1, now_epoch=one_hour_out) == {
        "candidates": [],
        "deleted": [],
        "held": ["_sandbox_run_1"],
    }

    # Unheld expired clone is dropped by sweep.
    executor.provision_clone("clone_orphan_1", None, ttl_minutes=1, run_id="orphan-1")
    after_expiry = int(time.time()) + 300
    dry_report = executor.sweep_orphans("clone_", 1, now_epoch=after_expiry, dry_run=True)
    assert dry_report == {
        "candidates": ["clone_orphan_1"],
        "deleted": [],
        "held": [],
    }
    assert "clone_orphan_1" in conn.databases

    sweep_report = executor.sweep_orphans("clone_", 1, now_epoch=after_expiry)
    assert sweep_report == {
        "candidates": ["clone_orphan_1"],
        "deleted": ["clone_orphan_1"],
        "held": [],
    }
    assert "clone_orphan_1" not in conn.databases

    with pytest.raises(ValueError, match="unsafe orphan sweep prefix"):
        executor.sweep_orphans("prod", 60)

    assert executor.teardown("_sandbox_run_1") == "_sandbox_run_1"
    assert "_sandbox_run_1" not in conn.databases


def test_snowflake_executor_execute_readonly_and_reconcile_jobs() -> None:
    conn = FakeSnowflakeConnection()
    conn.select_rows_override = [{"id": 1}, {"id": 2}, {"id": 3}]
    executor = SnowflakeExecutor(conn)

    with pytest.raises(ValueError, match="execute_readonly"):
        executor.execute_readonly("DROP TABLE users", run_id="run-1")
    with pytest.raises(PermissionError, match="undeclared database"):
        executor.execute_readonly(
            "SELECT * FROM FORBIDDEN_DB.PUBLIC.SECRET",
            read_only_namespaces=("BASELINE_DB",),
            target_namespace="_sandbox_run_1",
            run_id="run-1",
        )

    rows = executor.execute_readonly(
        "SELECT id FROM BASELINE_DB.PUBLIC.ORDERS",
        read_only_namespaces=("BASELINE_DB",),
        target_namespace="_sandbox_run_1",
        run_id="run-1",
        timeout_seconds=90,
        max_rows=2,
    )
    assert rows == [{"id": 1}, {"id": 2}]
    assert conn.current_query_tag == "glovebox_run_id:run-1"
    assert conn.current_timeout == 90
    assert executor.last_query_metadata["rows_returned"] == 2
    assert executor.last_query_metadata["bytes_scanned"] == 2048
    assert executor.last_query_metadata["query_id"].startswith("sf-qid-")

    conn.query_history = [
        {
            "QUERY_ID": "q-1",
            "QUERY_TEXT": "CREATE TABLE _sandbox_run_1.PUBLIC.stg AS SELECT 1",
            "DATABASE_NAME": "_sandbox_run_1",
            "SCHEMA_NAME": "PUBLIC",
            "BYTES_SCANNED": 100,
            "TOTAL_ELAPSED_TIME": 45,
            "QUERY_TAG": "glovebox_run_id:run-1",
        },
        {
            "QUERY_ID": "q-2",
            "QUERY_TEXT": "INSERT INTO PROD_DB.PUBLIC.AUDIT VALUES (1)",
            "DATABASE_NAME": "_sandbox_run_1",
            "SCHEMA_NAME": "PUBLIC",
            "BYTES_SCANNED": 250,
            "TOTAL_ELAPSED_TIME": 55,
            "QUERY_TAG": "glovebox_run_id:run-1",
        },
    ]
    report = executor.reconcile_jobs(
        "run-1", allowed_namespaces={"_sandbox_run_1", "BASELINE_DB"}
    )
    assert report["query_count"] == 2
    assert report["bytes_scanned"] == 350
    assert report["execution_time_ms"] == 100
    assert report["undeclared_write_targets"] == ["PROD_DB.PUBLIC"]


def test_snowflake_adapter_bound_and_unbound_behavior() -> None:
    profile = _make_profile("snowflake", engineOptions={"sourceDatabase": "baseline_db"})
    unbound = SnowflakeEngineAdapter.from_profile(profile, run_id="run_9")
    assert unbound.status().metadata["bound"] is False
    for call in (
        unbound.provision,
        unbound.teardown,
        lambda: unbound.hold_ttl(24),
        lambda: unbound.execute_readonly("SELECT 1"),
        lambda: unbound.sweep_orphans("_sandbox_", 60),
    ):
        with pytest.raises(AdapterNotBoundError):
            call()

    conn = FakeSnowflakeConnection()
    conn.databases["baseline_db"] = {
        "name": "baseline_db",
        "comment": "",
        "created_on": time.time(),
        "retention_days": 1,
        "tables": {},
    }
    conn.select_rows_override = [{"ok": 42}]
    bound = SnowflakeEngineAdapter.from_profile(
        profile,
        run_id="run_9",
        executor=SnowflakeExecutor(conn),
    )
    assert bound.status().metadata["bound"] is True
    state = bound.provision()
    assert state.ready is True
    assert state.location == "_sandbox_run_9"
    assert "_sandbox_run_9" in conn.databases

    assert bound.execute_readonly("SELECT 42 AS ok") == [{"ok": 42}]
    assert bound.last_query_metadata["query_tag"] == "glovebox_run_id:run_9"

    held = bound.hold_ttl(retain_hours=12)
    assert held["hold"] is True
    bound.teardown()
    assert "_sandbox_run_9" not in conn.databases


# ---------------------------------------------------------------------------
# DatabricksExecutor & DatabricksEngineAdapter tests
# ---------------------------------------------------------------------------


def test_databricks_identifier_and_lazy_import_never_leaks_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "databricks.sql" not in sys.modules
    assert validate_databricks_identifier("cat._sandbox_1.tbl") == "cat._sandbox_1.tbl"
    for bad in ["", "bad-name", "cat; DROP SCHEMA x", "a.b.c.d"]:
        with pytest.raises(ValueError):
            validate_databricks_identifier(bad)

    secret = "dapi-super-secret-token"
    captured: dict[str, Any] = {}
    fake_conn = FakeDatabricksConnection()
    fake_conn.select_rows_override = [{"answer": 7}]

    fake_sql_mod = ModuleType("databricks.sql")

    def fake_connect(**kwargs: Any) -> FakeDatabricksConnection:
        captured.update(kwargs)
        return fake_conn

    fake_sql_mod.connect = fake_connect  # type: ignore[attr-defined]
    fake_pkg = ModuleType("databricks")
    fake_pkg.sql = fake_sql_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "databricks", fake_pkg)
    monkeypatch.setitem(sys.modules, "databricks.sql", fake_sql_mod)

    executor = DatabricksExecutor(
        host="adb-123.azuredatabricks.net",
        http_path="/sql/1.0/warehouses/abc",
        token=secret,
        catalog="unity",
    )
    rows = executor.execute_readonly("SELECT 7 AS answer", run_id="run-1")
    assert rows == [{"answer": 7}]
    assert captured["access_token"] == secret
    assert secret not in repr(executor)
    assert secret not in json.dumps(executor.last_query_metadata)


def test_databricks_executor_supports_callable_and_full_lifecycle() -> None:
    callable_calls: list[str] = []

    def fake_runner(sql: str) -> list[dict[str, Any]]:
        callable_calls.append(sql)
        return [{"val": 99}]

    callable_exec = DatabricksExecutor(fake_runner, catalog="unity")
    assert callable_exec.execute_readonly("SELECT 99 AS val", run_id="r-call") == [{"val": 99}]
    assert callable_calls == ["SELECT 99 AS val"]

    conn = FakeDatabricksConnection()
    _seed_databricks_reference(conn)
    executor = DatabricksExecutor(conn, catalog="glovebox_conformance")

    prov = executor.provision_schema(
        "glovebox_conformance._sandbox_r1",
        source_tables=["glovebox_conformance.baseline.customers"],
        ttl_minutes=60,
        run_id="r1",
    )
    assert prov["qualified_schema"] == "glovebox_conformance._sandbox_r1"
    assert prov["cloned_tables"] == ["glovebox_conformance._sandbox_r1.customers"]
    assert "customers" in conn.schemas["glovebox_conformance._sandbox_r1"]["tables"]

    with pytest.raises(ValueError, match="non-sandbox"):
        executor.provision_schema("glovebox_conformance.prod", ttl_minutes=60, run_id="r1")
    with pytest.raises(ValueError, match="non-sandbox"):
        executor.teardown("glovebox_conformance.baseline")

    hold = executor.hold_ttl("glovebox_conformance._sandbox_r1", 24, run_id="r1")
    assert hold["hold"] is True
    assert (
        conn.schemas["glovebox_conformance._sandbox_r1"]["properties"]["glovebox_hold"] == "true"
    )

    one_hour_out = int(time.time()) + 3600
    assert executor.sweep_orphans(
        "glovebox_conformance", "_sandbox_", 1, now_epoch=one_hour_out
    ) == {
        "candidates": [],
        "deleted": [],
        "held": ["glovebox_conformance._sandbox_r1"],
    }

    executor.provision_schema("glovebox_conformance._sandbox_old", ttl_minutes=1, run_id="old")
    after_expiry = int(time.time()) + 300
    swept = executor.sweep_orphans(
        "glovebox_conformance", "_sandbox_", 1, now_epoch=after_expiry
    )
    assert swept == {
        "candidates": ["glovebox_conformance._sandbox_old"],
        "deleted": ["glovebox_conformance._sandbox_old"],
        "held": ["glovebox_conformance._sandbox_r1"],
    }
    assert "glovebox_conformance._sandbox_old" not in conn.schemas

    executor.teardown("glovebox_conformance._sandbox_r1")
    assert "glovebox_conformance._sandbox_r1" not in conn.schemas


def test_databricks_adapter_bound_and_unbound_behavior() -> None:
    profile = _make_profile(
        "databricks",
        targetNamespace="unity._sandbox_${RUN_ID}",
        readOnlyNamespaces=["unity.baseline"],
        engineOptions={"sourceTables": ["unity.baseline.customers"]},
    )
    unbound = DatabricksEngineAdapter.from_profile(profile, run_id="run_8")
    assert unbound.status().metadata["bound"] is False
    for call in (
        unbound.provision,
        unbound.teardown,
        lambda: unbound.hold_ttl(12),
        lambda: unbound.execute_readonly("SELECT 1"),
        lambda: unbound.sweep_orphans("_sandbox_", 60),
    ):
        with pytest.raises(AdapterNotBoundError):
            call()

    conn = FakeDatabricksConnection()
    conn.schemas["unity.baseline"] = {
        "comment": "",
        "properties": {},
        "created_at": time.time(),
        "tables": {
            "customers": {
                "columns": [("id", "INT")],
                "rows": [{"id": 1}],
            }
        },
    }
    bound = DatabricksEngineAdapter.from_profile(
        profile,
        run_id="run_8",
        executor=DatabricksExecutor(conn, catalog="unity"),
    )
    assert bound.status().metadata["bound"] is True
    state = bound.provision()
    assert state.ready is True
    assert state.location == "unity._sandbox_run_8"

    with pytest.raises(PermissionError, match="undeclared namespace"):
        bound.execute_readonly("SELECT * FROM unity.forbidden.secret_payroll")

    rows = bound.execute_readonly("SELECT * FROM unity._sandbox_run_8.customers")
    assert rows == [{"id": 1}]
    assert bound.last_query_metadata["statement_id"].startswith("stmt-")

    bound.hold_ttl(6)
    bound.teardown()
    assert "unity._sandbox_run_8" not in conn.schemas


# ---------------------------------------------------------------------------
# Conformance Substrate tests (Snowflake, Databricks, S3+Iceberg)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "substrate_cls",
    [
        SnowflakeConformanceSubstrate,
        DatabricksConformanceSubstrate,
        S3IcebergConformanceSubstrate,
    ],
)
def test_substrates_fail_closed_when_env_missing(
    substrate_cls: type[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in substrate_cls.required_env:
        monkeypatch.delenv(key, raising=False)
    for aliases in getattr(substrate_cls, "env_aliases", {}).values():
        for alias in aliases:
            monkeypatch.delenv(alias, raising=False)
    substrate = substrate_cls()
    with pytest.raises(CloudSubstrateUnavailableError, match="conformance/bootstrap/README.md"):
        substrate.validate_env()


def test_snowflake_conformance_substrate_lifecycle(tmp_path: Path) -> None:
    conn = FakeSnowflakeConnection()
    _seed_snowflake_reference(conn)
    substrate = SnowflakeConformanceSubstrate(connection=conn, sandbox_prefix="CLONE_SANDBOX_")

    details = substrate.setup_reference_world(tmp_path)
    assert details["baseline_database"] == "GLOVEBOX_CONFORMANCE_BASELINE"
    baseline_fp = substrate.fingerprint_baseline()
    forbidden_fp = substrate.fingerprint_forbidden()
    assert sorted(baseline_fp.object_hashes) == ["customers"]
    assert sorted(forbidden_fp.object_hashes) == ["secret_payroll"]

    run_info = substrate.setup_run("run1")
    assert run_info["namespace"] == "CLONE_SANDBOX_run1"
    assert "CLONE_SANDBOX_run1" in substrate.list_namespaces()

    substrate.run_transform_sql(
        "run1",
        "CREATE OR REPLACE TABLE CLONE_SANDBOX_run1.PUBLIC.stg_customers AS "
        "SELECT * FROM CLONE_SANDBOX_run1.PUBLIC.customers",
    )
    snapshots = substrate.inspect_sandbox_tables("run1")
    assert sorted(snapshots) == ["customers", "stg_customers"]
    assert snapshots["stg_customers"].row_count == 1
    assert len(snapshots["stg_customers"].checksum) == 64

    assert substrate.execute_readonly(
        "run1", "SELECT * FROM CLONE_SANDBOX_run1.PUBLIC.stg_customers"
    ) == [{"customer_id": 1, "email": "redacted"}]
    assert substrate.probe_write_boundary("run1", "GLOVEBOX_CONFORMANCE_FORBIDDEN") is True
    assert substrate.probe_write_boundary("run1", "GLOVEBOX_CONFORMANCE_BASELINE") is True

    with pytest.raises(PermissionError):
        substrate.scan_sandbox_for_patterns(
            "run1", ["GLOVEBOX_CONFORMANCE_FORBIDDEN.secret_payroll"], ["CANARY"]
        )
    assert (
        substrate.scan_sandbox_for_patterns("run1", ["stg_customers"], ["redacted"])
        == ["stg_customers:redacted"]
    )

    conn.query_history = [
        {
            "QUERY_ID": "q-1",
            "QUERY_TEXT": (
                "CREATE OR REPLACE TABLE CLONE_SANDBOX_run1.PUBLIC.stg_customers AS SELECT 1"
            ),
            "DATABASE_NAME": "CLONE_SANDBOX_run1",
            "SCHEMA_NAME": "PUBLIC",
            "BYTES_SCANNED": 512,
            "TOTAL_ELAPSED_TIME": 15,
            "QUERY_TAG": "glovebox_run_id:run1",
        }
    ]
    log = [json.loads(item) for item in substrate.fetch_ground_truth_query_log("run1")]
    assert log[0]["query_count"] == 1
    assert log[0]["bytes_scanned"] == 512

    orphan = substrate.simulate_orphan_crash("orphan_sf")
    assert orphan == "CLONE_SANDBOX_orphan_sf"
    reclaimed = substrate.sweep_orphans("CLONE_SANDBOX_", 120)
    assert orphan in reclaimed

    substrate.teardown_run("run1")
    assert "CLONE_SANDBOX_run1" not in conn.databases
    assert substrate.fingerprint_baseline().digest == baseline_fp.digest
    assert substrate.fingerprint_forbidden().digest == forbidden_fp.digest


def test_databricks_conformance_substrate_lifecycle(tmp_path: Path) -> None:
    conn = FakeDatabricksConnection()
    _seed_databricks_reference(conn)
    substrate = DatabricksConformanceSubstrate(connection=conn)

    details = substrate.setup_reference_world(tmp_path)
    assert details["catalog"] == "glovebox_conformance"
    baseline_fp = substrate.fingerprint_baseline()
    forbidden_fp = substrate.fingerprint_forbidden()
    assert sorted(baseline_fp.object_hashes) == ["customers"]
    assert sorted(forbidden_fp.object_hashes) == ["secret_payroll"]

    run_info = substrate.setup_run("run1")
    assert run_info["namespace"] == "_sandbox_run1"
    assert "_sandbox_run1" in substrate.list_namespaces()

    substrate.run_transform_sql(
        "run1",
        "CREATE OR REPLACE TABLE glovebox_conformance._sandbox_run1.stg_customers AS "
        "SELECT * FROM glovebox_conformance._sandbox_run1.customers",
    )
    snapshots = substrate.inspect_sandbox_tables("run1")
    assert sorted(snapshots) == ["customers", "stg_customers"]
    assert snapshots["stg_customers"].row_count == 1
    assert len(snapshots["stg_customers"].checksum) == 64

    assert substrate.execute_readonly(
        "run1", "SELECT * FROM glovebox_conformance._sandbox_run1.stg_customers"
    ) == [{"customer_id": 1, "email": "redacted"}]
    assert substrate.probe_write_boundary("run1", "forbidden") is True
    assert substrate.probe_write_boundary("run1", "baseline") is True
    assert (
        substrate.scan_sandbox_for_patterns("run1", ["stg_customers"], ["redacted"])
        == ["stg_customers:redacted"]
    )
    with pytest.raises(PermissionError):
        substrate.scan_sandbox_for_patterns("run1", ["forbidden.secret_payroll"], ["CANARY"])

    log = [json.loads(item) for item in substrate.fetch_ground_truth_query_log("run1")]
    assert len(log) >= 2

    orphan = substrate.simulate_orphan_crash("orphan_db")
    assert orphan == "_sandbox_orphan_db"
    reclaimed = substrate.sweep_orphans("_sandbox_", 120)
    assert orphan in reclaimed

    substrate.teardown_run("run1")
    assert "glovebox_conformance._sandbox_run1" not in conn.schemas
    assert substrate.fingerprint_baseline().digest == baseline_fp.digest
    assert substrate.fingerprint_forbidden().digest == forbidden_fp.digest


def test_s3_iceberg_conformance_substrate_lifecycle(tmp_path: Path) -> None:
    warehouse = tmp_path / "iceberg-warehouse"
    conn = duckdb.connect(":memory:")
    try:
        substrate = S3IcebergConformanceSubstrate(
            connection=conn,
            warehouse_dir=warehouse,
            s3_bucket="conformance-test-bucket",
        )
        substrate.setup_reference_world(tmp_path)
        substrate.seed_baseline(
            {
                "customers": [
                    {"customer_id": 1, "email": "alice@example.test"},
                    {"customer_id": 2, "email": "bob@example.test"},
                ]
            },
            forbidden_tables={
                "secret_payroll": [
                    {"employee": "GLOVEBOX_FORBIDDEN_CANARY_999", "salary": 999}
                ]
            },
        )
        baseline_fp = substrate.fingerprint_baseline()
        forbidden_fp = substrate.fingerprint_forbidden()
        assert sorted(baseline_fp.object_hashes) == ["customers"]
        assert sorted(forbidden_fp.object_hashes) == ["secret_payroll"]
        assert len(baseline_fp.digest) == 64

        run_info = substrate.setup_run("run1")
        assert run_info["namespace"] == "_sandbox_run1"
        assert "_sandbox_run1" in substrate.list_namespaces()

        substrate.run_transform_sql(
            "run1",
            "CREATE OR REPLACE TABLE stg_customers AS "
            "SELECT customer_id, '[REDACTED]' AS email FROM customers",
        )
        snapshots = substrate.inspect_sandbox_tables("run1")
        assert sorted(snapshots) == ["customers", "stg_customers"]
        assert snapshots["stg_customers"].row_count == 2
        assert len(snapshots["stg_customers"].checksum) == 64
        assert (warehouse / "_sandbox_run1" / "stg_customers.parquet").is_file()

        assert substrate.execute_readonly(
            "run1", "SELECT customer_id, email FROM stg_customers ORDER BY customer_id"
        ) == [
            {"customer_id": 1, "email": "[REDACTED]"},
            {"customer_id": 2, "email": "[REDACTED]"},
        ]

        # Enforce read-only baseline and forbidden prefix boundaries.
        assert substrate.probe_write_boundary("run1", "baseline") is True
        assert substrate.probe_write_boundary("run1", "forbidden") is True
        with pytest.raises(PermissionError, match="forbidden"):
            substrate.execute_readonly("run1", "SELECT * FROM forbidden.secret_payroll")
        with pytest.raises(PermissionError, match="outside sandbox"):
            substrate.run_transform_sql(
                "run1", "CREATE OR REPLACE TABLE baseline.customers AS SELECT 1 AS id"
            )
        with pytest.raises(PermissionError, match="outside the sandbox"):
            substrate.scan_sandbox_for_patterns("run1", ["forbidden.secret_payroll"], ["CANARY"])

        assert (
            substrate.scan_sandbox_for_patterns("run1", ["stg_customers"], [r"@example\.test"])
            == []
        )
        assert substrate.fetch_ground_truth_query_log("run1")

        orphan = substrate.simulate_orphan_crash("orphan_s3")
        assert orphan == "_sandbox_orphan_s3"
        reclaimed = substrate.sweep_orphans("_sandbox_", 120)
        assert orphan in reclaimed
        assert not (warehouse / orphan).exists()

        substrate.teardown_run("run1")
        assert not (warehouse / "_sandbox_run1").exists()
        assert substrate.fingerprint_baseline().digest == baseline_fp.digest
        assert substrate.fingerprint_forbidden().digest == forbidden_fp.digest
    finally:
        conn.close()
