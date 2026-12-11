# Snowpark Container Services (SPCS) deployment

This guide deploys Clean Room inside a Snowflake account with **zero outbound internet egress**. The workload runs as SPCS job services, warehouse state stays in ephemeral Snowflake clones, and agent inference can use Snowflake Cortex without sending data to an external model API.

The companion abstract manifest is [`examples/snowflake-spcs/cleanroom.yaml`](../../examples/snowflake-spcs/cleanroom.yaml). The normative contract is the [SPCS section of the specification](../../spec/SPEC.md#snowpark-container-services-spcs-compatibility-profilesnamespcs).

## Why the service topology matters

SPCS injects an OAuth token into every service container at `/snowflake/session/token` and sets account connection environment variables such as `SNOWFLAKE_HOST` and `SNOWFLAKE_ACCOUNT`. That token is not interchangeable between services: it acts as the Snowflake role attached to **that service**. The service topology is therefore the privilege boundary, not just a packaging choice.

| Topology | Services | When to use it | Security consequence |
| --- | --- | --- | --- |
| `two-service` (recommended) | `cleanroom-harness` plus `cleanroom-sandbox` | Production-shaped, agent-executing runs | The harness role owns clone, snapshot, teardown, and Cortex privileges. The sandbox role has no direct warehouse or control-plane privileges, so untrusted agent code cannot use its local token to escape the governed tool gateway. |
| `single-service` | one `cleanroom` service | Small proofs of concept or tightly supervised operator runs | One role must carry both harness and execution permissions. It is simpler, but a compromise of the agent container has a wider Snowflake blast radius. Scope it to `USAGE/SELECT` on read-only baselines and write access only inside the ephemeral target namespace. |

Because `/snowflake/session/token` appears in each container, never treat the token file as a secret shared across the whole deployment. It is a per-service workload identity. The `two-service` split uses that fact to keep the privileged harness token away from untrusted code while still giving the sandbox enough identity to call the governed gateway.

## Operating model

The standard mounts map cleanly onto Snowflake primitives:

| Container path | SPCS/Snowflake primitive | Mode | Purpose |
| --- | --- | --- | --- |
| `/fixtures` | `fixturesStage` | read-only | Immutable schemas, seed data, snapshots, cassettes, and shim configuration |
| `/artifacts` | `artifactsStage` | write/persist | Audit logs, query plans, diffs, spill files, and machine receipts |
| `/workspace` | `workspaceStage` | bounded write | Pipeline repository or rendered working copy |
| `/state` | ephemeral container storage | write, disposable | Engine state and checkpoints that must not outlive the job |

The abstract manifest uses `@CLEANROOM_FIXTURES`, `@CLEANROOM_ARTIFACTS`, and `@CLEANROOM_WORKSPACES` as placeholders. Replace them in a downstream overlay or render inputs with the stages your account actually owns; do not commit account-specific names to the public core.

## Prerequisites

1. SPCS is enabled in the Snowflake account and you can create or use a compute pool such as `CLEANROOM_POOL`.
2. An image repository exists, represented abstractly as `/CLEANROOM_DB/CLEANROOM_SCHEMA/CLEANROOM_IMAGES`.
3. Docker is installed locally and authenticated to the Snowflake registry host for `<org>-<account>`. Registry authentication is environment-specific; use your organization's approved Snowflake credential flow and never place credentials in the manifest or image.
4. The operator applying `deploy.sql` can create scoped roles, stages, services, and the orphan-sweep task, or can delegate those statements to the appropriate account administrator.

Docker image references must be lowercase. Even when Snowflake object identifiers are uppercase in SQL, use lowercase registry paths in Docker commands, for example `cleanroom_db/cleanroom_schema/cleanroom_images`.

## Deployment workflow

### 1. Mirror the `linux/amd64` image into the account registry

```bash
./deploy/spcs/push-to-spcs.sh \
  --source ghcr.io/<owner>/clean-room:dbt-snowflake \
  --target <org>-<account>.registry.snowflakecomputing.com/cleanroom_db/cleanroom_schema/cleanroom_images/clean-room:dbt-snowflake
```

Inspect the exact operations first:

```bash
./deploy/spcs/push-to-spcs.sh \
  --source ghcr.io/<owner>/clean-room:dbt-snowflake \
  --target <org>-<account>.registry.snowflakecomputing.com/cleanroom_db/cleanroom_schema/cleanroom_images/clean-room:dbt-snowflake \
  --dry-run
```

The script pulls the source image with `--platform linux/amd64`, retags that local image, and pushes it to the Snowflake Image Repository. It does not build a new image and does not bake credentials into layers.

### 2. Render service specs and deployment SQL

```bash
uv run cleanroom spcs render examples/snowflake-spcs/cleanroom.yaml \
  --profile snowflake-spcs \
  --out-dir ./spcs-out
```

For `spcs.topology: single-service`, the output is centered on `service_spec.yaml` plus `deploy.sql`. For the recommended `two-service` topology, the output separates `harness_spec.yaml` and `sandbox_spec.yaml` plus `deploy.sql`. Review the rendered files before applying them; they are infrastructure input, not disposable generated noise.

### 3. Upload the rendered specs to a stage

Upload the spec files to the stage or stage path referenced by the rendered SQL. With the Snowflake CLI this is typically:

```bash
snow stage copy ./spcs-out/ @CLEANROOM_WORKSPACES/spcs/ --overwrite
```

If your render output writes explicit `PUT` statements into `deploy.sql`, prefer those statements so the SQL and service specifications cannot drift apart. Keep rendered secrets out of the specs; SPCS service identity should come from `/snowflake/session/token`, not copied keys.

### 4. Apply `deploy.sql`

```bash
snow sql -f ./spcs-out/deploy.sql
```

A complete deployment script performs the following in order:

1. Creates or alters the fixtures, artifacts, and workspace stages.
2. Creates or validates the compute pool.
3. Creates least-privilege service and sandbox roles, then grants only the required stage, warehouse, database, schema, Cortex, and compute-pool privileges.
4. Creates or replaces the Clean Room service specification objects.
5. Starts an ephemeral run with `EXECUTE JOB SERVICE` when `executionMode: job-service` is selected.
6. Creates an hourly Snowflake `TASK` that drops expired clone namespaces matching `orphanSweep.namespacePrefix` and `orphanSweep.maxAgeMinutes`.

The orphan sweep is part of the safety contract, not an optional cleanup optimization. It is the control-plane backstop for crashed containers, timed-out agents, and interrupted operator sessions.

## Zero-egress versus external model APIs

| Dimension | Zero-egress Cortex deployment | External model API deployment |
| --- | --- | --- |
| Manifest posture | `useCortexInference: true`, `network: none`, `externalAccessIntegrations: []` | `useCortexInference: false`, `network: allowlist`, exactly one narrow External Access Integration per required API family |
| Network egress | No internet egress from services | Internet egress only to explicit hostnames through the EAI |
| Model execution | Snowflake Cortex inside the account | Outside the Snowflake account boundary |
| Data boundary | Prompts and tool outputs remain in-account, subject to Cortex service terms | Prompts, retrieved facts, samples, or diffs may leave the account unless deliberately minimized |
| Credential shape | Per-service OAuth token at `/snowflake/session/token`; no static model key in the image | Requires an additional API credential path; store it in Snowflake secrets or the approved broker, never in the image or manifest |
| Best fit | Default production posture, regulated data, least-moving-parts operation | Model capabilities unavailable in Cortex, after an explicit security review |

Prefer the zero-egress posture unless a concrete model requirement cannot be met in-account. If external inference is unavoidable, keep the sandbox service networkless and put only the controlled gateway behind the narrow EAI; do not give the untrusted workspace direct internet access.

## Operational checks

- Confirm the pushed image architecture is `linux/amd64` before starting a service.
- Confirm `/fixtures` is read-only from inside the sandbox service.
- Confirm neither the harness nor the sandbox image contains cloud keys, personal access tokens, or organization-specific endpoints.
- Confirm receipts and `tool-audit.jsonl` arrive on the artifacts stage after a smoke run.
- Confirm the orphan-sweep task is `STARTED` and its role can drop only namespaces with the configured prefix.
- Use `single-service` only when its combined role is still scoped to read-only baselines and the ephemeral target namespace.
