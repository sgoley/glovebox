"""Conformance substrate registry."""

from __future__ import annotations

from conformance.substrates.base import ConformanceSubstrate
from conformance.substrates.bigquery import BigQuerySubstrate
from conformance.substrates.databricks import DatabricksSubstrate
from conformance.substrates.duckdb_local import DuckDBLocalSubstrate
from conformance.substrates.s3_iceberg import S3IcebergSubstrate
from conformance.substrates.snowflake import SnowflakeSubstrate

SUBSTRATE_REGISTRY = {
    "duckdb-local": DuckDBLocalSubstrate,
    "s3-iceberg": S3IcebergSubstrate,
    "bigquery": BigQuerySubstrate,
    "snowflake": SnowflakeSubstrate,
    "databricks": DatabricksSubstrate,
}


def get_substrate(name: str, **kwargs) -> ConformanceSubstrate:
    try:
        substrate_type = SUBSTRATE_REGISTRY[name]
    except KeyError as exc:
        choices = ", ".join(sorted(SUBSTRATE_REGISTRY))
        raise ValueError(
            f"Unknown conformance substrate {name!r}; choose one of: {choices}"
        ) from exc
    return substrate_type(**kwargs)
