"""Credential-free Snowflake carve-out planner."""

from cleanroom.adapters.base import CloudCarveOutAdapter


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

    def plan_provision(self) -> list[str]:
        steps = [
            f"CREATE DATABASE {self.target_namespace} CLONE {self.source_database}",
            "apply least-privilege read-only baseline grants for upstream namespaces declared in "
            f"readOnlyNamespaces: {self._read_only_namespaces_text()}",
            f"use warehouse {self.warehouse} with host-enforced warehouse and query caps",
            "tag database with "
            f"cleanroom_ttl_minutes={self.profile.ttl_minutes} for host-scheduled expiration",
        ]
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
        prefixes = (prefix,)
        if prefix in self.managed_orphan_prefixes:
            prefixes = self.managed_orphan_prefixes
        steps = [
            f"SHOW DATABASES LIKE '{item}%'" for item in prefixes
        ]
        steps.append(
            "DROP DATABASE IF EXISTS <database_name> for each matching clone_* or _sandbox_* "
            f"database older than {max_age_minutes} minutes"
        )
        return steps
