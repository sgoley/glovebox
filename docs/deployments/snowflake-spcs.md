# Snowflake with Snowpark Container Services

Snowpark Container Services (SPCS) can keep container execution, Snowflake identity, and warehouse data inside one account with no internet egress. Glovebox includes an SPCS manifest model and renderer (`glovebox spcs render`), a host-side `SnowflakeExecutor` for live clone lifecycle and query enforcement, and `SnowflakeConformanceSubstrate` for TCK validation.

## Choose a service topology

SPCS injects `/snowflake/session/token` and connection environment values into each service. The token represents the Snowflake role attached to **that service**. It is not a deployment-wide credential to copy between containers.

| Topology | Intended use | Permission boundary |
| --- | --- | --- |
| `two-service` (recommended) | Production-shaped runs with untrusted agent or pipeline code | `glovebox-harness` owns clone, snapshot, teardown, and Cortex operations. `glovebox-sandbox` gets the isolated filesystem and governed gateway, with no direct warehouse/control-plane grant. |
| `single-service` | Supervised proof of concept or a workload that does not cross a separate trust boundary | One service role must perform harness and sandbox work. Limit reads to approved baseline namespaces and writes to the ephemeral target namespace. A compromise reaches every permission on that role. |

The `/snowflake/session/token` file is a service identity token. Do not print it, persist it in artifacts, mount one service's token into another, or replace it with a static private key. In the two-service design, the sandbox cannot use the harness service's privileges because it has its own token and role.

## Stages and ephemeral state

The renderer maps the standard paths to configured stages and a disposable memory volume:

| Path | SPCS source | Mode and contents |
| --- | --- | --- |
| `/fixtures` | `fixturesStage` | Read-only schemas, sanitized fixtures, snapshots, and cassettes |
| `/workspace` | `workspaceStage` | Bounded project working copy |
| `/artifacts` | `artifactsStage` | Run receipts, tool audit, diffs, and spills |
| `/state` | Ephemeral memory volume | Writable engine state and checkpoints that disappear with the service |

Set the stage names in the manifest or deployment overlay. Stage references such as `@GLOVEBOX_FIXTURES` are placeholders, not account resources created automatically. Confirm the stage ownership, access mode, retention, and task-specific grants in the rendered DDL before applying it.

## Inference and egress

The default in-account posture is `useCortexInference: true`, `network: none`, and `externalAccessIntegrations: []`. Director and Worker model calls use Snowflake Cortex, so the service has no external model API path and no model API key is placed in the image.

If the workload requires an external model, set `useCortexInference: false`, use `network: allowlist` (or a controlled proxy), and configure only the required External Access Integration (EAI). Bind the EAI to the smallest service that needs it, usually a controlled gateway rather than the untrusted sandbox. Keep domain and secret access narrow and document what data can leave the account.

## Render and apply

First mirror an image to the Snowflake registry. `deploy/spcs/push-to-spcs.sh` pulls the source image for `linux/amd64`, retags it, and pushes it; it does not build a new image or embed credentials. Preview it with `--dry-run` before pushing:

```bash
./deploy/spcs/push-to-spcs.sh \
  --source ghcr.io/<owner>/glovebox:dbt-snowflake \
  --target <org>-<account>.registry.snowflakecomputing.com/glovebox_db/glovebox_schema/glovebox_images/glovebox:dbt-snowflake \
  --dry-run
```

Render the service spec and deployment SQL from a Snowflake profile:

```bash
uv run glovebox spcs render examples/snowflake-spcs/glovebox.yaml \
  --profile snowflake-spcs --out-dir ./spcs-out
```

The renderer produces `service_spec.yaml` for `single-service`, or `harness_spec.yaml` and `sandbox_spec.yaml` for `two-service`, plus `deploy.sql`. The SQL embeds the service specification directly; the configured stages are mounted as runtime volumes. Review the image repository, role grants, stage names, compute pool, warehouse, and EAI configuration, then apply the reviewed SQL with the approved Snowflake operator role.

`executionMode: job-service` uses `EXECUTE JOB SERVICE` for an ephemeral run. `executionMode: long-running` uses `CREATE SERVICE` for a persistent service. Select the mode that matches the lifecycle and make teardown explicit. Do not grant the sandbox role permission to create arbitrary services or databases.

## TTL and orphan cleanup

The deployment SQL creates a Snowflake `TASK` on an hourly schedule to find and drop expired clone namespaces matching the configured `orphanSweep.namespacePrefix` and `maxAgeMinutes`. Keep the normal teardown path, but treat the task as a backstop for interrupted jobs and lost operator sessions. Verify that the task is started, its owner can see the metadata it needs, and its deletion scope is limited to Glovebox-owned prefixes.

Before enabling a run, confirm the sandbox's fixtures mount is read-only, artifacts arrive at the intended stage, both service roles are least-privilege, and the orphan sweep is active. The normative account-specific prerequisites and bootstrap instructions remain in the repository's deploy guide: [SPCS deployment README](https://github.com/sgoley/glovebox/blob/main/deploy/spcs/README.md).

## Host-side `SnowflakeExecutor` and conformance

`glovebox.adapters.snowflake.SnowflakeExecutor` implements live Snowflake lifecycle and guarded SQL execution on the trusted host (via `snowflake.connector` or an injected DB-API connection). It supports SPCS OAuth authentication from `/snowflake/session/token` (`detect_spcs_environment()`) as well as host key-pair (`private_key_path`) authentication:

- `provision_clone(...)`: creates a zero-copy `CREATE DATABASE ... CLONE ...` restricted to sandbox prefixes (`_sandbox_`, `clone_`), tags session `QUERY_TAG = 'glovebox_run_id:<run_id>'`, and records `glovebox_run_id`, `glovebox_expires_at`, and `glovebox_hold` database comment metadata with `DATA_RETENTION_TIME_IN_DAYS`.
- `execute_readonly(...)`: enforces `validate_readonly_sql()`, `check_namespace_policy()`, and declared `readOnlyNamespaces` via `sqlglot` AST inspection, applies `STATEMENT_TIMEOUT_IN_SECONDS`, tags the session, and captures `query_id` and `bytes_scanned`.
- `hold_ttl(...)`, `teardown(...)`, and `sweep_orphans(...)`: manage retention holds, prefix-guarded `DROP DATABASE IF EXISTS`, and age/expiration orphan cleanup while respecting active `glovebox_hold=true` databases.
- `reconcile_jobs(...)`: queries `INFORMATION_SCHEMA.QUERY_HISTORY()` by `QUERY_TAG` and flags any undeclared write targets.

Pass `--host-executor` (or `GLOVEBOX_HOST_EXECUTOR=1`) on the trusted host—or bind `SnowflakeEngineAdapter(..., executor=SnowflakeExecutor(...))` directly in Python. Glovebox refuses `--host-executor` whenever `GLOVEBOX_IN_SANDBOX=1` is present.

For live TCK verification against a Snowflake test account, `conformance.substrates.snowflake.SnowflakeConformanceSubstrate` wraps `SnowflakeExecutor` and reads `GLOVEBOX_CONFORMANCE_SNOWFLAKE_*` (or `GLOVEBOX_SNOWFLAKE_*`) environment variables to execute baseline seeding, fingerprinting, write-boundary probes, `QUERY_HISTORY` reconciliation, and orphan sweeps.
