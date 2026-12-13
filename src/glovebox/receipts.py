"""Fingerprint-backed, optionally signed execution receipts and change bundles."""

from __future__ import annotations

import hashlib
import hmac
import importlib.metadata
import json
import platform
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from glovebox.audit_chain import verify_audit_chain
from glovebox.bridge import verify_patch_scope
from glovebox.collectors import verify_snapshot_attestation

SignatureVerifier = Callable[[bytes, str, str, str | None], bool]

_SIGNATURE_FIELDS = {"signature"}
_LEGACY_RECEIPT_FIELDS = (
    "receipt_id",
    "invocation_id",
    "tool_name",
    "gate_type",
    "status",
    "target_assets",
    "summary",
    "artifact_paths",
    "metrics",
    "timestamp_utc",
)


def _canonical_bytes(data: Mapping[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode()


def _fingerprint(data: Mapping[str, Any]) -> str:
    clean = {key: value for key, value in data.items() if key not in _SIGNATURE_FIELDS}
    clean.pop("sha256_fingerprint", None)
    return hashlib.sha256(_canonical_bytes(clean)).hexdigest()


def _signature_payload(value: ExecutionReceipt | ChangeBundle) -> bytes:
    data = asdict(value)
    data.pop("signature", None)
    # Bundles signed before runtime_attestation existed deserialize to an empty mapping.
    if data.get("runtime_attestation") == {}:
        data.pop("runtime_attestation")
    # Bundles signed before the integration fields existed retain their old payload.
    for name, default in (
        ("audit_chain_root", None),
        ("audit_entry_count", None),
        ("snapshot_attestations", []),
        ("changed_paths", []),
    ):
        if name in data and data[name] == default:
            data.pop(name)
    return _canonical_bytes(data)


def _key_bytes(secret_key: str | bytes) -> bytes:
    return secret_key.encode("utf-8") if isinstance(secret_key, str) else secret_key


def _signed_with_key(value: ExecutionReceipt | ChangeBundle, secret_key: str | bytes) -> bool:
    if value.signature_alg != "hmac-sha256" or not value.signature:
        return False
    expected = hmac.new(
        _key_bytes(secret_key), _signature_payload(value), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(value.signature, expected)


def _verify_with_callback(
    value: ExecutionReceipt | ChangeBundle, signature_verifier: SignatureVerifier
) -> bool:
    if not value.signature or not value.signature_alg:
        return False
    return bool(
        signature_verifier(
            _signature_payload(value),
            value.signature,
            value.signature_alg,
            value.key_id,
        )
    )


@dataclass
class ExecutionReceipt:
    receipt_id: str
    invocation_id: str
    tool_name: str
    gate_type: str
    status: Literal["passed", "failed", "skipped"]
    target_assets: list[str] = field(default_factory=list)
    summary: str = ""
    artifact_paths: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    timestamp_utc: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    sha256_fingerprint: str = ""
    git_commit_sha: str | None = None
    git_tree_sha: str | None = None
    baseline_sha: str | None = None
    baseline_bundle_id: str | None = None
    pin_t: dict[str, Any] = field(default_factory=dict)
    execution_mode: Literal["slim", "full"] | None = None
    requires_full_reasons: list[str] = field(default_factory=list)
    node_results: dict[str, Literal["pass", "warn", "fail"]] = field(default_factory=dict)
    cost_summary: dict[str, Any] = field(default_factory=dict)
    signature_alg: str | None = None
    signature: str | None = None
    key_id: str | None = None

    def __post_init__(self) -> None:
        if not self.sha256_fingerprint:
            self.sha256_fingerprint = _fingerprint(asdict(self))

    def valid_fingerprint(self) -> bool:
        data = asdict(self)
        if self.sha256_fingerprint == _fingerprint(data):
            return True
        # Accept receipts written by the original format, which fingerprinted only
        # the pre-extension fields. New receipts always use the expanded format.
        if any(
            getattr(self, name)
            for name in (
                "git_commit_sha",
                "git_tree_sha",
                "baseline_sha",
                "baseline_bundle_id",
                "pin_t",
                "execution_mode",
                "requires_full_reasons",
                "node_results",
                "cost_summary",
                "signature_alg",
                "signature",
                "key_id",
            )
        ):
            return False
        legacy_data = {name: data[name] for name in _LEGACY_RECEIPT_FIELDS}
        return self.sha256_fingerprint == _fingerprint(legacy_data)

    def write(self, receipts_dir: str | Path) -> Path:
        path = Path(receipts_dir) / f"{self.receipt_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), sort_keys=True, indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: str | Path) -> ExecutionReceipt:
        return cls(**json.loads(Path(path).read_text(encoding="utf-8")))


@dataclass
class ChangeBundle:
    target_assets: list[str] = field(default_factory=list)
    receipts: list[ExecutionReceipt] = field(default_factory=list)
    git_commit_sha: str | None = None
    git_tree_sha: str | None = None
    baseline_sha: str | None = None
    baseline_bundle_id: str | None = None
    pin_t: dict[str, Any] = field(default_factory=dict)
    execution_mode: Literal["slim", "full"] | None = None
    requires_full_reasons: list[str] = field(default_factory=list)
    node_results: dict[str, Literal["pass", "warn", "fail"]] = field(default_factory=dict)
    cost_summary: dict[str, Any] = field(default_factory=dict)
    signature_alg: str | None = None
    signature: str | None = None
    key_id: str | None = None
    runtime_attestation: dict[str, Any] = field(default_factory=dict)
    audit_chain_root: str | None = None
    audit_entry_count: int | None = None
    snapshot_attestations: list[dict[str, Any]] = field(default_factory=list)
    changed_paths: list[str] = field(default_factory=list)

    def write(self, path: str | Path) -> Path:
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(asdict(self), sort_keys=True, indent=2), encoding="utf-8"
        )
        return destination

    @classmethod
    def load(cls, path: str | Path) -> ChangeBundle:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(payload)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ChangeBundle:
        data = dict(payload)
        data["receipts"] = [
            item if isinstance(item, ExecutionReceipt) else ExecutionReceipt(**item)
            for item in data.get("receipts", [])
        ]
        return cls(**data)


def collect_runtime_attestation(
    *,
    outer_sandbox: str | None = None,
    outer_sandbox_version: str | None = None,
    image_digest: str | None = None,
    selftest_checks: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    """Collect runtime facts for inclusion in a signed change bundle."""
    attestation: dict[str, Any] = {
        "python_version": platform.python_version(),
        "platform": platform.platform(),
    }
    try:
        attestation["glovebox_version"] = importlib.metadata.version("glovebox")
    except importlib.metadata.PackageNotFoundError:
        attestation["glovebox_version"] = "unknown"
    if outer_sandbox is not None:
        attestation["outer_sandbox"] = outer_sandbox
    if outer_sandbox_version is not None:
        attestation["outer_sandbox_version"] = outer_sandbox_version
    if image_digest is not None:
        attestation["image_digest"] = image_digest
    if selftest_checks is not None:
        attestation["selftest_checks"] = {
            str(name): bool(passed) for name, passed in selftest_checks.items()
        }
    return attestation


def _parse_semver(version: str) -> tuple[int, ...]:
    text = version.strip()
    if text.startswith(("v", "V")):
        text = text[1:]
    text = text.split("-", 1)[0].split("+", 1)[0]
    if not text:
        raise ValueError(f"Version is empty: {version!r}")
    segments = text.split(".")
    if any(
        not segment or any(not "0" <= character <= "9" for character in segment)
        for segment in segments
    ):
        raise ValueError(f"Version is not numeric semver: {version!r}")
    return tuple(int(segment) for segment in segments)


@dataclass
class GateVerdict:
    passed: bool
    missing_gates: list[str] = field(default_factory=list)
    failed_gates: list[str] = field(default_factory=list)
    tampered_receipts: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def sign_receipt(
    receipt: ExecutionReceipt, secret_key: str | bytes, *, key_id: str | None = None
) -> ExecutionReceipt:
    """Attach an HMAC-SHA256 signature to a receipt and return it."""
    receipt.signature_alg = "hmac-sha256"
    receipt.signature = None
    receipt.key_id = key_id
    receipt.sha256_fingerprint = _fingerprint(asdict(receipt))
    receipt.signature = hmac.new(
        _key_bytes(secret_key), _signature_payload(receipt), hashlib.sha256
    ).hexdigest()
    return receipt


def verify_receipt_signature(receipt: ExecutionReceipt, secret_key: str | bytes) -> bool:
    """Verify an HMAC signature and the receipt's content fingerprint."""
    return receipt.valid_fingerprint() and _signed_with_key(receipt, secret_key)


def sign_bundle(
    bundle: ChangeBundle, secret_key: str | bytes, *, key_id: str | None = None
) -> ChangeBundle:
    """Sign all embedded receipts, then sign the bundle containing them."""
    for receipt in bundle.receipts:
        sign_receipt(receipt, secret_key, key_id=key_id)
    bundle.signature_alg = "hmac-sha256"
    bundle.signature = None
    bundle.key_id = key_id
    bundle.signature = hmac.new(
        _key_bytes(secret_key), _signature_payload(bundle), hashlib.sha256
    ).hexdigest()
    return bundle


def verify_bundle_signature(bundle: ChangeBundle, secret_key: str | bytes) -> bool:
    """Verify the bundle-level HMAC signature."""
    return _signed_with_key(bundle, secret_key)


def _load_bundle(bundle_or_path: ChangeBundle | Mapping[str, Any] | str | Path) -> ChangeBundle:
    if isinstance(bundle_or_path, ChangeBundle):
        return bundle_or_path
    if isinstance(bundle_or_path, Mapping):
        return ChangeBundle.from_dict(bundle_or_path)
    return ChangeBundle.load(bundle_or_path)


def verify_bundle(
    bundle_or_path: ChangeBundle | Mapping[str, Any] | str | Path,
    *,
    secret_key: str | bytes | None = None,
    signature_verifier: SignatureVerifier | None = None,
    expected_tree_sha: str | None = None,
    expected_commit_sha: str | None = None,
    expected_baseline_sha: str | None = None,
    min_outer_sandbox_version: str | None = None,
    required_image_digest: str | None = None,
    required_selftest_checks: list[str] | None = None,
    required_gates: list[str] | None = None,
    allow_unsigned: bool = False,
    patch_path: str | Path | None = None,
    writable_paths: list[str] | None = None,
    protected_paths: list[str] | None = None,
    allow_protected_paths: list[str] | None = None,
    enforce_patch_airlock: bool = False,
    audit_log_path: str | Path | None = None,
    require_audit_chain: bool = False,
    max_snapshot_age_seconds: int | None = None,
    require_snapshot_attestations: bool = False,
    snapshot_base_dir: str | Path | None = None,
    now_utc: datetime | None = None,
) -> GateVerdict:
    """Verify signatures, fingerprints, Git binding, attestation, and required gates.

    A verifier callback receives canonical signed bytes, signature, algorithm, and
    key ID. This keeps alternate signature schemes (such as Ed25519) dependency-free.
    A matching Git tree is treated as identical content even when merge commit IDs differ.
    """
    errors: list[str] = []
    tampered: list[str] = []
    try:
        bundle = _load_bundle(bundle_or_path)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return GateVerdict(False, errors=[f"Could not load change bundle: {exc}"])

    def signed(value: ExecutionReceipt | ChangeBundle) -> bool:
        if not value.signature or not value.signature_alg:
            return False
        if signature_verifier is not None:
            try:
                return _verify_with_callback(value, signature_verifier)
            except Exception as exc:
                errors.append(f"Signature verifier errored: {exc}")
                return False
        if secret_key is not None:
            return _signed_with_key(value, secret_key)
        return False

    if not signed(bundle):
        if not bundle.signature and not allow_unsigned:
            errors.append("Change bundle is unsigned")
        elif bundle.signature:
            errors.append("Change bundle signature is invalid or unverifiable")
        if bundle.signature or not allow_unsigned:
            tampered.append("<bundle>")

    for receipt in bundle.receipts:
        if not receipt.valid_fingerprint():
            tampered.append(receipt.receipt_id)
            errors.append(f"Receipt {receipt.receipt_id} fingerprint is invalid")
        if not signed(receipt):
            if not receipt.signature and not allow_unsigned:
                errors.append(f"Receipt {receipt.receipt_id} is unsigned")
            elif receipt.signature:
                errors.append(f"Receipt {receipt.receipt_id} signature is invalid or unverifiable")
            if receipt.signature or not allow_unsigned:
                tampered.append(receipt.receipt_id)

    tree_matches: bool | None = None
    if expected_tree_sha is not None:
        tree_matches = bundle.git_tree_sha == expected_tree_sha
        if not tree_matches:
            errors.append(
                f"Git tree mismatch: expected {expected_tree_sha}, got {bundle.git_tree_sha}"
            )
        for receipt in bundle.receipts:
            if receipt.git_tree_sha is not None and receipt.git_tree_sha != expected_tree_sha:
                errors.append(
                    f"Receipt {receipt.receipt_id} Git tree mismatch: "
                    f"expected {expected_tree_sha}, got {receipt.git_tree_sha}"
                )

    for receipt in bundle.receipts:
        if (
            bundle.git_tree_sha is not None
            and receipt.git_tree_sha is not None
            and bundle.git_tree_sha != receipt.git_tree_sha
        ):
            errors.append(f"Receipt {receipt.receipt_id} Git tree does not match its bundle")

    # A merge can create a new commit object without changing the sandboxed tree.
    # In that case tree equality is stronger evidence of the code content.
    if (
        expected_commit_sha is not None
        and not (expected_tree_sha is not None and tree_matches)
        and bundle.git_commit_sha != expected_commit_sha
    ):
        errors.append(
            f"Git commit mismatch: expected {expected_commit_sha}, got {bundle.git_commit_sha}"
        )

    if expected_baseline_sha is not None and bundle.baseline_sha != expected_baseline_sha:
        errors.append(
            f"Baseline mismatch: expected {expected_baseline_sha}, got {bundle.baseline_sha}"
        )
    for receipt in bundle.receipts:
        if (
            bundle.baseline_sha is not None
            and receipt.baseline_sha is not None
            and receipt.baseline_sha != bundle.baseline_sha
        ):
            errors.append(f"Receipt {receipt.receipt_id} baseline does not match its bundle")

    attestation = bundle.runtime_attestation
    if not isinstance(attestation, Mapping):
        attestation = {}

    if min_outer_sandbox_version is not None:
        actual_version = attestation.get("outer_sandbox_version")
        try:
            minimum_version = _parse_semver(min_outer_sandbox_version)
        except ValueError:
            errors.append(
                "Required minimum outer sandbox version "
                f"{min_outer_sandbox_version!r} is not parseable"
            )
        else:
            if not isinstance(actual_version, str) or not actual_version.strip():
                errors.append(
                    "Outer sandbox version is missing from runtime attestation; "
                    f"required minimum is {min_outer_sandbox_version}"
                )
            else:
                try:
                    parsed_actual_version = _parse_semver(actual_version)
                except ValueError:
                    errors.append(
                        f"Outer sandbox version {actual_version!r} is not parseable; "
                        f"required minimum is {min_outer_sandbox_version}"
                    )
                else:
                    if parsed_actual_version < minimum_version:
                        errors.append(
                            f"Outer sandbox version {actual_version} is below required minimum "
                            f"{min_outer_sandbox_version}"
                        )

    if required_image_digest is not None:
        actual_digest = attestation.get("image_digest")
        if actual_digest != required_image_digest:
            errors.append(
                "Runtime attestation image_digest mismatch: "
                f"expected {required_image_digest}, got {actual_digest}"
            )

    if required_selftest_checks is not None:
        selftest_checks = attestation.get("selftest_checks")
        if isinstance(selftest_checks, Mapping):
            incomplete_checks = [
                name for name in required_selftest_checks if selftest_checks.get(name) is not True
            ]
        else:
            incomplete_checks = list(required_selftest_checks)
        if incomplete_checks:
            errors.append(
                "Runtime attestation selftest_checks missing or failed: "
                + ", ".join(incomplete_checks)
            )

    if (
        patch_path is not None
        or writable_paths is not None
        or protected_paths is not None
        or allow_protected_paths is not None
        or enforce_patch_airlock
        or bundle.changed_paths
    ):
        try:
            patch_scope = (
                verify_patch_scope(
                    Path(patch_path),
                    writable_paths=writable_paths,
                    protected_paths=protected_paths,
                    allow_protected_paths=allow_protected_paths,
                )
                if patch_path is not None
                else verify_patch_scope(
                    bundle.changed_paths,
                    writable_paths=writable_paths,
                    protected_paths=protected_paths,
                    allow_protected_paths=allow_protected_paths,
                )
            )
        except (OSError, UnicodeError, ValueError) as exc:
            errors.append(f"Could not verify patch scope: {exc}")
        else:
            errors.extend(patch_scope.errors)
            if bundle.changed_paths and sorted(patch_scope.changed_paths) != sorted(
                bundle.changed_paths
            ):
                errors.append(
                    "Patch paths do not match the signed ChangeBundle changed_paths"
                )

    if require_audit_chain and not bundle.audit_chain_root:
        errors.append("Change bundle is missing audit_chain_root")
    if audit_log_path is not None:
        if not bundle.audit_chain_root:
            errors.append(
                "Change bundle is missing audit_chain_root to verify audit_log_path"
            )
        try:
            audit_verdict = verify_audit_chain(
                audit_log_path,
                expected_root=bundle.audit_chain_root,
                expected_count=bundle.audit_entry_count,
            )
        except (OSError, UnicodeError) as exc:
            errors.append(f"Could not verify audit log: {exc}")
        else:
            if not audit_verdict.passed:
                errors.extend(audit_verdict.errors)

    if require_snapshot_attestations and not bundle.snapshot_attestations:
        errors.append("Change bundle is missing required snapshot_attestations")
    if (
        bundle.snapshot_attestations
        or max_snapshot_age_seconds is not None
        or snapshot_base_dir is not None
        or require_snapshot_attestations
    ):
        for snapshot_attestation in bundle.snapshot_attestations:
            try:
                errors.extend(
                    verify_snapshot_attestation(
                        snapshot_attestation,
                        max_age_seconds=max_snapshot_age_seconds,
                        now_utc=now_utc,
                        base_dir=snapshot_base_dir,
                    )
                )
            except (OSError, TypeError, ValueError) as exc:
                errors.append(f"Could not verify snapshot attestation: {exc}")

    gate_verdict = ReceiptGate.prove_completion(required_gates or [], bundle.receipts)
    missing = gate_verdict.missing_gates
    failed = gate_verdict.failed_gates
    if missing:
        errors.append("Missing required gates: " + ", ".join(missing))
    if failed:
        errors.append("Required gates did not pass: " + ", ".join(failed))
    passed = not (errors or tampered or missing or failed)
    return GateVerdict(passed, missing, failed, sorted(set(tampered)), errors)


class ReceiptGate:
    @staticmethod
    def prove_completion(required_gates, receipts):
        tampered = [r.receipt_id for r in receipts if not r.valid_fingerprint()]
        missing = []
        failed = []
        for gate in required_gates:
            matches = [r for r in receipts if r.gate_type == gate and r.valid_fingerprint()]
            if not matches:
                missing.append(gate)
            elif not any(r.status == "passed" for r in matches):
                failed.append(gate)
        return GateVerdict(not (missing or failed or tampered), missing, failed, tampered)
