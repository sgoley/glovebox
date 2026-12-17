"""Inspector for ChangeBundle, execution receipts, and hash-chained audit logs."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from glovebox.audit_chain import GENESIS_HASH, AuditChainVerdict, verify_audit_chain
from glovebox.bridge import verify_patch_scope
from glovebox.collectors import verify_snapshot_attestation
from glovebox.receipts import (
    ChangeBundle,
    ReceiptGate,
    verify_bundle,
    verify_bundle_signature,
    verify_receipt_signature,
)

_DENIAL_MARKERS = (
    "not allowed",
    "policy",
    "denied",
    "tripwire",
    "budget",
    "violation",
    "forbidden",
)
_PROD_DIFF_GATES = frozenset({"prod-diff", "data-diff", "diff_data"})


@dataclass
class InspectionReport:
    """Structured inspection summary of a ChangeBundle and/or audit chain."""

    bundle_path: str | None = None
    audit_log_path: str | None = None
    run_id: str | None = None
    verdict_ok: bool = False
    signature_verified: bool | None = None
    audit_chain: dict[str, Any] = field(default_factory=dict)
    tool_summary: dict[str, Any] = field(default_factory=dict)
    delegations: list[dict[str, Any]] = field(default_factory=list)
    cost_summary: dict[str, Any] = field(default_factory=dict)
    prod_diff_summary: dict[str, Any] = field(default_factory=dict)
    runtime_attestation: dict[str, Any] = field(default_factory=dict)
    snapshot_attestations: list[dict[str, Any]] = field(default_factory=list)
    changed_paths: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def _is_denied_entry(entry: Mapping[str, Any]) -> bool:
    if isinstance(entry.get("allowed"), bool):
        return not entry["allowed"]
    if entry.get("denied") is True:
        return True
    decision = str(entry.get("decision", "")).lower()
    if decision in {"deny", "denied", "block", "blocked"}:
        return True
    if entry.get("success") is False:
        err = str(entry.get("error") or "").lower()
        return any(marker in err for marker in _DENIAL_MARKERS)
    return False


def _entry_actor(entry: Mapping[str, Any]) -> str:
    actor = entry.get("actor") or entry.get("role")
    if isinstance(actor, str) and actor.strip():
        return actor.strip()
    worker_name = entry.get("worker_name")
    if isinstance(worker_name, str) and worker_name.strip():
        return f"worker:{worker_name.strip()}"
    return "unknown"


def _analyze_audit_entries(
    audit_log_path: Path,
    *,
    expected_root: str | None = None,
    expected_count: int | None = None,
) -> tuple[AuditChainVerdict, dict[str, Any], list[dict[str, Any]], str | None]:
    verdict = verify_audit_chain(
        audit_log_path,
        expected_root=expected_root,
        expected_count=expected_count,
    )
    per_tool: Counter[str] = Counter()
    per_actor: Counter[str] = Counter()
    total_calls = 0
    allowed = 0
    denied = 0
    error_count = 0
    run_id: str | None = None
    delegation_buckets: dict[str, dict[str, Any]] = {}

    if audit_log_path.is_file():
        for raw_line in audit_log_path.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            try:
                entry = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue

            if run_id is None and isinstance(entry.get("run_id"), str) and entry["run_id"].strip():
                run_id = entry["run_id"].strip()

            tool_name = str(entry.get("tool") or entry.get("event") or "unknown")
            actor = _entry_actor(entry)
            is_denied = _is_denied_entry(entry)
            has_error = entry.get("success") is False or bool(entry.get("error"))

            total_calls += 1
            per_tool[tool_name] += 1
            per_actor[actor] += 1
            if is_denied:
                denied += 1
            else:
                allowed += 1
            if has_error:
                error_count += 1

            worker_name: str | None = None
            if actor.startswith("worker:"):
                worker_name = actor.removeprefix("worker:")
            elif entry.get("worker_name"):
                worker_name = str(entry["worker_name"])
            elif tool_name == "delegate_worker" and isinstance(entry.get("arguments"), Mapping):
                arg_worker = entry["arguments"].get("worker_name")
                if arg_worker:
                    worker_name = str(arg_worker)

            if worker_name:
                bucket = delegation_buckets.setdefault(
                    worker_name,
                    {
                        "worker": worker_name,
                        "calls": 0,
                        "successes": 0,
                        "errors": 0,
                        "tools": set(),
                        "goals": [],
                    },
                )
                bucket["calls"] += 1
                if has_error:
                    bucket["errors"] += 1
                else:
                    bucket["successes"] += 1
                bucket["tools"].add(tool_name)
                goal = entry.get("worker_goal")
                if not goal and isinstance(entry.get("arguments"), Mapping):
                    goal = entry["arguments"].get("worker_goal")
                if isinstance(goal, str) and goal.strip() and goal.strip() not in bucket["goals"]:
                    bucket["goals"].append(goal.strip())

    delegations = [
        {
            "worker": bucket["worker"],
            "calls": bucket["calls"],
            "successes": bucket["successes"],
            "errors": bucket["errors"],
            "tools": sorted(bucket["tools"]),
            **({"goals": bucket["goals"]} if bucket["goals"] else {}),
        }
        for bucket in sorted(delegation_buckets.values(), key=lambda item: item["worker"])
    ]
    tool_summary = {
        "total_calls": total_calls,
        "allowed": allowed,
        "denied": denied,
        "error_count": error_count,
        "per_tool": dict(sorted(per_tool.items())),
        "per_actor": dict(sorted(per_actor.items())),
    }
    return verdict, tool_summary, delegations, run_id


def _summarize_costs(bundle: ChangeBundle) -> dict[str, Any]:
    if bundle.cost_summary:
        return dict(bundle.cost_summary)
    aggregated: dict[str, Any] = {}
    for receipt in bundle.receipts:
        for key, value in (receipt.cost_summary or {}).items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                aggregated[key] = aggregated.get(key, 0) + value
            elif key not in aggregated:
                aggregated[key] = value
    return aggregated


def _summarize_prod_diff(bundle: ChangeBundle) -> dict[str, Any]:
    diff_receipts = [
        receipt
        for receipt in bundle.receipts
        if receipt.gate_type in _PROD_DIFF_GATES or receipt.tool_name == "diff_data"
    ]
    if not diff_receipts:
        return {"checked": False, "passed": None, "comparisons": []}
    comparisons: list[dict[str, Any]] = []
    for receipt in diff_receipts:
        metrics = receipt.metrics if isinstance(receipt.metrics, Mapping) else {}
        prod_info = metrics.get("prod")
        sandbox_info = metrics.get("sandbox")
        comparisons.append(
            {
                "gate_type": receipt.gate_type,
                "status": receipt.status,
                "summary": receipt.summary,
                "target_assets": list(receipt.target_assets),
                "schema_matches": metrics.get("schema_matches"),
                "row_count_matches": metrics.get("row_count_matches"),
                "content_matches": metrics.get("content_matches"),
                "differences": list(metrics.get("differences") or []),
                "prod_table": (
                    prod_info.get("table")
                    if isinstance(prod_info, Mapping)
                    else metrics.get("prod_table")
                ),
                "sandbox_table": (
                    sandbox_info.get("table")
                    if isinstance(sandbox_info, Mapping)
                    else metrics.get("sandbox_table")
                ),
            }
        )
    return {
        "checked": True,
        "passed": all(receipt.status == "passed" for receipt in diff_receipts),
        "comparisons": comparisons,
    }


def inspect_audit_log(audit_log_path: Path | str) -> InspectionReport:
    """Inspect and verify a hash-chained ``tool-audit.jsonl`` log."""
    path = Path(audit_log_path)
    verdict, tool_summary, delegations, run_id = _analyze_audit_entries(path)
    warnings = list(verdict.errors)
    if tool_summary["denied"] > 0:
        warnings.append(f"{tool_summary['denied']} tool call(s) were denied by policy")

    return InspectionReport(
        bundle_path=None,
        audit_log_path=str(path),
        run_id=run_id,
        verdict_ok=verdict.passed,
        signature_verified=None,
        audit_chain={
            "valid": verdict.passed,
            "entry_count": verdict.entry_count,
            "chain_root": verdict.chain_root,
            "errors": list(verdict.errors),
        },
        tool_summary=tool_summary,
        delegations=delegations,
        warnings=warnings,
    )


def inspect_bundle(
    bundle_path: Path | str,
    *,
    audit_log_path: Path | str | None = None,
    signing_key: str | None = None,
) -> InspectionReport:
    """Inspect a ChangeBundle, its receipts, attestations, and optional audit log."""
    resolved_bundle = Path(bundle_path)
    resolved_audit = Path(audit_log_path) if audit_log_path is not None else None
    try:
        bundle = ChangeBundle.load(resolved_bundle)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return InspectionReport(
            bundle_path=str(resolved_bundle),
            audit_log_path=str(resolved_audit) if resolved_audit else None,
            verdict_ok=False,
            signature_verified=False,
            audit_chain={"valid": None, "entry_count": 0, "chain_root": GENESIS_HASH, "errors": []},
            tool_summary={
                "total_calls": 0,
                "allowed": 0,
                "denied": 0,
                "error_count": 0,
                "per_tool": {},
                "per_actor": {},
            },
            warnings=[f"Could not load change bundle: {exc}"],
        )

    warnings: list[str] = []
    required_gates = sorted({r.gate_type for r in bundle.receipts if r.gate_type})

    if signing_key is not None:
        gate_verdict = verify_bundle(
            bundle,
            secret_key=signing_key,
            allow_unsigned=False,
            required_gates=required_gates,
            audit_log_path=resolved_audit,
        )
        bundle_sig_ok = bool(bundle.signature) and verify_bundle_signature(bundle, signing_key)
        receipts_sig_ok = all(
            bool(receipt.signature) and verify_receipt_signature(receipt, signing_key)
            for receipt in bundle.receipts
        )
        signature_verified = bundle_sig_ok and receipts_sig_ok
        verdict_ok = gate_verdict.passed
        warnings.extend(gate_verdict.errors)
    else:
        signature_verified = False
        if bundle.signature:
            warnings.append(
                "Bundle is signed, but no signing_key was provided to verify signature"
            )
        else:
            warnings.append("Change bundle is unsigned")

        structural_errors: list[str] = []
        gate_verdict = ReceiptGate.prove_completion(required_gates, bundle.receipts)
        for tampered_id in gate_verdict.tampered_receipts:
            structural_errors.append(f"Receipt {tampered_id} fingerprint is invalid")
        if gate_verdict.missing_gates:
            structural_errors.append(
                "Missing required gates: " + ", ".join(gate_verdict.missing_gates)
            )
        if gate_verdict.failed_gates:
            structural_errors.append(
                "Required gates did not pass: " + ", ".join(gate_verdict.failed_gates)
            )
        if bundle.changed_paths:
            scope = verify_patch_scope(bundle.changed_paths)
            structural_errors.extend(scope.errors)
        for attestation in bundle.snapshot_attestations:
            structural_errors.extend(verify_snapshot_attestation(attestation))
        warnings.extend(structural_errors)
        verdict_ok = not structural_errors

    if resolved_audit is not None:
        chain_verdict, tool_summary, delegations, audit_run_id = _analyze_audit_entries(
            resolved_audit,
            expected_root=bundle.audit_chain_root,
            expected_count=bundle.audit_entry_count,
        )
        audit_chain = {
            "valid": chain_verdict.passed,
            "entry_count": chain_verdict.entry_count,
            "chain_root": chain_verdict.chain_root,
            "errors": list(chain_verdict.errors),
        }
        if not bundle.audit_chain_root and signing_key is None:
            msg = "Change bundle is missing audit_chain_root to verify audit_log_path"
            if msg not in warnings:
                warnings.append(msg)
            verdict_ok = False
        if not chain_verdict.passed:
            for err in chain_verdict.errors:
                if err not in warnings:
                    warnings.append(err)
            verdict_ok = False
        if tool_summary["denied"] > 0:
            warnings.append(f"{tool_summary['denied']} tool call(s) were denied by policy")
    else:
        audit_run_id = None
        audit_chain = {
            "valid": None,
            "entry_count": bundle.audit_entry_count or 0,
            "chain_root": bundle.audit_chain_root or "",
            "errors": [],
        }
        tool_summary = {
            "total_calls": 0,
            "allowed": 0,
            "denied": 0,
            "error_count": 0,
            "per_tool": {},
            "per_actor": {},
        }
        delegations = []
        if bundle.audit_chain_root:
            warnings.append(
                "Bundle records audit_chain_root, but no audit_log_path was provided"
            )

    runtime_att = (
        dict(bundle.runtime_attestation)
        if isinstance(bundle.runtime_attestation, Mapping)
        else {}
    )
    run_id = (
        str(runtime_att["run_id"])
        if runtime_att.get("run_id")
        else audit_run_id
        or bundle.baseline_bundle_id
        or (bundle.receipts[0].invocation_id if bundle.receipts else None)
    )

    return InspectionReport(
        bundle_path=str(resolved_bundle),
        audit_log_path=str(resolved_audit) if resolved_audit else None,
        run_id=run_id,
        verdict_ok=verdict_ok,
        signature_verified=signature_verified,
        audit_chain=audit_chain,
        tool_summary=tool_summary,
        delegations=delegations,
        cost_summary=_summarize_costs(bundle),
        prod_diff_summary=_summarize_prod_diff(bundle),
        runtime_attestation=runtime_att,
        snapshot_attestations=[dict(item) for item in bundle.snapshot_attestations],
        changed_paths=list(bundle.changed_paths),
        warnings=list(dict.fromkeys(warnings)),
    )


def format_inspection_report(
    report: InspectionReport,
    *,
    fmt: Literal["text", "markdown", "json"] = "text",
) -> str:
    """Format an ``InspectionReport`` for terminal, PR comment, or JSON consumption."""
    if fmt == "json":
        return json.dumps(report.to_dict(), indent=2, sort_keys=True, default=str)

    verdict_label = "PASS" if report.verdict_ok else "FAIL"
    sig_label = (
        "N/A"
        if report.signature_verified is None
        else ("verified" if report.signature_verified else "unverified")
    )
    chain = report.audit_chain or {}
    chain_valid = chain.get("valid")
    chain_label = "not checked" if chain_valid is None else ("valid" if chain_valid else "INVALID")
    tools = report.tool_summary or {}

    if fmt == "text":
        lines = [
            f"Glovebox Inspection: {verdict_label}",
            f"  Run ID:            {report.run_id or 'unknown'}",
        ]
        if report.bundle_path:
            lines.append(f"  Bundle:            {report.bundle_path}")
        if report.audit_log_path:
            lines.append(f"  Audit log:         {report.audit_log_path}")
        if report.signature_verified is not None:
            lines.append(f"  Signature:         {sig_label}")
        lines.append(
            f"  Audit chain:       {chain_label} "
            f"(entries={chain.get('entry_count', 0)}, root={chain.get('chain_root') or 'none'})"
        )
        lines.append(
            f"  Tool calls:        total={tools.get('total_calls', 0)}, "
            f"allowed={tools.get('allowed', 0)}, "
            f"denied={tools.get('denied', 0)}, "
            f"errors={tools.get('error_count', 0)}"
        )
        if tools.get("per_tool"):
            lines.append(
                "  Per tool:          "
                + ", ".join(f"{name}={count}" for name, count in sorted(tools["per_tool"].items()))
            )
        if tools.get("per_actor"):
            lines.append(
                "  Per actor:         "
                + ", ".join(f"{name}={count}" for name, count in sorted(tools["per_actor"].items()))
            )
        if report.delegations:
            lines.append("  Delegations:")
            for item in report.delegations:
                lines.append(
                    f"    - {item['worker']}: calls={item['calls']}, "
                    f"errors={item['errors']}, tools={','.join(item.get('tools', []))}"
                )
        if report.cost_summary:
            lines.append(
                "  Cost summary:      "
                + ", ".join(f"{k}={v}" for k, v in sorted(report.cost_summary.items()))
            )
        if report.prod_diff_summary.get("checked"):
            diff_status = "PASS" if report.prod_diff_summary.get("passed") else "FAIL"
            lines.append(
                f"  Prod diff:         {diff_status} "
                f"({len(report.prod_diff_summary.get('comparisons', []))} comparison(s))"
            )
        if report.changed_paths:
            lines.append(f"  Changed paths:     {len(report.changed_paths)} file(s)")
        if report.snapshot_attestations:
            lines.append(f"  Snapshots:         {len(report.snapshot_attestations)} attestation(s)")
        if report.warnings:
            lines.append("  Warnings:")
            for warning in report.warnings:
                lines.append(f"    ! {warning}")
        return "\n".join(lines)

    if fmt == "markdown":
        lines = [
            f"## Glovebox Inspection: {verdict_label}",
            "",
            f"- **Run ID:** `{report.run_id or 'unknown'}`",
        ]
        if report.bundle_path:
            lines.append(f"- **Bundle:** `{report.bundle_path}`")
        if report.audit_log_path:
            lines.append(f"- **Audit log:** `{report.audit_log_path}`")
        if report.signature_verified is not None:
            lines.append(f"- **Signature:** `{sig_label}`")
        lines.append(
            f"- **Audit chain:** `{chain_label}` "
            f"(`{chain.get('entry_count', 0)}` entries, root `{chain.get('chain_root') or 'none'}`)"
        )
        lines.extend(
            [
                "",
                "### Tool summary",
                "",
                "| Total | Allowed | Denied | Errors |",
                "| --- | --- | --- | --- |",
                f"| {tools.get('total_calls', 0)} | {tools.get('allowed', 0)} | "
                f"{tools.get('denied', 0)} | {tools.get('error_count', 0)} |",
            ]
        )
        if tools.get("per_tool"):
            lines.extend(["", "**Per tool:** " + ", ".join(
                f"`{name}` ({count})" for name, count in sorted(tools["per_tool"].items())
            )])
        if tools.get("per_actor"):
            lines.extend(["", "**Per actor:** " + ", ".join(
                f"`{name}` ({count})" for name, count in sorted(tools["per_actor"].items())
            )])
        if report.delegations:
            lines.extend(
                [
                    "",
                    "### Delegations",
                    "",
                    "| Worker | Calls | Errors | Tools |",
                    "| --- | --- | --- | --- |",
                ]
            )
            for item in report.delegations:
                lines.append(
                    f"| `{item['worker']}` | {item['calls']} | {item['errors']} | "
                    + ", ".join(f"`{t}`" for t in item.get("tools", []))
                    + " |"
                )
        if report.cost_summary:
            lines.extend(["", "### Cost summary", ""])
            lines.extend(
                f"- `{key}`: `{value}`" for key, value in sorted(report.cost_summary.items())
            )
        if report.prod_diff_summary.get("checked"):
            diff_status = "PASS" if report.prod_diff_summary.get("passed") else "FAIL"
            lines.extend(["", f"### Prod diff: {diff_status}", ""])
            for comp in report.prod_diff_summary.get("comparisons", []):
                diffs = "; ".join(comp.get("differences") or []) or comp.get("summary", "")
                lines.append(
                    f"- `{comp.get('gate_type')}` ({comp.get('status')}): {diffs}"
                )
        if report.changed_paths:
            lines.extend(["", "### Changed paths", ""])
            lines.extend(f"- `{path}`" for path in report.changed_paths)
        if report.warnings:
            lines.extend(["", "### Warnings", ""])
            lines.extend(f"- {warning}" for warning in report.warnings)
        return "\n".join(lines) + "\n"

    raise ValueError(f"Unsupported report format: {fmt!r}")


__all__ = [
    "InspectionReport",
    "format_inspection_report",
    "inspect_audit_log",
    "inspect_bundle",
]
