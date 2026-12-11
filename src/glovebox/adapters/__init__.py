"""Concrete engine adapter implementations and primary-engine factory."""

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
) -> EngineAdapter:
    """Resolve the default adapter for a profile's primary engine."""
    if profile.engine == "duckdb":
        if profile.mode != "hermetic":
            raise ValueError("duckdb profiles must use mode 'hermetic'")
        return DuckDBEngineAdapter.from_profile(profile, state_dir or Path(".glovebox/state"))

    adapter_type = _CLOUD_ADAPTERS.get(profile.engine)
    if adapter_type is None:
        raise KeyError(f"Unsupported primary engine adapter: {profile.engine}")
    return adapter_type(profile, run_id=run_id)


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
]
