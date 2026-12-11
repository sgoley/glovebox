from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from glovebox.manifest import GloveboxManifest, ProfileConfig, VerifyGate
from glovebox.protocols.verifier import VerificationStatus
from glovebox.receipts import sign_bundle, verify_bundle
from glovebox.verifiers import (
    evaluate_slim_escalation,
    format_verify_markdown,
    run_prod_diff,
    run_verification_suite,
    run_verify_gate,
)


def make_manifest(gates: list[dict] | None = None, **values) -> GloveboxManifest:
    return GloveboxManifest.model_validate(
        {
            "specVersion": "v1alpha1",
            "name": "verify-test",
            "profiles": {
                "local": {
                    "engine": "duckdb",
                    "mode": "hermetic",
                    "network": "none",
                    "auth": "none",
                }
            },
            "verify": gates or [],
            **values,
        }
    )


def test_slim_escalation_evaluates_each_default_trigger() -> None:
    cases = [
        {"removed_models": ["model_a"]},
        {"removed_macros": ["macro_a"]},
        {"changed_external_sources": ["warehouse.source_a"]},
        {"lockfiles_changed": ["uv.lock"]},
        {"vars_changed": True},
        {"dbt_version_changed": True},
        {"missing_baseline_coverage": ["model_b"]},
    ]
    for evidence in cases:
        mode, reasons = evaluate_slim_escalation(changed_files=["models/a.sql"], **evidence)
        assert mode == "full"
        assert reasons
    assert evaluate_slim_escalation(changed_files=["models/a.sql"]) == ("slim", [])
    assert evaluate_slim_escalation(
        changed_files=[], removed_models=["model_a"], triggers=["vars_drift"]
    ) == ("slim", [])


def test_prod_diff_checks_rows_hash_and_schema() -> None:
    connection = duckdb.connect(":memory:")
    connection.execute("CREATE TABLE baseline (id INTEGER, value VARCHAR)")
    connection.execute("CREATE TABLE sandbox (id INTEGER, value VARCHAR)")
    connection.execute("INSERT INTO baseline VALUES (1, 'a'), (2, 'b')")
    connection.execute("INSERT INTO sandbox VALUES (1, 'a'), (2, 'b')")
    assert run_prod_diff(
        connection=connection, prod_table="baseline", sandbox_table="sandbox", pin_t="T"
    ).passed

    connection.execute("INSERT INTO sandbox VALUES (3, 'c')")
    mismatch = run_prod_diff(connection=connection, prod_table="baseline", sandbox_table="sandbox")
    assert not mismatch.passed
    assert not mismatch.row_count_matches

    connection.execute("DELETE FROM sandbox WHERE id = 3")
    connection.execute("UPDATE sandbox SET value = 'changed' WHERE id = 2")
    changed_content = run_prod_diff(
        connection=connection, prod_table="baseline", sandbox_table="sandbox"
    )
    assert changed_content.row_count_matches
    assert not changed_content.content_matches

    connection.execute("DROP TABLE sandbox")
    connection.execute("CREATE TABLE sandbox (id BIGINT, value VARCHAR)")
    connection.execute("INSERT INTO sandbox VALUES (1, 'a'), (2, 'b')")
    schema_mismatch = run_prod_diff(
        connection=connection, prod_table="baseline", sandbox_table="sandbox"
    )
    assert not schema_mismatch.schema_matches
    connection.close()


def test_prod_diff_calls_fetch_stats_with_pin_for_baseline() -> None:
    seen = []

    def fetch_stats(table: str, *, pin_t=None):
        seen.append((table, pin_t))
        return {"columns": [("id", "INTEGER")], "row_count": 1, "canonical_sha256": "same"}

    result = run_prod_diff(
        prod_table="baseline", sandbox_table="sandbox", fetch_stats=fetch_stats, pin_t="T"
    )
    assert result.passed
    assert seen == [("baseline", "T"), ("sandbox", None)]


def test_schema_contract_gate_checks_expected_column_types() -> None:
    connection = duckdb.connect(":memory:")
    connection.execute("CREATE TABLE records (id INTEGER, label VARCHAR)")
    gate = VerifyGate(
        type="schema-contract",
        config={"table": "records", "expected_schema": {"id": "INTEGER", "label": "VARCHAR"}},
    )
    result = run_verify_gate(gate, connection=connection)
    assert result.status == VerificationStatus.PASSED
    connection.close()


def test_dbt_test_assembles_args_and_fails_on_warning(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "run_results.json").write_text(
        json.dumps({"results": [{"unique_id": "test.verify", "status": "warn"}]}),
        encoding="utf-8",
    )
    manifest = make_manifest(
        [
            {
                "type": "dbt-test",
                "selector": "changed+",
                "vars": {"region": "west"},
                "exclude": ["tag:slow"],
                "severityPolicy": {"failOnWarn": True},
                "config": {"target_path": "target", "state": "state-artifacts"},
            }
        ],
        transform={"projectDir": ".", "defer": True, "favorState": True},
    )
    captured = {}

    def runner(command, **kwargs):
        captured["command"] = command
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    result = run_verify_gate(
        manifest.verify[0], manifest=manifest, workspace_dir=tmp_path, subprocess_runner=runner
    )
    command = captured["command"]
    assert "--selector" in command and command[command.index("--selector") + 1] == "changed+"
    vars_value = command[command.index("--vars") + 1]
    assert "--vars" in command and "region" in vars_value and "west" in vars_value
    assert "--exclude" in command and "tag:slow" in command
    assert "--defer" in command and "--favor-state" in command and "--state" in command
    assert result.status == VerificationStatus.FAILED
    assert "warnings are disallowed" in result.message


def test_dbt_dry_run_plans_compiled_sql(tmp_path: Path) -> None:
    sql_path = tmp_path / "compiled.sql"
    sql_path.write_text("select 1", encoding="utf-8")
    seen = []
    gate = VerifyGate(type="dbt-dry-run", config={"compiled_sql": [str(sql_path)]})
    result = run_verify_gate(
        gate,
        workspace_dir=tmp_path,
        planner=lambda sql: seen.append(sql) or {"planned": True},
    )
    assert result.status == VerificationStatus.PASSED
    assert seen == ["select 1"]


def test_dbt_fusion_dry_run_and_test_use_static_analysis_and_defer_state(tmp_path: Path) -> None:
    calls = []
    manifest = make_manifest(
        [
            {"type": "dbt-dry-run"},
            {"type": "dbt-test"},
        ],
        transform={
            "engine": "dbt-fusion",
            "executable": "dbtf",
            "projectDir": ".",
            "deferStateSnapshotId": "baseline-state",
        },
        upstreamSnapshots=[
            {
                "id": "baseline-state",
                "source": "dbt-artifacts",
                "mountPath": "/fixtures/state",
            }
        ],
    )

    def runner(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    dry_run = run_verify_gate(
        manifest.verify[0], manifest=manifest, workspace_dir=tmp_path, subprocess_runner=runner
    )
    dbt_test = run_verify_gate(
        manifest.verify[1], manifest=manifest, workspace_dir=tmp_path, subprocess_runner=runner
    )
    assert dry_run.status == VerificationStatus.PASSED
    assert dbt_test.status == VerificationStatus.PASSED
    assert calls[0][:2] == ["dbtf", "compile"]
    assert calls[0][calls[0].index("--static-analysis") + 1] == "strict"
    assert calls[1][:2] == ["dbtf", "test"]
    assert calls[1][calls[1].index("--static-analysis") + 1] == "baseline"
    assert "--defer-state" in calls[0]
    assert calls[0][calls[0].index("--defer-state") + 1] == "/fixtures/state"
    assert "--defer-state" in calls[1]


def test_sqlmesh_gates_emit_signed_receipts_and_node_results(tmp_path: Path) -> None:
    manifest = make_manifest(
        [
            {"type": "sqlmesh-plan", "config": {"environment": "sandbox_change"}},
            {"type": "sqlmesh-test", "selector": "test_alpha"},
            {
                "type": "sqlmesh-audit",
                "config": {"start": "2026-10-01", "end": "2026-10-02", "model": "model_a"},
            },
        ],
        transform={
            "engine": "sqlmesh",
            "projectDir": ".",
            "gateway": "local",
            "baselineEnvironment": "prod",
        },
    )
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="model_alpha ... PASS", stderr="")

    bundle, results = run_verification_suite(
        manifest,
        workspace_dir=tmp_path,
        subprocess_runner=runner,
        signing_key="sqlmesh-verification-key",
    )
    assert all(result.status == VerificationStatus.PASSED for result in results)
    assert calls[0][-4:] == ["plan", "sandbox_change", "--no-auto-apply", "--no-prompts"]
    assert calls[1][-2:] == ["-k", "test_alpha"]
    assert calls[2][-6:] == ["--start", "2026-10-01", "--end", "2026-10-02", "--model", "model_a"]
    assert verify_bundle(
        bundle,
        secret_key="sqlmesh-verification-key",
        required_gates=["sqlmesh-plan", "sqlmesh-test", "sqlmesh-audit"],
    ).passed
    assert {receipt.gate_type for receipt in bundle.receipts} == {
        "sqlmesh-plan",
        "sqlmesh-test",
        "sqlmesh-audit",
    }
    assert bundle.node_results["sqlmesh:unit_tests"] == "pass"
    assert bundle.node_results["sqlmesh:audits"] == "pass"


@pytest.mark.parametrize("environment", ["prod", "PRODUCTION"])
def test_sqlmesh_verification_plan_refuses_protected_target(
    tmp_path: Path, environment: str
) -> None:
    manifest = make_manifest(
        [{"type": "sqlmesh-plan", "config": {"environment": environment}}],
        transform={"engine": "sqlmesh", "projectDir": "."},
    )
    result = run_verify_gate(
        manifest.verify[0],
        manifest=manifest,
        workspace_dir=tmp_path,
        subprocess_runner=lambda *_args, **_kwargs: pytest.fail("unsafe plan was executed"),
    )
    assert result.status == VerificationStatus.ERROR
    assert "protected environment" in result.message


def test_cost_gate_enforces_total_and_delta_limits() -> None:
    profile = ProfileConfig.model_validate(
        {"engine": "duckdb", "mode": "hermetic", "limits": {"maxTotalBytesBilled": 200}}
    )
    passed = run_verify_gate(
        VerifyGate(
            type="cost-gate",
            max_bytes_delta_pct=20,
            config={"bytes_processed": 90, "baseline_bytes": 80},
        ),
        profile=profile,
    )
    assert passed.status == VerificationStatus.PASSED
    failed = run_verify_gate(
        VerifyGate(
            type="cost-gate",
            max_bytes_delta_pct=20,
            config={"bytes_billed": 121, "baseline_bytes": 100},
        ),
        profile=profile,
    )
    assert failed.status == VerificationStatus.FAILED


def test_lock_check_command_and_signed_suite(tmp_path: Path, monkeypatch) -> None:
    import glovebox.verifiers as verifiers

    monkeypatch.setattr(
        verifiers,
        "run_lock_check",
        lambda *args, **kwargs: SimpleNamespace(
            passed=True, summary="no drift", mode="strict", base_ref="main", checked_files=[]
        ),
    )
    lock = run_verify_gate(VerifyGate(type="lock-check"), workspace_dir=tmp_path)
    assert lock.status == VerificationStatus.PASSED

    calls = []

    def runner(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout="done", stderr="")

    command = run_verify_gate(
        VerifyGate(type="command", config={"argv": ["tool", "--check"]}),
        workspace_dir=tmp_path,
        subprocess_runner=runner,
    )
    assert command.status == VerificationStatus.PASSED
    assert calls[0][0] == ["tool", "--check"]

    manifest = make_manifest([{"type": "command", "config": {"argv": ["tool", "--check"]}}])
    bundle, results = run_verification_suite(
        manifest, workspace_dir=tmp_path, subprocess_runner=runner, signing_key="secret"
    )
    assert results[0].status == VerificationStatus.PASSED
    assert verify_bundle(bundle, secret_key="secret", required_gates=["command"]).passed


def test_markdown_summary_contains_gate_cost_and_signature() -> None:
    manifest = make_manifest([])
    bundle, _ = run_verification_suite(manifest)
    sign_bundle(bundle, "secret")
    bundle.cost_summary = {"bytes_billed": 42}
    output = format_verify_markdown(
        bundle,
        [
            run_verify_gate(
                VerifyGate(type="command", name="unit", config={"argv": ["true"]}),
                subprocess_runner=lambda *args, **kwargs: SimpleNamespace(
                    returncode=0, stdout="", stderr=""
                ),
            )
        ],
    )
    assert "Glovebox verification: PASS" in output
    assert "| unit | PASSED |" in output
    assert "bytes_billed" in output
    assert "signed (HMAC-SHA256)" in output
