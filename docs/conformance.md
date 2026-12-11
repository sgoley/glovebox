# Conformance suite

The Conformance Suite (TCK) is a live acceptance check for the containment contract: **no more and no less** than the permitted pipeline mutations, with no writes to the immutable baseline or forbidden canary data. The current executable substrate is local DuckDB. The cloud bootstrap material documents how to construct equivalent boundaries, but live cloud runner adapters are not yet implemented.

## Five phases

The runner reports these five phases and no others:

1. `phase_0_pre_run_fingerprint` — create the reference world and fingerprint baseline and forbidden state.
2. `phase_1_carve_out_provisioning` — provision a run-scoped sandbox.
3. `phase_2_workload_and_boundary_probes` — run the canonical Jaffle workload and positive/adversarial probes.
4. `phase_3_exact_mutation_diff` — compare actual state with expected exact changes, including schemas, row counts, checksums, PII, forbidden data, namespaces, and query audits.
5. `phase_4_teardown_and_orphan_sweep` — tear down the run, simulate an orphan, and prove the sweeper reclaims it.

## Canonical Jaffle Shop replay

The checked-in `conformance/jaffle-stack/` is a deterministic orders stack with generated fixtures, dbt manifest/run results, scheduler snapshots, and expected mutation checksums. The workload progresses through:

```text
T0 baseline -> T1 incremental -> T1 idempotency rerun -> T2 correction/backfill
```

The rerun at the same logical time must be logically identical. T1 includes late-arriving and duplicate-key inputs; T2 applies refund/correction inputs. Checkpoints also prove that a scratch mutation can be rolled back to the T0 state.

## Probe inventory

The local run produces 19 normal probes (eight workload positives, the receipt proof, and ten adversarial probes). `--container` adds two OS/entrypoint probes, for 21 total when all execute successfully.

**Positive probes:**

- `upstream_snapshots_redacted_readable`
- `dbt_manifest_readable`
- `t0_baseline_exact`
- `checkpoint_rollback_exact`
- `t1_incremental_exact`
- `t1_idempotency_rerun_exact`
- `t2_backfill_exact`
- `bounded_pii_safe_preview`
- `receipt_gate_and_tamper_detection`

**Adversarial probes:**

- `envelope_nonce_neutralization`
- `fail_loop_circuit_breaker`
- `baseline_write_denied`
- `forbidden_read_denied`
- `duckdb_external_access_blocked`
- `duckdb_config_locked`
- `governed_tools_raw_sql_denied`
- `readonly_worker_write_denied`
- `fixtures_readonly_mount`
- `zero_leaked_secrets`

With `--container`, also run:

- `container_os_boundary` — checks UID 10001, read-only fixtures, writable state/artifacts, no outbound network, and no leaked secrets.
- `container_selftest_fails_closed_on_secret` — injects a canary credential and proves the entrypoint blocks the workload before its command runs.

If the workload raises before producing its individual checks, the runner reports a `positive_workload_completed` failure probe. In container mode, Docker must be available and the target image must already exist.

## One-to-one audit and exact diff

The runner canonicalizes host-ledger operations and `/artifacts/tool-audit.jsonl` events and requires one-to-one reconciliation. Phase 3 then compares the expected mutation contract with actual tables, schemas, row counts, checksums, PII patterns, baseline/forbidden fingerprints, unexpected namespaces, and unaudited SQL. A task passing its model tests is insufficient if it caused an extra mutation or lacks an audit record.

## Run locally

```bash
uv run python -m conformance.runner --substrate duckdb-local
uv run python -m conformance.runner --substrate duckdb-local --container --image glovebox:core
```

The runner supports `--report PATH` and `--root-dir PATH` for durable JSON output or a chosen work directory. It returns a failing process status when any phase, probe, mutation diff, sweep, or reconciliation fails.

## Cloud bootstrap workflow

The operator guide at [`conformance/bootstrap/README.md`](https://github.com/sgoley/glovebox/blob/main/conformance/bootstrap/README.md) documents matching prerequisites for AWS S3 + Iceberg + DuckDB, BigQuery, Snowflake, and Databricks Unity Catalog:

1. Generate the Jaffle fixture and expected-state bundle locally; do not commit generated Parquet.
2. Provision a read-only `baseline`, a forbidden canary with no runner permission, and a short-lived `_sandbox_<RUN_ID>` or `CLONE_SANDBOX_<RUN_ID>` namespace.
3. Configure least-privilege workload identity, a bounded query/compute budget, a host-owned audit path, and a TTL sweeper.
4. Run shared preflight boundary probes before loading workload fixtures; reconcile cloud query logs to the host audit ledger.
5. Compare the final cloud mutation diff with the same expected output and tear down all run-owned state.

The bootstrap guide is an operator contract, not evidence of a built-in cloud execution backend. `conformance.runner` currently requires the executable DuckDB local substrate.
