"""Databricks Unity Catalog conformance substrate stub."""

from __future__ import annotations

from conformance.substrates.base import CloudSubstrateStub


class DatabricksSubstrate(CloudSubstrateStub):
    """Validates the bootstrap contract for the future Databricks implementation."""

    name = "databricks"
    bootstrap_section = "conformance/bootstrap/README.md#4-databricks-unity-catalog"
    required_env = (
        "GLOVEBOX_CONFORMANCE_DATABRICKS_HOST",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_TOKEN",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_CATALOG",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_BASELINE_SCHEMA",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_FORBIDDEN_SCHEMA",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_SANDBOX_PREFIX",
        "GLOVEBOX_CONFORMANCE_DATABRICKS_HTTP_PATH",
    )
