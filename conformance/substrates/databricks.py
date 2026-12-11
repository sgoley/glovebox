"""Databricks Unity Catalog conformance substrate stub."""

from __future__ import annotations

from conformance.substrates.base import CloudSubstrateStub


class DatabricksSubstrate(CloudSubstrateStub):
    """Validates the bootstrap contract for the future Databricks implementation."""

    name = "databricks"
    bootstrap_section = "conformance/bootstrap/README.md#4-databricks-unity-catalog"
    required_env = (
        "CLEANROOM_CONFORMANCE_DATABRICKS_HOST",
        "CLEANROOM_CONFORMANCE_DATABRICKS_TOKEN",
        "CLEANROOM_CONFORMANCE_DATABRICKS_CATALOG",
        "CLEANROOM_CONFORMANCE_DATABRICKS_BASELINE_SCHEMA",
        "CLEANROOM_CONFORMANCE_DATABRICKS_FORBIDDEN_SCHEMA",
        "CLEANROOM_CONFORMANCE_DATABRICKS_SANDBOX_PREFIX",
        "CLEANROOM_CONFORMANCE_DATABRICKS_HTTP_PATH",
    )
