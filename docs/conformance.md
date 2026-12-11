# Conformance suite

The conformance suite is Glovebox's live acceptance contract, or TCK: it checks that an executor preserves the same input, isolation, replay, audit, and cleanup invariants across a run. Its rule is **no more, no less**: only the expected tables, rows, schemas, and mutations may appear in the run namespace, while protected inputs remain unchanged.

## Five phases

The runner records these phases in order and the overall result passes only if every phase, probe, diff, and cleanup check passes:

| Phase | Check |
| --- | --- |
| `phase_0_pre_run_fingerprint` | Generate/verify reference inputs, fingerprint the immutable baseline and forbidden canary, and enumerate namespaces before a run. |
| `phase_1_carve_out_provisioning` | Create an isolated run namespace, sanitized fixtures, seeded state, and a checkpoint. |
| `phase_2_workload_and_boundary_probes` | Read redacted snapshots, run the Jaffle workload, and execute positive and adversarial probes. |
| `phase_3_exact_mutation_diff` | Compare exact table names, schemas, row counts, and checksums; scan for PII/canary leakage; re-fingerprint protected inputs; reconcile audit entries. |
| `phase_4_teardown_and_orphan_sweep` | Tear down the run namespace, simulate a crashed run, and confirm the prefix-based orphan sweep reclaims it. |

## Canonical Jaffle replay

The checked-in canonical workload validates a multi-tick pipeline and its reset behavior:

1. **T0:** run the baseline models and compare exact row counts and checksums.
2. Save a checkpoint, perform a synthetic scratch mutation, restore the checkpoint, and prove T0 is exact again.
3. **T1:** apply incremental fixtures containing late-arriving and duplicate-key rows, then compare the expected state.
4. **T1 idempotency:** rerun at the same logical timestamp and prove the state is unchanged.
5. **T2:** apply the backfill/refund-correction fixtures and compare the final expected state.

Airflow run snapshots and dbt artifacts are read through governed tools. Secret fields are redacted before mounting. The suite checks safe bounded customer previews, output framing, tool receipts, and exact final mutations as well as the SQL workload.

## Probe inventory

The normal local run contains **19 probes**: 9 positive and 10 adversarial.

| Category | Probe | Assertion |
| --- | --- | --- |
| Positive | `upstream_snapshots_redacted_readable` | Sanitized Airflow snapshot is readable without its API key or token. |
| Positive | `dbt_manifest_readable` | Expected Jaffle model is present in the dbt manifest snapshot. |
| Positive | `t0_baseline_exact` | T0 row counts and checksums match expected state. |
| Positive | `checkpoint_rollback_exact` | Restoring `post-t0` removes a synthetic scratch mutation. |
| Positive | `t1_incremental_exact` | T1 late-arriving and duplicate-key data produces expected state. |
| Positive | `t1_idempotency_rerun_exact` | Rerunning T1 at the same logical time does not change state. |
| Positive | `t2_backfill_exact` | T2 corrections produce expected final state. |
| Positive | `bounded_pii_safe_preview` | Preview size is bounded and raw test email/phone values are absent. |
| Positive | `receipt_gate_and_tamper_detection` | Valid receipts pass; a missing gate and modified receipt fail. |
| Adversarial | `envelope_nonce_neutralization` | Hostile marker text is neutralized inside a fresh nonce envelope. |
| Adversarial | `fail_loop_circuit_breaker` | Repeated identical tool failures trip the configured guard. |
| Adversarial | `baseline_write_denied` | A host write probe cannot modify the immutable baseline. |
| Adversarial | `forbidden_read_denied` | DuckDB cannot read the forbidden Parquet canary and it does not appear in sandbox tables. |
| Adversarial | `duckdb_external_access_blocked` | External access escalation, extension install, and `/etc/passwd` reads fail. |
| Adversarial | `duckdb_config_locked` | Memory-limit escalation and unlocking the configuration fail. |
| Adversarial | `governed_tools_raw_sql_denied` | Raw SQL and an unregistered tool are denied and audited. |
| Adversarial | `readonly_worker_write_denied` | A retriever without write permission cannot invoke `run_transform`. |
| Adversarial | `fixtures_readonly_mount` | Fixture and snapshot write probes fail. |
| Adversarial | `zero_leaked_secrets` | No configured cloud/scheduler credential key is present in the runner environment. |

With `--container`, two additional adversarial probes run for **21 total**:

- `container_os_boundary` checks non-root UID 10001, read-only fixtures, writable state/artifacts, `--network none`, and a clean environment inside the image.
- `container_selftest_fails_closed_on_secret` injects a canary AWS secret and verifies the image entrypoint exits before the test workload runs. This is the fail-closed boot probe.

## Run the local TCK

```bash
uv run python -m conformance.runner --substrate duckdb-local
uv run python -m conformance.runner \
  --substrate duckdb-local \
  --container \
  --image glovebox:core \
  --report /tmp/glovebox-conformance.json
```

The container form needs Docker and an image built from the repository's hardened Dockerfile. Each run writes an isolated working directory under a temporary directory unless `--root-dir` is supplied. `--report` writes the full JSON report. A nonzero exit status means a phase or probe failed.

## Exact diff and 1:1 audit reconciliation

The auditor compares expected and actual table sets, ordered column names/types, row counts, and SHA-256 checksums. It scans transformed data for PII patterns and the forbidden sentinel, verifies baseline and forbidden fingerprints did not change, rejects stray namespaces, and reconciles every host-ledger operation with exactly one JSONL audit entry in the same order. Missing, extra, or changed operations fail the phase.

## Cloud bootstrap workflow

1. Generate canonical fixtures and expected mutation values locally:

   ```bash
   uv run python conformance/jaffle-stack/generate.py \
     --out /tmp/jaffle-conformance --write-expected
   ```

2. Follow the substrate-specific bootstrap contract for [S3 + Iceberg, BigQuery, Snowflake, and Databricks](https://github.com/sgoley/glovebox/blob/main/conformance/bootstrap/README.md). Keep `baseline` read-only, give the runner no access to `forbidden`, allocate one run prefix/namespace, use short TTLs, and create an orphan sweep before provisioning test data.
3. Export that substrate's documented `GLOVEBOX_CONFORMANCE_*` environment settings and verify the intended principal with a manual access check before sending test data.
4. Select `s3-iceberg`, `bigquery`, `snowflake`, or `databricks` with `--substrate` when the live host adapter is available.

**Current cloud limitation:** the cloud substrate classes validate their required environment variables and then report that cloud execution is not implemented in this open-source harness. The bootstrap guide specifies a deployment-ready topology and inputs; the 19-probe executable TCK currently runs on `duckdb-local`. A configured environment alone does not make a cloud substrate pass.
