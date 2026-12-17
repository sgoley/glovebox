"""Credential-free Databricks Unity Catalog carve-out planner and host-side executor."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

import sqlglot
from sqlglot import exp

from glovebox.adapters.base import _RUN_ID, CloudCarveOutAdapter, check_namespace_policy
from glovebox.adapters.sql import validate_readonly_sql
from glovebox.manifest import Profile
from glovebox.protocols.engine import EngineState

_SAFE_IDENTIFIER_PART = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SWEEP_PREFIX = re.compile(r"^_[a-z0-9_]+_$|^sandbox_[a-z0-9_]*$")


def validate_databricks_identifier(name: str, *, max_parts: int = 3) -> str:
    """Validate a Unity Catalog identifier or dotted table/schema reference."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Invalid Databricks identifier: {name!r}")
    parts = name.split(".")
    if len(parts) > max_parts or any(not _SAFE_IDENTIFIER_PART.fullmatch(part) for part in parts):
        raise ValueError(f"Unsafe Databricks identifier: {name!r}")
    return name


def _escape_sql_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "''")


def _epoch_seconds(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp())
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return _epoch_seconds(int(text))
        try:
            return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
        except ValueError:
            return None
    if isinstance(value, (int, float)):
        numeric = float(value)
        if numeric > 1_000_000_000_000_000:
            numeric /= 1_000_000
        elif numeric > 1_000_000_000_000:
            numeric /= 1_000
        return int(numeric)
    return None


def _parse_metadata_text(text: Any) -> dict[str, str]:
    if isinstance(text, dict):
        return {str(k): str(v) for k, v in text.items() if v is not None}
    if not isinstance(text, str) or not text.strip():
        return {}
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items() if v is not None}
    metadata: dict[str, str] = {}
    for key, value in re.findall(r"(glovebox_[a-z_]+)=([^\s,;)]+)", stripped):
        metadata[key] = value.strip("'\"")
    # Databricks DESCRIBE SCHEMA EXTENDED formats Properties like ((glovebox_hold,true), ...)
    for key, value in re.findall(
        r"\(\s*(glovebox_[a-z_]+)\s*,\s*([^)]+?)\s*\)", stripped
    ):
        metadata[key] = value.strip("'\" ")
    return metadata


def _row_to_dict(row: Any, description: Sequence[Any] | None) -> dict[str, Any]:
    if isinstance(row, dict):
        return dict(row)
    keys = getattr(row, "keys", None)
    if callable(keys):
        return {key: row[key] for key in keys()}
    if hasattr(row, "_asdict"):
        return dict(row._asdict())
    if description:
        columns = [str(col[0]) for col in description]
        return dict(zip(columns, row, strict=False))
    return {str(index): value for index, value in enumerate(row)}


def _case_insensitive_get(record: dict[str, Any], *names: str) -> Any:
    lowered = {str(k).lower(): v for k, v in record.items()}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _check_declared_read_namespaces(
    sql: str,
    *,
    read_only_namespaces: Iterable[str],
    target_namespace: str | None,
) -> None:
    allowed = {ns.lower() for ns in read_only_namespaces if ns}
    if target_namespace:
        allowed.add(target_namespace.lower())
        if "." in target_namespace:
            allowed.add(target_namespace.rsplit(".", 1)[-1].lower())
    if not allowed:
        return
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
            catalog = table.catalog.lower() if table.catalog else ""
            db = table.db.lower() if table.db else ""
            if catalog == "information_schema" or db == "information_schema":
                continue
            if catalog and db:
                qualified = f"{catalog}.{db}"
                if qualified not in allowed and db not in allowed:
                    raise PermissionError(
                        f"ad-hoc query references undeclared namespace {qualified!r}"
                    )
            elif db:
                db_allowed = db in allowed or any(item.endswith(f".{db}") for item in allowed)
                if not db_allowed:
                    raise PermissionError(
                        f"ad-hoc query references undeclared schema {table.db!r}"
                    )


class DatabricksExecutor:
    """Host-side Databricks Unity Catalog executor using DB-API or lazy databricks.sql."""

    def __init__(
        self,
        connection: Any | None = None,
        *,
        host: str | None = None,
        http_path: str | None = None,
        token: str | None = None,
        catalog: str = "glovebox",
    ) -> None:
        self._connection = connection
        self.host = host
        self.http_path = http_path
        self._token = token
        self.catalog = catalog
        self.last_query_metadata: dict[str, Any] = {}

    def __repr__(self) -> str:
        return (
            f"DatabricksExecutor(host={self.host!r}, http_path={self.http_path!r}, "
            f"catalog={self.catalog!r})"
        )

    def provision_schema(
        self,
        qualified_schema: str,
        *,
        source_tables: Iterable[str | tuple[str, str]] = (),
        ttl_minutes: int,
        run_id: str,
        retain_hours: int | None = None,
        allowed_prefix: str = "_sandbox_",
    ) -> dict[str, Any]:
        """Create a Unity Catalog sandbox schema with TTL properties and optional shallow clones."""
        if not _SWEEP_PREFIX.fullmatch(allowed_prefix):
            raise ValueError(f"unsafe sandbox schema prefix: {allowed_prefix!r}")
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"invalid run identifier: {run_id!r}")
        if retain_hours is None and ttl_minutes < 1:
            raise ValueError("ttl_minutes must be at least 1")
        if retain_hours is not None and retain_hours < 1:
            raise ValueError("retain_hours must be at least 1")

        catalog, schema = self._split_schema(qualified_schema)
        if not schema.startswith(allowed_prefix):
            raise ValueError(
                f"refusing to provision non-sandbox Databricks schema {catalog}.{schema!r}; "
                f"expected prefix {allowed_prefix!r}"
            )

        ttl_seconds = (int(retain_hours) * 3600) if retain_hours else (int(ttl_minutes) * 60)
        expires_at = int(time.time()) + ttl_seconds
        hold_flag = "true" if retain_hours else "false"
        comment = (
            f"glovebox_run_id={run_id} "
            f"glovebox_expires_at={expires_at} "
            f"glovebox_hold={hold_flag}"
        )

        self._execute(
            f"CREATE SCHEMA IF NOT EXISTS {catalog}.{schema} "
            f"COMMENT '{_escape_sql_literal(comment)}'"
        )
        self._execute(
            f"ALTER SCHEMA {catalog}.{schema} SET DBPROPERTIES ("
            f"'glovebox_run_id' = '{_escape_sql_literal(run_id)}', "
            f"'glovebox_expires_at' = '{expires_at}', "
            f"'glovebox_hold' = '{hold_flag}'"
            ")"
        )

        cloned_tables: list[str] = []
        for entry in source_tables:
            if isinstance(entry, tuple):
                target_table, source_table = entry
            else:
                source_table = str(entry)
                target_table = source_table.rsplit(".", 1)[-1]
            validate_databricks_identifier(target_table, max_parts=1)
            validate_databricks_identifier(source_table, max_parts=3)
            target_fqn = f"{catalog}.{schema}.{target_table}"
            self._execute(
                f"CREATE OR REPLACE TABLE {target_fqn} SHALLOW CLONE {source_table}"
            )
            cloned_tables.append(target_fqn)

        return {
            "catalog": catalog,
            "schema": schema,
            "qualified_schema": f"{catalog}.{schema}",
            "run_id": run_id,
            "expires_at": expires_at,
            "hold": bool(retain_hours),
            "cloned_tables": cloned_tables,
        }

    def execute_readonly(
        self,
        sql: str,
        *,
        read_only_namespaces: Iterable[str] = (),
        target_namespace: str | None = None,
        run_id: str,
        timeout_seconds: int | float | None = None,
        max_rows: int | None = None,
        namespace_policies: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Validate and execute a read-only SQL query and capture statement metadata."""
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("execute_readonly requires a non-empty SQL string")
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"invalid run identifier: {run_id!r}")
        validate_readonly_sql(sql)
        check_namespace_policy(sql, namespace_policies)
        ro_list = [str(ns) for ns in read_only_namespaces]
        _check_declared_read_namespaces(
            sql,
            read_only_namespaces=ro_list,
            target_namespace=target_namespace,
        )
        if max_rows is not None and max_rows < 1:
            raise ValueError("max_rows must be at least 1")

        rows, source_obj = self._query_rows(sql, max_rows=max_rows)
        statement_id = (
            getattr(source_obj, "statement_id", None)
            or getattr(source_obj, "query_id", None)
            or getattr(source_obj, "command_id", None)
            or getattr(source_obj, "operation_id", None)
        )
        self.last_query_metadata = {
            "statement_id": statement_id,
            "rows_returned": len(rows),
            "run_id": run_id,
            "timeout_seconds": timeout_seconds,
            "read_only_namespaces": ro_list,
            "target_namespace": target_namespace,
        }
        return rows

    def teardown(
        self,
        qualified_schema: str,
        *,
        allowed_prefix: str = "_sandbox_",
    ) -> str:
        """Drop a Unity Catalog sandbox schema after verifying sandbox prefix."""
        if not _SWEEP_PREFIX.fullmatch(allowed_prefix):
            raise ValueError(f"unsafe sandbox schema prefix: {allowed_prefix!r}")
        catalog, schema = self._split_schema(qualified_schema)
        if not schema.startswith(allowed_prefix):
            raise ValueError(
                f"refusing to tear down non-sandbox Databricks schema {catalog}.{schema!r}; "
                f"expected prefix {allowed_prefix!r}"
            )
        fqn = f"{catalog}.{schema}"
        self._execute(f"DROP SCHEMA IF EXISTS {fqn} CASCADE")
        return fqn

    def sweep_orphans(
        self,
        catalog: str,
        prefix: str,
        max_age_minutes: int,
        *,
        now_epoch: int | None = None,
        dry_run: bool = False,
        respect_holds: bool = True,
    ) -> dict[str, list[str]]:
        """List Unity Catalog schemas matching prefix and drop expired unheld orphans."""
        validate_databricks_identifier(catalog, max_parts=1)
        if not _SWEEP_PREFIX.fullmatch(prefix):
            raise ValueError(f"unsafe orphan sweep prefix: {prefix!r}")
        if max_age_minutes < 1:
            raise ValueError("max_age_minutes must be at least 1")

        now = int(time.time()) if now_epoch is None else int(now_epoch)
        rows, _ = self._query_rows(
            f"SHOW SCHEMAS IN {catalog} LIKE '{_escape_sql_literal(prefix)}*'"
        )
        result: dict[str, list[str]] = {"candidates": [], "deleted": [], "held": []}

        for row in rows:
            schema_name = _case_insensitive_get(
                row, "databaseName", "namespace", "schema_name", "name"
            )
            if not schema_name or not str(schema_name).startswith(prefix):
                continue
            schema_str = str(schema_name)
            validate_databricks_identifier(schema_str, max_parts=1)
            fqn = f"{catalog}.{schema_str}"

            meta, created_at = self._inspect_schema_metadata(row, fqn)
            expires_at = _epoch_seconds(meta.get("glovebox_expires_at"))
            hold_active = (
                respect_holds
                and meta.get("glovebox_hold") == "true"
                and expires_at is not None
                and expires_at > now
            )
            if hold_active:
                result["held"].append(fqn)
                continue

            age_expired = created_at is not None and created_at + max_age_minutes * 60 <= now
            expiration_expired = expires_at is not None and expires_at <= now
            if not (age_expired or expiration_expired):
                continue

            result["candidates"].append(fqn)
            if not dry_run:
                self._execute(f"DROP SCHEMA IF EXISTS {fqn} CASCADE")
                result["deleted"].append(fqn)
        return result

    def hold_ttl(
        self,
        qualified_schema: str,
        retain_hours: int,
        *,
        run_id: str | None = None,
        allowed_prefix: str = "_sandbox_",
    ) -> dict[str, Any]:
        """Extend DBPROPERTIES TTL metadata and enable hold on a sandbox schema."""
        if not _SWEEP_PREFIX.fullmatch(allowed_prefix):
            raise ValueError(f"unsafe sandbox schema prefix: {allowed_prefix!r}")
        if retain_hours < 1:
            raise ValueError("retain_hours must be at least 1")
        if run_id is not None and (not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id)):
            raise ValueError(f"invalid run identifier: {run_id!r}")
        catalog, schema = self._split_schema(qualified_schema)
        if not schema.startswith(allowed_prefix):
            raise ValueError(
                f"refusing to hold non-sandbox Databricks schema {catalog}.{schema!r}; "
                f"expected prefix {allowed_prefix!r}"
            )
        fqn = f"{catalog}.{schema}"
        expires_at = int(time.time()) + int(retain_hours) * 3600

        props = [
            f"'glovebox_expires_at' = '{expires_at}'",
            "'glovebox_hold' = 'true'",
        ]
        if run_id is not None:
            props.append(f"'glovebox_run_id' = '{_escape_sql_literal(run_id)}'")
        self._execute(f"ALTER SCHEMA {fqn} SET DBPROPERTIES ({', '.join(props)})")
        return {
            "catalog": catalog,
            "schema": schema,
            "qualified_schema": fqn,
            "expires_at": expires_at,
            "hold": True,
            "retain_hours": int(retain_hours),
        }

    def _inspect_schema_metadata(
        self, list_row: dict[str, Any], fqn: str
    ) -> tuple[dict[str, str], int | None]:
        meta: dict[str, str] = {}
        for key in ("properties", "dbproperties", "comment"):
            meta.update(_parse_metadata_text(_case_insensitive_get(list_row, key)))
        created_at = _epoch_seconds(
            _case_insensitive_get(list_row, "created_at", "created_time", "created")
        )
        if meta and (created_at is not None or "glovebox_expires_at" in meta):
            return meta, created_at

        describe_rows, _ = self._query_rows(f"DESCRIBE SCHEMA EXTENDED {fqn}")
        for drow in describe_rows:
            info_name = _case_insensitive_get(
                drow, "database_description_item", "info_name", "key", "property"
            )
            info_value = _case_insensitive_get(
                drow, "database_description_value", "info_value", "value"
            )
            if info_name is not None:
                lowered = str(info_name).strip().lower()
                if lowered in {"properties", "dbproperties", "comment"}:
                    meta.update(_parse_metadata_text(info_value))
                elif lowered in {"created time", "created_at", "created"}:
                    created_at = created_at or _epoch_seconds(info_value)
                elif lowered.startswith("glovebox_"):
                    meta[lowered] = str(info_value)
            else:
                for key in ("properties", "dbproperties", "comment"):
                    meta.update(_parse_metadata_text(_case_insensitive_get(drow, key)))
                created_at = created_at or _epoch_seconds(
                    _case_insensitive_get(drow, "created_at", "created_time", "created")
                )
        return meta, created_at

    def _split_schema(self, qualified_schema: str) -> tuple[str, str]:
        validate_databricks_identifier(qualified_schema, max_parts=2)
        if "." in qualified_schema:
            catalog, schema = qualified_schema.split(".", 1)
        else:
            catalog, schema = self.catalog, qualified_schema
        validate_databricks_identifier(catalog, max_parts=1)
        validate_databricks_identifier(schema, max_parts=1)
        return catalog, schema

    def _ensure_connection(self) -> Any:
        if self._connection is not None:
            return self._connection

        from databricks import sql as databricks_sql

        kwargs: dict[str, Any] = {}
        if self.host:
            kwargs["server_hostname"] = self.host
        if self.http_path:
            kwargs["http_path"] = self.http_path
        if self._token:
            kwargs["access_token"] = self._token
        self._connection = databricks_sql.connect(**kwargs)
        return self._connection

    def _execute(self, sql: str) -> Any:
        conn = self._ensure_connection()
        if callable(conn) and not hasattr(conn, "cursor") and not hasattr(conn, "execute"):
            return conn(sql)
        cursor_fn = getattr(conn, "cursor", None)
        if callable(cursor_fn):
            cursor = cursor_fn()
            try:
                return cursor.execute(sql)
            finally:
                if hasattr(cursor, "close"):
                    cursor.close()
        return conn.execute(sql)

    def _query_rows(
        self, sql: str, *, max_rows: int | None = None
    ) -> tuple[list[dict[str, Any]], Any]:
        conn = self._ensure_connection()
        if callable(conn) and not hasattr(conn, "cursor") and not hasattr(conn, "execute"):
            executed = conn(sql)
            return self._extract_rows(executed, None, max_rows=max_rows), executed

        cursor_fn = getattr(conn, "cursor", None)
        if callable(cursor_fn):
            cursor = cursor_fn()
            should_close = True
        else:
            cursor = conn
            should_close = False

        try:
            executed = cursor.execute(sql)
            return self._extract_rows(executed, cursor, max_rows=max_rows), cursor
        finally:
            if should_close and hasattr(cursor, "close"):
                cursor.close()

    @staticmethod
    def _extract_rows(
        executed: Any, cursor: Any, *, max_rows: int | None
    ) -> list[dict[str, Any]]:
        target = (
            executed
            if executed is not None
            and (hasattr(executed, "fetchall") or hasattr(executed, "fetchmany"))
            else cursor
        )
        description = getattr(target, "description", None) or getattr(
            cursor, "description", None
        )
        if target is not None and max_rows is not None and hasattr(target, "fetchmany"):
            raw_rows = target.fetchmany(max_rows)
        elif target is not None and hasattr(target, "fetchall"):
            raw_rows = target.fetchall()
        elif isinstance(executed, Iterable) and not isinstance(executed, (str, bytes, dict)):
            raw_rows = list(executed)
        else:
            raw_rows = []
        if max_rows is not None:
            raw_rows = list(raw_rows)[:max_rows]
        return [_row_to_dict(row, description) for row in raw_rows]


class DatabricksEngineAdapter(CloudCarveOutAdapter):
    """Unity Catalog schema clone/hybrid planner and host-side executor adapter."""

    engine_name = "databricks"
    default_orphan_prefix = "_sandbox_"

    def __init__(
        self,
        profile: Profile,
        *,
        run_id: str | None = None,
        template_vars: dict[str, Any] | None = None,
        executor: DatabricksExecutor | None = None,
    ) -> None:
        super().__init__(profile, run_id=run_id, template_vars=template_vars)
        self.executor = executor
        self.last_query_metadata: dict[str, Any] = {}

    @classmethod
    def from_profile(
        cls,
        profile: Profile,
        *,
        run_id: str | None = None,
        template_vars: dict[str, Any] | None = None,
        executor: DatabricksExecutor | None = None,
    ) -> DatabricksEngineAdapter:
        return cls(profile, run_id=run_id, template_vars=template_vars, executor=executor)

    @property
    def catalog(self) -> str:
        if "." in self.target_namespace:
            return self.target_namespace.split(".", 1)[0]
        return str(self.engine_options.get("catalog") or "glovebox")

    @property
    def qualified_schema(self) -> str:
        if "." in self.target_namespace:
            return self.target_namespace
        return f"{self.catalog}.{self.target_namespace}"

    def plan_provision(self) -> list[str]:
        sources = self._source_namespaces("sourceSchemas", "sourceNamespaces", "sourceSchema")
        source_text = ", ".join(sources) or "configured baseline tables"
        steps = [
            f"CREATE SCHEMA IF NOT EXISTS {self.qualified_schema} "
            "-- ephemeral Unity Catalog carve-out",
            "tag Unity Catalog schema with "
            f"glovebox_ttl_minutes={self.profile.ttl_minutes} for host-scheduled expiration",
            f"create Delta/Iceberg tables in {self.qualified_schema} using SHALLOW CLONE "
            f"from {source_text}",
            "enforce read-only access to upstream catalogs/schemas declared in readOnlyNamespaces: "
            f"{self._read_only_namespaces_text()}",
        ]
        limit_parts = self._limit_parts()
        if limit_parts:
            steps.append(
                "enforce Databricks statement timeout and run caps " + " ".join(limit_parts)
            )
        else:
            steps.append("enforce host-broker Databricks statement timeout before executing SQL")
        return steps

    def plan_teardown(self) -> list[str]:
        return [f"DROP SCHEMA IF EXISTS {self.qualified_schema} CASCADE"]

    def plan_orphan_sweep(self, prefix: str, max_age_minutes: int) -> list[str]:
        self._validate_sweep_arguments(prefix, max_age_minutes)
        return [
            "list Unity Catalog schemas whose schema_name starts with "
            f"{prefix} across allowed catalogs",
            "DROP SCHEMA IF EXISTS <catalog>.<schema> CASCADE for each schema older than "
            f"{max_age_minutes} minutes",
        ]

    def provision(self) -> EngineState:
        if self.executor is None:
            self._raise_unbound("provision the carve-out")
        source_tables = self.engine_options.get("sourceTables") or self.engine_options.get(
            "source_tables"
        ) or ()
        record = self.executor.provision_schema(
            self.qualified_schema,
            source_tables=source_tables,
            ttl_minutes=int(self.profile.ttl_minutes or 0),
            run_id=self.run_id,
            retain_hours=self.retain_hours,
            allowed_prefix=self.orphan_prefix,
        )
        return EngineState(
            engine=self.engine_name,
            mode=self.profile.mode,
            ready=True,
            location=self.qualified_schema,
            metadata={
                "bound": True,
                "runId": self.run_id,
                "namespaceFamily": list(self.namespace_family),
                "provisioned": record,
            },
        )

    def execute_readonly(self, sql: str) -> list[dict[str, Any]]:
        self.validate_readonly_sql(sql)
        check_namespace_policy(sql, self.namespace_policies)
        if self.executor is None:
            self._raise_unbound("execute read-only SQL")
        self.last_query_metadata = {}
        limits = self.profile.limits
        rows = self.executor.execute_readonly(
            sql,
            read_only_namespaces=self.profile.read_only_namespaces,
            target_namespace=self.qualified_schema,
            run_id=self.run_id,
            timeout_seconds=limits.timeout_seconds if limits else None,
            namespace_policies=self.namespace_policies,
        )
        self.last_query_metadata = dict(getattr(self.executor, "last_query_metadata", None) or {})
        return list(rows)

    def teardown(self) -> None:
        if self.executor is None:
            self._raise_unbound("tear down the carve-out")
        self.executor.teardown(self.qualified_schema, allowed_prefix=self.orphan_prefix)

    def hold_ttl(self, retain_hours: int | None = None) -> dict[str, Any]:
        if self.executor is None:
            self._raise_unbound("hold the carve-out for extended review")
        hours = retain_hours or self.retain_hours
        if hours is None or hours < 1:
            raise ValueError("retain_hours must be at least 1")
        return self.executor.hold_ttl(
            self.qualified_schema,
            hours,
            run_id=self.run_id,
            allowed_prefix=self.orphan_prefix,
        )

    def hold(self, retain_hours: int | None = None) -> dict[str, Any]:
        """Alias for hold_ttl matching BigQueryEngineAdapter and `glovebox hold`."""
        return self.hold_ttl(retain_hours)

    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        self._validate_sweep_arguments(prefix, max_age_minutes)
        if self.executor is None:
            self._raise_unbound("sweep orphaned cloud namespaces")
        result = self.executor.sweep_orphans(self.catalog, prefix, max_age_minutes, dry_run=False)
        return list(result["deleted"])

    def status(self) -> EngineState:
        state = super().status()
        if self.executor is None:
            return state
        metadata = dict(state.metadata)
        metadata["bound"] = True
        return EngineState(
            engine=state.engine,
            mode=state.mode,
            ready=state.ready,
            location=state.location,
            metadata=metadata,
        )
