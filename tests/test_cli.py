from pathlib import Path

import yaml

from cleanroom.cli import main


def manifest_data() -> dict:
    return {
        "specVersion": "v1alpha1",
        "name": "cli-test",
        "defaultProfile": "local",
        "runtime": {"features": ["dbt-core", "sqlfluff"]},
        "time": {"asOf": "2024-01-01T00:00:00Z", "timezone": "UTC", "ticks": []},
        "upstreamSnapshots": [
            {
                "id": "airflow-context",
                "source": "airflow-runs",
                "mountPath": "/fixtures/snapshots/airflow",
            }
        ],
        "toolPolicy": {
            "mode": "governed-tools-only",
            "allowRawSql": False,
            "allowLiveUpstreamApis": False,
            "allowedAgentTools": ["inspect_upstream_snapshot", "run_tests"],
        },
        "profiles": {
            "local": {
                "engine": "duckdb",
                "mode": "hermetic",
                "network": "none",
                "auth": "none",
            }
        },
        "verify": [{"type": "pytest", "name": "unit tests"}],
    }


def write_manifest(path: Path, data: dict | None = None) -> Path:
    path.write_text(yaml.safe_dump(data or manifest_data(), sort_keys=False), encoding="utf-8")
    return path


def test_validate_success(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "cleanroom.yaml")
    assert main(["validate", str(manifest)]) == 0
    assert "manifest valid" in capsys.readouterr().out


def test_validate_failure_exits_nonzero(tmp_path: Path, capsys) -> None:
    invalid = manifest_data()
    invalid["profiles"]["local"]["engine"] = "invalid"
    manifest = write_manifest(tmp_path / "bad.yaml", invalid)
    assert main(["validate", str(manifest)]) == 1
    assert "Invalid Clean Room manifest" in capsys.readouterr().err


def test_info_prints_profiles_features_clock_and_gates(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "cleanroom.yaml")
    assert main(["info", str(manifest)]) == 0
    output = capsys.readouterr().out
    assert "dbt-core" in output
    assert "local: engine=duckdb mode=hermetic" in output
    assert "logicalClock: asOf=2024-01-01" in output
    assert "airflow-context: source=airflow-runs" in output
    assert "mountPath=/fixtures/snapshots/airflow readOnly=true" in output
    assert "mode: governed-tools-only" in output
    assert "allowRawSql: false" in output
    assert "allowLiveUpstreamApis: false" in output
    assert "inspect_upstream_snapshot" in output
    assert "unit tests (pytest)" in output


def test_plan_prints_lifecycle_for_selected_profile(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "cleanroom.yaml")
    assert main(["plan", str(manifest), "--profile", "local"]) == 0
    output = capsys.readouterr().out
    assert "lifecycle plan for profile 'local'" in output
    assert "harness-owned pre-launch/teardown steps:" in output
    assert "pull 1 read-only upstream snapshots" in output
    assert "provision duckdb carve-out in hermetic mode" in output
    assert "apply security, network, credential, and resource guardrails" in output
    assert "schedule orphan sweep" in output
    assert "agent governed tool boundary:" in output
    assert "evaluate 1 verification gates" in output


def test_init_writes_valid_template(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["init", "--name", "generated-sandbox"]) == 0
    assert (tmp_path / "cleanroom.yaml").is_file()
    assert main(["validate", str(tmp_path / "cleanroom.yaml")]) == 0
    output = capsys.readouterr().out
    assert "created cleanroom.yaml" in output
    assert "manifest valid" in output
    generated = yaml.safe_load((tmp_path / "cleanroom.yaml").read_text(encoding="utf-8"))
    assert generated["toolPolicy"] == {
        "mode": "governed-tools-only",
        "allowRawSql": False,
        "allowLiveUpstreamApis": False,
    }


def cli_agents_manifest_data() -> dict:
    data = manifest_data()
    data["agents"] = {
        "topology": "dual-layer",
        "director": {
            "model": "frontier-director",
            "operations": ["plan", "read", "review", "delegate"],
            "allowedTools": ["inspect_upstream_snapshot", "run_tests"],
            "writablePaths": [],
            "prompt": {
                "base": "builtin://director",
                "mode": "append",
                "inline": "Director CLI override.",
            },
        },
        "workers": {
            "retriever": {
                "model": "fast-worker",
                "operations": ["retrieve", "read"],
                "allowedTools": ["inspect_upstream_snapshot"],
                "writablePaths": [],
                "prompt": {"base": "builtin://worker-retriever"},
            }
        },
    }
    return data


def test_info_prints_dual_layer_agents(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "cleanroom.yaml", cli_agents_manifest_data())
    assert main(["info", str(manifest)]) == 0
    output = capsys.readouterr().out
    assert "agents:" in output
    assert "topology: dual-layer" in output
    assert "director: model=frontier-director" in output
    assert "operations=plan,read,review,delegate" in output
    assert "- retriever: model=fast-worker" in output
    assert "operations=retrieve,read" in output
    assert "writablePaths=none" in output


def test_plan_prints_dual_layer_agents(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "cleanroom.yaml", cli_agents_manifest_data())
    assert main(["plan", str(manifest), "--profile", "local"]) == 0
    output = capsys.readouterr().out
    assert "agents:" in output
    assert "topology: dual-layer" in output
    assert "director: model=frontier-director" in output
    assert "- retriever: model=fast-worker" in output


def test_prompt_prints_resolved_director_prompt(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "cleanroom.yaml", cli_agents_manifest_data())
    assert main(["prompt", str(manifest), "--role", "director"]) == 0
    output = capsys.readouterr().out
    assert output.startswith("# Clean Room Director")
    assert "sandbox `cli-test`" in output
    assert "Director CLI override." in output
    assert "{{sandbox_name}}" not in output


def test_prompt_prints_resolved_worker_prompt(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "cleanroom.yaml", cli_agents_manifest_data())
    assert main(["prompt", str(manifest), "--role", "worker:retriever"]) == 0
    output = capsys.readouterr().out
    assert output.startswith("# Clean Room Retriever Worker")
    assert "sandbox `cli-test`" in output


def test_prompt_unknown_role_exits_nonzero(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "cleanroom.yaml", cli_agents_manifest_data())
    assert main(["prompt", str(manifest), "--role", "worker:missing"]) == 1
    assert "Unknown worker role" in capsys.readouterr().err


def test_selftest_passes_and_json_reports_checks(monkeypatch, capsys) -> None:
    for key in (
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "SNOWFLAKE_PRIVATE_KEY",
        "SNOWFLAKE_PASSWORD",
        "DATABRICKS_TOKEN",
        "AIRFLOW_API_TOKEN",
        "DBT_CLOUD_API_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    assert main(["selftest", "--json"]) == 0
    output = __import__("json").loads(capsys.readouterr().out)
    assert output["passed"] is True
    assert output["checks"]["duckdb_lockdown"] is True


def test_selftest_fails_closed_on_forbidden_environment_key(monkeypatch, capsys) -> None:
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "present")
    assert main(["selftest"]) == 1
    assert "FAIL credential_environment" in capsys.readouterr().out
