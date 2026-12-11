# Topology deployment checklists

Use a topology only when its concrete substrate and harness exist. The `v1alpha1` manifest and SPCS renderer describe contracts and render inputs; the repository README identifies local DuckDB as executable and cloud executor implementations as roadmap. The conformance bootstrap describes isolation patterns, not a claim that each cloud control plane is production-ready.

## 1. Local hermetic DuckDB 2.0

Use the `core` image for manifest/lifecycle work or `dbt` for local dbt. The default profile shape is:

```yaml
profiles:
  local:
    engine: duckdb
    mode: hermetic
    network: none
    auth: none
    limits:
      memoryMb: 2048
      threads: 4
      timeoutSeconds: 600
```

The runtime mounts `/workspace` read-write, `/fixtures` read-only, `/state` ephemeral, and `/artifacts` append/write. Apply all four DuckDB settings before executing pipeline SQL: `enable_external_access=false`, `autoload_known_extensions=false`, `autoinstall_known_extensions=false`, `lock_configuration=true`. Use `glovebox selftest`; in a hardened container pass `--require-non-root --require-ro-fixtures`. The local adapter supports `up`, `reset`, and `down`. Keep SQL dialect emulation explicit with `dialectShim`; it is not cloud-engine equivalence.

## 2. Snowflake Snowpark Container Services (SPCS)

### Topology and identity

Use the profile block `spcs.topology: two-service` (recommended) to keep privileged harness work in `glovebox-harness` and agent execution in `glovebox-sandbox`. The sandbox role receives no direct warehouse grant and calls the governed gateway. `single-service` combines privileges and should be reserved for constrained or supervised runs; scope it to baseline `USAGE/SELECT` and the ephemeral target namespace.

SPCS injects a per-service OAuth token at `/snowflake/session/token` with `SNOWFLAKE_HOST` and `SNOWFLAKE_ACCOUNT`. Treat it as that service's workload identity, not a shared static key. Mount `/fixtures` read-only via `fixturesStage`, persist `/artifacts` via `artifactsStage`, bind `/workspace` to `workspaceStage`, and keep `/state` ephemeral.

### Image and rendering workflow

```bash
./deploy/spcs/push-to-spcs.sh \
  --source ghcr.io/<owner>/glovebox:dbt-snowflake \
  --target <org>-<account>.registry.snowflakecomputing.com/glovebox_db/glovebox_schema/glovebox_images/glovebox:dbt-snowflake \
  --dry-run

uv run glovebox spcs render examples/snowflake-spcs/glovebox.yaml \
  --profile snowflake-spcs \
  --out-dir ./spcs-out
```

Remove `--dry-run` only after reviewing the image mirroring operation. The script pulls `linux/amd64`, retags, and pushes; it does not build an image. `spcs render` supports optional `--image-ref`; it emits `service_spec.yaml` for single-service or `harness_spec.yaml` and `sandbox_spec.yaml` for two-service, plus `deploy.sql`. Review generated files, stage the specs, then apply using the approved Snowflake operator path.

For zero egress, set `useCortexInference: true`, `network: none`, and `externalAccessIntegrations: []`. If external inference is required, set `useCortexInference: false`, use `network: allowlist`, and scope one External Access Integration per required API family to the controlled gateway. Keep the sandbox service networkless; never let the untrusted workspace call the Internet directly.

The generated `deploy.sql` includes an hourly `CREATE TASK` orphan sweep when sweeping is enabled or omitted. It drops expired managed-prefix clone databases older than `orphanSweep.maxAgeMinutes`. Check that its role can drop only the configured namespace prefix and verify the task is `STARTED` after deployment.

## 3. AWS S3 + Apache Iceberg + DuckDB / AgentCore

Separate object data into `baseline/` (read-only canonical inputs), `forbidden/` (canary), and `_sandbox_<RUN_ID>/` (the only writable prefix). Grant baseline list/get only. Add explicit denies for `forbidden` listing and all object actions. Limit sandbox list/read/write/delete to its prefix. For Glue or REST catalogs, apply the same namespace rule; where IAM cannot enforce a name prefix, enforce it in the trusted broker and audit every operation.

Expire sandbox objects and incomplete multipart uploads after the short run TTL; never apply lifecycle expiry to `baseline/` or `forbidden/`. Prefer host-brokered role credentials or workload identity; keep them outside the agent container. Use Arrow/Parquet as the bounded interchange/carve-out format into local DuckDB; materialize only sanitized, representative slices. AgentCore is an agent runtime host and must not widen the governed tool set or inherit the privileged broker identity.

Before release, probe denied reads and writes against the canary, reject writes outside `_sandbox_`, validate catalog namespace routing, and prove cleanup. See `conformance/bootstrap/README.md` for the sample prefix IAM pattern and environment variable contract.

## 4. GCP BigQuery

Use distinct harness and sandbox principals: let the harness create, tag, and delete run datasets; let the agent-facing identity see approved baseline reads and the governed job surface, with writes constrained by the host broker to `_sandbox_<RUN_ID>`. The conformance bootstrap's minimal runner example grants baseline viewer access and leaves the forbidden dataset ungranted; never copy that into a direct-credential agent container.

Use `targetNamespace` with `${RUN_ID}` and `namespaceSuffixes` for a logical family such as `""`, `_cleansed`, `_modeled`, `_output`. Provision, label, TTL, hold, teardown, and sweep the entire family atomically. Preserve `default_partition_expiration_ms = NULL` on every sandbox dataset; use `default_table_expiration_ms` aligned to the profile TTL so partition policy cannot unexpectedly delete retained/baseline rows.

Set `profiles.<name>.limits.maxBytesBilled`, `maxTotalBytesBilled`, and `maxQueries`; the harness must put `maximum_bytes_billed` on every query job. For external raw namespaces, configure `namespacePolicies` with `externalTable: true`, `blockAdHocQueries: true`, required predicates, and a sandbox `redirectDdlNamespace` as appropriate. Keep raw external table scans predicate-bound and redirect external DDL into the run namespace.

## 5. Databricks Unity Catalog

Separate catalog baseline and forbidden schemas; give the runner `USE CATALOG`, baseline `USE SCHEMA`/`SELECT`, and only the minimum schema-creation authority needed for run namespaces. Grant no privileges on the forbidden schema. Because catalog-level create-schema permission cannot express a prefix, enforce `_sandbox_` creation in the trusted broker.

Create the run schema and use Delta/Iceberg `SHALLOW CLONE` for only the baseline tables needed. Route mutations to the clone schema, never to baseline. Use a small serverless/job cluster policy, a small SQL warehouse/cluster cap, statement timeouts, profile TTL, and an orphan sweeper that drops only expired sandbox schemas. Test the forbidden canary and namespace escape attempts before accepting the deployment.

## Shared least-privilege acceptance probes

Before enabling an agent, verify all of the following from the actual sandbox identity:

1. Read allowed baseline rows; prove baseline mutation fails.
2. Read, write, and delete the forbidden canary; each must fail.
3. Create/write only in the run-owned namespace; an out-of-prefix write must fail.
4. Confirm cost, query, memory, thread, and time limits at the backend boundary.
5. Confirm fixtures are immutable, credentials are absent from the container, and sensitive snapshot fields are redacted before mount.
6. Create, mutate, and tear down one sandbox; simulate an abandoned run and prove the sweeper reclaims only that run's resources.
7. Preserve receipts and append-only tool audit records outside agent-writable paths.
