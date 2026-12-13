from __future__ import annotations

import hashlib
import hmac
import json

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
    legacy_payload = {key: value for key, value in payload.items() if key != "signature"}
    payload["signature"] = hmac.new(
        b"secret",
        json.dumps(legacy_payload, sort_keys=True, separators=(",", ":")).encode(),
        hashlib.sha256,
    ).hexdigest()

    loaded = ChangeBundle.from_dict(payload)

    assert loaded.runtime_attestation == {}
    assert verify_bundle(loaded, secret_key="secret", required_gates=["unit"]).passed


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
