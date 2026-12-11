# Google BigQuery

BigQuery's dataset boundary gives a host broker a clear place to allocate short-lived writable state while keeping production or shared upstream datasets read-only. The Glovebox BigQuery adapter currently validates the profile and emits a dry-run lifecycle plan; a trusted host integration must execute jobs, apply IAM, and reconcile cost.

## Dataset layout

Keep baseline and forbidden inputs in separately managed datasets. For each run, allocate a dataset named `_sandbox_<run_id>` in the configured project and location. Populate it with zero-copy clones or snapshots of the tables required by the workload. Grant the sandbox read access to explicitly listed upstream datasets in `hybrid` mode and write access only to its own dataset.

The runner principal should have no access to the forbidden dataset. An explicit deny is not the BigQuery model; use IAM grants at project/dataset/table scope so no inherited project-level role or authorized view unintentionally exposes the canary. Test access with the same short-lived principal used for the run.

## Query cost and time-to-live

Set the per-query `maximum_bytes_billed` job configuration for every query submitted through the broker. Apply a second, cumulative per-run `maxTotalBytesBilled` budget in the host ledger; the per-job cap alone does not bound the sum of many queries. Also enforce `timeoutSeconds`, `maxQueries`, and an appropriate concurrency limit.

Set the run dataset's `default_table_expiration_ms` from `ttlMinutes` so copied or generated tables expire even if the job disappears. The dataset itself still needs explicit teardown and an orphan sweep. Do not assign an overly short table TTL to shared baseline tables.

## Audit and orphan sweep

Record job ID, principal, run ID, bytes billed, referenced datasets, and result status for every tool invocation. Reconcile this host ledger against `region-<location>.INFORMATION_SCHEMA.JOBS` (or the applicable project/region view), scoped to the run's job labels and time window. Fail the run if a query reads an undeclared dataset, exceeds the budget, or has no matching audit record.

The scheduled orphan sweep lists datasets with the `_sandbox_` prefix, checks the run ownership and age metadata, then deletes expired matches with contents. Scope the service identity to the designated project and only the allocated dataset namespace. Table expiration is a safety net; the sweep is needed to remove empty datasets and other owned resources.

## Profile sketch

```yaml
profiles:
  bq-ci:
    engine: bigquery
    mode: hybrid
    targetNamespace: _sandbox_${RUN_ID}
    readOnlyNamespaces: [analytics_baseline]
    ttlMinutes: 120
    orphanSweep:
      enabled: true
      namespacePrefix: _sandbox_
      maxAgeMinutes: 180
    network: none
    auth: host-broker
    limits:
      timeoutSeconds: 600
      maxBytesBilled: 2000000000
      maxTotalBytesBilled: 10000000000
      maxQueries: 100
```

The profile describes a planned carve-out. The open-source adapter cannot submit BigQuery jobs or enforce the profile limits itself. Use the [deployment comparison](index.md) to compare this with a fully local replay or with the [cloud bootstrap contract](https://github.com/sgoley/glovebox/blob/main/conformance/bootstrap/README.md).
