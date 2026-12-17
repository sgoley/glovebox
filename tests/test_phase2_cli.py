"""Phase 2 CLI, adapter factory, and top-level export tests."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

import glovebox
from glovebox.adapters import (
    DatabricksExecutor,
    SnowflakeExecutor,
    get_engine_adapter,
)
from glovebox.audit_chain import append_chained_audit_entry, read_audit_chain_head
from glovebox.cli import main
from glovebox.collectors import build_snapshot_attestation
from glovebox.manifest import Profile
from glovebox.protocols.snapshot import SnapshotArtifact
from glovebox.receipts import (
    ChangeBundle,
    ExecutionReceipt,
    collect_runtime_attestation,
    sign_bundle,
)
from glovebox.runtime_loop import AgentTurnAction


def _manifest_dict() -> dict[str, Any]:
    return {
        "specVersion": "v1alpha1",
        "name": "phase2-cli-test",
        "defaultProfile": "local",
        "runtime": {
            "base": "ghcr.io/example/glovebox:test",
            "features": ["dbt-core"],
        },
        "toolPolicy": {
            "mode": "governed-tools-only",
            "allowRawSql": False,
            "allowLiveUpstreamApis": False,
            "allowedAgentTools": ["inspect_upstream_snapshot", "run_tests"],
        },
        "sessions": {
            "mode": "single",
            "protectedPaths": ["secrets/**"],
            "allowProtectedPaths": [],
        },
        "agents": {
            "topology": "dual-layer",
            "director": {
                "model": "gpt-4o-mini",
                "operations": ["plan", "read", "review", "delegate"],
                "allowedTools": ["inspect_upstream_snapshot", "run_tests"],
                "writablePaths": ["models/**"],
            },
            "workers": {},
        },
        "profiles": {
            "local": {
                "engine": "duckdb",
                "mode": "hermetic",
                "network": "none",
                "auth": "none",
            }
        },
        "verify": [],
    }


def _write_manifest(path: Path, data: dict[str, Any] | None = None) -> Path:
    path.write_text(yaml.safe_dump(data or _manifest_dict(), sort_keys=False), encoding="utf-8")
    return path


def _build_signed_bundle(
    tmp_path: Path,
    *,
    signing_key: str = "phase2-secret-key",
    changed_paths: list[str] | None = None,
    with_runtime_attestation: bool = True,
) -> tuple[Path, Path]:
    audit_log = tmp_path / "artifacts" / "tool-audit.jsonl"
    append_chained_audit_entry(
        audit_log,
        {
            "run_id": "run-p2-1",
            "actor": "director",
            "tool": "inspect_upstream_snapshot",
            "allowed": True,
            "success": True,
        },
    )
    append_chained_audit_entry(
        audit_log,
        {
            "run_id": "run-p2-1",
            "actor": "worker:builder",
            "tool": "run_tests",
            "allowed": True,
            "success": True,
        },
    )
    chain_root, entry_count = read_audit_chain_head(audit_log)

    snap_file = tmp_path / "fixtures" / "customers.parquet"
    snap_file.parent.mkdir(parents=True, exist_ok=True)
    snap_file.write_bytes(b"parquet-bytes")
    from glovebox.manifest import UpstreamSnapshot

    snap = UpstreamSnapshot.model_validate(
        {
            "id": "seeded-fixtures",
            "source": "custom",
            "mountPath": "/fixtures",
            "maxStalenessSeconds": 3600,
        }
    )
    snap_att = build_snapshot_attestation(
        snap,
        [
            SnapshotArtifact(
                snapshot_id="seeded-fixtures",
                source="custom",
                path=snap_file,
                collected_at=datetime.now(UTC),
                metadata={},
            )
        ],
    )

    receipt = ExecutionReceipt(
        receipt_id="rcpt-1",
        invocation_id="run-p2-1",
        tool_name="run-verification-gate",
        gate_type="pytest",
        status="passed",
        target_assets=["models/orders.sql"],
        summary="all tests passed",
        git_commit_sha="deadbeef1234",
        git_tree_sha="cafebabe5678",
        cost_summary={"bytes_billed": 1024},
    )
    runtime_att = (
        collect_runtime_attestation(
            outer_sandbox="docker",
            outer_sandbox_version="0.52.0",
            image_digest="sha256:pinned123",
            selftest_checks={"no_network_egress": True},
        )
        if with_runtime_attestation
        else {}
    )
    bundle = ChangeBundle(
        target_assets=["models/orders.sql"],
        receipts=[receipt],
        git_commit_sha="deadbeef1234",
        git_tree_sha="cafebabe5678",
        cost_summary={"bytes_billed": 1024},
        runtime_attestation=runtime_att,
        audit_chain_root=chain_root,
        audit_entry_count=entry_count,
        snapshot_attestations=[snap_att],
        changed_paths=changed_paths if changed_paths is not None else ["models/orders.sql"],
    )
    sign_bundle(bundle, signing_key)
    bundle_path = tmp_path / "artifacts" / "change-bundle.json"
    bundle.write(bundle_path)
    return bundle_path, audit_log


# ---------------------------------------------------------------------------
# Package exports
# ---------------------------------------------------------------------------


def test_top_level_package_exports_phase2_symbols() -> None:
    expected = [
        "SandboxRuntimeKind",
        "detect_container_runtime",
        "LaunchConfig",
        "LaunchResult",
        "build_container_command",
        "HostBrokerBridge",
        "UnixSocketBrokerClient",
        "SandboxLauncher",
        "SnowflakeExecutor",
        "DatabricksExecutor",
        "PiiColumnRule",
        "ForeignKeyRelation",
        "DeterministicSanitizer",
        "FixtureSeeder",
        "OpenAICompatibleDriver",
        "GeminiDriver",
        "resolve_agent_driver",
        "InspectionReport",
        "inspect_bundle",
        "inspect_audit_log",
        "format_inspection_report",
    ]
    for symbol in expected:
        assert hasattr(glovebox, symbol), f"glovebox missing export: {symbol}"
        assert symbol in glovebox.__all__, f"glovebox.__all__ missing: {symbol}"


# ---------------------------------------------------------------------------
# Adapter factory wiring
# ---------------------------------------------------------------------------


def test_get_engine_adapter_binds_snowflake_and_databricks_executors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GLOVEBOX_IN_SANDBOX", raising=False)
    import glovebox.adapters as adapters_pkg

    monkeypatch.setattr(adapters_pkg, "is_sandbox_container", lambda: False)

    sf_profile = Profile.model_validate(
        {
            "engine": "snowflake",
            "mode": "hybrid",
            "targetNamespace": "_sandbox_run1",
            "ttlMinutes": 60,
            "network": "proxy-only",
            "auth": "spcs-oauth",
            "engineOptions": {
                "account": "acct-example",
                "warehouse": "COMPUTE_WH",
                "role": "SANDBOX_ROLE",
                "database": "ANALYTICS_DEV",
            },
        }
    )
    sf_plan_only = get_engine_adapter(sf_profile, run_id="r1", bind_host_executor=False)
    assert sf_plan_only.executor is None

    sf_bound = get_engine_adapter(sf_profile, run_id="r1", bind_host_executor=True)
    assert isinstance(sf_bound.executor, SnowflakeExecutor)
    assert sf_bound.executor.account == "acct-example"
    assert sf_bound.executor.warehouse == "COMPUTE_WH"
    assert sf_bound.executor.role == "SANDBOX_ROLE"
    assert sf_bound.executor.database == "ANALYTICS_DEV"
    assert sf_bound.executor.authenticator == "oauth"

    dbx_profile = Profile.model_validate(
        {
            "engine": "databricks",
            "mode": "clone",
            "targetNamespace": "_sandbox_run2",
            "ttlMinutes": 60,
            "network": "proxy-only",
            "auth": "host-broker",
            "engineOptions": {
                "catalog": "sandbox_cat",
                "host": "adb.example.invalid",
                "http_path": "/sql/1.0/warehouses/wh1",
            },
        }
    )
    dbx_plan_only = get_engine_adapter(dbx_profile, run_id="r2", bind_host_executor=False)
    assert dbx_plan_only.executor is None

    dbx_bound = get_engine_adapter(dbx_profile, run_id="r2", bind_host_executor=True)
    assert isinstance(dbx_bound.executor, DatabricksExecutor)
    assert dbx_bound.executor.catalog == "sandbox_cat"
    assert dbx_bound.executor.host == "adb.example.invalid"
    assert dbx_bound.executor.http_path == "/sql/1.0/warehouses/wh1"


def test_get_engine_adapter_refuses_host_executor_inside_sandbox_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GLOVEBOX_IN_SANDBOX", "1")
    sf_profile = Profile.model_validate(
        {
            "engine": "snowflake",
            "mode": "clone",
            "targetNamespace": "_sandbox_r1",
            "network": "proxy-only",
            "auth": "host-broker",
        }
    )
    with pytest.raises(PermissionError, match="Refusing --host-executor"):
        get_engine_adapter(sf_profile, run_id="r1", bind_host_executor=True)


# ---------------------------------------------------------------------------
# glovebox launch
# ---------------------------------------------------------------------------


def test_launch_dry_run_json_and_manifest_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GLOVEBOX_IN_SANDBOX", raising=False)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    manifest = _write_manifest(tmp_path / "glovebox.yaml")

    rc = main(
        [
            "launch",
            "-f",
            str(manifest),
            "--runtime",
            "docker",
            "--workspace",
            str(workspace),
            "--fixtures",
            str(fixtures),
            "--readonly-workspace",
            "--dry-run",
            "--json",
            "--",
            "glovebox",
            "selftest",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["runtime"] == "docker"
    assert payload["exit_code"] == 0
    assert "ghcr.io/example/glovebox:test" in payload["command"]
    assert "--network" in payload["command"]
    assert "none" in payload["command"]
    assert f"{workspace.resolve()}:/workspace:ro" in payload["command"]
    assert f"{fixtures.resolve()}:/fixtures:ro" in payload["command"]
    assert payload["command"][-2:] == ["glovebox", "selftest"]


def test_launch_without_default_manifest_succeeds_in_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    rc = main(["launch", "--runtime", "podman", "--dry-run", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["runtime"] == "podman"
    assert payload["dry_run"] is True


def test_launch_fail_closed_on_missing_explicit_manifest_and_forbidden_env(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc_missing = main(
        ["launch", str(tmp_path / "missing.yaml"), "--runtime", "docker", "--dry-run"]
    )
    assert rc_missing == 1
    assert "Manifest not found" in capsys.readouterr().err

    manifest = _write_manifest(tmp_path / "glovebox.yaml")
    rc_env = main(
        [
            "launch",
            str(manifest),
            "--runtime",
            "docker",
            "--dry-run",
            "--env",
            "AWS_SECRET_ACCESS_KEY=should-not-pass",
        ]
    )
    assert rc_env == 1
    assert "forbidden credential environment variable" in capsys.readouterr().err.lower()


# ---------------------------------------------------------------------------
# glovebox verify-bundle
# ---------------------------------------------------------------------------


def test_verify_bundle_valid_and_tampered_writes_markdown_even_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle_path, audit_log = _build_signed_bundle(tmp_path)
    manifest = _write_manifest(tmp_path / "glovebox.yaml")
    markdown_ok = tmp_path / "reports" / "ok.md"
    monkeypatch.setenv("GLOVEBOX_SIGNING_KEY", "phase2-secret-key")

    rc = main(
        [
            "verify-bundle",
            "--bundle",
            str(bundle_path),
            "--audit-log",
            str(audit_log),
            "--manifest",
            str(manifest),
            "--require-audit-chain",
            "--require-runtime-attestation",
            "--required-image-digest",
            "sha256:pinned123",
            "--max-snapshot-age",
            "3600",
            "--expected-git-sha",
            "deadbeef1234",
            "--markdown-out",
            str(markdown_ok),
            "--json",
        ]
    )
    assert rc == 0
    result = json.loads(capsys.readouterr().out)
    assert result["passed"] is True
    assert result["errors"] == []
    assert markdown_ok.is_file()
    assert "PASS" in markdown_ok.read_text(encoding="utf-8")

    # Tamper with bundle target_assets -> signature breaks, exit 1, markdown still written.
    tampered_bundle = tmp_path / "artifacts" / "tampered-bundle.json"
    bundle_json = json.loads(bundle_path.read_text(encoding="utf-8"))
    bundle_json["target_assets"] = ["models/tampered.sql"]
    tampered_bundle.write_text(json.dumps(bundle_json), encoding="utf-8")
    markdown_bad_bundle = tmp_path / "reports" / "bad-bundle.md"

    rc_bad = main(
        [
            "verify-bundle",
            "--bundle",
            str(tampered_bundle),
            "--audit-log",
            str(audit_log),
            "--require-audit-chain",
            "--markdown-out",
            str(markdown_bad_bundle),
            "--json",
        ]
    )
    assert rc_bad == 1
    bad_result = json.loads(capsys.readouterr().out)
    assert bad_result["passed"] is False
    assert markdown_bad_bundle.is_file()
    bad_md = markdown_bad_bundle.read_text(encoding="utf-8")
    assert "FAIL" in bad_md

    # Tamper with audit chain -> exit 1, markdown still written.
    tampered_audit = tmp_path / "artifacts" / "tampered-audit.jsonl"
    audit_lines = audit_log.read_text(encoding="utf-8").splitlines()
    first = json.loads(audit_lines[0])
    first["tool"] = "tampered_tool"
    audit_lines[0] = json.dumps(first)
    tampered_audit.write_text("\n".join(audit_lines) + "\n", encoding="utf-8")
    markdown_bad_audit = tmp_path / "reports" / "bad-audit.md"

    rc_audit = main(
        [
            "verify-bundle",
            "--bundle",
            str(bundle_path),
            "--audit-log",
            str(tampered_audit),
            "--require-audit-chain",
            "--markdown-out",
            str(markdown_bad_audit),
        ]
    )
    assert rc_audit == 1
    assert "FAIL" in capsys.readouterr().out
    assert markdown_bad_audit.is_file()
    assert "FAIL" in markdown_bad_audit.read_text(encoding="utf-8")


def test_verify_bundle_requires_runtime_attestation_and_enforces_airlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle_path, audit_log = _build_signed_bundle(
        tmp_path,
        changed_paths=["secrets/keys.txt"],
        with_runtime_attestation=False,
    )
    manifest = _write_manifest(tmp_path / "glovebox.yaml")
    monkeypatch.setenv("GLOVEBOX_SIGNING_KEY", "phase2-secret-key")

    rc = main(
        [
            "verify-bundle",
            "--bundle",
            str(bundle_path),
            "--audit-log",
            str(audit_log),
            "--manifest",
            str(manifest),
            "--require-runtime-attestation",
            "--json",
        ]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is False
    combined = " ".join(out["errors"])
    assert "runtime_attestation" in combined
    assert "protected" in combined.lower() or "writable" in combined.lower()


# ---------------------------------------------------------------------------
# glovebox seed
# ---------------------------------------------------------------------------


def test_seed_from_source_dir_with_pii_and_fks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source_dir = tmp_path / "src_csv"
    source_dir.mkdir()
    (source_dir / "customers.csv").write_text(
        "id,email,full_name\n1,alice@corp.invalid,Alice Smith\n2,bob@corp.invalid,Bob Jones\n",
        encoding="utf-8",
    )
    (source_dir / "orders.csv").write_text(
        "order_id,customer_id,amount\n10,1,99.5\n11,999,12.0\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "seeded"
    pii_rules_file = tmp_path / "pii.json"
    pii_rules_file.write_text(
        json.dumps(
            [
                {
                    "table": "customers",
                    "column": "email",
                    "transform": "format_preserving_fake",
                    "params": {"kind": "email"},
                },
                {
                    "table": "customers",
                    "column": "full_name",
                    "transform": "redact",
                },
            ]
        ),
        encoding="utf-8",
    )
    fk_inline = json.dumps(
        [
            {
                "child_table": "orders",
                "child_column": "customer_id",
                "parent_table": "customers",
                "parent_column": "id",
            }
        ]
    )
    monkeypatch.setenv("GLOVEBOX_SEED_SALT", "deterministic-phase2-salt")

    rc = main(
        [
            "seed",
            "--source-dir",
            str(source_dir),
            "--out-dir",
            str(out_dir),
            "--tables",
            "customers,orders",
            "--pii-rules",
            str(pii_rules_file),
            "--foreign-keys",
            fk_inline,
            "--sample-rows",
            "10",
            "--max-staleness-seconds",
            "3600",
            "--json",
        ]
    )
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["tables"] == ["customers", "orders"]
    assert report["rows_loaded"] == 3  # 2 customers + 1 matching order (orphan 999 filtered)

    customers_pq = out_dir / "customers.parquet"
    orders_pq = out_dir / "orders.parquet"
    att_file = out_dir / "snapshot-attestation.json"
    assert customers_pq.is_file()
    assert orders_pq.is_file()
    assert att_file.is_file()
    assert stat.S_IMODE(customers_pq.stat().st_mode) == 0o444
    assert stat.S_IMODE(orders_pq.stat().st_mode) == 0o444

    conn = duckdb.connect(":memory:")
    try:
        rows = conn.execute(
            f"SELECT id, email, full_name FROM '{customers_pq}' ORDER BY id"
        ).fetchall()
        assert len(rows) == 2
        assert rows[0][1].endswith("@example.test")
        assert rows[0][2] == "[REDACTED]"
        order_rows = conn.execute(f"SELECT order_id, customer_id FROM '{orders_pq}'").fetchall()
        assert order_rows == [(10, 1)]
    finally:
        conn.close()


def test_seed_from_duckdb_with_no_attestation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "source.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE users (id INTEGER, secret_note VARCHAR)")
        conn.execute("INSERT INTO users VALUES (1, 'private-a'), (2, 'private-b')")
    finally:
        conn.close()

    out_dir = tmp_path / "seeded_db"
    rc = main(
        [
            "seed",
            "--source-duckdb",
            str(db_path),
            "--out-dir",
            str(out_dir),
            "--tables",
            "users",
            "--pii-rules",
            json.dumps([{"table": "users", "column": "secret_note", "transform": "drop"}]),
            "--no-attestation",
            "--json",
        ]
    )
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows_loaded"] == 2
    assert report["details"]["dropped_columns"] == ["users.secret_note"]
    assert not (out_dir / "snapshot-attestation.json").exists()
    assert (out_dir / "users.parquet").is_file()


# ---------------------------------------------------------------------------
# glovebox inspect
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["text", "markdown", "json"])
def test_inspect_bundle_and_audit_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fmt: str
) -> None:
    bundle_path, audit_log = _build_signed_bundle(tmp_path)
    monkeypatch.setenv("GLOVEBOX_SIGNING_KEY", "phase2-secret-key")

    rc = main(
        [
            "inspect",
            "--bundle",
            str(bundle_path),
            "--audit-log",
            str(audit_log),
            "--format",
            fmt,
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    if fmt == "json":
        parsed = json.loads(out)
        assert parsed["verdict_ok"] is True
        assert parsed["signature_verified"] is True
        assert parsed["tool_summary"]["total_calls"] == 2
    elif fmt == "markdown":
        assert "## Glovebox Inspection: PASS" in out
        assert "### Tool summary" in out
    else:
        assert "Glovebox Inspection: PASS" in out
        assert "total=2" in out


def test_inspect_requires_bundle_or_audit_log(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["inspect"]) == 1
    assert "requires at least one" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# glovebox run --driver enhancement
# ---------------------------------------------------------------------------


def test_run_with_driver_flag_uses_resolve_agent_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess

    import glovebox.cli as cli

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    manifest = _write_manifest(tmp_path / "glovebox.yaml")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)
    captured: dict[str, Any] = {}

    class FakeDriver:
        def next_action(self, ctx: Any, history: list[dict[str, Any]]) -> AgentTurnAction:
            return AgentTurnAction(kind="complete", summary="done via fake driver", tokens_used=12)

    def fake_resolve(provider: str, **kwargs: Any) -> FakeDriver:
        captured["provider"] = provider
        captured["kwargs"] = kwargs
        return FakeDriver()

    monkeypatch.setattr(cli, "resolve_agent_driver", fake_resolve)

    rc = main(
        [
            "run",
            str(manifest),
            "--goal",
            "verify driver wiring",
            "--workspace",
            str(tmp_path),
            "--artifacts",
            str(tmp_path / "artifacts"),
            "--driver",
            "openai-compatible",
            "--driver-model",
            "local-model",
            "--driver-base-url",
            "http://localhost:8000/v1",
            "--driver-api-key-env",
            "CUSTOM_API_KEY",
        ]
    )
    assert rc == 0
    assert captured["provider"] == "openai-compatible"
    assert captured["kwargs"] == {
        "model": "local-model",
        "base_url": "http://localhost:8000/v1",
        "api_key_env": "CUSTOM_API_KEY",
    }
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "completed"
    assert output["summary"] == "done via fake driver"


# ---------------------------------------------------------------------------
# Security & review regression checks
# ---------------------------------------------------------------------------


def test_verify_bundle_enforces_default_airlock_without_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle_path, _ = _build_signed_bundle(
        tmp_path, changed_paths=[".github/workflows/ci.yml"]
    )
    monkeypatch.setenv("GLOVEBOX_SIGNING_KEY", "phase2-secret-key")

    rc = main(["verify-bundle", "--bundle", str(bundle_path), "--json"])
    assert rc == 1
    result = json.loads(capsys.readouterr().out)
    assert result["passed"] is False
    assert any(".github/workflows/ci.yml" in err for err in result["errors"])


def test_cloud_executors_reject_two_part_undeclared_schema_and_prod_hold() -> None:
    from glovebox.adapters.databricks import DatabricksExecutor
    from glovebox.adapters.snowflake import SnowflakeExecutor

    class DummyConn:
        def cursor(self) -> Any:
            raise AssertionError("Should fail before executing SQL")

    sf = SnowflakeExecutor(connection=DummyConn())
    with pytest.raises(PermissionError, match="undeclared schema"):
        sf.execute_readonly(
            "SELECT * FROM secret_schema.users",
            read_only_namespaces=["analytics"],
            target_namespace="_sandbox_run1",
            run_id="run1",
        )
    with pytest.raises(ValueError, match="non-sandbox"):
        sf.hold_ttl("PROD_DB", 12)

    dbx = DatabricksExecutor(connection=DummyConn())
    with pytest.raises(PermissionError, match="undeclared schema"):
        dbx.execute_readonly(
            "SELECT * FROM secret_schema.users",
            read_only_namespaces=["main.analytics"],
            target_namespace="main._sandbox_run1",
            run_id="run1",
        )
    with pytest.raises(ValueError, match="non-sandbox"):
        dbx.hold_ttl("main.prod_schema", 12)


def test_drivers_seeder_and_launcher_review_hardening(tmp_path: Path) -> None:
    import socket

    from glovebox.drivers import urllib_post_json
    from glovebox.launcher import (
        MAX_BROKER_REQUEST_BYTES,
        HostBrokerBridge,
        LaunchConfig,
        build_container_command,
    )
    from glovebox.seeder import FixtureSeeder

    with pytest.raises(ValueError, match="http or https"):
        urllib_post_json("file:///etc/passwd", {}, {}, 5.0)

    with pytest.raises(ValueError, match="Unsafe SQL identifier"):
        FixtureSeeder(
            output_dir=tmp_path / "out",
            tables=["schema..table"],
            source_dir=tmp_path,
        )

    cmd = build_container_command(LaunchConfig(workspace_dir=tmp_path), runtime="docker")
    assert "GLOVEBOX_REQUIRE_HARDENED_PROC=1" in cmd

    with pytest.raises(PermissionError):
        build_container_command(
            LaunchConfig(workspace_dir=tmp_path, extra_env={"PGPASSWORD": "secret"}),
            runtime="docker",
        )

    class DummyBroker:
        def dispatch(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return {"tool": tool, "arguments": arguments}

    with HostBrokerBridge(DummyBroker()) as bridge:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(str(bridge.socket_path))
            sock.sendall(b"x" * (MAX_BROKER_REQUEST_BYTES + 32) + b"\n")
            resp = json.loads(sock.makefile("r", encoding="utf-8").readline())
        assert resp["ok"] is False
        assert "maximum frame size" in resp["error"]
