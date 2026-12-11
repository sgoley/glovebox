"""Concrete engine adapter implementations and primary-engine factory."""

import os
from pathlib import Path

from glovebox.adapters.base import AdapterNotBoundError, CloudCarveOutAdapter
from glovebox.adapters.bigquery import BigQueryEngineAdapter, BigQueryExecutor
from glovebox.adapters.databricks import DatabricksEngineAdapter
from glovebox.adapters.duckdb import DuckDBEngineAdapter
from glovebox.adapters.snowflake import SnowflakeEngineAdapter
from glovebox.manifest import Profile
from glovebox.protocols.engine import EngineAdapter

PRIMARY_ENGINE_ADAPTERS = ("duckdb", "bigquery", "snowflake", "databricks")

_CLOUD_ADAPTERS = {
    "bigquery": BigQueryEngineAdapter,
    "snowflake": SnowflakeEngineAdapter,
    "databricks": DatabricksEngineAdapter,
}


def get_engine_adapter(
    profile: Profile,
    state_dir: Path | None = None,
    run_id: str | None = None,
    *,
    bind_host_executor: bool = False,
) -> EngineAdapter:
    """Resolve the default adapter for a profile's primary engine."""
    if bind_host_executor and is_sandbox_container():
        raise PermissionError(
            "Refusing --host-executor / bind_host_executor inside a Glovebox sandbox "
            "container; host credentials must stay outside the sandbox."
        )
    if profile.engine == "duckdb":
        if profile.mode != "hermetic":
            raise ValueError("duckdb profiles must use mode 'hermetic'")
        return DuckDBEngineAdapter.from_profile(profile, state_dir or Path(".glovebox/state"))

    adapter_type = _CLOUD_ADAPTERS.get(profile.engine)
    if adapter_type is None:
        raise KeyError(f"Unsupported primary engine adapter: {profile.engine}")
    if profile.engine == "bigquery" and bind_host_executor:
        executor = BigQueryExecutor(
            project=profile.engine_options.get("project"),
            location=profile.engine_options.get("location"),
        )
        return BigQueryEngineAdapter(profile, run_id=run_id, executor=executor)
    return adapter_type(profile, run_id=run_id)


def is_sandbox_container() -> bool:
    """Return whether this process is running inside an official sandbox container."""
    marker = os.environ.get("GLOVEBOX_IN_SANDBOX", "").strip().lower()
    return marker in {"1", "true", "yes"} or Path("/etc/glovebox/duckdb_init.sql").exists()


__all__ = [
    "PRIMARY_ENGINE_ADAPTERS",
    "AdapterNotBoundError",
    "BigQueryEngineAdapter",
    "BigQueryExecutor",
    "CloudCarveOutAdapter",
    "DatabricksEngineAdapter",
    "DuckDBEngineAdapter",
    "SnowflakeEngineAdapter",
    "get_engine_adapter",
    "is_sandbox_container",
]
