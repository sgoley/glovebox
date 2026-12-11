# Databricks Unity Catalog

Unity Catalog can scope a run to a dedicated catalog or schema while preserving read-only access to shared upstream data. Delta and Iceberg shallow clones can reduce the cost of preparing a representative copy, subject to source format and workspace permissions. Glovebox's Databricks adapter currently emits a dry-run plan; the host broker must implement grants, SQL execution, reconciliation, and cleanup.

## Namespace and clone layout

Allocate a run-specific schema such as `glovebox_sandbox._sandbox_<run_id>` or a dedicated run catalog where catalog-level isolation is required. Create Delta or Iceberg tables in that namespace using `SHALLOW CLONE` from approved baseline tables. Shallow clones share underlying data files with the source, so keep source tables immutable for the run and validate retention/vacuum behavior before relying on a clone for a long-running job.

Use `hybrid` mode to list the allowed upstream catalogs or schemas and grant the sandbox identity only the read permissions it needs there. Grant create, modify, and drop only inside the run namespace. Do not give the agent workspace owner rights or permission to alter the baseline catalog.

## Workload and cost controls

Apply SQL warehouse size, auto-stop, concurrency, and statement timeout policies appropriate to the run. Enforce per-query and cumulative query budgets in the host broker, then record query ID, run ID, principal, warehouse, elapsed time, and bytes/compute metrics exposed by the workspace. A profile's `maxBytesBilled` field is part of the shared limit contract; Databricks-specific integrations must map it to meaningful engine or broker controls rather than assume the cloud planner enforces it.

## Reconcile and sweep

Reconcile the host tool ledger against `system.query.history` for the run's principal, time range, and query tags. Reject untagged or unaudited queries and reads from namespaces not declared by the profile. Attach an owner, run ID, creation time, and TTL to each sandbox schema or catalog.

The orphan sweep scans only approved catalogs for schemas whose names use the configured sandbox prefix, checks expiration metadata, and drops expired run-owned objects. Follow the workspace's retention and shallow-clone rules when deleting; never use a global cleanup identity that can drop arbitrary shared schemas.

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
