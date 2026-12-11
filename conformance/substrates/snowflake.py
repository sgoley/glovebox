"""Snowflake conformance substrate stub."""

from __future__ import annotations

from conformance.substrates.base import CloudSubstrateStub


class SnowflakeSubstrate(CloudSubstrateStub):
    """Validates the bootstrap contract for the future Snowflake implementation."""

    name = "snowflake"
    bootstrap_section = "conformance/bootstrap/README.md#3-snowflake"
    required_env = (
        "CLEANROOM_CONFORMANCE_SNOWFLAKE_ACCOUNT",
        "CLEANROOM_CONFORMANCE_SNOWFLAKE_USER",
        "CLEANROOM_CONFORMANCE_SNOWFLAKE_ROLE",
        "CLEANROOM_CONFORMANCE_SNOWFLAKE_WAREHOUSE",
        "CLEANROOM_CONFORMANCE_SNOWFLAKE_BASELINE_DATABASE",
        "CLEANROOM_CONFORMANCE_SNOWFLAKE_FORBIDDEN_DATABASE",
        "CLEANROOM_CONFORMANCE_SNOWFLAKE_SANDBOX_PREFIX",
        "CLEANROOM_CONFORMANCE_SNOWFLAKE_PRIVATE_KEY_PATH",
    )
