import copy
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from glovebox.adapters import (
    PRIMARY_ENGINE_ADAPTERS,
    AdapterNotBoundError,
    BigQueryEngineAdapter,
    BigQueryExecutor,
    DatabricksEngineAdapter,
    DuckDBEngineAdapter,
    SnowflakeEngineAdapter,
    get_engine_adapter,
)
from glovebox.adapters.base import (
    CloudCarveOutAdapter,
    check_namespace_policy,
    resolve_namespace_family,
)
from glovebox.adapters.bigquery import sanitize_bq_label
from glovebox.cli import main
from glovebox.manifest import Profile


def cloud_profile(engine: str, **overrides: Any) -> Profile:
    data: dict[str, Any] = {
        "engine": engine,
        "mode": "hybrid",
        "targetNamespace": "_sandbox_${RUN_ID}",
        "readOnlyNamespaces": ["analytics_staging", "reference_data"],
        "ttlMinutes": 120,
        "orphanSweep": {
            "enabled": True,
            "namespacePrefix": "_sandbox_",
            "maxAgeMinutes": 240,
        },
        "network": "proxy-only",
        "auth": "host-broker",
        "limits": {
            "timeoutSeconds": 300,
            "maxBytesBilled": 1024,
            "maxTotalBytesBilled": 4096,
            "maxQueries": 10,
        },
    }
    data.update(overrides)
    return Profile.model_validate(data)


def cloud_adapter(engine: str, **overrides: Any):
    return get_engine_adapter(cloud_profile(engine, **overrides), run_id="run-7")


def test_primary_engine_adapters_include_local_and_cloud_defaults() -> None:
    assert PRIMARY_ENGINE_ADAPTERS == ("duckdb", "bigquery", "snowflake", "databricks")


@pytest.mark.parametrize(
    ("engine", "adapter_type"),
    [
        ("duckdb", DuckDBEngineAdapter),
        ("bigquery", BigQueryEngineAdapter),
        ("snowflake", SnowflakeEngineAdapter),
        ("databricks", DatabricksEngineAdapter),
    ],
)
def test_factory_instantiates_each_primary_adapter(
    tmp_path: Path, engine: str, adapter_type: type
) -> None:
    if engine == "duckdb":
        profile = Profile.model_validate({"engine": "duckdb", "mode": "hermetic"})
        adapter = get_engine_adapter(profile, tmp_path)
    else:
        adapter = cloud_adapter(engine)
    assert isinstance(adapter, adapter_type)


def test_factory_rejects_unsupported_engine(tmp_path: Path) -> None:
    profile = Profile.model_validate({"engine": "postgres", "mode": "clone"})
    with pytest.raises(KeyError, match="Unsupported primary engine adapter"):
        get_engine_adapter(profile, tmp_path)


def test_factory_rejects_non_hermetic_duckdb(tmp_path: Path) -> None:
    profile = Profile.model_validate({"engine": "duckdb", "mode": "clone"})
    with pytest.raises(ValueError, match="mode 'hermetic'"):
        get_engine_adapter(profile, tmp_path)


def test_bigquery_plans_dataset_clone_caps_ttl_and_sweep() -> None:
    adapter = cloud_adapter("bigquery")

    provision = adapter.plan_provision()
    assert any("_sandbox_run-7" in step for step in provision)
    assert any("default_table_expiration_ms=7200000" in step for step in provision)
    assert any("zero-copy clone or snapshot" in step for step in provision)
    assert any("analytics_staging" in step and "reference_data" in step for step in provision)
    assert any("maxBytesBilled=1024" in step for step in provision)
    assert any("maxTotalBytesBilled=4096" in step for step in provision)

    teardown = adapter.plan_teardown()
    assert any("delete BigQuery dataset" in step for step in teardown)
    assert any("_sandbox_run-7" in step for step in teardown)

    sweep = adapter.plan_orphan_sweep("_sandbox_", 240)
    assert any("prefix _sandbox_" in step for step in sweep)
    assert any("older than 240 minutes" in step for step in sweep)


def test_snowflake_plans_database_clone_caps_teardown_and_sweep() -> None:
    adapter = cloud_adapter("snowflake", engineOptions={"sourceDatabase": "ANALYTICS"})

    provision = adapter.plan_provision()
    assert "CREATE DATABASE _sandbox_run-7 CLONE ANALYTICS" in provision[0]
    assert any("least-privilege read-only" in step for step in provision)
    assert any("timeoutSeconds=300" in step for step in provision)

    assert adapter.plan_teardown() == ["DROP DATABASE IF EXISTS _sandbox_run-7"]

    sweep = adapter.plan_orphan_sweep("_sandbox_", 240)
    assert any("clone_" in step for step in sweep)
    assert any("_sandbox_" in step for step in sweep)
    assert any("older than 240 minutes" in step for step in sweep)


def test_databricks_plans_schema_shallow_clone_teardown_and_sweep() -> None:
    adapter = cloud_adapter(
        "databricks",
        targetNamespace="unity._sandbox_${RUN_ID}",
        engineOptions={"sourceSchemas": ["prod.analytics"]},
    )

    provision = adapter.plan_provision()
    assert any("CREATE SCHEMA IF NOT EXISTS unity._sandbox_run-7" in step for step in provision)
    assert any("SHALLOW CLONE" in step and "prod.analytics" in step for step in provision)
    assert any("glovebox_ttl_minutes=120" in step for step in provision)

    assert adapter.plan_teardown() == ["DROP SCHEMA IF EXISTS unity._sandbox_run-7 CASCADE"]

    sweep = adapter.plan_orphan_sweep("_sandbox_", 240)
    assert any("schema_name starts with _sandbox_" in step for step in sweep)
    assert any("CASCADE" in step and "older than 240 minutes" in step for step in sweep)


@pytest.mark.parametrize("engine", ["bigquery", "snowflake", "databricks"])
@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE events",
        "INSERT INTO events VALUES (1)",
        "SELECT * INTO copied_events FROM events",
        "SELECT * FROM events FOR UPDATE",
    ],
)
def test_execute_readonly_rejects_mutating_sql_before_binding_check(
    engine: str, sql: str
) -> None:
    adapter = cloud_adapter(engine)
    with pytest.raises(ValueError, match="execute_readonly"):
        adapter.execute_readonly(sql)


@pytest.mark.parametrize("engine", ["bigquery", "snowflake", "databricks"])
def test_unbound_cloud_live_methods_raise_actionable_error(engine: str) -> None:
    adapter = cloud_adapter(engine)

    live_calls = [
        adapter.provision,
        lambda: adapter.checkpoint("baseline"),
        lambda: adapter.restore("baseline"),
        adapter.reset,
        adapter.teardown,
        lambda: adapter.execute_readonly("SELECT 1"),
        lambda: adapter.sweep_orphans("_sandbox_", 240),
    ]
    for call in live_calls:
        with pytest.raises(AdapterNotBoundError, match="host-broker executor"):
            call()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"mode": "hermetic"}, "mode 'clone' or 'hybrid'"),
        ({"targetNamespace": None}, "targetNamespace"),
        ({"ttlMinutes": None}, "ttlMinutes"),
        (
            {"limits": {"maxBytesBilled": 4096, "maxTotalBytesBilled": 1024}},
            "maxBytesBilled must not exceed",
        ),
        (
            {"orphanSweep": {"enabled": True, "namespacePrefix": "bad prefix"}},
            "namespace prefix",
        ),
    ],
)
def test_cloud_profile_guardrail_validation(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        cloud_adapter("bigquery", **overrides)


def test_cloud_status_is_deterministic_and_unbound() -> None:
    status = cloud_adapter("databricks").status()
    assert status.engine == "databricks"
    assert status.mode == "hybrid"
    assert status.ready is False
    assert status.location == "_sandbox_run-7"
    assert status.metadata["bound"] is False
    assert status.metadata["ttlMinutes"] == 120


def test_optional_extras_are_defined_without_changing_core_dependencies() -> None:
    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )
    extras = pyproject["project"]["optional-dependencies"]
    for name in ("bigquery", "snowflake", "databricks", "dbt", "airflow", "dagster", "prefect"):
        assert name in extras
    assert "google-cloud-bigquery" not in pyproject["project"]["dependencies"]
    assert "snowflake-connector-python" not in pyproject["project"]["dependencies"]


def manifest_with_cloud_profile(engine: str) -> dict[str, Any]:
    return {
        "specVersion": "v1alpha1",
        "name": "cloud-cli-test",
        "defaultProfile": "cloud",
        "profiles": {
            "cloud": {
                "engine": engine,
                "mode": "hybrid",
                "targetNamespace": "_sandbox_${RUN_ID}",
                "readOnlyNamespaces": ["analytics_staging"],
                "ttlMinutes": 120,
                "orphanSweep": {
                    "enabled": True,
                    "namespacePrefix": "_sandbox_",
                    "maxAgeMinutes": 240,
                },
                "network": "proxy-only",
                "auth": "host-broker",
                "limits": {
                    "timeoutSeconds": 300,
                    "maxBytesBilled": 1024,
                    "maxTotalBytesBilled": 4096,
                },
            }
        },
    }


def write_cli_manifest(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "glovebox.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("engine", "expected"),
    [
        ("bigquery", "default_table_expiration_ms=7200000"),
        ("snowflake", "CREATE DATABASE _sandbox_dry_run CLONE analytics_staging"),
        ("databricks", "SHALLOW CLONE"),
    ],
)
def test_cli_plan_includes_cloud_adapter_steps(
    tmp_path: Path, capsys, engine: str, expected: str
) -> None:
    manifest = write_cli_manifest(tmp_path, manifest_with_cloud_profile(engine))
    assert main(["plan", str(manifest), "--profile", "cloud"]) == 0
    output = capsys.readouterr().out
    assert "engine adapter dry-run plan:" in output
    assert expected in output
    assert "orphan sweep:" in output


@pytest.mark.parametrize("command", ["up", "reset", "down"])
def test_cli_cloud_lifecycle_returns_nonzero_when_unbound(
    tmp_path: Path, capsys, command: str
) -> None:
    manifest = write_cli_manifest(tmp_path, manifest_with_cloud_profile("bigquery"))
    assert main([command, str(manifest), "--profile", "cloud"]) == 1
    captured = capsys.readouterr()
    assert "host-broker executor" in captured.err
    assert "credentials are intentionally unavailable" in captured.err


def test_cli_plan_includes_duckdb_adapter_steps(tmp_path: Path, capsys) -> None:
    data = {
        "specVersion": "v1alpha1",
        "name": "duckdb-cli-test",
        "profiles": {"local": {"engine": "duckdb", "mode": "hermetic"}},
    }
    manifest = write_cli_manifest(tmp_path, data)
    assert main(["plan", str(manifest), "--profile", "local"]) == 0
    output = capsys.readouterr().out
    assert "engine adapter dry-run plan:" in output
    assert "create immutable baseline database" in output


def test_context_rich_namespace_template_vars() -> None:
    resolved = CloudCarveOutAdapter._resolve_target_namespace(
        "_sandbox_${TICKET_ID}_${PR_NUMBER}_${GIT_SHA8}_${RUN_ID}",
        "run-9",
        template_vars={"TICKET_ID": "TCKT-42", "PR_NUMBER": "123", "GIT_SHA8": "abc12345"},
    )
    assert resolved == "_sandbox_TCKT-42_123_abc12345_run-9"

    profile = cloud_profile(
        "bigquery",
        targetNamespace="_sandbox_${TICKET_ID}_${RUN_ID}",
        engineOptions={"templateVars": {"TICKET_ID": "TCKT-42"}},
    )
    adapter = BigQueryEngineAdapter(profile, run_id="run-9")
    assert adapter.target_namespace == "_sandbox_TCKT-42_run-9"


@pytest.mark.parametrize(
    ("template", "template_vars", "message"),
    [
        ("_sandbox_${UNKNOWN}", {}, "Unknown targetNamespace template placeholder"),
        ("_sandbox_${TICKET_ID}", {}, "has no supplied value"),
        (
            "_sandbox_${TICKET_ID}",
            {"TICKET_ID": "bad;value"},
            "Unsafe targetNamespace template value",
        ),
    ],
)
def test_namespace_template_rejects_unknown_missing_and_unsafe_vars(
    template: str, template_vars: dict[str, str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        CloudCarveOutAdapter._resolve_target_namespace(
            template, "run-9", template_vars=template_vars
        )


def test_resolve_namespace_family_validates_suffixes_and_deduplicates() -> None:
    assert resolve_namespace_family(
        "_sandbox_r1", ["", "_cleansed", "_modeled", "_cleansed"]
    ) == ["_sandbox_r1", "_sandbox_r1_cleansed", "_sandbox_r1_modeled"]
    assert resolve_namespace_family("_sandbox_r1", None) == ["_sandbox_r1"]

    for suffix in ["cleansed", "_bad suffix", "_" * 42]:
        with pytest.raises(ValueError, match="Invalid namespace suffix"):
            resolve_namespace_family("_sandbox_r1", [suffix])


def test_check_namespace_policy_blocks_unpredicated_external_table_query() -> None:
    policies = {
        "raw": {
            "externalTable": True,
            "blockAdHocQueries": True,
            "requiredPredicates": ["_FILE_NAME"],
        }
    }
    with pytest.raises(PermissionError, match="_FILE_NAME"):
        check_namespace_policy("SELECT * FROM raw.events", policies)

    check_namespace_policy(
        "SELECT * FROM raw.events WHERE _FILE_NAME = 'events/2026-01-01.parquet'",
        policies,
    )
    check_namespace_policy(
        "SELECT * FROM project.raw.events WHERE _file_name IS NOT NULL",
        policies,
    )
    check_namespace_policy("SELECT * FROM raw.events", policies, operation="transform")


def test_execute_readonly_enforces_namespace_policy_before_unbound_error() -> None:
    adapter = cloud_adapter(
        "bigquery",
        namespacePolicies={
            "raw": {"blockAdHocQueries": True, "requiredPredicates": ["_FILE_NAME"]}
        },
    )
    with pytest.raises(PermissionError, match="_FILE_NAME"):
        adapter.execute_readonly("SELECT * FROM raw.events")


def test_bigquery_dataset_family_planning_renders_every_dataset() -> None:
    adapter = cloud_adapter(
        "bigquery",
        namespaceSuffixes=["", "_cleansed", "_modeled"],
        engineOptions={"project": "unit-project"},
    )
    provision = adapter.plan_provision()
    creates = [step for step in provision if step.startswith("create ephemeral BigQuery dataset")]
    assert len(creates) == 3
    for dataset in ("_sandbox_run-7", "_sandbox_run-7_cleansed", "_sandbox_run-7_modeled"):
        assert any(f"unit-project.{dataset}" in step for step in creates)
    assert all("default_table_expiration_ms=7200000" in step for step in creates)
    assert all("default_partition_expiration_ms=NULL" in step for step in creates)

    teardown = adapter.plan_teardown()
    deletes = [step for step in teardown if step.startswith("delete BigQuery dataset")]
    assert len(deletes) == 3
    assert any("_sandbox_run-7_modeled" in step for step in deletes)


class FakeBigQueryClient:
    """Small in-memory duck type for the subset of google.cloud.bigquery used by executor."""

    project = "test-project"

    def __init__(self) -> None:
        self.datasets: dict[tuple[str, str], Any] = {}
        self.update_calls: list[tuple[str, list[str]]] = []
        self.delete_calls: list[tuple[str, bool]] = []
        self.queries: list[str] = []
        self.query_rows: list[dict[str, Any]] = []
        self.query_job: Any | None = None
        self.query_job_configs: list[Any] = []

    @staticmethod
    def _key(value: Any) -> tuple[str, str]:
        if isinstance(value, str):
            project, dataset_id = value.split(".", 1)
            return project, dataset_id
        project = getattr(value, "project", None)
        dataset_id = getattr(value, "dataset_id", None)
        if dataset_id is None and getattr(value, "reference", None) is not None:
            reference = value.reference
            project = getattr(reference, "project", project)
            dataset_id = getattr(reference, "dataset_id", None)
        return str(project), str(dataset_id)

    def create_dataset(self, dataset: Any, exists_ok: bool = False) -> Any:
        key = self._key(dataset)
        if key in self.datasets:
            if not exists_ok:
                raise ValueError(f"dataset exists: {key}")
            return self.datasets[key]
        stored = copy.deepcopy(dataset)
        stored.created = time.time()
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

    def query(self, sql: str, job_config: Any = None) -> Any:
        self.queries.append(sql)
        self.query_job_configs.append(job_config)
        if self.query_job is not None:
            return self.query_job
        return self.query_rows


class FakeQueryJob:
    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        job_id: str = "job-1",
        total_bytes_billed: int = 0,
        total_bytes_processed: int = 0,
    ) -> None:
        self.rows = rows
        self.job_id = job_id
        self.total_bytes_billed = total_bytes_billed
        self.total_bytes_processed = total_bytes_processed
        self.result_timeouts: list[float | None] = []

    def result(self, timeout: float | None = None) -> list[dict[str, Any]]:
        self.result_timeouts.append(timeout)
        return self.rows


def executor_family() -> list[str]:
    return ["_sandbox_r1", "_sandbox_r1_cleansed", "_sandbox_r1_modeled"]


def test_bigquery_executor_provisions_family_with_guardrails_and_iam_split() -> None:
    client = FakeBigQueryClient()
    executor = BigQueryExecutor(client, project="test-project", location="US")
    family = [*executor_family(), "shared_scratch"]

    records = executor.provision_family(
        family,
        ttl_minutes=120,
        git_sha="abc12345",
        run_id="r1",
        harness_principal="serviceAccount:harness@example.com",
        sandbox_principal="serviceAccount:sandbox@example.com",
        location="US",
    )

    assert [record["dataset"] for record in records] == family
    for dataset_id in executor_family():
        dataset = client.datasets[("test-project", dataset_id)]
        assert dataset.location == "US"
        assert dataset.default_table_expiration_ms == 7_200_000
        assert dataset.default_partition_expiration_ms is None
        assert dataset.labels["glovebox_run_id"] == "r1"
        assert dataset.labels["glovebox_git_sha"] == "abc12345"
        assert dataset.labels["glovebox_hold"] == "false"
        assert int(dataset.labels["glovebox_expires_at"]) >= int(time.time()) + 7_000
        assert len(dataset.access_entries) == 1
        entry = dataset.access_entries[0]
        assert entry.role == "roles/bigquery.dataEditor"
        assert entry.entity_id == "sandbox@example.com"
        assert all(
            getattr(entry, "entity_id", "") != "harness@example.com"
            for entry in dataset.access_entries
        )

    shared = client.datasets[("test-project", "shared_scratch")]
    assert shared.access_entries == []
    assert records[-1]["sandbox_principal"] is None


def test_bigquery_executor_hold_and_sweep_respect_retention_and_dry_run() -> None:
    client = FakeBigQueryClient()
    executor = BigQueryExecutor(client, project="test-project")
    executor.provision_family(["_sandbox_r2"], ttl_minutes=1, run_id="r2")
    held_records = executor.hold_family(["_sandbox_r2"], retain_hours=2)

    assert held_records[0]["hold"] is True
    dataset = client.datasets[("test-project", "_sandbox_r2")]
    assert dataset.labels["glovebox_hold"] == "true"
    assert dataset.default_table_expiration_ms == 7_200_000
    assert dataset.default_partition_expiration_ms is None
    assert client.update_calls[0][0] == "_sandbox_r2"

    one_hour_out = int(time.time()) + 3_600
    held = executor.sweep_orphans("_sandbox_", 1, now_epoch=one_hour_out)
    assert held == {"candidates": [], "deleted": [], "held": ["_sandbox_r2"]}

    after_expiry = int(dataset.labels["glovebox_expires_at"]) + 1
    dry_run = executor.sweep_orphans("_sandbox_", 1, now_epoch=after_expiry)
    assert dry_run["candidates"] == ["_sandbox_r2"]
    assert dry_run["deleted"] == []
    assert ("test-project", "_sandbox_r2") in client.datasets

    execute = executor.sweep_orphans("_sandbox_", 1, dry_run=False, now_epoch=after_expiry)
    assert execute["deleted"] == ["_sandbox_r2"]
    assert ("test-project", "_sandbox_r2") not in client.datasets


@pytest.mark.parametrize("prefix", ["", "prod", "_sandbox_r1", "analytics"])
def test_bigquery_executor_sweep_rejects_dangerous_prefixes(prefix: str) -> None:
    executor = BigQueryExecutor(FakeBigQueryClient(), project="test-project")
    with pytest.raises(ValueError, match="unsafe orphan sweep prefix"):
        executor.sweep_orphans(prefix, 60)


def test_bigquery_executor_reconcile_jobs_totals_cost_and_flags_undeclared_reads() -> None:
    client = FakeBigQueryClient()
    client.query_rows = [
        {
            "job_id": "job-1",
            "total_bytes_billed": 100,
            "total_bytes_processed": 1_000,
            "referenced_tables": [
                {"project_id": "test-project", "dataset_id": "_sandbox_r3", "table_id": "events"}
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
    result = BigQueryExecutor(client, project="test-project").reconcile_jobs(
        "run-3", allowed_namespaces={"_sandbox_r3"}
    )

    assert result == {
        "total_bytes_billed": 300,
        "total_bytes_processed": 3_000,
        "query_count": 2,
        "undeclared_namespaces": ["test-project.production"],
    }
    assert "INFORMATION_SCHEMA.JOBS" in client.queries[0]
    assert "glovebox_run_id" in client.queries[0]
    assert "run-3" in client.queries[0]


def test_bound_bigquery_adapter_executes_family_lifecycle() -> None:
    client = FakeBigQueryClient()
    adapter = BigQueryEngineAdapter(
        cloud_profile(
            "bigquery",
            engineOptions={
                "project": "test-project",
                "location": "US",
                "namespaceSuffixes": ["", "_cleansed"],
                "sandboxPrincipal": "sandbox@example.com",
            },
        ),
        run_id="r9",
        executor=BigQueryExecutor(client, project="test-project", location="US"),
    )

    state = adapter.provision()
    assert state.ready is True
    assert state.metadata["namespaceFamily"] == ["_sandbox_r9", "_sandbox_r9_cleansed"]
    assert ("test-project", "_sandbox_r9") in client.datasets
    assert ("test-project", "_sandbox_r9_cleansed") in client.datasets

    held = adapter.hold(retain_hours=24)
    assert [record["dataset"] for record in held] == ["_sandbox_r9", "_sandbox_r9_cleansed"]
    assert adapter.status().metadata["bound"] is True

    adapter.teardown()
    assert client.datasets == {}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("run-7", "run-7"),
        ("run_1", "run_1"),
        ("Run.ID/ABC", "run-id-abc"),
        ("Run..ID", "run-id"),
        ("-_Run_-", "run"),
        ("!!!", "run"),
        ("A" * 70, "a" * 63),
    ],
)
def test_sanitize_bq_label_normalizes_values(raw: str, expected: str) -> None:
    assert sanitize_bq_label(raw) == expected


def test_bigquery_executor_execute_readonly_labels_limits_rows_and_metadata() -> None:
    client = FakeBigQueryClient()
    job = FakeQueryJob(
        [{"answer": 1}],
        job_id="job-42",
        total_bytes_billed=123,
        total_bytes_processed=456,
    )
    client.query_job = job
    executor = BigQueryExecutor(client, project="test-project")

    result = executor.execute_readonly(
        "SELECT 1",
        run_id="Run.ID/ABC",
        max_bytes_billed=2048,
        timeout_seconds=12.5,
    )

    assert result == {
        "rows": [{"answer": 1}],
        "job_id": "job-42",
        "total_bytes_billed": 123,
        "total_bytes_processed": 456,
        "labels": {"glovebox_run_id": "run-id-abc"},
    }
    assert executor.last_query_metadata == {
        "job_id": "job-42",
        "total_bytes_billed": 123,
        "total_bytes_processed": 456,
        "labels": {"glovebox_run_id": "run-id-abc"},
    }
    config = client.query_job_configs[-1]
    assert config.maximum_bytes_billed == 2048
    assert config.labels == {"glovebox_run_id": "run-id-abc"}
    assert job.result_timeouts == [12.5]


def test_bigquery_executor_execute_readonly_falls_back_when_timeout_is_unsupported() -> None:
    class TimeoutlessJob:
        job_id = "job-no-timeout"
        total_bytes_billed = 1
        total_bytes_processed = 2

        def result(self) -> list[dict[str, Any]]:
            return [{"answer": 1}]

    client = FakeBigQueryClient()
    client.query_job = TimeoutlessJob()
    executor = BigQueryExecutor(client, project="test-project")

    result = executor.execute_readonly("SELECT 1", run_id="run-1", timeout_seconds=1)

    assert result["rows"] == [{"answer": 1}]
    assert result["job_id"] == "job-no-timeout"


def test_bigquery_executor_execute_readonly_rejects_empty_sql() -> None:
    executor = BigQueryExecutor(FakeBigQueryClient(), project="test-project")
    with pytest.raises(ValueError, match="non-empty SQL"):
        executor.execute_readonly("  ", run_id="run-1")


def test_bigquery_executor_reconcile_jobs_uses_sanitized_run_label() -> None:
    client = FakeBigQueryClient()
    executor = BigQueryExecutor(client, project="test-project")

    executor.reconcile_jobs("RUN-4", allowed_namespaces=set())

    assert "label.value = 'run-4'" in client.queries[-1]
    assert "RUN-4" not in client.queries[-1]


def test_bound_bigquery_adapter_execute_readonly_delegates_limits_and_metadata() -> None:
    client = FakeBigQueryClient()
    client.query_job = FakeQueryJob(
        [{"answer": 1}],
        job_id="job-99",
        total_bytes_billed=10,
        total_bytes_processed=20,
    )
    adapter = BigQueryEngineAdapter(
        cloud_profile("bigquery", engineOptions={"project": "test-project"}),
        run_id="run-8",
        executor=BigQueryExecutor(client, project="test-project"),
    )

    assert adapter.execute_readonly("SELECT 1") == [{"answer": 1}]
    assert adapter.last_query_metadata == {
        "job_id": "job-99",
        "total_bytes_billed": 10,
        "total_bytes_processed": 20,
        "labels": {"glovebox_run_id": "run-8"},
    }
    config = client.query_job_configs[-1]
    assert config.maximum_bytes_billed == 1024
    assert config.labels == {"glovebox_run_id": "run-8"}
    assert client.query_job.result_timeouts == [300]


def test_bound_bigquery_adapter_rejects_unsafe_sql_before_executor_call() -> None:
    client = FakeBigQueryClient()
    client.query_job = FakeQueryJob([])
    adapter = BigQueryEngineAdapter(
        cloud_profile(
            "bigquery",
            engineOptions={"project": "test-project"},
            namespacePolicies={
                "raw": {"blockAdHocQueries": True, "requiredPredicates": ["_FILE_NAME"]}
            },
        ),
        run_id="run-8",
        executor=BigQueryExecutor(client, project="test-project"),
    )

    with pytest.raises(ValueError, match="execute_readonly"):
        adapter.execute_readonly("DROP TABLE events")
    with pytest.raises(PermissionError, match="_FILE_NAME"):
        adapter.execute_readonly("SELECT * FROM raw.events")
    assert client.queries == []


@pytest.mark.parametrize(
    ("prefix", "dataset_id"),
    [("sandbox_ci_", "sandbox_ci_r1"), ("_ci_", "_ci_r1")],
)
def test_bigquery_executor_provision_family_custom_prefix_grants_only_matches(
    prefix: str, dataset_id: str
) -> None:
    client = FakeBigQueryClient()
    executor = BigQueryExecutor(client, project="test-project")

    records = executor.provision_family(
        [dataset_id, "shared_scratch"],
        ttl_minutes=60,
        run_id="run-1",
        sandbox_principal="serviceAccount:sandbox@example.com",
        allowed_prefix=prefix,
    )

    matching = client.datasets[("test-project", dataset_id)]
    assert len(matching.access_entries) == 1
    assert matching.access_entries[0].entity_id == "sandbox@example.com"
    assert client.datasets[("test-project", "shared_scratch")].access_entries == []
    assert records[0]["sandbox_principal"] == "serviceAccount:sandbox@example.com"
    assert records[1]["sandbox_principal"] is None


@pytest.mark.parametrize("prefix", ["prod_", "", "analytics_"])
def test_bigquery_executor_provision_family_rejects_unsafe_prefixes(prefix: str) -> None:
    executor = BigQueryExecutor(FakeBigQueryClient(), project="test-project")
    with pytest.raises(ValueError, match="unsafe sandbox dataset prefix"):
        executor.provision_family(
            ["_sandbox_r1"], ttl_minutes=60, run_id="run-1", allowed_prefix=prefix
        )


def test_bigquery_executor_provision_family_idempotently_updates_existing_dataset() -> None:
    client = FakeBigQueryClient()
    owner_entry = SimpleNamespace(
        role="roles/bigquery.dataOwner",
        entity_type="userByEmail",
        entity_id="owner@example.com",
    )
    existing = SimpleNamespace(
        project="test-project",
        dataset_id="_sandbox_r5",
        reference=SimpleNamespace(project="test-project", dataset_id="_sandbox_r5"),
        location="US",
        labels={"existing_label": "kept", "glovebox_run_id": "stale"},
        default_table_expiration_ms=123,
        default_partition_expiration_ms=456,
        access_entries=[owner_entry],
    )
    client.datasets[("test-project", "_sandbox_r5")] = existing
    executor = BigQueryExecutor(client, project="test-project")

    for _ in range(2):
        executor.provision_family(
            ["_sandbox_r5"],
            ttl_minutes=60,
            git_sha="abc12345",
            run_id="RUN.ID/5",
            sandbox_principal="serviceAccount:sandbox@example.com",
            location="US",
        )

    assert client.update_calls
    updated_name, fields = client.update_calls[-1]
    assert updated_name == "_sandbox_r5"
    assert fields == [
        "labels",
        "default_table_expiration_ms",
        "default_partition_expiration_ms",
        "access_entries",
    ]
    dataset = client.datasets[("test-project", "_sandbox_r5")]
    assert dataset.default_table_expiration_ms == 3_600_000
    assert dataset.default_partition_expiration_ms is None
    assert dataset.labels["existing_label"] == "kept"
    assert dataset.labels["glovebox_run_id"] == "run-id-5"
    assert dataset.labels["glovebox_git_sha"] == "abc12345"
    access = [
        (entry.role, entry.entity_type, entry.entity_id) for entry in dataset.access_entries
    ]
    assert access.count(("roles/bigquery.dataEditor", "userByEmail", "sandbox@example.com")) == 1
    assert ("roles/bigquery.dataOwner", "userByEmail", "owner@example.com") in access


def test_snowflake_time_travel_clause_validation() -> None:
    timestamp = "2026-01-02T03:04:05+00:00"
    assert (
        SnowflakeEngineAdapter.time_travel_clause(timestamp)
        == "AT(TIMESTAMP => '2026-01-02T03:04:05+00:00'::TIMESTAMP_TZ)"
    )
    assert SnowflakeEngineAdapter.time_travel_clause(
        "2026-01-02T03:04:05Z"
    ) == "AT(TIMESTAMP => '2026-01-02T03:04:05Z'::TIMESTAMP_TZ)"

    for invalid in ["not-a-time", "2026-01-02'; DROP TABLE x; --"]:
        with pytest.raises(ValueError, match="time-travel timestamp"):
            SnowflakeEngineAdapter.time_travel_clause(invalid)


def test_snowflake_plan_prod_diff_covers_row_schema_and_hash_at_pin() -> None:
    adapter = cloud_adapter("snowflake", engineOptions={"sourceDatabase": "ANALYTICS"})
    steps = adapter.plan_prod_diff(
        ["orders"],
        prod_namespace="ANALYTICS_PROD",
        time_travel_at="2026-01-02T03:04:05+00:00",
    )

    assert len(steps) == 3
    assert any("harness-owned row-count comparison" in step for step in steps)
    assert any("harness-owned column-schema comparison" in step for step in steps)
    assert any("harness-owned hash comparison" in step for step in steps)
    assert all("_sandbox_run-7.orders" in step for step in steps)
    assert all("ANALYTICS_PROD.orders" in step for step in steps)
    pin_clause = "AT(TIMESTAMP => '2026-01-02T03:04:05+00:00'::TIMESTAMP_TZ)"
    assert all(pin_clause in step for step in steps)

    configured = cloud_adapter(
        "snowflake",
        engineOptions={"sourceDatabase": "ANALYTICS"},
        timeTravelAt="2026-01-02T03:04:05+00:00",
    )
    assert any(pin_clause in step for step in configured.plan_prod_diff(
        ["orders"], prod_namespace="ANALYTICS_PROD"
    ))


def test_snowflake_hybrid_plan_includes_dbt_defer_and_time_travel() -> None:
    adapter = cloud_adapter(
        "snowflake",
        timeTravelAt="2026-01-02T03:04:05+00:00",
        engineOptions={
            "sourceDatabase": "ANALYTICS",
            "deferManifestUri": "s3://artifacts/prod/manifest.json",
        },
    )

    provision = adapter.plan_provision()
    assert any("dbt --defer --favor-state" in step for step in provision)
    assert any("s3://artifacts/prod/manifest.json" in step for step in provision)
    pin_clause = "AT(TIMESTAMP => '2026-01-02T03:04:05+00:00'::TIMESTAMP_TZ)"
    assert any(pin_clause in step for step in provision)
