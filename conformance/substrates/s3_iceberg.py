"""AWS S3 + Apache Iceberg conformance substrate stub."""

from __future__ import annotations

from conformance.substrates.base import CloudSubstrateStub


class S3IcebergSubstrate(CloudSubstrateStub):
    """Validates the bootstrap contract for the future S3/Iceberg implementation."""

    name = "s3-iceberg"
    bootstrap_section = "conformance/bootstrap/README.md#1-aws-s3--apache-iceberg--duckdb"
    required_env = (
        "GLOVEBOX_CONFORMANCE_AWS_REGION",
        "GLOVEBOX_CONFORMANCE_AWS_ROLE_ARN",
        "GLOVEBOX_CONFORMANCE_S3_BUCKET",
        "GLOVEBOX_CONFORMANCE_S3_BASELINE_PREFIX",
        "GLOVEBOX_CONFORMANCE_S3_FORBIDDEN_PREFIX",
        "GLOVEBOX_CONFORMANCE_S3_SANDBOX_PREFIX",
        "GLOVEBOX_CONFORMANCE_ICEBERG_CATALOG",
        "GLOVEBOX_CONFORMANCE_ICEBERG_WAREHOUSE",
        "GLOVEBOX_CONFORMANCE_GLUE_DATABASE",
    )
