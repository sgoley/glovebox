"""Credential-free BigQuery carve-out planner."""

from cleanroom.adapters.base import CloudCarveOutAdapter


class BigQueryEngineAdapter(CloudCarveOutAdapter):
    """BigQuery dataset clone/hybrid planner with cost and TTL guardrails."""

    engine_name = "bigquery"
    default_orphan_prefix = "_sandbox_"

    @property
    def project(self) -> str:
        return str(self.engine_options.get("project") or "<project>")

    @property
    def location(self) -> str:
        return str(self.engine_options.get("location") or "<location>")

    @property
    def qualified_dataset(self) -> str:
        return f"{self.project}.{self.target_namespace}"

    def plan_provision(self) -> list[str]:
        ttl_ms = int(self.profile.ttl_minutes or 0) * 60 * 1000
        sources = self._source_namespaces("sourceDatasets", "sourceNamespaces", "sourceDataset")
        source_text = ", ".join(sources) or "configured baseline datasets"
        steps = [
            f"create ephemeral BigQuery dataset {self.qualified_dataset} "
            f"in location {self.location} "
            f"with default_table_expiration_ms={ttl_ms}",
            f"zero-copy clone or snapshot tables from {source_text} "
            f"into {self.target_namespace}",
            "enforce read-only access to upstream datasets declared in readOnlyNamespaces: "
            f"{self._read_only_namespaces_text()}",
        ]
        limit_parts = self._limit_parts()
        if limit_parts:
            steps.append("enforce BigQuery query and run cost caps " + " ".join(limit_parts))
        else:
            steps.append("enforce host-broker BigQuery cost caps before executing any query")
        return steps

    def plan_teardown(self) -> list[str]:
        return [
            f"delete BigQuery dataset {self.qualified_dataset} with deleteContents=true",
            f"verify no tables or snapshots remain under {self.target_namespace}",
        ]

    def plan_orphan_sweep(self, prefix: str, max_age_minutes: int) -> list[str]:
        self._validate_sweep_arguments(prefix, max_age_minutes)
        return [
            f"list BigQuery datasets in project {self.project} with dataset_id prefix {prefix}",
            "delete matching datasets older than "
            f"{max_age_minutes} minutes with deleteContents=true",
        ]
