# Deployment patterns

Glovebox describes the boundary and lifecycle that a trusted host should provide. The local DuckDB adapter is executable. BigQuery, Snowflake, and Databricks adapters currently emit deterministic plans; AWS S3 and Iceberg are represented by the conformance substrate contract. The cloud pages below are implementation guides for a host broker, not claims that the open-source CLI provisions cloud resources today.

## Compare the substrates

| Substrate | Best fit | Carve-out and baseline | Identity and network | Cost and cleanup | Current Glovebox status |
| --- | --- | --- | --- | --- | --- |
| [Local DuckDB](local-duckdb.md) | Fast, repeatable development and CI without cloud credentials | Copy an immutable baseline database into per-run DuckDB state; named checkpoints are file copies | Hermetic, no network; four DuckDB settings lock down external access and extension loading | Local memory/thread limits; explicit `down`, plus prefix-based local orphan sweep | Implemented reference adapter |
| [Snowflake + SPCS](snowflake-spcs.md) | Snowflake data with the compute and identity boundary kept in-account | Clone a database or schema into a run namespace; protect upstream namespaces as read-only | Per-service OAuth identity; zero-egress Cortex path or narrowly scoped External Access Integration (EAI) | Warehouse and query caps, TTL tags, hourly Snowflake orphan task | SPCS renderer and dry-run adapter; live host executor is not included |
| [AWS S3 + Iceberg + DuckDB](aws-s3-iceberg.md) | Portable file/table fixtures and an AWS-hosted execution boundary | Immutable S3 `baseline/`, explicitly denied `forbidden/`, and writable `_sandbox_<run_id>/`; Iceberg catalog supplies table metadata | Task role and host broker own AWS credentials; sandbox uses a narrow proxy if any egress is needed | Query/resource caps and S3 lifecycle expiry for sandbox prefixes | Conformance substrate contract; live AWS SDK executor is not included |
| [Google BigQuery](bigquery.md) | Warehouse-native SQL tests against BigQuery datasets | Ephemeral `_sandbox_<run_id>` dataset populated with zero-copy clones; upstream datasets stay `hybrid` read-only | Host broker supplies short-lived identity; agent tools receive bounded query access | `maximum_bytes_billed`, aggregate run caps, dataset table TTL, and job-history reconciliation | Dry-run planner; live executor is not included |
| [Databricks Unity Catalog](databricks.md) | Delta or Iceberg workflows governed by Unity Catalog | Run-scoped schema/catalog with shallow clones; upstream catalogs and schemas are read-only | Brokered identity and grants limited to the run namespace | SQL warehouse limits, query-history reconciliation, and TTL orphan sweep | Dry-run planner; live executor is not included |

Transform engine choice is orthogonal to the substrate. See [Transform engines](transform-engines.md) for the dbt Core, dbt Fusion, and SQLMesh execution, isolation, verification, and image-layer comparison.

## Decision guide

1. **Choose Local DuckDB** when a fixture-sized workload fits one container and you need a fast offline loop. It is the reference for immutable reset, replay, and agent-boundary tests.
2. **Choose SPCS** when Snowflake data should stay in the account and operators want Snowflake to own service identity, stages, compute, and orphan cleanup. Prefer the `two-service` topology and Cortex inference when supported.
3. **Choose S3 + Iceberg** when the source of truth is object storage, table format portability matters, or an AWS workload needs a container executor independent of a single warehouse.
4. **Choose BigQuery** for dataset-level test isolation, native query billing controls, and warehouse SQL with an auditable job ledger.
5. **Choose Databricks** when the main assets are governed through Unity Catalog and Delta/Iceberg shallow clones provide the needed isolation.

Across cloud options, require the same invariants: protected immutable inputs, explicit denial of forbidden data, one writable run namespace, bounded query cost, a logical clock, auditable operations, and cleanup after both normal completion and process failure. If those invariants cannot be enforced by grants and the host broker, use a smaller local fixture or a different substrate.

## Lifecycle shape

```mermaid
flowchart LR
  M[Resolve manifest and run ID] --> S[Collect and redact snapshots]
  S --> B[Create isolated run carve-out]
  B --> I[Mount immutable fixtures]
  I --> A[Run governed tools and replay ticks]
  A --> E[Reconcile evidence and query ledger]
  E --> D[Drop run state]
  D --> O[Orphan sweep backstop]
```

The manifest and `glovebox plan` describe intended steps. A deployment-specific, trusted host integration must perform cloud provisioning, credential brokering, verification, teardown, and sweeping.
