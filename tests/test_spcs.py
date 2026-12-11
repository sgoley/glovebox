import json
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from glovebox.adapters.snowflake import SnowflakeEngineAdapter, detect_spcs_environment
from glovebox.cli import main
from glovebox.manifest import GloveboxManifest, validate_manifest_dict
from glovebox.spcs import render_spcs_bundle

ROOT = Path(__file__).resolve().parents[1]


def snowflake_manifest(spcs: dict | None = None, **profile_overrides) -> dict:
    profile = {
        "engine": "snowflake",
        "mode": "clone",
        "targetNamespace": "CLONE_SANDBOX_{run_id}",
        "readOnlyNamespaces": ["ANALYTICS"],
        "ttlMinutes": 120,
        "network": "none",
        "auth": "spcs-oauth",
        "limits": {"memoryMb": 1024, "threads": 2, "timeoutSeconds": 300},
        "orphanSweep": {
            "enabled": True,
            "namespacePrefix": "CLONE_SANDBOX_",
            "maxAgeMinutes": 90,
        },
    }
    if spcs is not None:
        profile["spcs"] = spcs
    profile.update(profile_overrides)
    return {
        "specVersion": "v1alpha1",
        "name": "spcs-test",
        "defaultProfile": "snow",
        "time": {"timezone": "America/New_York", "asOf": "2024-02-03T04:05:06Z"},
        "profiles": {"snow": profile},
    }


def manifest(data: dict) -> GloveboxManifest:
    assert validate_manifest_dict(data) == []
    return GloveboxManifest.model_validate(data)


def test_schema_sync_byte_for_byte() -> None:
    assert (ROOT / "src/glovebox/glovebox.schema.json").read_bytes() == (
        ROOT / "spec/glovebox.schema.json"
    ).read_bytes()


def test_spcs_config_valid_snowflake_profile() -> None:
    parsed = manifest(snowflake_manifest({"topology": "two-service"}))
    profile = parsed.profiles["snow"]
    assert profile.auth == "spcs-oauth"
    assert profile.spcs is not None
    assert profile.spcs.topology == "two-service"
    assert profile.spcs.execution_mode == "job-service"
    assert profile.spcs.compute_pool == "GLOVEBOX_POOL"


@pytest.mark.parametrize("engine", ["duckdb", "bigquery"])
def test_spcs_config_rejected_on_non_snowflake(engine: str) -> None:
    data = snowflake_manifest({"topology": "two-service"})
    profile = data["profiles"]["snow"]
    profile["engine"] = engine
    profile["mode"] = "hermetic"
    with pytest.raises(ValidationError, match="spcs configuration is only valid"):
        GloveboxManifest.model_validate(data)


def test_spcs_oauth_rejected_on_non_snowflake() -> None:
    data = snowflake_manifest()
    data["profiles"]["snow"]["engine"] = "duckdb"
    data["profiles"]["snow"]["mode"] = "hermetic"
    with pytest.raises(ValidationError, match="spcs-oauth auth is only valid"):
        GloveboxManifest.model_validate(data)


def test_external_access_integrations_rejected_with_network_none() -> None:
    data = snowflake_manifest({"externalAccessIntegrations": ["ALLOWED_ENDPOINTS"]})
    with pytest.raises(ValidationError, match="externalAccessIntegrations requires network"):
        GloveboxManifest.model_validate(data)


def test_render_two_service_job_service_bundle() -> None:
    parsed = manifest(snowflake_manifest({"topology": "two-service"}))
    bundle = render_spcs_bundle(parsed, "snow", image_ref="/repo/glovebox:abc")

    assert bundle.topology == "two-service"
    assert sorted(bundle.specs) == ["harness_spec.yaml", "sandbox_spec.yaml"]
    harness = yaml.safe_load(bundle.specs["harness_spec.yaml"])
    sandbox = yaml.safe_load(bundle.specs["sandbox_spec.yaml"])
    harness_container = harness["spec"]["containers"][0]
    sandbox_container = sandbox["spec"]["containers"][0]

    assert harness_container["image"] == "/repo/glovebox:abc"
    assert harness_container["env"]["GLOVEBOX_SELFTEST"] == "1"
    assert harness_container["env"]["GLOVEBOX_REQUIRE_RO_FIXTURES"] == "1"
    assert harness_container["env"]["GLOVEBOX_TIMEZONE"] == "America/New_York"
    assert harness_container["env"]["GLOVEBOX_AS_OF"] == "2024-02-03T04:05:06+00:00"
    assert harness_container["resources"]["limits"] == {"memory": "1024Mi", "cpu": "2"}
    assert harness["spec"]["endpoints"] == [
        {"name": "governed-tools", "port": 8080, "public": False}
    ]
    assert sandbox_container["env"]["GLOVEBOX_HARNESS_URL"] == "http://glovebox-harness:8080"

    for document in (harness, sandbox):
        container = document["spec"]["containers"][0]
        mounts = {item["name"]: item for item in container["volumeMounts"]}
        assert mounts["fixtures"]["readOnly"] is True
        assert mounts["fixtures"]["mountPath"] == "/fixtures"
        assert mounts["state"]["mountPath"] == "/state"
        volumes = {item["name"]: item for item in document["spec"]["volumes"]}
        assert volumes["fixtures"]["source"] == "@GLOVEBOX_FIXTURES"
        assert volumes["artifacts"]["source"] == "@GLOVEBOX_ARTIFACTS"

    sql = bundle.deploy_sql
    assert "useCortexInference=true" in sql
    assert "topology=two-service executionMode=job-service" in sql
    assert "CREATE IMAGE REPOSITORY IF NOT EXISTS GLOVEBOX_IMAGE_REPOSITORY;" in sql
    assert (
        "CREATE STAGE IF NOT EXISTS GLOVEBOX_FIXTURES "
        "ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE');" in sql
    )
    assert "CREATE COMPUTE POOL IF NOT EXISTS GLOVEBOX_POOL" in sql
    assert "CREATE ROLE IF NOT EXISTS GLOVEBOX_SERVICE_ROLE;" in sql
    assert "CREATE ROLE IF NOT EXISTS GLOVEBOX_SANDBOX_ROLE;" in sql
    assert "GRANT CREATE DATABASE ON ACCOUNT TO ROLE GLOVEBOX_SERVICE_ROLE;" in sql
    assert "No warehouse grants are made to GLOVEBOX_SANDBOX_ROLE" in sql
    assert "EXECUTE JOB SERVICE" in sql
    assert "EXTERNAL_ACCESS_INTEGRATIONS" not in sql
    assert "CREATE TASK IF NOT EXISTS" in sql
    assert "SCHEDULE = '60 MINUTE'" in sql
    assert "SHOW DATABASES LIKE 'CLONE_SANDBOX_%'" in sql
    assert "-90, CURRENT_TIMESTAMP()" in sql


def test_render_single_service_long_running_with_allowlisted_eai() -> None:
    data = snowflake_manifest(
        {
            "topology": "single-service",
            "executionMode": "long-running",
            "externalAccessIntegrations": ["ALLOWED_ENDPOINTS"],
            "imageRepository": "GLOVEBOX_DB.PUBLIC.IMAGES",
            "warehouse": "GLOVEBOX_WH",
        },
        network="allowlist",
        allowlist=["example.com"],
    )
    parsed = manifest(data)
    bundle = render_spcs_bundle(parsed, "snow")

    assert bundle.topology == "single-service"
    assert list(bundle.specs) == ["service_spec.yaml"]
    assert yaml.safe_load(bundle.specs["service_spec.yaml"])["spec"]["containers"]
    sql = bundle.deploy_sql
    assert "CREATE SERVICE IF NOT EXISTS GLOVEBOX_SNOW" in sql
    assert "EXTERNAL_ACCESS_INTEGRATIONS = (ALLOWED_ENDPOINTS)" in sql
    assert "CREATE IMAGE REPOSITORY IF NOT EXISTS GLOVEBOX_DB.PUBLIC.IMAGES;" in sql
    assert "/glovebox_db/public/images/glovebox-harness:latest" in sql


@pytest.mark.parametrize(
    ("image_repository", "expected_sql", "expected_image"),
    [
        (
            "/GLOVEBOX_DB/GLOVEBOX_SCHEMA/GLOVEBOX_IMAGES",
            "GLOVEBOX_DB.GLOVEBOX_SCHEMA.GLOVEBOX_IMAGES",
            "/glovebox_db/glovebox_schema/glovebox_images/glovebox-harness:latest",
        ),
        (
            "GLOVEBOX_DB.GLOVEBOX_SCHEMA.GLOVEBOX_IMAGES",
            "GLOVEBOX_DB.GLOVEBOX_SCHEMA.GLOVEBOX_IMAGES",
            "/glovebox_db/glovebox_schema/glovebox_images/glovebox-harness:latest",
        ),
    ],
)
def test_image_repository_accepts_spcs_path_and_dot_forms(
    image_repository: str, expected_sql: str, expected_image: str
) -> None:
    parsed = manifest(snowflake_manifest({"imageRepository": image_repository}))
    bundle = render_spcs_bundle(parsed, "snow")

    harness = yaml.safe_load(bundle.specs["harness_spec.yaml"])
    assert harness["spec"]["containers"][0]["image"] == expected_image
    assert f"CREATE IMAGE REPOSITORY IF NOT EXISTS {expected_sql};" in bundle.deploy_sql
    assert f"GRANT READ ON IMAGE REPOSITORY {expected_sql} TO ROLE" in bundle.deploy_sql


@pytest.mark.parametrize(
    "image_repository",
    [
        "/GLOVEBOX_DB//GLOVEBOX_IMAGES",
        "/GLOVEBOX_DB/GLOVEBOX_SCHEMA/GLOVEBOX_IMAGES/EXTRA",
        "GLOVEBOX_DB..GLOVEBOX_IMAGES",
        "/GLOVEBOX_DB/GLOVEBOX_SCHEMA/BAD-REPO",
    ],
)
def test_image_repository_rejects_unsafe_or_malformed_segments(image_repository: str) -> None:
    parsed = manifest(snowflake_manifest({"imageRepository": image_repository}))
    with pytest.raises(ValueError, match="imageRepository|image repository segment"):
        render_spcs_bundle(parsed, "snow")


def test_render_rejects_missing_and_non_snowflake_profiles() -> None:
    parsed = manifest(snowflake_manifest())
    with pytest.raises(ValueError, match="Profile not found"):
        render_spcs_bundle(parsed, "missing")
    parsed.profiles["local"] = parsed.profiles["snow"].model_copy(update={"engine": "duckdb"})
    with pytest.raises(ValueError, match="requires a snowflake profile"):
        render_spcs_bundle(parsed, "local")


def test_detect_spcs_environment_never_leaks_token_contents(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("super-secret-token", encoding="utf-8")
    env = {"SNOWFLAKE_HOST": "example.snowflakecomputing.com", "SNOWFLAKE_ACCOUNT": "acct"}
    detected = detect_spcs_environment(env=env, token_path=token)
    assert detected == {
        "in_spcs": True,
        "snowflake_host": "example.snowflakecomputing.com",
        "snowflake_account": "acct",
        "token_present": True,
    }
    assert "super-secret-token" not in json.dumps(detected)


def test_snowflake_adapter_plan_mentions_spcs_oauth_topology_and_task() -> None:
    parsed = manifest(snowflake_manifest({"topology": "two-service"}))
    adapter = SnowflakeEngineAdapter(parsed.profiles["snow"], run_id="abc")
    provision = "\n".join(adapter.plan_provision())
    sweep = "\n".join(adapter.plan_orphan_sweep("CLONE_SANDBOX_", 90))
    assert "/snowflake/session/token" in provision
    assert "topology=two-service" in provision
    assert "Snowflake TASK" in sweep


def write_manifest(path: Path, data: dict) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_spcs_render_cli_writes_out_dir(tmp_path: Path, capsys) -> None:
    manifest_path = write_manifest(tmp_path / "glovebox.yaml", snowflake_manifest({}))
    out_dir = tmp_path / "rendered"
    result = main(
        ["spcs", "render", str(manifest_path), "--profile", "snow", "--out-dir", str(out_dir)]
    )
    assert result == 0
    output = capsys.readouterr().out
    assert str(out_dir / "harness_spec.yaml") in output
    assert str(out_dir / "sandbox_spec.yaml") in output
    assert str(out_dir / "deploy.sql") in output
    assert yaml.safe_load((out_dir / "harness_spec.yaml").read_text())
    assert "EXECUTE JOB SERVICE" in (out_dir / "deploy.sql").read_text()


def test_spcs_render_cli_prints_stdout(tmp_path: Path, capsys) -> None:
    manifest_path = write_manifest(tmp_path / "glovebox.yaml", snowflake_manifest({}))
    assert main(["spcs", "render", str(manifest_path), "--profile", "snow"]) == 0
    output = capsys.readouterr().out
    assert "--- harness_spec.yaml ---" in output
    assert "--- sandbox_spec.yaml ---" in output
    assert "--- deploy.sql ---" in output


def test_selftest_allows_spcs_environment_but_rejects_static_snowflake_key(monkeypatch) -> None:
    for key in ("SNOWFLAKE_PRIVATE_KEY", "SNOWFLAKE_PASSWORD"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SNOWFLAKE_HOST", "example.snowflakecomputing.com")
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "acct")
    assert main(["selftest", "--json"]) == 0
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY", "present")
    assert main(["selftest", "--json"]) == 1
