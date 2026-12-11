"""Snowflake conformance substrate stub."""

from __future__ import annotations

from conformance.substrates.base import CloudSubstrateStub


class SnowflakeSubstrate(CloudSubstrateStub):
    """Validates the bootstrap contract for the future Snowflake implementation."""

    name = "snowflake"
    bootstrap_section = "conformance/bootstrap/README.md#3-snowflake"
    required_env = (
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_ACCOUNT",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_USER",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_ROLE",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_WAREHOUSE",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_BASELINE_DATABASE",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_FORBIDDEN_DATABASE",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_SANDBOX_PREFIX",
        "GLOVEBOX_CONFORMANCE_SNOWFLAKE_PRIVATE_KEY_PATH",
    )
