# Google BigQuery

Glovebox's BigQuery deployment uses **ephemeral dataset families plus a trusted host executor**. The sandbox container remains credential-free and network-closed; the host broker is the only component that can use Google Cloud credentials. This makes BigQuery suitable for warehouse-fidelity dbt review without standing up persistent `beta` or `staging` warehouse environments.

A complete, schema-valid reference manifest is available at [`examples/bigquery-dbt-hybrid/glovebox.yaml`](https://github.com/sgoley/glovebox/blob/main/examples/bigquery-dbt-hybrid/glovebox.yaml). Pair it with the [release gating](release-gating.md) workflow when the evidence bundle gates a production deployment.

## Trust boundary and host opt-in

The default remains fail-closed:

- Sandbox containers carry no Application Default Credentials, service-account keys, cloud tokens, or live upstream API access.
- Inside a container, cloud adapters are planners only. Lifecycle operations that would touch BigQuery refuse to run unless a host-side executor is bound.
- `network: none` means the sandbox itself cannot reach `bigquery.googleapis.com`; network access belongs to the separate trusted host process.

Live execution is explicit host opt-in, either per command:

```bash
glovebox up examples/bigquery-dbt-hybrid/glovebox.yaml \
  --profile warehouse-sandbox \
  --host-executor
```

or through the host environment:

```bash
export GLOVEBOX_HOST_EXECUTOR=1
glovebox mcp examples/bigquery-dbt-hybrid/glovebox.yaml --profile warehouse-sandbox
```

The opt-in is refused when `GLOVEBOX_IN_SANDBOX=1` (or the official sandbox-container marker) is present. Never pass `--host-executor` to a process inside the sandbox image; run the MCP broker, lifecycle command, or release verifier on the trusted host that already has narrowly scoped Google Cloud credentials.

## Dataset families and lifecycle hygiene

BigQuery isolation is dataset-scoped. A hybrid profile names a family stem such as `_sandbox_${RUN_ID}` and provisions every entry in `namespaceSuffixes` as one atomic family:

```yaml
targetNamespace: "_sandbox_${RUN_ID}"
namespaceSuffixes: ["_staging", "_intermediate", "_marts"]
readOnlyNamespaces: [analytics_raw, analytics_marts, external_events]
ttlMinutes: 240
retainHours: 48
orphanSweep:
  enabled: true
  namespacePrefix: "_sandbox_"
  maxAgeMinutes: 240
```

For each dataset in the family, the host executor enforces:

- `default_table_expiration_ms` derived from `ttlMinutes` (or the longer review hold);
- `default_partition_expiration_ms = NULL`, so historical partitions are not silently dropped while the sandbox exists;
- run labels such as `glovebox_run_id` and `glovebox_expires_at` for ownership and reconciliation;
- idempotent creation/update through the BigQuery dataset API, including `update_dataset` for the expiration and label fields when a dataset already exists.

Use two principals rather than one broad identity:

1. the **harness principal** creates, updates, holds, reconciles, and deletes sandbox datasets; and
2. the **sandbox principal** receives write access only to the ephemeral family and read access only to explicitly declared upstream datasets.

Do not grant the sandbox principal project-wide editor or owner roles. External or sensitive upstream datasets can additionally use `namespacePolicies`; for example, an external events dataset can require an `event_date` predicate before a bounded read-only query is admitted.

## Review holds and orphan sweeping

Normal teardown deletes every dataset in the family with contents. For PR review, explicitly extend retention instead of weakening the sweeper:

```bash
glovebox hold examples/bigquery-dbt-hybrid/glovebox.yaml \
  --profile warehouse-sandbox \
  --run-id "$RUN_ID" \
  --retain-hours 48 \
  --host-executor
```

A hold labels the family, extends table expiration, and is respected by the orphan sweep until it expires. Cleanup is constrained by the same unified prefix declared in the profile:

```bash
# Plan only by default; add --execute on the trusted host to delete.
glovebox sweep examples/bigquery-dbt-hybrid/glovebox.yaml \
  --profile warehouse-sandbox \
  --host-executor
```

Keep `orphanSweep.namespacePrefix` narrow and shared by provisioning, holds, teardown, and sweeping. A broad prefix is a data-loss risk, so the executor validates the prefix shape before deleting anything.

## Bounded read-only queries and cost enforcement

Agents do not receive raw warehouse access. They call governed tools such as `preview_sample` and `bounded_readonly_query` through `HostBroker`. The broker:

1. validates that the SQL is read-only and single-purpose;
2. applies external-table namespace predicates before dispatch;
3. reserves each query against `maxQueries`, per-query `maxBytesBilled`, and the cumulative `maxTotalBytesBilled` budget;
4. submits host-side read-only jobs with the `glovebox_run_id` label;
5. reconciles actual billed bytes after completion and fails closed if the cumulative budget is exceeded.

`maxBytesBilled` is not sufficient by itself: it caps one job, while `maxTotalBytesBilled` bounds the whole run. The broker owns that cumulative ledger and keeps it outside agent control.

After a run, reconcile the ledger with `INFORMATION_SCHEMA.JOBS`, scoped to the run label and region (for example `region-us` for location `US`). Reconciliation totals bytes billed and processed, counts jobs, and flags referenced datasets outside the declared sandbox family or read-only namespaces. A job without a matching host audit record, or a read from an undeclared namespace, is a failed release gate rather than a warning.

## dbt execution and signed receipts

When the host executor is bound, the built-in `DbtHostHandler` backs the governed transformation tools:

- `run_transform` performs the configured dbt slim/deferred build or run;
- `run_tests` executes the selected dbt test slice, including release-check tags;
- `diff_schema` compares sandbox relations with the pinned baseline.

The handler runs on the trusted host, uses the pinned production manifest for deferral, and never exposes host credentials to the sandbox. `HostBroker` writes signed `ExecutionReceipt`s for receipt-producing tools when a signing key is configured. Verification suites aggregate those receipts into `receipts/bundle.json`, bound to the Git tree and baseline SHA.

Use the manifest's `transform` block for slim CI execution:

```yaml
transform:
  engine: dbt
  projectDir: /workspace
  stateSnapshotId: dbt-prod-manifest
  defer: true
  favorState: true
  selection: state:modified+
  excludeTags: [heavy_backfill]
  keepModifiedExcludedTags: true
```

Then require `dbt-dry-run`, `dbt-test`, `cost-gate`, `lock-check`, and `sqlfluff` evidence before production deployment. The exact Airflow, Dagster, and GitHub Actions handoff is documented in [Release gating](release-gating.md).

## Profile shape

The reference profile is intentionally host-brokered and network-closed:

```yaml
warehouse-sandbox:
  engine: bigquery
  mode: hybrid
  targetNamespace: "_sandbox_${RUN_ID}"
  namespaceSuffixes: ["_staging", "_intermediate", "_marts"]
  readOnlyNamespaces: [analytics_raw, analytics_marts, external_events]
  ttlMinutes: 240
  retainHours: 48
  network: none
  auth: host-broker
  limits:
    timeoutSeconds: 1800
    maxBytesBilled: 10737418240
    maxTotalBytesBilled: 53687091200
    maxQueries: 250
  engineOptions:
    project: example-analytics-dev
    location: US
```

Use placeholder project IDs such as `example-analytics-dev` in public examples, and inject real project, principal, and secret values only through trusted host configuration.
