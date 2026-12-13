from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from glovebox.audit_chain import append_chained_audit_entry, read_audit_chain_head
from glovebox.collectors import build_snapshot_attestation
from glovebox.manifest import UpstreamSnapshot
from glovebox.protocols.snapshot import SnapshotArtifact
from glovebox.receipts import (
    ChangeBundle,
    ExecutionReceipt,
    ReceiptGate,
    collect_runtime_attestation,
    sign_bundle,
    sign_receipt,
    verify_bundle,
    verify_bundle_signature,
    verify_receipt_signature,
)


def receipt(
    receipt_id: str = "r-1",
    *,
    tree: str | None = "tree-a",
    baseline: str | None = "base-a",
    status: str = "passed",
) -> ExecutionReceipt:
    return ExecutionReceipt(
        receipt_id=receipt_id,
        invocation_id="invoke-1",
        tool_name="run-tests",
        gate_type="unit",
        status=status,
        git_tree_sha=tree,
        baseline_sha=baseline,
    )


def bundle() -> ChangeBundle:
    return ChangeBundle(
        target_assets=["model_a"],
        receipts=[receipt()],
        git_commit_sha="sandbox-commit",
        git_tree_sha="tree-a",
        baseline_sha="base-a",
        pin_t={"manifestSha256": "manifest-digest", "timeTravelAt": "2025-01-01T00:00:00Z"},
        execution_mode="slim",
        node_results={"model_a": "pass"},
        cost_summary={"bytes_processed": 64},
    )


def attested_bundle(
    *,
    outer_sandbox_version: str | None = "0.51.0",
    selftest_checks: dict[str, bool] | None = None,
) -> ChangeBundle:
    checks = selftest_checks
    if checks is None:
        checks = {
            "duckdb_lockdown": True,
            "credential_environment": True,
            "credential_files": True,
            "no_network_egress": True,
        }
    signed = bundle()
    signed.runtime_attestation = collect_runtime_attestation(
        outer_sandbox="test-outer-sandbox",
        outer_sandbox_version=outer_sandbox_version,
        image_digest="sha256:attested-image",
        selftest_checks=checks,
    )
    sign_bundle(signed, "secret")
    return signed


def test_legacy_receipt_construction_and_receipt_gate_remain_compatible() -> None:
    old_style = ExecutionReceipt("id", "invocation", "tool", "unit", "passed")
    assert old_style.valid_fingerprint()
    assert ReceiptGate.prove_completion(["unit"], [old_style]).passed
    assert old_style.target_assets == []


def test_hmac_receipt_and_bundle_round_trip(tmp_path) -> None:
    item = receipt()
    sign_receipt(item, b"test secret", key_id="host-key-1")
    assert verify_receipt_signature(item, b"test secret")
    assert not verify_receipt_signature(item, b"wrong secret")

    signed_bundle = bundle()
    sign_bundle(signed_bundle, b"test secret", key_id="host-key-1")
    assert verify_bundle_signature(signed_bundle, b"test secret")
    assert verify_bundle(
        signed_bundle,
        secret_key=b"test secret",
        expected_tree_sha="tree-a",
        expected_baseline_sha="base-a",
        required_gates=["unit"],
    ).passed

    destination = signed_bundle.write(tmp_path / "bundles" / "change.json")
    loaded = ChangeBundle.load(destination)
    assert loaded.receipts[0].receipt_id == "r-1"
    assert verify_bundle(loaded, secret_key=b"test secret", required_gates=["unit"]).passed


def test_collect_runtime_attestation_populates_runtime_facts() -> None:
    attestation = collect_runtime_attestation(
        outer_sandbox="test-outer-sandbox",
        outer_sandbox_version="0.51.0",
        image_digest="sha256:attested-image",
        selftest_checks={"duckdb_lockdown": True, "no_network_egress": False},
    )

    assert attestation["outer_sandbox"] == "test-outer-sandbox"
    assert attestation["outer_sandbox_version"] == "0.51.0"
    assert attestation["image_digest"] == "sha256:attested-image"
    assert attestation["selftest_checks"] == {
        "duckdb_lockdown": True,
        "no_network_egress": False,
    }
    assert attestation["python_version"]
    assert attestation["platform"]
    assert attestation["glovebox_version"]


def test_verify_bundle_enforces_minimum_outer_sandbox_version() -> None:
    for version in ("0.51.0", "v0.52.1"):
        verdict = verify_bundle(
            attested_bundle(outer_sandbox_version=version),
            secret_key="secret",
            min_outer_sandbox_version="0.51.0",
        )
        assert verdict.passed

    below = verify_bundle(
        attested_bundle(outer_sandbox_version="0.50.9"),
        secret_key="secret",
        min_outer_sandbox_version="0.51.0",
    )
    assert not below.passed
    assert any("below required minimum" in error for error in below.errors)

    missing = verify_bundle(
        attested_bundle(outer_sandbox_version=None),
        secret_key="secret",
        min_outer_sandbox_version="0.51.0",
    )
    assert not missing.passed
    assert any("Outer sandbox version is missing" in error for error in missing.errors)


def test_verify_bundle_enforces_image_digest_and_selftest_checks() -> None:
    required_checks = [
        "duckdb_lockdown",
        "credential_environment",
        "credential_files",
        "no_network_egress",
    ]
    passing = verify_bundle(
        attested_bundle(),
        secret_key="secret",
        required_image_digest="sha256:attested-image",
        required_selftest_checks=required_checks,
    )
    assert passing.passed

    wrong_digest = verify_bundle(
        attested_bundle(),
        secret_key="secret",
        required_image_digest="sha256:other-image",
    )
    assert not wrong_digest.passed
    assert any("image_digest mismatch" in error for error in wrong_digest.errors)

    incomplete = attested_bundle(
        selftest_checks={"duckdb_lockdown": True, "credential_environment": False}
    )
    failed_checks = verify_bundle(
        incomplete,
        secret_key="secret",
        required_selftest_checks=required_checks,
    )
    assert not failed_checks.passed
    assert any("credential_environment" in error for error in failed_checks.errors)
    assert any("credential_files" in error for error in failed_checks.errors)
    assert any("no_network_egress" in error for error in failed_checks.errors)


def test_tampering_runtime_attestation_invalidates_bundle_signature() -> None:
    signed = attested_bundle()
    signed.runtime_attestation["outer_sandbox_version"] = "9.9.9"

    verdict = verify_bundle(
        signed,
        secret_key="secret",
        min_outer_sandbox_version="0.51.0",
    )

    assert not verdict.passed
    assert "<bundle>" in verdict.tampered_receipts
    assert any("signature" in error.lower() for error in verdict.errors)


def test_legacy_bundle_without_runtime_attestation_still_verifies(tmp_path) -> None:
    signed = bundle()
    sign_bundle(signed, "secret")
    payload = json.loads(signed.write(tmp_path / "bundle.json").read_text())
    payload.pop("runtime_attestation")
    payload.pop("audit_chain_root")
    payload.pop("audit_entry_count")
    payload.pop("snapshot_attestations")
    payload.pop("changed_paths")
    legacy_payload = {key: value for key, value in payload.items() if key != "signature"}
    payload["signature"] = hmac.new(
        b"secret",
        json.dumps(legacy_payload, sort_keys=True, separators=(",", ":")).encode(),
        hashlib.sha256,
    ).hexdigest()

    loaded = ChangeBundle.from_dict(payload)

    assert loaded.runtime_attestation == {}
    assert verify_bundle(loaded, secret_key="secret", required_gates=["unit"]).passed


def _patch(path: str) -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -0,0 +1 @@\n+changed\n"
    )


def test_verify_bundle_enforces_patch_airlock_and_signed_changed_paths(tmp_path: Path) -> None:
    patch_path = tmp_path / "change.patch"
    patch_path.write_text(_patch("models/stg_orders.sql"), encoding="utf-8")
    scoped = bundle()
    scoped.changed_paths = ["models/stg_orders.sql"]
    sign_bundle(scoped, "secret")

    assert verify_bundle(
        scoped,
        secret_key="secret",
        patch_path=patch_path,
        writable_paths=["models/**"],
    ).passed

    protected_patch = tmp_path / "protected.patch"
    protected_patch.write_text(_patch(".github/workflows/ci.yml"), encoding="utf-8")
    protected = bundle()
    protected.changed_paths = [".github/workflows/ci.yml"]
    sign_bundle(protected, "secret")
    blocked = verify_bundle(
        protected,
        secret_key="secret",
        patch_path=protected_patch,
        writable_paths=["**"],
    )
    assert not blocked.passed
    assert any("protected paths" in error for error in blocked.errors)

    mismatch = verify_bundle(
        scoped,
        secret_key="secret",
        patch_path=protected_patch,
        writable_paths=["**"],
    )
    assert not mismatch.passed
    assert any("do not match the signed" in error for error in mismatch.errors)

    manifest_patch = tmp_path / "manifest.patch"
    manifest_patch.write_text(_patch("glovebox.yaml"), encoding="utf-8")
    manifest_change = bundle()
    manifest_change.changed_paths = ["glovebox.yaml"]
    sign_bundle(manifest_change, "secret")
    allowed_override = verify_bundle(
        manifest_change,
        secret_key="secret",
        patch_path=manifest_patch,
        writable_paths=["**"],
        allow_protected_paths=["glovebox.yaml"],
    )
    assert allowed_override.passed


def _write_audit_chain(path: Path, count: int = 3) -> tuple[str, int]:
    for index in range(count):
        append_chained_audit_entry(
            path,
            {
                "at": f"2026-01-01T00:00:0{index}+00:00",
                "tool": "run_tests",
                "arguments": {"case": index},
                "sql": None,
                "success": index != 1,
                "error": None if index != 1 else "example failure",
            },
        )
    root, entries = read_audit_chain_head(path)
    assert root is not None
    return root, entries


def test_verify_bundle_commits_to_a_valid_audit_chain(tmp_path: Path) -> None:
    audit_path = tmp_path / "tool-audit.jsonl"
    root, count = _write_audit_chain(audit_path)
    committed = bundle()
    committed.audit_chain_root = root
    committed.audit_entry_count = count
    sign_bundle(committed, "secret")

    verdict = verify_bundle(
        committed,
        secret_key="secret",
        audit_log_path=audit_path,
        require_audit_chain=True,
    )
    assert verdict.passed


def test_verify_bundle_rejects_tampered_dropped_reordered_and_mismatched_audit_chains(
    tmp_path: Path,
) -> None:
    audit_path = tmp_path / "tool-audit.jsonl"
    root, count = _write_audit_chain(audit_path)

    def verify(path: Path, *, expected_root: str = root, expected_count: int = count):
        committed = bundle()
        committed.audit_chain_root = expected_root
        committed.audit_entry_count = expected_count
        sign_bundle(committed, "secret")
        return verify_bundle(
            committed,
            secret_key="secret",
            audit_log_path=path,
            require_audit_chain=True,
        )

    lines = audit_path.read_text(encoding="utf-8").splitlines()
    tampered_path = tmp_path / "tampered.jsonl"
    tampered = json.loads(lines[1])
    tampered["arguments"]["case"] = "changed"
    lines_tampered = list(lines)
    lines_tampered[1] = json.dumps(tampered, sort_keys=True)
    tampered_path.write_text("\n".join(lines_tampered) + "\n", encoding="utf-8")
    assert not verify(tampered_path).passed

    dropped_path = tmp_path / "dropped.jsonl"
    dropped_path.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")
    dropped = verify(dropped_path)
    assert not dropped.passed
    assert any("Entry count mismatch" in error for error in dropped.errors)

    reordered_path = tmp_path / "reordered.jsonl"
    reordered_path.write_text("\n".join(reversed(lines)) + "\n", encoding="utf-8")
    reordered = verify(reordered_path)
    assert not reordered.passed
    assert any("sequence mismatch" in error for error in reordered.errors)

    wrong_root = verify(audit_path, expected_root="f" * 64)
    assert not wrong_root.passed
    assert any("Chain root mismatch" in error for error in wrong_root.errors)


def _snapshot_fixture(tmp_path: Path, collected_at: datetime):
    artifact_path = tmp_path / "snapshot.json"
    artifact_path.write_text('{"status":"ready"}', encoding="utf-8")
    snapshot = UpstreamSnapshot(
        id="snapshot-a",
        source="custom",
        mountPath="/fixtures/snapshots/a",
    )
    artifact = SnapshotArtifact(
        snapshot_id=snapshot.id,
        source=snapshot.source,
        path=artifact_path,
        collected_at=collected_at,
        metadata={"sha256": hashlib.sha256(artifact_path.read_bytes()).hexdigest()},
    )
    attestation = build_snapshot_attestation(
        snapshot, [artifact], collected_at=collected_at
    )
    return artifact_path, attestation


def test_verify_bundle_checks_snapshot_attestations_for_freshness_and_integrity(
    tmp_path: Path,
) -> None:
    collected_at = datetime(2026, 1, 1, tzinfo=UTC)
    artifact_path, attestation = _snapshot_fixture(tmp_path, collected_at)
    committed = bundle()
    committed.snapshot_attestations = [attestation]
    sign_bundle(committed, "secret")

    fresh = verify_bundle(
        committed,
        secret_key="secret",
        max_snapshot_age_seconds=60,
        require_snapshot_attestations=True,
        snapshot_base_dir=tmp_path,
        now_utc=collected_at + timedelta(seconds=30),
    )
    assert fresh.passed

    stale = verify_bundle(
        committed,
        secret_key="secret",
        max_snapshot_age_seconds=60,
        require_snapshot_attestations=True,
        now_utc=collected_at + timedelta(seconds=120),
    )
    assert not stale.passed
    assert any("Snapshot attestation is stale" in error for error in stale.errors)

    bad_digest_attestation = dict(attestation)
    bad_digest_attestation["source"] = "changed-source"
    tampered_commitment = bundle()
    tampered_commitment.snapshot_attestations = [bad_digest_attestation]
    sign_bundle(tampered_commitment, "secret")
    bad_digest = verify_bundle(
        tampered_commitment,
        secret_key="secret",
        require_snapshot_attestations=True,
        now_utc=collected_at,
    )
    assert not bad_digest.passed
    assert any("Attestation digest mismatch" in error for error in bad_digest.errors)

    artifact_path.write_text('{"status":"modified"}', encoding="utf-8")
    changed_artifact = verify_bundle(
        committed,
        secret_key="secret",
        require_snapshot_attestations=True,
        snapshot_base_dir=tmp_path,
        now_utc=collected_at,
    )
    assert not changed_artifact.passed
    assert any("Artifact hash mismatch" in error for error in changed_artifact.errors)

    missing = bundle()
    sign_bundle(missing, "secret")
    missing_verdict = verify_bundle(
        missing, secret_key="secret", require_snapshot_attestations=True
    )
    assert not missing_verdict.passed
    assert any(
        "missing required snapshot_attestations" in error
        for error in missing_verdict.errors
    )


def test_tampering_new_bundle_commitments_invalidates_hmac_signature() -> None:
    mutations = (
        lambda item: setattr(item, "audit_chain_root", "f" * 64),
        lambda item: item.changed_paths.append("models/forged.sql"),
        lambda item: item.snapshot_attestations.append({"snapshot_id": "forged"}),
    )
    for mutate in mutations:
        signed = bundle()
        signed.audit_chain_root = "a" * 64
        signed.audit_entry_count = 2
        signed.changed_paths = ["models/stg_orders.sql"]
        signed.snapshot_attestations = [{"snapshot_id": "snapshot-a"}]
        sign_bundle(signed, "secret")
        mutate(signed)

        verdict = verify_bundle(signed, secret_key="secret")
        assert not verdict.passed
        assert "<bundle>" in verdict.tampered_receipts


def test_verify_bundle_rejects_tampered_receipt_and_unsigned_bundle() -> None:
    changed = bundle()
    sign_bundle(changed, "secret")
    changed.receipts[0].summary = "forged after signing"
    verdict = verify_bundle(changed, secret_key="secret", required_gates=["unit"])
    assert not verdict.passed
    assert "r-1" in verdict.tampered_receipts
    assert any("fingerprint" in error for error in verdict.errors)

    unsigned = bundle()
    verdict = verify_bundle(unsigned, expected_tree_sha="tree-a", required_gates=["unit"])
    assert not verdict.passed
    assert "<bundle>" in verdict.tampered_receipts
    assert any("unsigned" in error for error in verdict.errors)


def test_verify_bundle_allows_tree_equivalent_merge_commit_but_checks_baseline() -> None:
    signed = bundle()
    sign_bundle(signed, "secret")
    merged_tree_verdict = verify_bundle(
        signed,
        secret_key="secret",
        expected_tree_sha="tree-a",
        expected_commit_sha="merge-commit",
        expected_baseline_sha="base-a",
    )
    assert merged_tree_verdict.passed

    wrong_tree = verify_bundle(signed, secret_key="secret", expected_tree_sha="tree-b")
    assert not wrong_tree.passed
    assert any("Git tree mismatch" in error for error in wrong_tree.errors)

    wrong_baseline = verify_bundle(
        signed, secret_key="secret", expected_tree_sha="tree-a", expected_baseline_sha="base-b"
    )
    assert not wrong_baseline.passed
    assert any("Baseline mismatch" in error for error in wrong_baseline.errors)


def test_unsigned_mode_still_checks_fingerprints_and_required_gates(tmp_path) -> None:
    valid_unsigned = bundle()
    verdict = verify_bundle(
        valid_unsigned,
        expected_tree_sha="tree-a",
        required_gates=["unit"],
        allow_unsigned=True,
    )
    assert verdict.passed

    failed_gate = bundle()
    failed_gate.receipts[0] = receipt(status="failed")
    verdict = verify_bundle(failed_gate, allow_unsigned=True, required_gates=["unit"])
    assert not verdict.passed
    assert verdict.failed_gates == ["unit"]


def test_bundle_json_is_readable_and_custom_verifier_can_be_plugged_in(tmp_path) -> None:
    signed = bundle()
    sign_bundle(signed, "secret", key_id="example")
    payload = json.loads(signed.write(tmp_path / "bundle.json").read_text())
    signatures = {
        item["signature"] for item in payload["receipts"]
    } | {payload["signature"]}

    def verifier(data: bytes, signature: str, algorithm: str, key_id: str | None) -> bool:
        assert data
        assert algorithm == "hmac-sha256"
        assert key_id == "example"
        return signature in signatures

    assert verify_bundle(payload, signature_verifier=verifier, required_gates=["unit"]).passed
