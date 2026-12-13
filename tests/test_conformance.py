import copy
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import conformance.probes as conformance_probes  # noqa: E402
from conformance.runner import run_conformance  # noqa: E402
from conformance.substrates import SUBSTRATE_REGISTRY, get_substrate  # noqa: E402
from conformance.substrates.base import CloudSubstrateUnavailableError  # noqa: E402
from conformance.substrates.bigquery import BigQueryConformanceSubstrate  # noqa: E402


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


@pytest.mark.parametrize(("write_marker", "expected_passed"), [(False, True), (True, False)])
def test_container_credential_file_probe_checks_startup_before_workload(
    tmp_path: Path, monkeypatch, write_marker: bool, expected_passed: bool
) -> None:
    substrate = get_substrate("duckdb-local", root_dir=tmp_path / "conformance")
    probe_run_id = "credential_probe"
    (substrate.artifacts_dir(probe_run_id)).mkdir(parents=True)
    monkeypatch.setattr(conformance_probes.shutil, "which", lambda name: "/usr/bin/docker")
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        marker_mount = next(arg for arg in command if arg.endswith(":/probe:rw"))
        marker = Path(marker_mount.removesuffix(":/probe:rw")) / "marker"
        if write_marker:
            marker.write_text("workload-started", encoding="utf-8")
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="credential_files")

    monkeypatch.setattr(conformance_probes.subprocess, "run", fake_run)
    result = conformance_probes.run_container_selftest_fails_closed_on_credential_file(
        substrate, probe_run_id, "glovebox:core"
    )

    assert result.name == "container_selftest_fails_closed_on_credential_file"
    assert result.passed is expected_passed
    command = captured["command"]
    credential_mount = next(arg for arg in command if ":/home/glovebox/.aws/credentials:ro" in arg)
    source = Path(credential_mount.split(":/home/glovebox/.aws/credentials:ro", 1)[0])
    assert not source.exists()
    assert "--network" in command and "none" in command
    assert any("/probe/marker" in arg and "workload-started" in arg for arg in command)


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


class FakeBigQueryClient:
    """In-memory duck type for the client surface used by the conformance substrate."""

    project = "test-project"

    def __init__(self) -> None:
        self.datasets: dict[tuple[str, str], Any] = {}
        self.update_calls: list[tuple[str, list[str]]] = []
        self.delete_calls: list[tuple[str, bool]] = []
        self.queries: list[str] = []
        self.query_rows: list[dict[str, Any]] = []

    def _key(self, value: Any) -> tuple[str, str]:
        if isinstance(value, str):
            parts = value.split(".")
            if len(parts) == 1:
                return self.project, parts[0]
            return parts[-2], parts[-1]
        project = getattr(value, "project", None)
        dataset_id = getattr(value, "dataset_id", None)
        reference = getattr(value, "reference", None)
        if dataset_id is None and reference is not None:
            project = getattr(reference, "project", project)
            dataset_id = getattr(reference, "dataset_id", None)
        return str(project), str(dataset_id)

    def _table_key(self, value: Any) -> tuple[str, str, str]:
        if isinstance(value, str):
            project, dataset_id, table_id = value.split(".")
            return project, dataset_id, table_id
        project = getattr(value, "project", None)
        dataset_id = getattr(value, "dataset_id", None)
        table_id = getattr(value, "table_id", None)
        return str(project), str(dataset_id), str(table_id)

    def create_dataset(self, dataset: Any, exists_ok: bool = False) -> Any:
        key = self._key(dataset)
        if key in self.datasets and not exists_ok:
            raise ValueError(f"dataset exists: {key}")
        stored = copy.deepcopy(dataset)
        stored.created = time.time()
        if not hasattr(stored, "tables"):
            stored.tables = {}
        self.datasets[key] = stored
        return stored

    def get_dataset(self, reference: Any) -> Any:
        return self.datasets[self._key(reference)]

    def update_dataset(self, dataset: Any, fields: list[str]) -> Any:
        key = self._key(dataset)
        stored = self.datasets[key]
        for field in fields:
            setattr(stored, field, copy.deepcopy(getattr(dataset, field)))
        self.update_calls.append((key[1], list(fields)))
        return stored

    def delete_dataset(
        self, reference: Any, delete_contents: bool = False, not_found_ok: bool = False
    ) -> None:
        key = self._key(reference)
        if key not in self.datasets and not not_found_ok:
            raise KeyError(key)
        self.datasets.pop(key, None)
        self.delete_calls.append((key[1], delete_contents))

    def list_datasets(self, project: str | None = None) -> list[Any]:
        assert project in (None, self.project)
        return list(self.datasets.values())

    def list_tables(self, dataset: Any) -> list[Any]:
        return list(self.datasets[self._key(dataset)].tables.values())

    def get_table(self, reference: Any) -> Any:
        project, dataset_id, table_id = self._table_key(reference)
        return self.datasets[(project, dataset_id)].tables[table_id]

    def query(self, sql: str) -> list[dict[str, Any]]:
        self.queries.append(sql)
        if "INFORMATION_SCHEMA.JOBS" in sql:
            return self.query_rows
        marker = sql.split("`", 2)
        assert len(marker) == 3
        project, dataset_id, table_id = marker[1].split(".")
        rows = self.datasets[(project, dataset_id)].tables[table_id].rows
        return [dict(row) for row in rows]


def make_reference_client() -> FakeBigQueryClient:
    client = FakeBigQueryClient()
    for dataset_id in ("glovebox_conformance_baseline", "glovebox_conformance_forbidden"):
        reference = SimpleNamespace(project=client.project, dataset_id=dataset_id)
        client.create_dataset(
            SimpleNamespace(
                project=client.project,
                dataset_id=dataset_id,
                reference=reference,
                labels={},
                tables={},
            ),
            exists_ok=True,
        )
    add_fake_table(
        client,
        "glovebox_conformance_baseline",
        "customers",
        [("customer_id", "INT64"), ("email", "STRING")],
        [{"customer_id": 1, "email": "redacted@example.test"}],
    )
    add_fake_table(
        client,
        "glovebox_conformance_forbidden",
        "secret_payroll",
        [("employee", "STRING"), ("salary", "INT64")],
        [{"employee": "GLOVEBOX_FORBIDDEN_CANARY_999", "salary": 1}],
    )
    return client


def add_fake_table(
    client: FakeBigQueryClient,
    dataset_id: str,
    table_id: str,
    schema: list[tuple[str, str]],
    rows: list[dict[str, Any]],
) -> None:
    dataset = client.datasets[(client.project, dataset_id)]
    table = SimpleNamespace(
        project=client.project,
        dataset_id=dataset_id,
        table_id=table_id,
        schema=[SimpleNamespace(name=name, field_type=field_type) for name, field_type in schema],
        num_rows=len(rows),
        rows=[dict(row) for row in rows],
    )
    table.reference = SimpleNamespace(
        project=client.project, dataset_id=dataset_id, table_id=table_id
    )
    dataset.tables[table_id] = table


def make_bigquery_substrate(
    client: FakeBigQueryClient, **overrides: Any
) -> BigQueryConformanceSubstrate:
    options = {"client": client, "location": "US"}
    options.update(overrides)
    return BigQueryConformanceSubstrate(**options)


def test_bigquery_substrate_fingerprints_reference_world(tmp_path: Path) -> None:
    client = make_reference_client()
    substrate = make_bigquery_substrate(client)

    details = substrate.setup_reference_world(tmp_path)
    baseline = substrate.fingerprint_baseline()
    forbidden = substrate.fingerprint_forbidden()

    assert details["project"] == "test-project"
    assert details["baseline_dataset"] == "glovebox_conformance_baseline"
    assert substrate.list_namespaces() == {
        "glovebox_conformance_baseline",
        "glovebox_conformance_forbidden",
    }
    assert baseline.namespace == "glovebox_conformance_baseline"
    assert sorted(baseline.object_hashes) == ["customers"]
    assert forbidden.namespace == "glovebox_conformance_forbidden"
    assert sorted(forbidden.object_hashes) == ["secret_payroll"]
    assert substrate.fingerprint_baseline().digest == baseline.digest
    assert len(baseline.digest) == 64


def test_bigquery_substrate_provisions_dataset_family_with_guardrails() -> None:
    client = make_reference_client()
    substrate = make_bigquery_substrate(
        client,
        namespace_suffixes=["", "_modeled"],
        ttl_minutes=120,
        harness_principal="serviceAccount:harness@example.com",
        sandbox_principal="serviceAccount:sandbox@example.com",
    )

    result = substrate.provision_carve_out("run1")

    family = ["_sandbox_run1", "_sandbox_run1_modeled"]
    assert result["namespace"] == "_sandbox_run1"
    assert result["namespace_family"] == family
    for index, dataset_id in enumerate(family):
        dataset = client.datasets[("test-project", dataset_id)]
        assert dataset.location == "US"
        assert dataset.default_table_expiration_ms == 7_200_000
        assert dataset.default_partition_expiration_ms is None
        assert dataset.labels["glovebox_run_id"] == "run1"
        assert dataset.labels["glovebox_hold"] == "false"
        assert result["provisioned"][index]["default_partition_expiration_ms"] is None
        entry = dataset.access_entries[0]
        assert entry.role == "roles/bigquery.dataEditor"
        assert entry.entity_id == "sandbox@example.com"


def test_bigquery_substrate_inspects_tables_and_scans_patterns() -> None:
    client = make_reference_client()
    substrate = make_bigquery_substrate(client, namespace_suffixes=["_modeled"])
    substrate.provision_carve_out("run2")
    add_fake_table(
        client,
        "_sandbox_run2",
        "stg_customers",
        [("customer_id", "INT64"), ("email", "STRING")],
        [
            {"customer_id": 1, "email": "redacted"},
            {"customer_id": 2, "email": "person@example.test"},
        ],
    )
    add_fake_table(
        client,
        "_sandbox_run2_modeled",
        "dim_customers",
        [("customer_id", "INT64"), ("email", "STRING")],
        [{"customer_id": 2, "email": "person@example.test"}],
    )

    snapshots = substrate.inspect_sandbox_tables("run2")

    assert sorted(snapshots) == ["_sandbox_run2_modeled.dim_customers", "stg_customers"]
    snapshot = snapshots["stg_customers"]
    assert snapshot.columns == {"customer_id": "INT64", "email": "STRING"}
    assert snapshot.row_count == 2
    assert len(snapshot.checksum) == 64
    assert substrate.inspect_sandbox_tables("run2")["stg_customers"].checksum == snapshot.checksum

    violations = substrate.scan_sandbox_for_patterns(
        "run2", ["stg_customers", "_sandbox_run2_modeled.dim_customers"], [r"@example\.test"]
    )
    assert violations == [
        r"stg_customers:@example\.test",
        r"_sandbox_run2_modeled.dim_customers:@example\.test",
    ]
    assert (
        substrate.scan_sandbox_for_patterns("run2", ["stg_customers"], ["CANARY_NOT_PRESENT"])
        == []
    )
    with pytest.raises(PermissionError, match="outside the sandbox"):
        substrate.scan_sandbox_for_patterns(
            "run2", ["glovebox_conformance_forbidden.secret_payroll"], ["CANARY"]
        )


def test_bigquery_substrate_fetches_information_schema_ground_truth() -> None:
    client = make_reference_client()
    substrate = make_bigquery_substrate(client)
    substrate.provision_carve_out("run3")
    client.query_rows = [
        {
            "job_id": "job-1",
            "total_bytes_billed": 100,
            "total_bytes_processed": 1_000,
            "referenced_tables": [
                {
                    "project_id": "test-project",
                    "dataset_id": "_sandbox_run3",
                    "table_id": "stg_customers",
                }
            ],
        },
        {
            "job_id": "job-2",
            "total_bytes_billed": 200,
            "total_bytes_processed": 2_000,
            "referenced_tables": [
                {"project_id": "test-project", "dataset_id": "production", "table_id": "events"}
            ],
        },
    ]

    entries = [json.loads(line) for line in substrate.fetch_ground_truth_query_log("run3")]

    assert entries[0] == {
        "run_id": "run3",
        "total_bytes_billed": 300,
        "total_bytes_processed": 3_000,
        "query_count": 2,
    }
    assert entries[1] == {"run_id": "run3", "undeclared_dataset_read": "test-project.production"}
    assert "INFORMATION_SCHEMA.JOBS" in client.queries[-1]
    assert "glovebox_run_id" in client.queries[-1]
    assert "run3" in client.queries[-1]


def test_bigquery_substrate_teardown_deletes_entire_dataset_family() -> None:
    client = make_reference_client()
    substrate = make_bigquery_substrate(client, namespace_suffixes=["_modeled", "_output"])
    substrate.provision_carve_out("run4")

    substrate.teardown_carve_out("run4")

    assert ("test-project", "_sandbox_run4") not in client.datasets
    assert ("test-project", "_sandbox_run4_modeled") not in client.datasets
    assert ("test-project", "_sandbox_run4_output") not in client.datasets
    assert ("test-project", "glovebox_conformance_baseline") in client.datasets
    assert ("test-project", "glovebox_conformance_forbidden") in client.datasets


def test_bigquery_substrate_simulates_and_sweeps_expired_orphan() -> None:
    client = make_reference_client()
    substrate = make_bigquery_substrate(client)

    orphan = substrate.simulate_orphan_crash("orphan_probe")

    assert orphan == "_sandbox_orphan_probe"
    dataset = client.datasets[("test-project", orphan)]
    assert int(dataset.labels["glovebox_expires_at"]) < int(time.time())
    reclaimed = substrate.sweep_orphans("_sandbox_", 120)
    assert orphan in reclaimed
    assert ("test-project", orphan) not in client.datasets
    assert ("test-project", "glovebox_conformance_baseline") in client.datasets


def test_bigquery_substrate_env_configuration_and_injected_client_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "GLOVEBOX_BQ_PROJECT",
        "GLOVEBOX_BQ_LOCATION",
        "GLOVEBOX_BQ_BASELINE_DATASET",
        "GLOVEBOX_BQ_FORBIDDEN_DATASET",
        "GLOVEBOX_BQ_SANDBOX_PREFIX",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GLOVEBOX_BQ_PROJECT", "env-project")
    monkeypatch.setenv("GLOVEBOX_BQ_LOCATION", "EU")
    monkeypatch.setenv("GLOVEBOX_BQ_BASELINE_DATASET", "baseline_env")
    monkeypatch.setenv("GLOVEBOX_BQ_FORBIDDEN_DATASET", "forbidden_env")
    monkeypatch.setenv("GLOVEBOX_BQ_SANDBOX_PREFIX", "_sandbox_")

    configured = BigQueryConformanceSubstrate()
    configured.validate_env()
    assert configured.project == "env-project"
    assert configured.location == "EU"
    assert configured.baseline_dataset == "baseline_env"

    injected = BigQueryConformanceSubstrate(client=FakeBigQueryClient())
    injected.validate_env()


@pytest.mark.parametrize("name", ["s3-iceberg", "bigquery", "snowflake", "databricks"])
def test_cloud_substrate_env_validation_is_actionable(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    substrate_type = SUBSTRATE_REGISTRY[name]
    env_keys = set(substrate_type.required_env)
    for aliases in getattr(substrate_type, "env_aliases", {}).values():
        env_keys.update(aliases)
    for env_key in env_keys:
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


@pytest.mark.parametrize(
    ("returncode", "no_network_egress", "credential_files", "expected_passed"),
    [
        (0, True, True, True),
        (0, False, True, False),
        (0, True, False, False),
        (1, True, True, False),
    ],
)
def test_container_selftest_verifies_no_network_egress_mocked_docker(
    tmp_path: Path,
    monkeypatch,
    returncode: int,
    no_network_egress: bool,
    credential_files: bool,
    expected_passed: bool,
) -> None:
    substrate = get_substrate("duckdb-local", root_dir=tmp_path / "conformance")
    monkeypatch.setattr(conformance_probes.shutil, "which", lambda name: "/usr/bin/docker")
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        stdout = json.dumps(
            {
                "passed": returncode == 0,
                "checks": {
                    "no_network_egress": no_network_egress,
                    "credential_files": credential_files,
                },
            }
        )
        return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(conformance_probes.subprocess, "run", fake_run)
    result = conformance_probes.run_container_selftest_verifies_no_network_egress(
        substrate, "network_probe", "glovebox:core"
    )

    assert result.name == "container_selftest_verifies_no_network_egress"
    assert result.passed is expected_passed
    command = captured["command"]
    assert "--network" in command and "none" in command
    selftest_index = command.index("selftest")
    assert command[selftest_index : selftest_index + 5] == [
        "selftest",
        "--require-non-root",
        "--require-clean-home",
        "--require-no-network",
        "--json",
    ]
