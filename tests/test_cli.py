from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from glovebox.cli import main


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


def bigquery_manifest_data() -> dict:
    data = manifest_data()
    data["profiles"]["local"] = {
        "engine": "bigquery",
        "mode": "clone",
        "network": "none",
        "auth": "host-broker",
        "targetNamespace": "sandbox_cli",
        "ttlMinutes": 30,
        "engineOptions": {"project": "test-project", "location": "US"},
    }
    return data


def test_validate_success(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "glovebox.yaml")
    assert main(["validate", str(manifest)]) == 0
    assert "manifest valid" in capsys.readouterr().out


def test_validate_failure_exits_nonzero(tmp_path: Path, capsys) -> None:
    invalid = manifest_data()
    invalid["profiles"]["local"]["engine"] = "invalid"
    manifest = write_manifest(tmp_path / "bad.yaml", invalid)
    assert main(["validate", str(manifest)]) == 1
    assert "Invalid Glovebox manifest" in capsys.readouterr().err


def test_info_prints_profiles_features_clock_and_gates(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "glovebox.yaml")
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
    manifest = write_manifest(tmp_path / "glovebox.yaml")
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
    assert (tmp_path / "glovebox.yaml").is_file()
    assert main(["validate", str(tmp_path / "glovebox.yaml")]) == 0
    output = capsys.readouterr().out
    assert "created glovebox.yaml" in output
    assert "manifest valid" in output
    generated = yaml.safe_load((tmp_path / "glovebox.yaml").read_text(encoding="utf-8"))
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
    manifest = write_manifest(tmp_path / "glovebox.yaml", cli_agents_manifest_data())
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
    manifest = write_manifest(tmp_path / "glovebox.yaml", cli_agents_manifest_data())
    assert main(["plan", str(manifest), "--profile", "local"]) == 0
    output = capsys.readouterr().out
    assert "agents:" in output
    assert "topology: dual-layer" in output
    assert "director: model=frontier-director" in output
    assert "- retriever: model=fast-worker" in output


def test_prompt_prints_resolved_director_prompt(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "glovebox.yaml", cli_agents_manifest_data())
    assert main(["prompt", str(manifest), "--role", "director"]) == 0
    output = capsys.readouterr().out
    assert output.startswith("# Glovebox Director")
    assert "sandbox `cli-test`" in output
    assert "Director CLI override." in output
    assert "{{sandbox_name}}" not in output


def test_prompt_prints_resolved_worker_prompt(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "glovebox.yaml", cli_agents_manifest_data())
    assert main(["prompt", str(manifest), "--role", "worker:retriever"]) == 0
    output = capsys.readouterr().out
    assert output.startswith("# Glovebox Retriever Worker")
    assert "sandbox `cli-test`" in output


def test_prompt_unknown_role_exits_nonzero(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "glovebox.yaml", cli_agents_manifest_data())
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
        "GLOVEBOX_SIGNING_KEY",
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


def test_selftest_checks_home_credentials_only_when_required(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    home = tmp_path / "home"
    credential_file = home / ".aws" / "credentials"
    credential_file.parent.mkdir(parents=True)
    credential_file.write_text("fake credentials", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GLOVEBOX_IN_SANDBOX", raising=False)
    monkeypatch.delenv("GLOVEBOX_SELFTEST_CLEAN_HOME", raising=False)
    import glovebox.cli as cli

    monkeypatch.setattr(cli, "is_sandbox_container", lambda: False)

    assert main(["selftest", "--json"]) == 0
    local_result = __import__("json").loads(capsys.readouterr().out)
    assert "credential_files" not in local_result["checks"]

    assert main(["selftest", "--require-clean-home", "--json"]) == 1
    required_result = __import__("json").loads(capsys.readouterr().out)
    assert required_result["checks"]["credential_files"] is False


def test_selftest_clean_home_environment_and_sandbox_switches(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GLOVEBOX_SELFTEST_CLEAN_HOME", "1")
    monkeypatch.delenv("GLOVEBOX_IN_SANDBOX", raising=False)
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)

    import glovebox.cli as cli

    assert main(["selftest", "--json"]) == 0
    assert "credential_files" in __import__("json").loads(capsys.readouterr().out)["checks"]
    monkeypatch.delenv("GLOVEBOX_SELFTEST_CLEAN_HOME")
    monkeypatch.setattr(cli, "is_sandbox_container", lambda: True)
    assert main(["selftest", "--json"]) == 0
    assert "credential_files" in __import__("json").loads(capsys.readouterr().out)["checks"]


def test_verify_markdown_writes_bundle_and_receipts(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(
        tmp_path / "glovebox.yaml",
        {
            **manifest_data(),
            "verify": [],
        },
    )
    artifacts = tmp_path / "artifacts"
    assert (
        main(
            [
                "verify",
                str(manifest),
                "--format",
                "markdown",
                "--workspace",
                str(tmp_path),
                "--artifacts",
                str(artifacts),
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "Glovebox verification: PASS" in output
    assert (artifacts / "receipts" / "bundle.json").is_file()


def test_verify_auto_attaches_v04_settlement_fields_and_passes_strict_verify_bundle(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import subprocess
    from datetime import UTC, datetime

    from glovebox.audit_chain import append_chained_audit_entry
    from glovebox.collectors import build_snapshot_attestation, write_snapshot_attestation
    from glovebox.manifest import UpstreamSnapshot
    from glovebox.protocols.snapshot import SnapshotArtifact
    from glovebox.receipts import verify_bundle

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "models").mkdir()
    (repo / "models" / "orders.sql").write_text("select 1\n", encoding="utf-8")
    manifest = write_manifest(
        repo / "glovebox.yaml",
        {**manifest_data(), "verify": []},
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    (repo / "models" / "orders.sql").write_text("select 2\n", encoding="utf-8")

    artifacts = tmp_path / "artifacts"
    audit_log = artifacts / "tool-audit.jsonl"
    append_chained_audit_entry(audit_log, {"tool": "run_transform", "ok": True})

    fixtures = tmp_path / "fixtures"
    snap_dir = fixtures / "snapshots" / "dbt"
    snap_dir.mkdir(parents=True)
    manifest_json = snap_dir / "manifest.json"
    manifest_json.write_text('{"nodes":{}}', encoding="utf-8")
    snap = UpstreamSnapshot.model_validate(
        {
            "id": "dbt-master-baseline",
            "source": "dbt-artifacts",
            "mountPath": "/fixtures/snapshots/dbt",
            "maxStalenessSeconds": 3600,
        }
    )
    att = build_snapshot_attestation(
        snap,
        [
            SnapshotArtifact(
                snapshot_id="dbt-master-baseline",
                source="dbt-artifacts",
                path=manifest_json,
                collected_at=datetime.now(UTC),
                metadata={},
            )
        ],
    )
    write_snapshot_attestation(snap_dir, att)

    monkeypatch.setenv("TEST_GB_KEY", "super-secret-key")
    rc = main(
        [
            "verify",
            str(manifest),
            "--workspace",
            str(repo),
            "--fixtures",
            str(fixtures),
            "--artifacts",
            str(artifacts),
            "--sign-key-env",
            "TEST_GB_KEY",
            "--attest-runtime",
            "--outer-sandbox",
            "docker",
            "--outer-sandbox-version",
            "0.52.0",
            "--image-digest",
            "sha256:abc123",
            "--emit-patch",
            "--emit-check",
        ]
    )
    assert rc == 0
    capsys.readouterr()

    bundle_path = artifacts / "receipts" / "bundle.json"
    patch_path = artifacts / "change.patch"
    verdict = verify_bundle(
        bundle_path,
        secret_key="super-secret-key",
        min_outer_sandbox_version="0.51.0",
        required_image_digest="sha256:abc123",
        patch_path=patch_path,
        writable_paths=["models/**"],
        enforce_patch_airlock=True,
        audit_log_path=audit_log,
        require_audit_chain=True,
        max_snapshot_age_seconds=3600,
        require_snapshot_attestations=True,
        snapshot_base_dir=snap_dir,
    )
    assert verdict.passed, verdict.errors


def test_lock_check_uses_manifest_files_and_cli_overrides(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import glovebox.lockcheck

    calls = {}

    def fake_lock_check(repo_dir, files, base_ref="main", mode="strict"):
        calls.update(repo_dir=repo_dir, files=files, base_ref=base_ref, mode=mode)
        return SimpleNamespace(
            passed=True, summary="No lockfile drift", checked_files=[], mode=mode
        )

    monkeypatch.setattr(glovebox.lockcheck, "run_lock_check", fake_lock_check)
    data = manifest_data()
    data["lockCheck"] = {"enabled": True, "mode": "warn", "baseRef": "trunk", "files": ["uv.lock"]}
    manifest = write_manifest(tmp_path / "glovebox.yaml", data)
    assert main(["lock-check", str(manifest), "--repo-dir", str(tmp_path)]) == 0
    assert calls["files"] == ["uv.lock"]
    assert calls["base_ref"] == "trunk"
    assert calls["mode"] == "warn"
    assert "No lockfile drift" in capsys.readouterr().out


def test_sweep_defaults_to_dry_run(tmp_path: Path, capsys) -> None:
    data = manifest_data()
    data["profiles"]["local"]["orphanSweep"] = {
        "enabled": True,
        "namespacePrefix": "tmp_",
        "maxAgeMinutes": 30,
    }
    manifest = write_manifest(tmp_path / "glovebox.yaml", data)
    assert main(["sweep", str(manifest), "--profile", "local"]) == 0
    output = capsys.readouterr().out
    assert "prefix tmp_" in output
    assert "dry-run only" in output


def test_session_handoff_emits_patch_and_markdown(tmp_path: Path, monkeypatch, capsys) -> None:
    from glovebox.sessions import SessionChainManager

    def fake_emit(self, base_ref="HEAD", out_path=None):
        target = out_path or self._configured_path(self.config.change_patch_path, "change.patch")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
        self.last_patch_sha256 = "empty-patch"
        return target

    monkeypatch.setattr(SessionChainManager, "emit_change_patch", fake_emit)
    manifest = write_manifest(tmp_path / "glovebox.yaml", manifest_data())
    artifacts = tmp_path / "artifacts"
    assert (
        main(
            [
                "session",
                "handoff",
                str(manifest),
                "--workspace",
                str(tmp_path),
                "--artifacts",
                str(artifacts),
                "--goal",
                "Review the change",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "change patch:" in output
    assert "handoff:" in output
    assert (artifacts / "change.patch").is_file()
    assert "Review the change" in (artifacts / "handoff.md").read_text(encoding="utf-8")


def test_hold_shows_local_adapter_plan(tmp_path: Path, capsys) -> None:
    manifest = write_manifest(tmp_path / "glovebox.yaml")
    assert (
        main(
            [
                "hold",
                str(manifest),
                "--profile",
                "local",
                "--run-id",
                "review-1",
                "--retain-hours",
                "24",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "run=review-1" in output
    assert "does not support retention holds" in output


def test_snapshot_pull_uses_configured_local_dbt_artifacts(tmp_path: Path, capsys) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "manifest.json").write_text('{"nodes": {}}', encoding="utf-8")
    data = manifest_data()
    data["upstreamSnapshots"] = [
        {
            "id": "dbt-state",
            "source": "dbt-artifacts",
            "mountPath": "/fixtures/dbt",
            "artifacts": ["manifest.json"],
            "config": {"sourceDir": str(source)},
        }
    ]
    manifest = write_manifest(tmp_path / "glovebox.yaml", data)
    output_dir = tmp_path / "snapshots"
    assert (
        main(["snapshot", "pull", str(manifest), "--out-dir", str(output_dir), "--id", "dbt-state"])
        == 0
    )
    output = capsys.readouterr().out
    assert str(output_dir / "dbt-state" / "manifest.json") in output
    assert (output_dir / "dbt-state" / "manifest.json").read_text(
        encoding="utf-8"
    ) == '{"nodes": {}}'


def test_cli_host_executor_opt_in_binds_only_when_requested(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import glovebox.adapters as adapters
    import glovebox.cli as cli

    calls = []

    class FakeExecutor:
        def __init__(self, *, project=None, location=None):
            calls.append(("construct", project, location))

        def provision_family(self, datasets, **kwargs):
            calls.append(("provision", datasets, kwargs))
            return []

        def teardown_family(self, datasets, **kwargs):
            calls.append(("teardown", datasets, kwargs))
            return []

        def hold_family(self, datasets, **kwargs):
            calls.append(("hold", datasets, kwargs))
            return []

        def sweep_orphans(self, prefix, max_age, **kwargs):
            calls.append(("sweep", prefix, max_age, kwargs))
            return {"deleted": []}

    class DummyMcpServer:
        instances = []

        def __init__(self, broker, role=None):
            self.broker = broker
            self.role = role
            self.instances.append(self)

        def serve_stdio(self):
            return None

        def serve_uds(self, _path):
            return None

    monkeypatch.setattr(adapters, "BigQueryExecutor", FakeExecutor)
    monkeypatch.setattr(cli, "GloveboxMcpServer", DummyMcpServer)
    monkeypatch.delenv("GLOVEBOX_HOST_EXECUTOR", raising=False)
    monkeypatch.delenv("GLOVEBOX_IN_SANDBOX", raising=False)
    manifest = write_manifest(tmp_path / "bigquery.yaml", bigquery_manifest_data())

    # The default remains unbound and does not construct an executor.
    assert main(["up", str(manifest)]) == 1
    assert calls == []
    assert "cannot provision" in capsys.readouterr().err

    assert main(["up", str(manifest), "--host-executor"]) == 0
    assert main(["down", str(manifest), "--host-executor"]) == 0
    assert (
        main(
            [
                "hold",
                str(manifest),
                "--profile",
                "local",
                "--run-id",
                "review-1",
                "--retain-hours",
                "12",
                "--host-executor",
            ]
        )
        == 0
    )
    assert main(["sweep", str(manifest), "--profile", "local", "--execute", "--host-executor"]) == 0
    monkeypatch.setenv("GLOVEBOX_HOST_EXECUTOR", " yes ")
    assert main(["mcp", str(manifest), "--transport", "uds"]) == 0
    assert DummyMcpServer.instances[-1].broker.engine_adapter.executor is not None
    monkeypatch.delenv("GLOVEBOX_HOST_EXECUTOR")
    assert main(["run", str(manifest), "--goal", "inspect", "--dry-run", "--host-executor"]) == 0
    assert calls[0] == ("construct", "test-project", "US")
    assert {item[0] for item in calls} >= {"provision", "teardown", "hold", "sweep"}


@pytest.mark.parametrize(
    ("command", "arguments"),
    [
        ("up", []),
        ("down", []),
        ("hold", ["--profile", "local", "--run-id", "review-1", "--retain-hours", "12"]),
        ("sweep", ["--profile", "local"]),
        ("mcp", []),
        ("run", ["--goal", "inspect", "--dry-run"]),
    ],
)
@pytest.mark.parametrize("opt_in", ["flag", "environment"])
def test_cli_host_executor_refuses_sandbox_container(
    tmp_path: Path, monkeypatch, capsys, command: str, arguments: list[str], opt_in: str
) -> None:
    manifest = write_manifest(tmp_path / "bigquery.yaml", bigquery_manifest_data())
    monkeypatch.setenv("GLOVEBOX_IN_SANDBOX", "1")
    monkeypatch.delenv("GLOVEBOX_HOST_EXECUTOR", raising=False)
    invocation = [command, str(manifest), *arguments]
    if opt_in == "flag":
        invocation.append("--host-executor")
    else:
        monkeypatch.setenv("GLOVEBOX_HOST_EXECUTOR", "true")
    assert main(invocation) == 1
    assert "Refusing --host-executor" in capsys.readouterr().err


def clear_selftest_environment(monkeypatch) -> None:
    import glovebox.cli as cli

    for key in (*cli.FORBIDDEN_CREDENTIAL_ENV_VARS, *cli.FORBIDDEN_SANDBOX_ENV_VARS):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("GLOVEBOX_IN_SANDBOX", raising=False)
    monkeypatch.delenv("GLOVEBOX_SELFTEST_CLEAN_HOME", raising=False)
    monkeypatch.setattr(cli, "is_sandbox_container", lambda: False)


def selftest_json(capsys) -> dict:
    return __import__("json").loads(capsys.readouterr().out)


@pytest.mark.parametrize("env_key", ["SSH_AUTH_SOCK", "GITHUB_TOKEN"])
def test_selftest_clean_home_rejects_sandbox_credential_environment(
    tmp_path: Path, monkeypatch, capsys, env_key: str
) -> None:
    clear_selftest_environment(monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(env_key, "present")

    assert main(["selftest", "--require-clean-home", "--json"]) == 1
    assert selftest_json(capsys)["checks"]["credential_environment"] is False


def test_selftest_clean_home_rejects_ssh_private_key(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    clear_selftest_environment(monkeypatch)
    ssh_dir = tmp_path / "home" / ".ssh"
    ssh_dir.mkdir(parents=True)
    (ssh_dir / "id_ed25519").write_text("fake private key", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    assert main(["selftest", "--require-clean-home", "--json"]) == 1
    assert selftest_json(capsys)["checks"]["credential_files"] is False


def test_selftest_normal_host_ignores_ssh_auth_sock(monkeypatch, capsys) -> None:
    clear_selftest_environment(monkeypatch)
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")

    assert main(["selftest", "--json"]) == 0
    result = selftest_json(capsys)
    assert result["checks"]["credential_environment"] is True
    assert "credential_files" not in result["checks"]


class FakeUdpSocket:
    def __init__(self, fail: bool) -> None:
        self.fail = fail

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def settimeout(self, _timeout: float) -> None:
        return None

    def connect(self, _address) -> None:
        if self.fail:
            raise OSError("network unreachable")

    def send(self, _payload: bytes) -> int:
        if self.fail:
            raise OSError("network unreachable")
        return 1


class FakeTcpConnection:
    def close(self) -> None:
        return None


def patch_network(monkeypatch, *, dns_fail: bool, tcp_fail: bool, udp_fail: bool) -> None:
    import glovebox.cli as cli

    def getaddrinfo(*_args):
        if dns_fail:
            raise OSError("dns blocked")
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    def create_connection(*_args, **_kwargs):
        if tcp_fail:
            raise OSError("tcp blocked")
        return FakeTcpConnection()

    monkeypatch.setattr(cli.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(cli.socket, "create_connection", create_connection)
    monkeypatch.setattr(
        cli.socket,
        "socket",
        lambda *_args: FakeUdpSocket(udp_fail),
    )


def test_selftest_require_no_network_passes_when_dns_tcp_udp_fail(
    monkeypatch, capsys
) -> None:
    clear_selftest_environment(monkeypatch)
    patch_network(monkeypatch, dns_fail=True, tcp_fail=True, udp_fail=True)

    assert main(["selftest", "--require-no-network", "--json"]) == 0
    assert selftest_json(capsys)["checks"]["no_network_egress"] is True


@pytest.mark.parametrize(
    ("dns_fail", "tcp_fail", "udp_fail"),
    [
        (False, True, True),
        (True, False, True),
        (True, True, False),
    ],
)
def test_selftest_require_no_network_fails_when_any_egress_succeeds(
    monkeypatch, capsys, dns_fail: bool, tcp_fail: bool, udp_fail: bool
) -> None:
    clear_selftest_environment(monkeypatch)
    patch_network(monkeypatch, dns_fail=dns_fail, tcp_fail=tcp_fail, udp_fail=udp_fail)

    assert main(["selftest", "--require-no-network", "--json"]) == 1
    assert selftest_json(capsys)["checks"]["no_network_egress"] is False


def run_hardened_selftest(tmp_path: Path, monkeypatch, capsys, content: str | None) -> dict:
    import glovebox.cli as cli

    clear_selftest_environment(monkeypatch)
    status = tmp_path / "status"
    if content is not None:
        status.write_text(content, encoding="utf-8")
    real_check = cli._check_hardened_proc
    monkeypatch.setattr(cli, "_check_hardened_proc", lambda: real_check(status))

    exit_code = main(["selftest", "--require-hardened-proc", "--json"])
    result = selftest_json(capsys)
    result["exit_code"] = exit_code
    return result


def test_selftest_require_hardened_proc_passes_on_hardened_linux_status(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    result = run_hardened_selftest(
        tmp_path,
        monkeypatch,
        capsys,
        "Name:\tglovebox\nNoNewPrivs:\t1\nCapEff:\t0000000000000000\n",
    )
    assert result["exit_code"] == 0
    assert result["checks"]["hardened_proc"] is True


@pytest.mark.parametrize(
    "content",
    [
        "NoNewPrivs:\t0\nCapEff:\t0000000000000000\n",
        "NoNewPrivs:\t1\nCapEff:\t0000000000000001\n",
        None,
    ],
)
def test_selftest_require_hardened_proc_fails_when_unhardened_or_missing(
    tmp_path: Path, monkeypatch, capsys, content: str | None
) -> None:
    result = run_hardened_selftest(tmp_path, monkeypatch, capsys, content)
    assert result["exit_code"] == 1
    assert result["checks"]["hardened_proc"] is False
