from __future__ import annotations

import hashlib
import inspect
import json
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from glovebox.audit_chain import append_chained_audit_entry, read_audit_chain_head
from glovebox.collectors import build_snapshot_attestation
from glovebox.manifest import UpstreamSnapshot
from glovebox.protocols.snapshot import SnapshotArtifact
from glovebox.receipts import (
    ChangeBundle,
    ExecutionReceipt,
    collect_runtime_attestation,
    sign_bundle,
)
from glovebox.shims.airflow import (
    AirflowShim,
    BundleGateError,
    make_airflow_bundle_gate,
    verify_bundle_for_airflow,
)
from glovebox.shims.dagster import (
    DagsterShim,
    to_dagster_asset_check_result,
    verify_bundle_for_dagster,
)
from glovebox.shims.prefect import (
    PrefectShim,
    make_prefect_bundle_gate,
    verify_bundle_for_prefect,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_audit_chain(path: Path, run_id: str = "run-abc123") -> tuple[str, int]:
    for index in range(2):
        append_chained_audit_entry(
            path,
            {
                "at": f"2026-01-01T00:00:0{index}+00:00",
                "run_id": run_id,
                "tool": "run_tests",
                "arguments": {"case": index},
                "sql": None,
                "success": True,
                "error": None,
            },
        )
    root, count = read_audit_chain_head(path)
    assert root is not None
    return root, count


def _build_signed_fixture(
    tmp_path: Path,
    *,
    secret: str = "test-signing-key",
    run_id: str = "run-abc123",
    collected_at: datetime | None = None,
    changed_paths: list[str] | None = None,
    sign: bool = True,
) -> tuple[Path, Path, Path, str]:
    audit_path = tmp_path / "tool-audit.jsonl"
    audit_root, audit_count = _write_audit_chain(audit_path, run_id=run_id)

    snapshot_file = tmp_path / "snapshot.json"
    snapshot_file.write_text('{"ok": true}', encoding="utf-8")
    ts = collected_at or datetime.now(UTC)
    snapshot = UpstreamSnapshot(
        id="orders-snapshot",
        source="custom",
        mountPath="/fixtures/orders",
    )
    artifact = SnapshotArtifact(
        snapshot_id=snapshot.id,
        source=snapshot.source,
        path=snapshot_file,
        collected_at=ts,
        metadata={"sha256": hashlib.sha256(snapshot_file.read_bytes()).hexdigest()},
    )
    attestation = build_snapshot_attestation(snapshot, [artifact], collected_at=ts)

    receipt = ExecutionReceipt(
        receipt_id="rcpt-1",
        invocation_id=run_id,
        tool_name="run-verification-gate",
        gate_type="dbt-test",
        status="passed",
        git_commit_sha="commit-123",
        git_tree_sha="tree-123",
        baseline_sha="base-123",
    )
    bundle = ChangeBundle(
        target_assets=["models/orders.sql"],
        receipts=[receipt],
        git_commit_sha="commit-123",
        git_tree_sha="tree-123",
        baseline_sha="base-123",
        execution_mode="slim",
        node_results={"model.orders": "warn"},
        runtime_attestation={
            **collect_runtime_attestation(
                outer_sandbox="docker",
                outer_sandbox_version="0.51.0",
                image_digest="sha256:image-123",
            ),
            "run_id": run_id,
        },
        audit_chain_root=audit_root,
        audit_entry_count=audit_count,
        snapshot_attestations=[attestation],
        changed_paths=changed_paths if changed_paths is not None else ["models/orders.sql"],
    )
    if sign:
        sign_bundle(bundle, secret)
    bundle_path = bundle.write(tmp_path / "change-bundle.json")
    return bundle_path, audit_path, tmp_path, audit_root


def test_shims_do_not_require_orchestrator_sdks_and_stay_backwards_compatible(
    tmp_path: Path,
) -> None:
    for sdk in ("airflow", "dagster", "prefect"):
        assert sdk not in sys.modules

    airflow = AirflowShim()
    airflow.prepare(tmp_path)
    assert airflow.kind == "airflow"
    assert airflow.env_vars()["AIRFLOW_HOME"] == str(tmp_path / "airflow")
    with pytest.raises(NotImplementedError):
        airflow.run_task()
    airflow.teardown()
    assert airflow.env_vars()["AIRFLOW_HOME"] == ""

    dagster = DagsterShim()
    dagster.prepare(tmp_path)
    assert dagster.kind == "dagster"
    assert dagster.env_vars()["DAGSTER_HOME"] == str(tmp_path / "dagster")
    with pytest.raises(NotImplementedError):
        dagster.run_job()
    dagster.teardown()
    assert dagster.env_vars()["DAGSTER_HOME"] == ""

    prefect = PrefectShim()
    prefect.prepare(tmp_path)
    assert prefect.kind == "prefect"
    assert prefect.env_vars()["PREFECT_HOME"] == str(tmp_path / "prefect")
    with pytest.raises(NotImplementedError):
        prefect.run_flow()
    prefect.teardown()
    assert prefect.env_vars()["PREFECT_HOME"] == ""


def test_airflow_gate_passes_valid_bundle_and_returns_xcom_dict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_path, audit_path, snapshot_dir, audit_root = _build_signed_fixture(tmp_path)
    monkeypatch.setenv("GLOVEBOX_SIGNING_KEY", "test-signing-key")

    result = verify_bundle_for_airflow(
        bundle_path,
        audit_log_path=audit_path,
        require_audit_chain=True,
        required_image_digest="sha256:image-123",
        max_snapshot_age_seconds=3600,
        expected_git_sha="commit-123",
        snapshot_base_dir=snapshot_dir,
    )

    assert result == {
        "verified": True,
        "run_id": "run-abc123",
        "git_sha": "commit-123",
        "audit_chain_root": audit_root,
        "receipt_count": 1,
        "warnings": ["Node model.orders reported status 'warn'"],
    }
    json.dumps(result)

    gate = make_airflow_bundle_gate(
        bundle_path,
        audit_log_path=audit_path,
        require_audit_chain=True,
        snapshot_base_dir=snapshot_dir,
    )
    assert len(inspect.signature(gate).parameters) == 0
    assert gate()["verified"] is True

    shim = AirflowShim({"signing_key": "test-signing-key", "require_audit_chain": True})
    assert shim.verify_bundle(
        bundle_path, audit_log_path=audit_path, snapshot_base_dir=snapshot_dir
    )["verified"]


def test_airflow_and_prefect_gates_fail_closed_on_tampering_and_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GLOVEBOX_SIGNING_KEY", raising=False)
    stale_time = datetime.now(UTC) - timedelta(hours=5)

    # 1. Bad signature
    bad_sig_bundle, audit_path, snap_dir, _ = _build_signed_fixture(
        tmp_path / "bad_sig", secret="right-key"
    )
    with pytest.raises(RuntimeError, match="signature"):
        verify_bundle_for_airflow(
            bad_sig_bundle,
            signing_key="wrong-key",
            audit_log_path=audit_path,
            snapshot_base_dir=snap_dir,
        )
    with pytest.raises(BundleGateError, match="signature"):
        verify_bundle_for_prefect(
            bad_sig_bundle,
            signing_key="wrong-key",
            audit_log_path=audit_path,
            snapshot_base_dir=snap_dir,
        )

    # 2. Tampered / missing audit chain
    chain_bundle, chain_audit, chain_snap, _ = _build_signed_fixture(tmp_path / "bad_chain")
    chain_audit.write_text('{"seq": 1, "tampered": true}\n', encoding="utf-8")
    with pytest.raises(RuntimeError):
        verify_bundle_for_airflow(
            chain_bundle,
            signing_key="test-signing-key",
            audit_log_path=chain_audit,
            require_audit_chain=True,
            snapshot_base_dir=chain_snap,
        )

    unsigned_no_chain = ChangeBundle(
        receipts=[],
        git_commit_sha="c1",
    )
    sign_bundle(unsigned_no_chain, "test-signing-key")
    no_chain_path = unsigned_no_chain.write(tmp_path / "no-chain.json")
    with pytest.raises(RuntimeError, match="audit_chain_root"):
        verify_bundle_for_prefect(
            no_chain_path,
            signing_key="test-signing-key",
            require_audit_chain=True,
        )

    # 3. Stale snapshot
    stale_bundle, stale_audit, stale_snap, _ = _build_signed_fixture(
        tmp_path / "stale", collected_at=stale_time
    )
    with pytest.raises(RuntimeError, match="stale"):
        verify_bundle_for_airflow(
            stale_bundle,
            signing_key="test-signing-key",
            audit_log_path=stale_audit,
            max_snapshot_age_seconds=60,
            snapshot_base_dir=stale_snap,
        )

    # 4. Forbidden protected path in airlock
    forbidden_bundle, forb_audit, forb_snap, _ = _build_signed_fixture(
        tmp_path / "forbidden",
        changed_paths=[".github/workflows/ci.yml"],
    )
    with pytest.raises(RuntimeError, match="protected paths"):
        verify_bundle_for_prefect(
            forbidden_bundle,
            signing_key="test-signing-key",
            audit_log_path=forb_audit,
            enforce_airlock=True,
            snapshot_base_dir=forb_snap,
        )

    # 5. Missing bundle file
    with pytest.raises(RuntimeError, match="Could not load change bundle"):
        verify_bundle_for_airflow(tmp_path / "does-not-exist.json", signing_key="test-signing-key")


def test_dagster_gate_returns_asset_check_payload_and_converts_lazily(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_path, audit_path, snap_dir, audit_root = _build_signed_fixture(tmp_path)

    passed = verify_bundle_for_dagster(
        bundle_path,
        signing_key="test-signing-key",
        audit_log_path=audit_path,
        require_audit_chain=True,
        snapshot_base_dir=snap_dir,
    )
    assert passed["passed"] is True
    assert passed["errors"] == []
    assert passed["metadata"]["run_id"] == "run-abc123"
    assert passed["metadata"]["git_sha"] == "commit-123"
    assert passed["metadata"]["audit_chain_root"] == audit_root
    assert passed["metadata"]["receipt_count"] == 1
    assert "verified" in passed["description"].lower()

    # Without dagster installed, returns the structured dict unchanged.
    assert to_dagster_asset_check_result(passed) is passed

    # With a mock dagster module installed, lazily constructs AssetCheckResult.
    class FakeAssetCheckResult:
        def __init__(self, *, passed: bool, metadata: dict, description: str) -> None:
            self.passed = passed
            self.metadata = metadata
            self.description = description

    fake_dagster = types.ModuleType("dagster")
    fake_dagster.AssetCheckResult = FakeAssetCheckResult  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dagster", fake_dagster)
    converted = to_dagster_asset_check_result(passed)
    assert isinstance(converted, FakeAssetCheckResult)
    assert converted.passed is True
    assert converted.metadata["run_id"] == "run-abc123"

    # Fail-closed payload without raising by default.
    failed = verify_bundle_for_dagster(
        bundle_path,
        signing_key="wrong-key",
        audit_log_path=audit_path,
        snapshot_base_dir=snap_dir,
    )
    assert failed["passed"] is False
    assert failed["errors"]
    assert "failed" in failed["description"].lower()

    with pytest.raises(BundleGateError):
        DagsterShim({"signing_key": "wrong-key", "raise_on_failure": True}).verify_bundle(
            bundle_path, audit_log_path=audit_path, snapshot_base_dir=snap_dir
        )


def test_prefect_gate_callable_and_non_raising_mode(tmp_path: Path) -> None:
    bundle_path, audit_path, snap_dir, _ = _build_signed_fixture(tmp_path)

    gate = make_prefect_bundle_gate(
        bundle_path,
        signing_key="test-signing-key",
        audit_log_path=audit_path,
        require_audit_chain=True,
        snapshot_base_dir=snap_dir,
    )
    assert len(inspect.signature(gate).parameters) == 0
    summary = gate()
    assert summary["verified"] is True
    assert summary["errors"] == []

    failed_summary = PrefectShim().verify_bundle(
        bundle_path,
        signing_key="wrong-key",
        audit_log_path=audit_path,
        raise_on_failure=False,
        snapshot_base_dir=snap_dir,
    )
    assert failed_summary["verified"] is False
    assert failed_summary["errors"]


def test_verify_bundle_github_action_schema_and_safety() -> None:
    action_path = REPO_ROOT / ".github" / "actions" / "verify-bundle" / "action.yml"
    raw = action_path.read_text(encoding="utf-8")
    action = yaml.safe_load(raw)

    assert action["runs"]["using"] == "composite"
    inputs = action["inputs"]
    assert inputs["bundle-path"]["required"] is True
    for key in (
        "audit-log-path",
        "signing-key",
        "require-audit-chain",
        "require-runtime-attestation",
        "required-image-digest",
        "max-snapshot-age-seconds",
        "post-pr-comment",
        "glovebox-ref",
    ):
        assert key in inputs
    assert inputs["require-audit-chain"]["default"] == "true"
    assert inputs["require-runtime-attestation"]["default"] == "false"
    assert inputs["post-pr-comment"]["default"] == "true"
    assert inputs["glovebox-ref"]["default"] == "main"

    outputs = action["outputs"]
    assert "verified" in outputs
    assert "markdown-path" in outputs

    steps = action["runs"]["steps"]
    verify_step = next(step for step in steps if step.get("id") == "verify")
    assert verify_step["env"]["GLOVEBOX_SIGNING_KEY"] == "${{ inputs.signing-key }}"
    assert "glovebox verify-bundle" not in verify_step["run"] or "--bundle" in verify_step["run"]
    assert "verify-bundle" in verify_step["run"]
    assert "--markdown-out" in verify_step["run"]
    assert "echo \"$GLOVEBOX_SIGNING_KEY\"" not in raw
    assert "echo \"${GLOVEBOX_SIGNING_KEY}\"" not in raw

    comment_step = next(step for step in steps if "PR" in step.get("name", ""))
    assert "<!-- glovebox-verify-bundle -->" in comment_step["run"]
    assert "pull_request" in comment_step["if"]


def test_release_workflow_configures_oidc_pypi_trusted_publishing() -> None:
    release_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
    workflow = yaml.safe_load(release_path.read_text(encoding="utf-8"))

    triggers = workflow.get("on") or workflow.get(True)
    assert triggers["push"]["tags"] == ["v*"]
    assert "workflow_dispatch" in triggers
    assert workflow["permissions"] == {"contents": "read"}

    build_job = workflow["jobs"]["build"]
    build_runs = "\n".join(step.get("run", "") for step in build_job["steps"])
    assert "uv build" in build_runs
    assert "glovebox selftest" in build_runs
    assert any(
        step.get("uses", "").startswith("actions/upload-artifact@")
        for step in build_job["steps"]
    )

    publish_job = workflow["jobs"]["publish-pypi"]
    assert publish_job["needs"] == "build"
    assert publish_job["environment"]["name"] == "pypi"
    assert publish_job["permissions"] == {"id-token": "write"}
    assert "refs/tags/v" in publish_job["if"]
    assert any(
        step.get("uses") == "pypa/gh-action-pypi-publish@release/v1"
        for step in publish_job["steps"]
    )
    # Ensure no static PyPI tokens are referenced.
    assert "PYPI_API_TOKEN" not in release_path.read_text(encoding="utf-8")


def test_images_workflow_preserves_12_targets_and_adds_provenance_and_cosign() -> None:
    images_path = REPO_ROOT / ".github" / "workflows" / "images.yml"
    workflow = yaml.safe_load(images_path.read_text(encoding="utf-8"))

    assert workflow["permissions"] == {
        "contents": "read",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }

    build_job = workflow["jobs"]["build"]
    targets = build_job["strategy"]["matrix"]["target"]
    assert len(targets) == 12
    assert targets == [
        "core",
        "dbt",
        "dbt-bigquery",
        "dbt-snowflake",
        "dbt-databricks",
        "dbt-postgres",
        "sqlmesh",
        "sqlmesh-bigquery",
        "sqlmesh-snowflake",
        "sqlmesh-databricks",
        "sqlmesh-postgres",
        "dbt-fusion",
    ]

    steps = build_job["steps"]
    build_step = next(
        step for step in steps if step.get("uses", "").startswith("docker/build-push-action@")
    )
    assert build_step["id"] == "build"
    assert build_step["with"]["sbom"] is True
    assert build_step["with"]["provenance"] == "mode=max"

    attest_step = next(
        step
        for step in steps
        if step.get("uses", "").startswith("actions/attest-build-provenance@v2")
    )
    assert attest_step["if"] == "github.event_name != 'pull_request'"
    assert attest_step["with"]["subject-name"] == "${{ env.IMAGE_NAME }}"
    assert attest_step["with"]["subject-digest"] == "${{ steps.build.outputs.digest }}"

    cosign_install = next(
        step for step in steps if step.get("uses", "").startswith("sigstore/cosign-installer@v3")
    )
    assert cosign_install["if"] == "github.event_name != 'pull_request'"

    cosign_sign = next(
        step for step in steps if "cosign sign" in step.get("run", "")
    )
    assert cosign_sign["if"] == "github.event_name != 'pull_request'"
    assert cosign_sign["env"]["COSIGN_YES"] == "true"
    assert "${{ env.IMAGE_NAME }}@${{ steps.build.outputs.digest }}" in cosign_sign["run"]

    trivy_step = next(
        step for step in steps if step.get("uses", "").startswith("aquasecurity/trivy-action@")
    )
    assert trivy_step["with"]["exit-code"] == "0"
