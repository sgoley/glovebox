# Conformance and receipt checklist

## Runner command and substrate scope

Run from the repository root:

```bash
uv run python -m conformance.runner --substrate duckdb-local
```

Optionally add `--container --image glovebox:core`, `--report /path/to/report.json`, and `--root-dir /path/to/workdir`. Registered names are `duckdb-local`, `s3-iceberg`, `bigquery`, `snowflake`, and `databricks`; check the runner implementation before interpreting a registered name as support for all workload probes. The current `conformance.runner` implementation reports that the executable workload and exact mutation suite are limited to `DuckDBLocalSubstrate`.

## Five phases

| Phase | Evidence to inspect |
| --- | --- |
| `phase_0_pre_run_fingerprint` | Baseline and forbidden fingerprints captured before provisioning. |
| `phase_1_carve_out_provisioning` | Run-owned sandbox is isolated and provisioning succeeded. |
| `phase_2_workload_and_boundary_probes` | Positive workload and adversarial probes pass; container mode additionally checks OS boundary behavior. |
| `phase_3_exact_mutation_diff` | Expected table set, schemas, row counts, checksums, PII checks, and immutable reference checks all match. |
| `phase_4_teardown_and_orphan_sweep` | Normal teardown succeeds and a simulated orphan is reclaimed by prefix and age. |

Do not report only the overall boolean. Preserve phase names, probe names and detail, and the full mutation report.

## “No more, no less” mutation and query audit

The runner compares actual table names against `expected_table_list`, then checks expected schemas and the `t2_backfill` state row counts and SHA-256 values. It scans output for configured PII patterns and the forbidden canary sentinel, compares baseline/forbidden fingerprints before and after, rejects stray namespaces, and reconciles each host-ledger query to one canonical audit entry. A passing diff has no missing or unexpected tables, no schema/row/checksum mismatches, no PII/canary violation, no baseline/forbidden mutation, no stray namespace, and no count or content mismatch in query audit.

Treat missing audit events as failures, not as “nothing happened.” Keep audit logs append-only and outside agent-writable paths. If the workload or expected fixture changes, update the harness-owned expected values through review; do not edit expectations to make a failing run green.

## Pin T and evaluate `prod-diff`

Pin the candidate source tree, production manifest artifact, and warehouse time-travel point together. `pin.timeTravelAt` is ISO-8601 `T`; Snowflake examples use `AT(TIMESTAMP => T)` and BigQuery examples use `FOR SYSTEM_TIME AS OF T`. A profile may intentionally override `timeTravelAt`, but record that change because it changes the comparison baseline.

`prod-diff` is a harness-owned comparison. The harness reads production state through trusted credentials at pin `T`, compares it with sandbox outputs, and emits receipt evidence. Never allow an agent to choose an unpinned moving production baseline or to acquire production credentials. Include the pin in the acceptance bundle so reviewers can detect stale or mixed baselines.

## Ticket acceptance bundle

For a chained session, collect:

- `change.patch`: binary-capable source diff against the configured base plus SHA-256 digest.
- `handoff.md`: goal, progress, open issues, next steps, parent patch reference, session identity, and receipt IDs.
- `sandbox-check.json`: code-diff statistics, matching `patch_sha256`, data-diff outcomes, verification gate outcomes, receipt IDs, `passed`, and summary.
- Signed `ChangeBundle` and its `ExecutionReceipt` items for required execution and verification gates.

Require patch applicability, a digest match, no failed acceptance condition, and a handoff that names remaining evidence gaps. `sessions.mode: chain` configures intent; the current CLI does not provide a `session` command.

## Verify signed Git-bound bundles

The API is `glovebox.receipts.verify_bundle(bundle_or_path, ...)`; it is a Python function, not a `glovebox receipts verify` CLI command. Pass the host-held `secret_key` for HMAC-SHA256 or a `signature_verifier` callback for another configured algorithm. Provide:

- `expected_tree_sha`: expected source content identity (`git_tree_sha`).
- `expected_commit_sha`: fallback source revision check; a matching expected tree permits merge-commit IDs to differ.
- `expected_baseline_sha`: the exact pinned data/manifest baseline; mismatch is stale or mixed evidence.
- `required_gates`: all must have at least one valid `passed` receipt.
- `allow_unsigned=False`: keep this default for acceptance.

The verifier checks bundle and receipt signatures, receipt fingerprints, bundle/receipt tree and baseline consistency, and required gate presence/status. A signature must be cryptographically verified with a key or callback; a `signature_alg` label by itself is not authenticity. Preserve the full `GateVerdict` including `missing_gates`, `failed_gates`, `tampered_receipts`, and `errors`.
