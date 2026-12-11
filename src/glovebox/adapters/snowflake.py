"""Credential-free Snowflake carve-out planner."""

from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from glovebox.adapters.base import CloudCarveOutAdapter

SPCS_TOKEN_PATH = Path("/snowflake/session/token")
_SAFE_RELATION = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.$-]*")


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


class SnowflakeEngineAdapter(CloudCarveOutAdapter):
    """Snowflake database clone/hybrid planner with least-privilege guardrails."""

    engine_name = "snowflake"
    default_orphan_prefix = "_sandbox_"
    managed_orphan_prefixes = ("clone_", "_sandbox_")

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
