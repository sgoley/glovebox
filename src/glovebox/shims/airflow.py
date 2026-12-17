"""Airflow orchestrator shim and fail-closed bundle release gate."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from glovebox.protocols.shim import OrchestratorShim
from glovebox.receipts import ChangeBundle, SignatureVerifier, verify_bundle

_GATE_CONFIG_KEYS = frozenset(
    {
        "signing_key",
        "signing_key_env",
        "audit_log_path",
        "require_audit_chain",
        "required_image_digest",
        "max_snapshot_age_seconds",
        "enforce_airlock",
        "expected_git_sha",
        "expected_tree_sha",
        "expected_baseline_sha",
        "min_outer_sandbox_version",
        "required_selftest_checks",
        "required_gates",
        "allow_unsigned",
        "patch_path",
        "writable_paths",
        "protected_paths",
        "allow_protected_paths",
        "require_snapshot_attestations",
        "snapshot_base_dir",
        "now_utc",
        "signature_verifier",
    }
)


class BundleGateError(RuntimeError):
    """Raised when a Glovebox ChangeBundle fails release-gate verification."""

    def __init__(self, message: str, *, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors: list[str] = list(errors or [])


def _merge_shim_gate_kwargs(
    config: Mapping[str, Any], kwargs: Mapping[str, Any]
) -> dict[str, Any]:
    merged = {key: value for key, value in config.items() if key in _GATE_CONFIG_KEYS}
    merged.update(kwargs)
    return merged


def _audit_run_id(audit_log_path: Path | str | None) -> str | None:
    if audit_log_path is None:
        return None
    path = Path(audit_log_path)
    if not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, Mapping):
            value = entry.get("run_id")
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _evaluate_bundle_gate(
    bundle_path: Path | str,
    *,
    signing_key: str | None = None,
    signing_key_env: str = "GLOVEBOX_SIGNING_KEY",
    audit_log_path: Path | str | None = None,
    require_audit_chain: bool = False,
    required_image_digest: str | None = None,
    max_snapshot_age_seconds: int | None = None,
    enforce_airlock: bool = True,
    expected_git_sha: str | None = None,
    expected_tree_sha: str | None = None,
    expected_baseline_sha: str | None = None,
    min_outer_sandbox_version: str | None = None,
    required_selftest_checks: list[str] | None = None,
    required_gates: list[str] | None = None,
    allow_unsigned: bool = False,
    patch_path: Path | str | None = None,
    writable_paths: list[str] | None = None,
    protected_paths: list[str] | None = None,
    allow_protected_paths: list[str] | None = None,
    require_snapshot_attestations: bool = False,
    snapshot_base_dir: Path | str | None = None,
    now_utc: datetime | None = None,
    signature_verifier: SignatureVerifier | None = None,
) -> dict[str, Any]:
    path = Path(bundle_path)
    try:
        bundle = ChangeBundle.load(path)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return {
            "verified": False,
            "run_id": None,
            "git_sha": None,
            "git_tree_sha": None,
            "baseline_sha": None,
            "audit_chain_root": None,
            "receipt_count": 0,
            "warnings": [],
            "errors": [f"Could not load change bundle from {path}: {exc}"],
            "missing_gates": [],
            "failed_gates": [],
            "tampered_receipts": [],
            "bundle_path": str(path),
        }

    resolved_key = (
        signing_key if signing_key is not None else (os.environ.get(signing_key_env) or None)
    )

    verdict = verify_bundle(
        bundle,
        secret_key=resolved_key,
        signature_verifier=signature_verifier,
        expected_tree_sha=expected_tree_sha,
        expected_commit_sha=expected_git_sha,
        expected_baseline_sha=expected_baseline_sha,
        min_outer_sandbox_version=min_outer_sandbox_version,
        required_image_digest=required_image_digest,
        required_selftest_checks=required_selftest_checks,
        required_gates=required_gates,
        allow_unsigned=allow_unsigned,
        patch_path=patch_path,
        writable_paths=writable_paths,
        protected_paths=protected_paths,
        allow_protected_paths=allow_protected_paths,
        enforce_patch_airlock=enforce_airlock,
        audit_log_path=audit_log_path,
        require_audit_chain=require_audit_chain,
        max_snapshot_age_seconds=max_snapshot_age_seconds,
        require_snapshot_attestations=require_snapshot_attestations,
        snapshot_base_dir=snapshot_base_dir,
        now_utc=now_utc,
    )

    runtime_att = (
        bundle.runtime_attestation if isinstance(bundle.runtime_attestation, Mapping) else {}
    )
    runtime_run_id = runtime_att.get("run_id")
    run_id = (
        str(runtime_run_id)
        if runtime_run_id
        else _audit_run_id(audit_log_path)
        or bundle.baseline_bundle_id
        or (bundle.receipts[0].invocation_id if bundle.receipts else None)
    )

    warnings: list[str] = []
    for node, status in sorted(bundle.node_results.items()):
        if status == "warn":
            warnings.append(f"Node {node} reported status 'warn'")
    for receipt in bundle.receipts:
        if receipt.status == "skipped":
            warnings.append(f"Receipt {receipt.receipt_id} ({receipt.gate_type}) was skipped")
    if bundle.audit_chain_root and audit_log_path is None and not require_audit_chain:
        warnings.append("Bundle records audit_chain_root, but no audit_log_path was provided")

    errors = list(verdict.errors)
    if (
        not verdict.passed
        and resolved_key is None
        and not allow_unsigned
        and signature_verifier is None
    ):
        errors.append(
            f"No signing key configured (signing_key is None and {signing_key_env} is unset)"
        )
    if not verdict.passed and not errors:
        errors.append("Bundle verification failed")

    return {
        "verified": bool(verdict.passed),
        "run_id": run_id,
        "git_sha": bundle.git_commit_sha or bundle.git_tree_sha,
        "git_tree_sha": bundle.git_tree_sha,
        "baseline_sha": bundle.baseline_sha,
        "audit_chain_root": bundle.audit_chain_root,
        "receipt_count": len(bundle.receipts),
        "warnings": warnings,
        "errors": errors,
        "missing_gates": list(verdict.missing_gates),
        "failed_gates": list(verdict.failed_gates),
        "tampered_receipts": list(verdict.tampered_receipts),
        "bundle_path": str(path),
    }


def verify_bundle_for_airflow(
    bundle_path: Path | str,
    *,
    signing_key: str | None = None,
    signing_key_env: str = "GLOVEBOX_SIGNING_KEY",
    audit_log_path: Path | str | None = None,
    require_audit_chain: bool = False,
    required_image_digest: str | None = None,
    max_snapshot_age_seconds: int | None = None,
    enforce_airlock: bool = True,
    expected_git_sha: str | None = None,
    expected_tree_sha: str | None = None,
    expected_baseline_sha: str | None = None,
    min_outer_sandbox_version: str | None = None,
    required_selftest_checks: list[str] | None = None,
    required_gates: list[str] | None = None,
    allow_unsigned: bool = False,
    patch_path: Path | str | None = None,
    writable_paths: list[str] | None = None,
    protected_paths: list[str] | None = None,
    allow_protected_paths: list[str] | None = None,
    require_snapshot_attestations: bool = False,
    snapshot_base_dir: Path | str | None = None,
    now_utc: datetime | None = None,
    signature_verifier: SignatureVerifier | None = None,
) -> dict[str, Any]:
    """Verify a ChangeBundle fail-closed and return an XCom-serializable summary."""
    evaluation = _evaluate_bundle_gate(
        bundle_path,
        signing_key=signing_key,
        signing_key_env=signing_key_env,
        audit_log_path=audit_log_path,
        require_audit_chain=require_audit_chain,
        required_image_digest=required_image_digest,
        max_snapshot_age_seconds=max_snapshot_age_seconds,
        enforce_airlock=enforce_airlock,
        expected_git_sha=expected_git_sha,
        expected_tree_sha=expected_tree_sha,
        expected_baseline_sha=expected_baseline_sha,
        min_outer_sandbox_version=min_outer_sandbox_version,
        required_selftest_checks=required_selftest_checks,
        required_gates=required_gates,
        allow_unsigned=allow_unsigned,
        patch_path=patch_path,
        writable_paths=writable_paths,
        protected_paths=protected_paths,
        allow_protected_paths=allow_protected_paths,
        require_snapshot_attestations=require_snapshot_attestations,
        snapshot_base_dir=snapshot_base_dir,
        now_utc=now_utc,
        signature_verifier=signature_verifier,
    )
    if not evaluation["verified"]:
        reasons = "; ".join(evaluation["errors"])
        raise BundleGateError(
            f"Airflow bundle gate failed for {bundle_path}: {reasons}",
            errors=evaluation["errors"],
        )
    return {
        "verified": True,
        "run_id": evaluation["run_id"],
        "git_sha": evaluation["git_sha"],
        "audit_chain_root": evaluation["audit_chain_root"],
        "receipt_count": evaluation["receipt_count"],
        "warnings": evaluation["warnings"],
    }


def make_airflow_bundle_gate(
    bundle_path: Path | str, **kwargs: Any
) -> Callable[[], dict[str, Any]]:
    """Build a zero-argument Airflow task callable for release-gating a ChangeBundle."""

    def _airflow_bundle_gate() -> dict[str, Any]:
        return verify_bundle_for_airflow(bundle_path, **kwargs)

    return _airflow_bundle_gate


class AirflowShim(OrchestratorShim):
    kind = "airflow"

    def __init__(self, config: dict | None = None) -> None:
        self.config = config or {}
        self.home: Path | None = None

    def prepare(self, state_dir: Path) -> None:
        self.home = state_dir / "airflow"
        self.home.mkdir(parents=True, exist_ok=True)

    def env_vars(self) -> dict[str, str]:
        home = str(self.home) if self.home else ""
        return {
            "AIRFLOW_HOME": home,
            "AIRFLOW__CORE__UNIT_TEST_MODE": "True",
            "AIRFLOW__CORE__LOAD_EXAMPLES": "False",
        }

    def verify_bundle(self, bundle_path: Path | str, **kwargs: Any) -> dict[str, Any]:
        """Verify a ChangeBundle using Airflow release-gate semantics."""
        return verify_bundle_for_airflow(
            bundle_path, **_merge_shim_gate_kwargs(self.config, kwargs)
        )

    def run_task(self, *_args: object, **_kwargs: object) -> None:
        raise NotImplementedError("Airflow task execution is an adapter extension point")

    def teardown(self) -> None:
        self.home = None


__all__ = [
    "AirflowShim",
    "BundleGateError",
    "make_airflow_bundle_gate",
    "verify_bundle_for_airflow",
]
