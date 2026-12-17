# Databricks Unity Catalog

Unity Catalog can scope a run to a dedicated catalog or schema while preserving read-only access to shared upstream data. Delta and Iceberg shallow clones reduce the cost of preparing a representative copy, subject to source format and workspace permissions. Glovebox provides `DatabricksEngineAdapter` for deterministic planning alongside `DatabricksExecutor` for host-side Unity Catalog execution and `DatabricksConformanceSubstrate` for TCK verification.

## Namespace and clone layout

Allocate a run-specific schema such as `glovebox_sandbox._sandbox_<run_id>` or a dedicated run catalog where catalog-level isolation is required. Create Delta or Iceberg tables in that namespace using `SHALLOW CLONE` from approved baseline tables. Shallow clones share underlying data files with the source, so keep source tables immutable for the run and validate retention/vacuum behavior before relying on a clone for a long-running job.

Use `hybrid` mode to list the allowed upstream catalogs or schemas and grant the sandbox identity only the read permissions it needs there. Grant create, modify, and drop only inside the run namespace. Do not give the agent workspace owner rights or permission to alter the baseline catalog.

## Workload and cost controls

Apply SQL warehouse size, auto-stop, concurrency, and statement timeout policies appropriate to the run. Enforce per-query and cumulative query budgets in the host broker, then record query ID, run ID, principal, warehouse, elapsed time, and bytes/compute metrics exposed by the workspace. A profile's `maxBytesBilled` field is part of the shared limit contract; Databricks-specific integrations must map it to meaningful engine or broker controls rather than assume the cloud planner enforces it.

## Reconcile and sweep

Reconcile the host tool ledger against `system.query.history` for the run's principal, time range, and query tags. Reject untagged or unaudited queries and reads from namespaces not declared by the profile. Attach an owner, run ID, creation time, and TTL to each sandbox schema or catalog.

The orphan sweep scans only approved catalogs for schemas whose names use the configured sandbox prefix, checks expiration metadata, and drops expired run-owned objects. Follow the workspace's retention and shallow-clone rules when deleting; never use a global cleanup identity that can drop arbitrary shared schemas.

## Host-side `DatabricksExecutor` and conformance

`glovebox.adapters.databricks.DatabricksExecutor` executes Unity Catalog operations on the trusted host (via `databricks.sql` or an injected DB-API connection):

- `provision_schema(...)`: creates `<catalog>.<schema>` only when `<schema>` matches the configured sandbox prefix (`_sandbox_` or `sandbox_*`), sets `glovebox_run_id`, `glovebox_expires_at`, and `glovebox_hold` in schema `COMMENT` and `DBPROPERTIES`, and materializes requested tables via `CREATE OR REPLACE TABLE ... SHALLOW CLONE ...`.
- `execute_readonly(...)`: enforces `validate_readonly_sql()`, `check_namespace_policy()`, and declared `readOnlyNamespaces` via `sqlglot` AST checks, returning rows and capturing `statement_id` metadata.
- `hold_ttl(...)`, `teardown(...)`, and `sweep_orphans(...)`: extend `DBPROPERTIES` expiration holds, execute prefix-guarded `DROP SCHEMA IF EXISTS ... CASCADE`, and sweep expired unheld schemas via `SHOW SCHEMAS` and `DESCRIBE SCHEMA EXTENDED`.

On the trusted host, bind `DatabricksEngineAdapter(..., executor=DatabricksExecutor(...))` or opt in with `--host-executor` / `GLOVEBOX_HOST_EXECUTOR=1` (always rejected inside sandbox containers).

For live TCK verification against a Databricks SQL warehouse, `conformance.substrates.databricks.DatabricksConformanceSubstrate` backs the five-phase conformance contract using `GLOVEBOX_CONFORMANCE_DATABRICKS_*` (or `GLOVEBOX_DATABRICKS_*`) configuration.

## Profile sketch

```yaml
profiles:
  databricks-ci:
    engine: databricks
    mode: hybrid
    targetNamespace: glovebox_sandbox._sandbox_${RUN_ID}
    readOnlyNamespaces: [main.analytics_baseline]
    ttlMinutes: 120
    orphanSweep:
      enabled: true
      namespacePrefix: _sandbox_
      maxAgeMinutes: 180
    network: proxy-only
    auth: host-broker
    limits:
      timeoutSeconds: 600
      maxQueries: 100
```

This is a declaration for a host-side executor, not a working connection configuration. See the [deployment comparison](index.md) and the [cloud bootstrap contract](https://github.com/sgoley/glovebox/blob/main/conformance/bootstrap/README.md).
