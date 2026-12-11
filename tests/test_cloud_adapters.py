import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from cleanroom.adapters import (
    PRIMARY_ENGINE_ADAPTERS,
    AdapterNotBoundError,
    BigQueryEngineAdapter,
    DatabricksEngineAdapter,
    DuckDBEngineAdapter,
    SnowflakeEngineAdapter,
    get_engine_adapter,
)
from cleanroom.cli import main
from cleanroom.manifest import Profile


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
    assert any("cleanroom_ttl_minutes=120" in step for step in provision)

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
    path = tmp_path / "cleanroom.yaml"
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
