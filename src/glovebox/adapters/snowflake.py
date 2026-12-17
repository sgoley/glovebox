"""Credential-free Snowflake carve-out planner and host-side executor."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp

from glovebox.adapters.base import _RUN_ID, CloudCarveOutAdapter, check_namespace_policy
from glovebox.adapters.sql import validate_readonly_sql
from glovebox.manifest import Profile
from glovebox.protocols.engine import EngineState

SPCS_TOKEN_PATH = Path("/snowflake/session/token")
_SAFE_RELATION = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.$-]*")
_SAFE_IDENTIFIER_PART = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_SWEEP_PREFIX = re.compile(
    r"^(?:_[A-Za-z0-9_]+_|[Cc][Ll][Oo][Nn][Ee]_[A-Za-z0-9_]*|[Ss][Aa][Nn][Dd][Bb][Oo][Xx]_[A-Za-z0-9_]*)$"
)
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


def detect_spcs_environment(
    env: dict[str, str] | None = None, token_path: Path = SPCS_TOKEN_PATH
) -> dict[str, Any]:
    """Report whether the process is inside SPCS without exposing token contents."""
    source = os.environ if env is None else env
    host = source.get("SNOWFLAKE_HOST")
    account = source.get("SNOWFLAKE_ACCOUNT")
    token_present = token_path.is_file()
    return {
        "in_spcs": bool(token_present and host),
        "snowflake_host": host,
        "snowflake_account": account,
        "token_present": token_present,
    }


def validate_snowflake_identifier(name: str, *, max_parts: int = 3) -> str:
    """Validate an unquoted Snowflake identifier or dotted relation name."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Invalid Snowflake identifier: {name!r}")
    parts = name.split(".")
    if len(parts) > max_parts or any(not _SAFE_IDENTIFIER_PART.fullmatch(part) for part in parts):
        raise ValueError(f"Unsafe Snowflake identifier: {name!r}")
    return name


def build_query_tag(run_id: str) -> str:
    """Return a validated Snowflake QUERY_TAG marker for one run."""
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError(f"Invalid run identifier for Snowflake QUERY_TAG: {run_id!r}")
    return f"glovebox_run_id:{run_id}"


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


def _parse_comment_metadata(comment: Any) -> dict[str, str]:
    if not comment or not isinstance(comment, str):
        return {}
    stripped = comment.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items() if v is not None}
    metadata: dict[str, str] = {}
    for key, value in re.findall(r"(glovebox_[a-z_]+)=([^\s,;]+)", stripped):
        metadata[key] = value
    return metadata


def _matches_allowed_prefix(name: str, allowed_prefixes: Sequence[str]) -> bool:
    if not allowed_prefixes:
        raise ValueError("allowed_prefixes must not be empty")
    lowered = name.lower()
    return any(
        prefix and _SAFE_IDENTIFIER_PART.fullmatch(prefix) and lowered.startswith(prefix.lower())
        for prefix in allowed_prefixes
    )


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
            if catalog:
                qualified = f"{catalog}.{db}" if db else catalog
                if catalog not in allowed and qualified not in allowed:
                    raise PermissionError(
                        f"ad-hoc query references undeclared database {table.catalog!r}"
                    )
            elif db:
                db_allowed = db in allowed or any(item.endswith(f".{db}") for item in allowed)
                if not db_allowed:
                    raise PermissionError(
                        f"ad-hoc query references undeclared schema {table.db!r}"
                    )


class SnowflakeExecutor:
    """Host-side Snowflake lifecycle executor using a DB-API connection or lazy connector."""

    def __init__(
        self,
        connection: Any | None = None,
        *,
        account: str | None = None,
        user: str | None = None,
        role: str | None = None,
        warehouse: str | None = None,
        database: str | None = None,
        authenticator: str | None = None,
        token_path: Path | str = SPCS_TOKEN_PATH,
        host: str | None = None,
        private_key_path: Path | str | None = None,
    ) -> None:
        self._connection = connection
        self.account = account
        self.user = user
        self.role = role
        self.warehouse = warehouse
        self.database = database
        self.authenticator = authenticator
        self.token_path = Path(token_path)
        self.host = host
        self.private_key_path = Path(private_key_path) if private_key_path else None
        self.last_query_metadata: dict[str, Any] = {}

    def __repr__(self) -> str:
        return (
            f"SnowflakeExecutor(account={self.account!r}, warehouse={self.warehouse!r}, "
            f"database={self.database!r}, authenticator={self.authenticator!r})"
        )

    def provision_clone(
        self,
        target_database: str,
        source_database: str | None = None,
        *,
        ttl_minutes: int,
        run_id: str,
        retain_hours: int | None = None,
        allowed_prefixes: Sequence[str] = ("_sandbox_", "clone_"),
    ) -> dict[str, Any]:
        """Create or refresh a zero-copy Snowflake clone database with TTL metadata."""
        validate_snowflake_identifier(target_database, max_parts=1)
        if not _matches_allowed_prefix(target_database, allowed_prefixes):
            raise ValueError(
                f"refusing to provision non-sandbox Snowflake database {target_database!r}; "
                f"expected prefix in {tuple(allowed_prefixes)!r}"
            )
        if source_database is not None:
            validate_snowflake_identifier(source_database, max_parts=1)
        if retain_hours is None and ttl_minutes < 1:
            raise ValueError("ttl_minutes must be at least 1")
        if retain_hours is not None and retain_hours < 1:
            raise ValueError("retain_hours must be at least 1")

        safe_tag = build_query_tag(run_id)
        ttl_seconds = (int(retain_hours) * 3600) if retain_hours else (int(ttl_minutes) * 60)
        expires_at = int(time.time()) + ttl_seconds
        retention_days = max(1, min(90, (ttl_seconds + 86399) // 86400))
        hold_flag = "true" if retain_hours else "false"
        comment = (
            f"glovebox_run_id={run_id} "
            f"glovebox_expires_at={expires_at} "
            f"glovebox_hold={hold_flag}"
        )

        self._execute(f"ALTER SESSION SET QUERY_TAG = '{_escape_sql_literal(safe_tag)}'")
        if source_database:
            self._execute(
                f"CREATE DATABASE IF NOT EXISTS {target_database} CLONE {source_database}"
            )
        else:
            self._execute(f"CREATE DATABASE IF NOT EXISTS {target_database}")
        self._execute(
            f"ALTER DATABASE {target_database} "
            f"SET COMMENT = '{_escape_sql_literal(comment)}' "
            f"DATA_RETENTION_TIME_IN_DAYS = {retention_days}"
        )
        return {
            "database": target_database,
            "source_database": source_database,
            "run_id": run_id,
            "expires_at": expires_at,
            "hold": bool(retain_hours),
            "data_retention_time_in_days": retention_days,
            "comment": comment,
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
        """Validate and execute a read-only Snowflake SQL query with session guardrails."""
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("execute_readonly requires a non-empty SQL string")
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

        query_tag = build_query_tag(run_id)
        self._execute(f"ALTER SESSION SET QUERY_TAG = '{_escape_sql_literal(query_tag)}'")
        if timeout_seconds is not None:
            self._execute(
                f"ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = {max(1, int(timeout_seconds))}"
            )

        rows, cursor = self._query_rows(sql, max_rows=max_rows)
        query_id = getattr(cursor, "sfqid", None) or getattr(cursor, "query_id", None)
        bytes_scanned = int(getattr(cursor, "bytes_scanned", None) or 0)
        self.last_query_metadata = {
            "query_id": query_id,
            "rows_returned": len(rows),
            "bytes_scanned": bytes_scanned,
            "query_tag": query_tag,
            "run_id": run_id,
            "timeout_seconds": timeout_seconds,
            "read_only_namespaces": ro_list,
            "target_namespace": target_namespace,
        }
        return rows

    def teardown(
        self,
        target_database: str,
        *,
        allowed_prefixes: Sequence[str] = ("_sandbox_", "clone_"),
    ) -> str:
        """Drop a sandbox clone database after enforcing sandbox prefix guardrails."""
        validate_snowflake_identifier(target_database, max_parts=1)
        if not _matches_allowed_prefix(target_database, allowed_prefixes):
            raise ValueError(
                f"refusing to tear down non-sandbox Snowflake database {target_database!r}; "
                f"expected prefix in {tuple(allowed_prefixes)!r}"
            )
        self._execute(f"DROP DATABASE IF EXISTS {target_database}")
        return target_database

    def sweep_orphans(
        self,
        prefix: str,
        max_age_minutes: int,
        *,
        now_epoch: int | None = None,
        dry_run: bool = False,
        respect_holds: bool = True,
    ) -> dict[str, list[str]]:
        """List matching databases and drop expired unheld sandbox orphans."""
        if not _SWEEP_PREFIX.fullmatch(prefix):
            raise ValueError(f"unsafe orphan sweep prefix: {prefix!r}")
        if max_age_minutes < 1:
            raise ValueError("max_age_minutes must be at least 1")

        now = int(time.time()) if now_epoch is None else int(now_epoch)
        rows, _ = self._query_rows(f"SHOW DATABASES LIKE '{_escape_sql_literal(prefix)}%'")
        result: dict[str, list[str]] = {"candidates": [], "deleted": [], "held": []}

        for row in rows:
            db_name = _case_insensitive_get(row, "name", "database_name")
            if not db_name or not str(db_name).lower().startswith(prefix.lower()):
                continue
            db_name_str = str(db_name)
            comment = _case_insensitive_get(row, "comment")
            meta = _parse_comment_metadata(comment)
            expires_at = _epoch_seconds(meta.get("glovebox_expires_at"))
            created_at = _epoch_seconds(
                _case_insensitive_get(row, "created_on", "created_at", "created")
            )
            hold_active = (
                respect_holds
                and meta.get("glovebox_hold") == "true"
                and expires_at is not None
                and expires_at > now
            )
            if hold_active:
                result["held"].append(db_name_str)
                continue

            age_expired = created_at is not None and created_at + max_age_minutes * 60 <= now
            expiration_expired = expires_at is not None and expires_at <= now
            if not (age_expired or expiration_expired):
                continue

            validate_snowflake_identifier(db_name_str, max_parts=1)
            result["candidates"].append(db_name_str)
            if not dry_run:
                self._execute(f"DROP DATABASE IF EXISTS {db_name_str}")
                result["deleted"].append(db_name_str)
        return result

    def hold_ttl(
        self,
        target_database: str,
        retain_hours: int,
        *,
        run_id: str | None = None,
        allowed_prefixes: Sequence[str] = ("_sandbox_", "clone_"),
    ) -> dict[str, Any]:
        """Extend retention metadata on a sandbox database and mark an active hold."""
        validate_snowflake_identifier(target_database, max_parts=1)
        if not _matches_allowed_prefix(target_database, allowed_prefixes):
            raise ValueError(
                f"refusing to hold non-sandbox Snowflake database {target_database!r}; "
                f"expected prefix in {tuple(allowed_prefixes)!r}"
            )
        if retain_hours < 1:
            raise ValueError("retain_hours must be at least 1")
        if run_id is not None:
            build_query_tag(run_id)
        expires_at = int(time.time()) + int(retain_hours) * 3600
        retention_days = max(1, min(90, (int(retain_hours) + 23) // 24))
        parts = []
        if run_id is not None:
            parts.append(f"glovebox_run_id={run_id}")
        parts.append(f"glovebox_expires_at={expires_at}")
        parts.append("glovebox_hold=true")
        comment = " ".join(parts)
        self._execute(
            f"ALTER DATABASE {target_database} "
            f"SET COMMENT = '{_escape_sql_literal(comment)}' "
            f"DATA_RETENTION_TIME_IN_DAYS = {retention_days}"
        )
        return {
            "database": target_database,
            "expires_at": expires_at,
            "hold": True,
            "retain_hours": int(retain_hours),
            "data_retention_time_in_days": retention_days,
            "comment": comment,
        }

    def reconcile_jobs(
        self,
        run_id: str,
        *,
        allowed_namespaces: Iterable[str] = (),
    ) -> dict[str, Any]:
        """Query Snowflake QUERY_HISTORY by QUERY_TAG and flag undeclared write targets."""
        query_tag = build_query_tag(run_id)
        sql = (
            "SELECT QUERY_ID, QUERY_TEXT, DATABASE_NAME, SCHEMA_NAME, "
            "BYTES_SCANNED, TOTAL_ELAPSED_TIME, QUERY_TAG "
            "FROM TABLE(INFORMATION_SCHEMA.QUERY_HISTORY()) "
            f"WHERE QUERY_TAG = '{_escape_sql_literal(query_tag)}'"
        )
        rows, _ = self._query_rows(sql)
        allowed = {str(ns).lower() for ns in allowed_namespaces if ns}

        query_count = 0
        bytes_scanned = 0
        execution_time_ms = 0
        undeclared_targets: set[str] = set()

        for row in rows:
            raw_query_count = _case_insensitive_get(row, "query_count")
            query_count += 1 if raw_query_count is None else int(raw_query_count)
            bytes_scanned += int(_case_insensitive_get(row, "bytes_scanned") or 0)
            execution_time_ms += int(
                _case_insensitive_get(
                    row, "total_elapsed_time", "execution_time_ms", "execution_time"
                )
                or 0
            )
            query_text = _case_insensitive_get(row, "query_text")
            db_name = _case_insensitive_get(row, "database_name")
            explicit_target = _case_insensitive_get(
                row, "write_target", "target_namespace", "target_database"
            )
            if explicit_target and allowed and str(explicit_target).lower() not in allowed:
                undeclared_targets.add(str(explicit_target))
            if query_text and allowed:
                undeclared_targets.update(
                    _extract_undeclared_write_targets(
                        str(query_text),
                        session_database=str(db_name) if db_name else None,
                        allowed=allowed,
                    )
                )
            elif db_name and allowed and str(db_name).lower() not in allowed:
                undeclared_targets.add(str(db_name))

        sorted_undeclared = sorted(undeclared_targets)
        return {
            "run_id": run_id,
            "query_tag": query_tag,
            "query_count": query_count,
            "bytes_scanned": bytes_scanned,
            "execution_time_ms": execution_time_ms,
            "undeclared_write_targets": sorted_undeclared,
            "undeclared_namespaces": sorted_undeclared,
        }

    def _ensure_connection(self) -> Any:
        if self._connection is not None:
            return self._connection

        import snowflake.connector

        spcs = detect_spcs_environment(token_path=self.token_path)
        kwargs: dict[str, Any] = {}
        account = self.account or spcs.get("snowflake_account")
        if account:
            kwargs["account"] = account
        if self.user:
            kwargs["user"] = self.user
        if self.role:
            kwargs["role"] = self.role
        if self.warehouse:
            kwargs["warehouse"] = self.warehouse
        if self.database:
            kwargs["database"] = self.database
        host = self.host or spcs.get("snowflake_host")
        if host:
            kwargs["host"] = host

        if self.authenticator == "oauth" or spcs["in_spcs"]:
            token = self.token_path.read_text(encoding="utf-8").strip()
            if not token:
                raise ValueError("Snowflake OAuth token file is empty")
            kwargs["authenticator"] = "oauth"
            kwargs["token"] = token
        elif self.authenticator:
            kwargs["authenticator"] = self.authenticator

        if self.private_key_path is not None:
            kwargs["private_key_file"] = str(self.private_key_path)

        self._connection = snowflake.connector.connect(**kwargs)
        return self._connection

    def _open_cursor(self) -> tuple[Any, bool]:
        conn = self._ensure_connection()
        cursor_fn = getattr(conn, "cursor", None)
        if callable(cursor_fn):
            return cursor_fn(), True
        return conn, False

    def _execute(self, sql: str) -> Any:
        cursor, should_close = self._open_cursor()
        try:
            return cursor.execute(sql)
        finally:
            if should_close and hasattr(cursor, "close"):
                cursor.close()

    def _query_rows(
        self, sql: str, *, max_rows: int | None = None
    ) -> tuple[list[dict[str, Any]], Any]:
        cursor, should_close = self._open_cursor()
        try:
            executed = cursor.execute(sql)
            target = (
                executed
                if executed is not None
                and (hasattr(executed, "fetchall") or hasattr(executed, "fetchmany"))
                else cursor
            )
            description = getattr(target, "description", None) or getattr(
                cursor, "description", None
            )
            if max_rows is not None and hasattr(target, "fetchmany"):
                raw_rows = target.fetchmany(max_rows)
            elif hasattr(target, "fetchall"):
                raw_rows = target.fetchall()
            elif isinstance(executed, Iterable) and not isinstance(executed, (str, bytes, dict)):
                raw_rows = list(executed)
            else:
                raw_rows = []
            if max_rows is not None:
                raw_rows = list(raw_rows)[:max_rows]
            return [_row_to_dict(row, description) for row in raw_rows], cursor
        finally:
            if should_close and hasattr(cursor, "close"):
                cursor.close()


def _extract_undeclared_write_targets(
    query_text: str, *, session_database: str | None, allowed: set[str]
) -> set[str]:
    try:
        statements = sqlglot.parse(query_text)
    except sqlglot.errors.ParseError:
        return set()
    undeclared: set[str] = set()
    for statement in statements:
        if statement is None or not isinstance(statement, _WRITE_STATEMENTS):
            continue
        target = statement.this
        if isinstance(target, exp.Schema):
            target = target.this
        if not isinstance(target, exp.Table):
            continue
        catalog = target.catalog
        db = target.db
        if catalog:
            qualified = f"{catalog}.{db}" if db else catalog
            if catalog.lower() not in allowed and qualified.lower() not in allowed:
                undeclared.add(qualified)
        elif session_database and session_database.lower() not in allowed:
            undeclared.add(session_database)
    return undeclared


class SnowflakeEngineAdapter(CloudCarveOutAdapter):
    """Snowflake database clone/hybrid planner and host-side executor adapter."""

    engine_name = "snowflake"
    default_orphan_prefix = "_sandbox_"
    managed_orphan_prefixes = ("clone_", "_sandbox_")

    def __init__(
        self,
        profile: Profile,
        *,
        run_id: str | None = None,
        template_vars: dict[str, Any] | None = None,
        executor: SnowflakeExecutor | None = None,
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
        executor: SnowflakeExecutor | None = None,
    ) -> SnowflakeEngineAdapter:
        return cls(profile, run_id=run_id, template_vars=template_vars, executor=executor)

    @property
    def source_database(self) -> str:
        configured = self.engine_options.get("sourceDatabase") or self.engine_options.get(
            "sourceNamespace"
        )
        if configured:
            return str(configured)
        if self.profile.read_only_namespaces:
            return self.profile.read_only_namespaces[0]
        return "<source_database>"

    @property
    def warehouse(self) -> str:
        return str(self.engine_options.get("warehouse") or "<warehouse>")

    @property
    def defer_manifest_uri(self) -> str | None:
        value = self._profile_option(
            "defer_manifest_uri", "deferManifestUri", "defer_manifest_uri"
        )
        return str(value) if value is not None else None

    @staticmethod
    def time_travel_clause(timestamp_iso: str) -> str:
        """Render a safely validated Snowflake Time Travel clause for pin T."""
        value = str(timestamp_iso).strip()
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"Invalid ISO-8601 time-travel timestamp: {timestamp_iso!r}") from exc
        if "'" in value or not re.fullmatch(r"[0-9A-Za-z:.,+_ -]+", value):
            raise ValueError(f"Unsafe time-travel timestamp: {timestamp_iso!r}")
        return f"AT(TIMESTAMP => '{value}'::TIMESTAMP_TZ)"

    def plan_prod_diff(
        self,
        table_names: list[str],
        *,
        prod_namespace: str,
        time_travel_at: str | None = None,
    ) -> list[str]:
        """Describe harness-owned row-count, schema, and hash comparisons against prod."""
        if not table_names:
            raise ValueError("plan_prod_diff requires at least one table")
        if not prod_namespace or not _SAFE_RELATION.fullmatch(prod_namespace):
            raise ValueError(f"Invalid production namespace: {prod_namespace!r}")
        pin = time_travel_at or self.time_travel_at
        travel = self.time_travel_clause(pin) if pin else ""
        steps = []
        for table in table_names:
            if not table or not _SAFE_RELATION.fullmatch(table):
                raise ValueError(f"Invalid table name for prod diff: {table!r}")
            fully_qualified = len(table.split(".")) >= 3
            sandbox_relation = table if fully_qualified else f"{self.target_namespace}.{table}"
            prod_relation = (
                table
                if fully_qualified or table.startswith(f"{prod_namespace}.")
                else f"{prod_namespace}.{table}"
            )
            pinned_prod = f"{prod_relation} {travel}".rstrip()
            steps.extend(
                [
                    "harness-owned row-count comparison: "
                    f"{sandbox_relation} versus {pinned_prod}",
                    "harness-owned column-schema comparison: "
                    f"{sandbox_relation} versus {pinned_prod}",
                    f"harness-owned hash comparison: {sandbox_relation} versus {pinned_prod}",
                ]
            )
        return steps

    def _spcs_enabled(self) -> bool:
        return self.profile.auth == "spcs-oauth" or self.profile.spcs is not None

    def _allowed_sandbox_prefixes(self) -> tuple[str, ...]:
        prefixes = list(self.managed_orphan_prefixes)
        if self.orphan_prefix and self.orphan_prefix not in prefixes:
            prefixes.append(self.orphan_prefix)
        return tuple(prefixes)

    def plan_provision(self) -> list[str]:
        steps = []
        if self._spcs_enabled():
            topology = self.profile.spcs.topology if self.profile.spcs else "two-service"
            steps.append(
                "authenticate inside Snowpark Container Services using role-scoped OAuth token "
                "from /snowflake/session/token; never copy static credentials into containers"
            )
            steps.append(
                f"run SPCS deployment topology={topology} with Snowflake in-account isolation"
            )
        steps.extend([
            f"CREATE DATABASE {self.target_namespace} CLONE {self.source_database}",
            "apply least-privilege read-only baseline grants for upstream namespaces declared in "
            f"readOnlyNamespaces: {self._read_only_namespaces_text()}",
            f"use warehouse {self.warehouse} with host-enforced warehouse and query caps",
            "tag database with "
            f"glovebox_ttl_minutes={self.profile.ttl_minutes} for host-scheduled expiration",
        ])
        if self.profile.mode == "hybrid" or self.time_travel_at:
            manifest = self.defer_manifest_uri or "pinned production manifest artifact"
            steps.append(
                "plan dbt --defer --favor-state against "
                f"{manifest}; escalate to full refresh when state coverage is missing"
            )
            if self.time_travel_at:
                steps.append(
                    "pin Snowflake upstream reads and prod comparisons with "
                    f"{self.time_travel_clause(self.time_travel_at)}"
                )
        limit_parts = self._limit_parts()
        if limit_parts:
            steps.append(
                "enforce Snowflake statement timeout and run caps " + " ".join(limit_parts)
            )
        else:
            steps.append("enforce Snowflake STATEMENT_TIMEOUT_IN_SECONDS through the host broker")
        return steps

    def plan_teardown(self) -> list[str]:
        return [f"DROP DATABASE IF EXISTS {self.target_namespace}"]

    def plan_orphan_sweep(self, prefix: str, max_age_minutes: int) -> list[str]:
        self._validate_sweep_arguments(prefix, max_age_minutes)
        steps = []
        if self._spcs_enabled():
            steps.append(
                "schedule Snowflake TASK owned by the harness service role for orphan sweeping "
                "inside the in-account SPCS deployment"
            )
        prefixes = (prefix,)
        if prefix in self.managed_orphan_prefixes:
            prefixes = self.managed_orphan_prefixes
        steps.extend([f"SHOW DATABASES LIKE '{item}%'" for item in prefixes])
        steps.append(
            "DROP DATABASE IF EXISTS <database_name> for each matching clone_* or _sandbox_* "
            f"database older than {max_age_minutes} minutes"
        )
        return steps

    def provision(self) -> EngineState:
        if self.executor is None:
            self._raise_unbound("provision the carve-out")
        source = None if self.source_database == "<source_database>" else self.source_database
        record = self.executor.provision_clone(
            self.target_namespace,
            source,
            ttl_minutes=int(self.profile.ttl_minutes or 0),
            run_id=self.run_id,
            retain_hours=self.retain_hours,
            allowed_prefixes=self._allowed_sandbox_prefixes(),
        )
        return EngineState(
            engine=self.engine_name,
            mode=self.profile.mode,
            ready=True,
            location=self.target_namespace,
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
            target_namespace=self.target_namespace,
            run_id=self.run_id,
            timeout_seconds=limits.timeout_seconds if limits else None,
            namespace_policies=self.namespace_policies,
        )
        self.last_query_metadata = dict(getattr(self.executor, "last_query_metadata", None) or {})
        return list(rows)

    def teardown(self) -> None:
        if self.executor is None:
            self._raise_unbound("tear down the carve-out")
        self.executor.teardown(
            self.target_namespace,
            allowed_prefixes=self._allowed_sandbox_prefixes(),
        )

    def hold_ttl(self, retain_hours: int | None = None) -> dict[str, Any]:
        if self.executor is None:
            self._raise_unbound("hold the carve-out for extended review")
        hours = retain_hours or self.retain_hours
        if hours is None or hours < 1:
            raise ValueError("retain_hours must be at least 1")
        return self.executor.hold_ttl(
            self.target_namespace,
            hours,
            run_id=self.run_id,
            allowed_prefixes=self._allowed_sandbox_prefixes(),
        )

    def hold(self, retain_hours: int | None = None) -> dict[str, Any]:
        """Alias for hold_ttl matching BigQueryEngineAdapter and `glovebox hold`."""
        return self.hold_ttl(retain_hours)

    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        self._validate_sweep_arguments(prefix, max_age_minutes)
        if self.executor is None:
            self._raise_unbound("sweep orphaned cloud namespaces")
        result = self.executor.sweep_orphans(prefix, max_age_minutes, dry_run=False)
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
