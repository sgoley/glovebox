"""Credential-free Databricks Unity Catalog carve-out planner."""

from cleanroom.adapters.base import CloudCarveOutAdapter


class DatabricksEngineAdapter(CloudCarveOutAdapter):
    """Unity Catalog schema clone/hybrid planner with shallow-clone guardrails."""

    engine_name = "databricks"
    default_orphan_prefix = "_sandbox_"

    @property
    def qualified_schema(self) -> str:
        if "." in self.target_namespace:
            return self.target_namespace
        catalog = str(self.engine_options.get("catalog") or "cleanroom")
        return f"{catalog}.{self.target_namespace}"

    def plan_provision(self) -> list[str]:
        sources = self._source_namespaces("sourceSchemas", "sourceNamespaces", "sourceSchema")
        source_text = ", ".join(sources) or "configured baseline tables"
        steps = [
            f"CREATE SCHEMA IF NOT EXISTS {self.qualified_schema} "
            "-- ephemeral Unity Catalog carve-out",
            "tag Unity Catalog schema with "
            f"cleanroom_ttl_minutes={self.profile.ttl_minutes} for host-scheduled expiration",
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
