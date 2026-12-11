"""Credential-free Snowflake carve-out planner."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from cleanroom.adapters.base import CloudCarveOutAdapter

SPCS_TOKEN_PATH = Path("/snowflake/session/token")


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
            f"cleanroom_ttl_minutes={self.profile.ttl_minutes} for host-scheduled expiration",
        ])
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
