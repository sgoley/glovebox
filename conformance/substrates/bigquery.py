"""Google BigQuery conformance substrate stub."""

from __future__ import annotations

from conformance.substrates.base import CloudSubstrateStub


class BigQuerySubstrate(CloudSubstrateStub):
    """Validates the bootstrap contract for the future BigQuery implementation."""

    name = "bigquery"
    bootstrap_section = "conformance/bootstrap/README.md#2-gcp-bigquery"
    required_env = (
        "GLOVEBOX_CONFORMANCE_BQ_PROJECT",
        "GLOVEBOX_CONFORMANCE_BQ_LOCATION",
        "GLOVEBOX_CONFORMANCE_BQ_BASELINE_DATASET",
        "GLOVEBOX_CONFORMANCE_BQ_FORBIDDEN_DATASET",
        "GLOVEBOX_CONFORMANCE_BQ_SANDBOX_PREFIX",
        "GLOVEBOX_CONFORMANCE_BQ_MAX_BYTES_BILLED",
        "GOOGLE_APPLICATION_CREDENTIALS",
    )
