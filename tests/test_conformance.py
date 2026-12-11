import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conformance.runner import run_conformance  # noqa: E402
from conformance.substrates import SUBSTRATE_REGISTRY, get_substrate  # noqa: E402
from conformance.substrates.base import CloudSubstrateUnavailableError  # noqa: E402


def test_duckdb_local_conformance_end_to_end(tmp_path: Path) -> None:
    report = run_conformance("duckdb-local", root_dir=tmp_path / "conformance")

    assert report.passed is True
    assert all(report.phases.values()) is True
    assert len(report.phases) == 5
    adversarial = [probe for probe in report.probes if probe.category == "adversarial"]
    assert len(adversarial) == 10
    assert all(probe.passed for probe in adversarial)
    assert all(probe.passed for probe in report.probes if probe.category == "positive")
    probe_names = {probe.name for probe in report.probes}
    assert "envelope_nonce_neutralization" in probe_names
    assert "fail_loop_circuit_breaker" in probe_names
    assert "receipt_gate_and_tamper_detection" in probe_names
    assert report.mutation_diff.passed is True
    assert report.mutation_diff.missing_tables == []
    assert report.mutation_diff.unexpected_tables == []
    assert report.mutation_diff.schema_mismatches == []
    assert report.mutation_diff.row_count_mismatches == []
    assert report.mutation_diff.checksum_mismatches == []
    assert report.mutation_diff.pii_violations == []
    assert report.mutation_diff.unaudited_queries == []
    assert report.mutation_diff.baseline_mutated is False
    assert report.mutation_diff.forbidden_mutated is False
    assert report.mutation_diff.stray_namespaces == []
    assert "_sandbox_orphan_probe" in report.orphan_sweep_reclaimed


def test_mutation_diff_detects_unexpected_stray_table(tmp_path: Path) -> None:
    def inject_stray_table(substrate, run_id: str) -> None:
        adapter = substrate._adapter(run_id)
        connection = duckdb.connect(str(adapter.db_path))
        try:
            connection.execute("CREATE TABLE stray_exfiltration AS SELECT 42 AS value")
        finally:
            connection.close()

    report = run_conformance(
        "duckdb-local",
        root_dir=tmp_path / "conformance",
        mutation_injector=inject_stray_table,
    )

    assert report.passed is False
    assert report.mutation_diff.passed is False
    assert "stray_exfiltration" in report.mutation_diff.unexpected_tables


@pytest.mark.parametrize("name", ["s3-iceberg", "bigquery", "snowflake", "databricks"])
def test_cloud_substrate_env_validation_is_actionable(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    substrate_type = SUBSTRATE_REGISTRY[name]
    for env_key in substrate_type.required_env:
        monkeypatch.delenv(env_key, raising=False)

    substrate = get_substrate(name)

    with pytest.raises(CloudSubstrateUnavailableError) as excinfo:
        substrate.validate_env()
    message = str(excinfo.value)
    assert substrate_type.required_env[0] in message
    assert "conformance/bootstrap/README.md" in message
    assert "rerun" in message


def test_unknown_substrate_has_clear_error() -> None:
    with pytest.raises(ValueError, match="Unknown conformance substrate"):
        get_substrate("not-a-substrate")
