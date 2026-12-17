"""Prefect orchestrator shim and task-ready bundle release gate."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from glovebox.protocols.shim import OrchestratorShim
from glovebox.receipts import SignatureVerifier
from glovebox.shims.airflow import (
    BundleGateError,
    _evaluate_bundle_gate,
    _merge_shim_gate_kwargs,
)


def verify_bundle_for_prefect(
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
    raise_on_failure: bool = True,
) -> dict[str, Any]:
    """Verify a ChangeBundle fail-closed for Prefect task failure semantics."""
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
    summary: dict[str, Any] = {
        "verified": bool(evaluation["verified"]),
        "run_id": evaluation["run_id"],
        "git_sha": evaluation["git_sha"],
        "audit_chain_root": evaluation["audit_chain_root"],
        "receipt_count": evaluation["receipt_count"],
        "warnings": evaluation["warnings"],
        "errors": evaluation["errors"],
    }
    if not summary["verified"] and raise_on_failure:
        reasons = "; ".join(evaluation["errors"])
        raise BundleGateError(
            f"Prefect bundle gate failed for {bundle_path}: {reasons}",
            errors=evaluation["errors"],
        )
    return summary


def make_prefect_bundle_gate(
    bundle_path: Path | str, **kwargs: Any
) -> Callable[[], dict[str, Any]]:
    """Build a zero-argument Prefect task callable for release-gating a ChangeBundle."""

    def _prefect_bundle_gate() -> dict[str, Any]:
        return verify_bundle_for_prefect(bundle_path, **kwargs)

    return _prefect_bundle_gate


class PrefectShim(OrchestratorShim):
    kind = "prefect"

    def __init__(self, config: dict | None = None) -> None:
        self.config = config or {}
        self.home: Path | None = None

    def prepare(self, state_dir: Path) -> None:
        self.home = state_dir / "prefect"
        self.home.mkdir(parents=True, exist_ok=True)

    def env_vars(self) -> dict[str, str]:
        home = str(self.home) if self.home else ""
        return {
            "PREFECT_HOME": home,
            "PREFECT_API_URL": "",
        }

    def verify_bundle(self, bundle_path: Path | str, **kwargs: Any) -> dict[str, Any]:
        """Verify a ChangeBundle using Prefect task failure semantics."""
        merged = _merge_shim_gate_kwargs(self.config, kwargs)
        if "raise_on_failure" in kwargs:
            merged["raise_on_failure"] = kwargs["raise_on_failure"]
        elif "raise_on_failure" in self.config:
            merged["raise_on_failure"] = self.config["raise_on_failure"]
        return verify_bundle_for_prefect(bundle_path, **merged)

    def run_flow(self, *_args: object, **_kwargs: object) -> None:
        raise NotImplementedError("Prefect flow execution is an adapter extension point")

    def teardown(self) -> None:
        self.home = None


__all__ = [
    "BundleGateError",
    "PrefectShim",
    "make_prefect_bundle_gate",
    "verify_bundle_for_prefect",
]
