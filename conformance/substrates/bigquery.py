"""Google BigQuery conformance substrate stub."""

from __future__ import annotations

from conformance.substrates.base import CloudSubstrateStub


class BigQuerySubstrate(CloudSubstrateStub):
    """Validates the bootstrap contract for the future BigQuery implementation."""

    name = "bigquery"
    bootstrap_section = "conformance/bootstrap/README.md#2-gcp-bigquery"
    required_env = (
        "CLEANROOM_CONFORMANCE_BQ_PROJECT",
        "CLEANROOM_CONFORMANCE_BQ_LOCATION",
        "CLEANROOM_CONFORMANCE_BQ_BASELINE_DATASET",
        "CLEANROOM_CONFORMANCE_BQ_FORBIDDEN_DATASET",
        "CLEANROOM_CONFORMANCE_BQ_SANDBOX_PREFIX",
        "CLEANROOM_CONFORMANCE_BQ_MAX_BYTES_BILLED",
        "GOOGLE_APPLICATION_CREDENTIALS",
    )
