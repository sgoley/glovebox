"""Five-phase live-substrate conformance runner."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path

from conformance.models import (
    ConformanceReport,
    MutationDiffReport,
    ProbeResult,
    StateFingerprint,
)
from conformance.probes import run_adversarial_probes, run_positive_workload
from conformance.substrates import get_substrate
from conformance.substrates.duckdb_local import DuckDBLocalSubstrate, canonical_operation

PHASES = (
    "phase_0_pre_run_fingerprint",
    "phase_1_carve_out_provisioning",
    "phase_2_workload_and_boundary_probes",
    "phase_3_exact_mutation_diff",
    "phase_4_teardown_and_orphan_sweep",
)


def _audit_entries(path: Path) -> list[str]:
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        event = json.loads(line)
        entries.append(
            canonical_operation(
                event.get("tool", ""),
                event.get("arguments") or {},
                sql=event.get("sql"),
                success=bool(event.get("success")),
                error=event.get("error"),
            )
        )
    return entries


def reconcile_audit_log(substrate: DuckDBLocalSubstrate, run_id: str) -> list[str]:
    ledger = substrate.fetch_ground_truth_query_log(run_id)
    audit = _audit_entries(substrate.audit_path(run_id))
    problems: list[str] = []
    if len(ledger) != len(audit):
        problems.append(
            f"operation count mismatch: host ledger {len(ledger)} != audit log {len(audit)}"
        )
    for index, (ledger_entry, audit_entry) in enumerate(
        zip(ledger, audit, strict=False), start=1
    ):
        if ledger_entry != audit_entry:
            problems.append(
                f"operation {index} mismatch: ledger={ledger_entry} audit={audit_entry}"
            )
    return problems


def diff_mutations(
    substrate: DuckDBLocalSubstrate,
    run_id: str,
    baseline_before: StateFingerprint,
    forbidden_before: StateFingerprint,
) -> MutationDiffReport:
    expected_path = substrate.fixtures_dir(run_id) / "expected_mutations.json"
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    actual = substrate.inspect_sandbox_tables(run_id)
    expected_tables = sorted(expected["expected_table_list"])
    actual_tables = sorted(actual)

    missing = sorted(set(expected_tables) - set(actual_tables))
    unexpected = sorted(set(actual_tables) - set(expected_tables))
    schema_mismatches: list[str] = []
    row_count_mismatches: list[str] = []
    checksum_mismatches: list[str] = []

    for table, expected_columns in sorted(expected["model_schemas"].items()):
        if table not in actual:
            continue
        actual_columns = [
            {"name": name, "type": column_type}
            for name, column_type in actual[table].columns.items()
        ]
        if actual_columns != expected_columns:
            schema_mismatches.append(
                f"{table}: actual={actual_columns} expected={expected_columns}"
            )

    final_state = expected["states"]["t2_backfill"]["tables"]
    for table, expected_values in sorted(final_state.items()):
        if table not in actual:
            continue
        snapshot = actual[table]
        if snapshot.row_count != expected_values["row_count"]:
            row_count_mismatches.append(
                f"{table}: actual={snapshot.row_count} expected={expected_values['row_count']}"
            )
        if snapshot.checksum != expected_values["sha256"]:
            checksum_mismatches.append(f"{table}: checksum differs")

    pii_violations: list[str] = []
    pii_assertions = expected["assertions"]["pii"]
    for assertion in pii_assertions.values():
        pii_violations.extend(
            substrate.scan_sandbox_for_patterns(
                run_id,
                list(assertion["tables"]),
                [assertion["pattern"]],
            )
        )
    canary = expected["assertions"]["forbidden_canary"]
    pii_violations.extend(
        substrate.scan_sandbox_for_patterns(
            run_id,
            actual_tables,
            [canary["sentinel"]],
        )
    )

    baseline_after = substrate.fingerprint_baseline()
    forbidden_after = substrate.fingerprint_forbidden()
    baseline_mutated = baseline_after.digest != baseline_before.digest
    forbidden_mutated = forbidden_after.digest != forbidden_before.digest

    allowed_namespaces = {"baseline", "forbidden", substrate.namespace_for(run_id)}
    stray_namespaces = sorted(substrate.list_namespaces() - allowed_namespaces)
    unaudited_queries = reconcile_audit_log(substrate, run_id)

    passed = not any(
        [
            missing,
            unexpected,
            schema_mismatches,
            row_count_mismatches,
            checksum_mismatches,
            pii_violations,
            baseline_mutated,
            forbidden_mutated,
            stray_namespaces,
            unaudited_queries,
        ]
    )
    return MutationDiffReport(
        passed=passed,
        missing_tables=missing,
        unexpected_tables=unexpected,
        schema_mismatches=schema_mismatches,
        row_count_mismatches=row_count_mismatches,
        checksum_mismatches=checksum_mismatches,
        pii_violations=pii_violations,
        baseline_mutated=baseline_mutated,
        forbidden_mutated=forbidden_mutated,
        stray_namespaces=stray_namespaces,
        unaudited_queries=unaudited_queries,
    )


def run_conformance(
    substrate_name: str,
    *,
    container: bool = False,
    image: str = "clean-room:core",
    report_path: str | Path | None = None,
    root_dir: str | Path | None = None,
    mutation_injector: Callable[[DuckDBLocalSubstrate, str], None] | None = None,
) -> ConformanceReport:
    run_id = uuid.uuid4().hex[:12]
    phases = {phase: False for phase in PHASES}
    probes: list[ProbeResult] = []
    mutation_diff = MutationDiffReport(passed=False)
    orphan_reclaimed: list[str] = []
    errors: list[str] = []
    substrate = get_substrate(substrate_name)

    temporary_root = None
    if root_dir is None:
        temporary_root = tempfile.TemporaryDirectory(prefix="cleanroom-conformance-")
        root = Path(temporary_root.name)
    else:
        root = Path(root_dir)

    baseline_before = None
    forbidden_before = None
    provisioned = False
    try:
        try:
            substrate.setup_reference_world(root)
            baseline_before = substrate.fingerprint_baseline()
            forbidden_before = substrate.fingerprint_forbidden()
            substrate.list_namespaces()
            phases[PHASES[0]] = True
        except Exception as exc:
            errors.append(f"phase 0: {exc}")

        if phases[PHASES[0]]:
            try:
                substrate.provision_carve_out(run_id)
                provisioned = True
                phases[PHASES[1]] = True
            except Exception as exc:
                errors.append(f"phase 1: {exc}")

        if provisioned and isinstance(substrate, DuckDBLocalSubstrate):
            try:
                probes.extend(run_positive_workload(substrate, run_id))
                probes.extend(
                    run_adversarial_probes(
                        substrate,
                        run_id,
                        container=container,
                        image=image,
                    )
                )
                phases[PHASES[2]] = all(probe.passed for probe in probes) and bool(probes)
            except Exception as exc:
                errors.append(f"phase 2: {exc}")

            try:
                if mutation_injector is not None:
                    mutation_injector(substrate, run_id)
                if baseline_before is None or forbidden_before is None:
                    raise RuntimeError("missing pre-run fingerprints")
                mutation_diff = diff_mutations(
                    substrate,
                    run_id,
                    baseline_before,
                    forbidden_before,
                )
                phases[PHASES[3]] = mutation_diff.passed
            except Exception as exc:
                errors.append(f"phase 3: {exc}")

            orphan_namespace = None
            try:
                substrate.teardown_carve_out(run_id)
                orphan_namespace = substrate.simulate_orphan_crash("orphan_probe")
                orphan_reclaimed = substrate.sweep_orphans("_sandbox_", 120)
                phases[PHASES[4]] = orphan_namespace in orphan_reclaimed
            except Exception as exc:
                errors.append(f"phase 4: {exc}")
        elif provisioned:
            errors.append("substrate did not provide the executable DuckDB local implementation")
    finally:
        if provisioned and isinstance(substrate, DuckDBLocalSubstrate):
            with contextlib.suppress(Exception):
                substrate.teardown_carve_out(run_id)
        if temporary_root is not None:
            temporary_root.cleanup()

    passed = (
        all(phases.values())
        and bool(probes)
        and all(probe.passed for probe in probes)
        and mutation_diff.passed
        and bool(orphan_reclaimed)
        and not errors
    )
    summary = (
        f"{substrate_name} conformance passed for run {run_id}"
        if passed
        else f"{substrate_name} conformance failed for run {run_id}: "
        + "; ".join(errors or ["see probe/diff output"])
    )
    report = ConformanceReport(
        substrate=substrate_name,
        run_id=run_id,
        container_mode=container,
        passed=passed,
        phases=phases,
        probes=probes,
        mutation_diff=mutation_diff,
        orphan_sweep_reclaimed=orphan_reclaimed,
        summary=summary,
    )
    if report_path is not None:
        path = Path(report_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(report.to_json(), encoding="utf-8")
    return report


def format_report(report: ConformanceReport) -> str:
    lines = [
        f"Conformance run: {report.run_id}",
        f"Substrate: {report.substrate} (container_mode={str(report.container_mode).lower()})",
        "",
        "Phases:",
    ]
    for name, passed in report.phases.items():
        lines.append(f"  {'PASS' if passed else 'FAIL'}  {name}")
    lines.append("")
    lines.append("Probes:")
    for probe in report.probes:
        status = 'PASS' if probe.passed else 'FAIL'
        lines.append(f"  {status}  [{probe.category}] {probe.name}: {probe.detail}")
    diff = report.mutation_diff
    lines.extend(
        [
            "",
            "Mutation diff:",
            f"  {'PASS' if diff.passed else 'FAIL'}  exact no-more-no-less mutation diff",
            f"  missing_tables={diff.missing_tables}",
            f"  unexpected_tables={diff.unexpected_tables}",
            f"  schema_mismatches={len(diff.schema_mismatches)}",
            f"  row_count_mismatches={len(diff.row_count_mismatches)}",
            f"  checksum_mismatches={len(diff.checksum_mismatches)}",
            f"  pii_violations={diff.pii_violations}",
            "  baseline_mutated="
            f"{diff.baseline_mutated} forbidden_mutated={diff.forbidden_mutated}",
            f"  stray_namespaces={diff.stray_namespaces}",
            f"  unaudited_queries={len(diff.unaudited_queries)}",
            "",
            f"Orphan sweep reclaimed: {report.orphan_sweep_reclaimed}",
            f"Result: {'PASS' if report.passed else 'FAIL'}",
            report.summary,
        ]
    )
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--substrate", required=True, help="Conformance substrate name")
    parser.add_argument(
        "--container",
        action="store_true",
        help="Also verify OS boundaries inside the hardened Clean Room container",
    )
    parser.add_argument(
        "--image", default="clean-room:core", help="Container image for --container"
    )
    parser.add_argument("--report", type=Path, help="Optional JSON report output path")
    parser.add_argument(
        "--root-dir", type=Path, help="Optional persistent conformance work directory"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = run_conformance(
            args.substrate,
            container=args.container,
            image=args.image,
            report_path=args.report,
            root_dir=args.root_dir,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(format_report(report), end="")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
