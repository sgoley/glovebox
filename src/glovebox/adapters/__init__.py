"""Concrete engine adapter implementations and primary-engine factory."""

import os
from pathlib import Path

from glovebox.adapters.base import AdapterNotBoundError, CloudCarveOutAdapter
from glovebox.adapters.bigquery import BigQueryEngineAdapter, BigQueryExecutor
from glovebox.adapters.databricks import DatabricksEngineAdapter, DatabricksExecutor
from glovebox.adapters.duckdb import DuckDBEngineAdapter
from glovebox.adapters.snowflake import SnowflakeEngineAdapter, SnowflakeExecutor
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
    if bind_host_executor:
        opts = profile.engine_options
        if profile.engine == "bigquery":
            executor = BigQueryExecutor(
                project=opts.get("project"),
                location=opts.get("location"),
            )
            return BigQueryEngineAdapter(profile, run_id=run_id, executor=executor)
        if profile.engine == "snowflake":
            authenticator = "oauth" if profile.auth == "spcs-oauth" else opts.get("authenticator")
            warehouse = opts.get("warehouse") or (
                profile.spcs.warehouse if profile.spcs else None
            )
            sf_kwargs: dict[str, object] = {
                "account": opts.get("account"),
                "warehouse": warehouse,
                "role": opts.get("role"),
                "database": opts.get("database"),
                "authenticator": authenticator,
            }
            for opt_key, kw_name in (
                ("user", "user"),
                ("host", "host"),
                ("token_path", "token_path"),
                ("tokenPath", "token_path"),
                ("private_key_path", "private_key_path"),
                ("privateKeyPath", "private_key_path"),
            ):
                if opts.get(opt_key) is not None:
                    sf_kwargs[kw_name] = opts[opt_key]
            executor = SnowflakeExecutor(**sf_kwargs)  # type: ignore[arg-type]
            return SnowflakeEngineAdapter(profile, run_id=run_id, executor=executor)
        if profile.engine == "databricks":
            executor = DatabricksExecutor(
                host=opts.get("host"),
                http_path=opts.get("http_path") or opts.get("httpPath"),
                catalog=opts.get("catalog") or "glovebox",
            )
            return DatabricksEngineAdapter(profile, run_id=run_id, executor=executor)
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
    "DatabricksExecutor",
    "DuckDBEngineAdapter",
    "SnowflakeEngineAdapter",
    "SnowflakeExecutor",
    "get_engine_adapter",
    "is_sandbox_container",
]
