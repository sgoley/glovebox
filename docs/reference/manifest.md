# Manifest reference

A `glovebox.yaml` is a closed `v1alpha1` object. Unknown fields are rejected. The authoritative machine schema is [`spec/glovebox.schema.json`](https://github.com/sgoley/glovebox/blob/main/spec/glovebox.schema.json); the Python model also validates constraints that depend on multiple fields.

## Top-level fields

| Field | Type | Meaning |
| --- | --- | --- |
| `specVersion` | string, required; currently `v1alpha1` | Manifest contract version. |
| `name` | string, required | Lowercase project identifier matching `^[a-z0-9][a-z0-9._-]{0,62}$`. |
| `description` | string | Human-readable purpose. |
| `extends` | list of paths | Local manifest overlays, resolved relative to the declaring file. |
| `runtime` | object | Image features, mounts, and agent file scope. |
| `time` | object | Logical clock and ordered input ticks. |
| `data` | object | Schema source, PII policy, and seed contract. |
| `shims` | object | Orchestrator, storage, and HTTP replay seams. |
| `upstreamSnapshots` | list | Bounded, redacted read-only upstream context. |
| `toolPolicy` | object | Agent tools, harness-owned actions, and runtime defense settings. |
| `agents` | object | Director/Worker roles, budgets, and projections. |
| `defaultProfile` | string | Profile used when a command does not select one. |
| `profiles` | map, required and non-empty | Named engine, isolation, auth, network, SPCS, and resource settings. |
| `verify` | list | Declarative verification gates. |

## Runtime and time

### `runtime`

| Field | Type | Default / notes |
| --- | --- | --- |
| `base` | string | Optional OCI image reference. |
| `features` | list of strings | Optional feature layer names. |
| `mounts` | object | `workspace`, `fixtures`, `state`, `artifacts`; defaults are the standard four absolute paths. |
| `agentSlot` | object | Optional file-scope contract. |
| `agentSlot.enabled` | boolean | Defaults to `false`. |
| `agentSlot.readOnlyPaths` | list of strings | Defaults to `[]`. |
| `agentSlot.writablePaths` | list of strings | Defaults to `[]`. |

### `time`

| Field | Type | Default / notes |
| --- | --- | --- |
| `asOf` | datetime | Optional frozen logical instant. |
| `timezone` | string | Defaults to `UTC`. |
| `ticks` | list of tick objects | Ordered logical replay inputs. |
| `ticks[].id` | string, required | Name-pattern identifier. |
| `ticks[].at` | datetime, required | Logical time for the tick. |
| `ticks[].fixtures` | list of strings | Defaults to `[]`; fixture paths applied at the tick by a future replay runner. |
| `ticks[].description` | string | Optional explanation. |

## Data, shims, and snapshots

### `data`

| Field | Type | Values / notes |
| --- | --- | --- |
| `schemaSource` | string | `ddl`, `dbt-manifest`, `information-schema`, `iceberg-metadata`, or `custom`. |
| `schemaPath` | string | Optional path to the schema input. |
| `piiPolicy.default` | string | `pass`, `redact`, `salted_hash`, `format_preserving_fake`, or `drop`; defaults to `pass`. |
| `piiPolicy.rules[]` | object | `match` selector, `action` (`pass`, `redact`, `salted_hash`, `format_preserving_fake`, `date_shift`, `drop`), and free-form `params`. |
| `seeding.strategy` | string | `golden-slices`, `referential-sample`, `profiled-synthetic`, `empty`, or `custom`. |
| `seeding.immutableSnapshot` | boolean | Defaults to `true`. |
| `seeding.anchor` | object | Optional `table`, `filter`, and positive integer `limit`. |
| `seeding.fixtures` | list of strings | Defaults to `[]`. |

### `shims`

- `shims.orchestrator.kind`: `none`, `airflow`, `dagster`, or `prefect`; `config` is an arbitrary object.
- `shims.storage.kind`: `none`, `local-fs`, or `minio-ephemeral`; `buckets` lists `name`, `mode` (`ro` or `rw`), and optional `seedPath`.
- `shims.httpReplay.mode`: `disabled`, `replay`, or `record`; `cassetteDir` is optional.

### `upstreamSnapshots[]`

Each item has `id`, `source`, and `mountPath`. `source` is `airflow-runs`, `dagster-runs`, `prefect-runs`, `dbt-artifacts`, `warehouse-metadata`, `catalog-lineage`, or `custom`. `readOnly` is fixed to `true`. Optional fields are `artifacts`, positive `lookbackHours`, positive `maxItems`, `redactFields`, and free-form `config`.

## Policy and agents

### `toolPolicy`

| Field | Type | Default / values |
| --- | --- | --- |
| `mode` | string | `governed-tools-only` (default), `bounded-sql`, or `unrestricted-dev`. |
| `allowRawSql` | boolean | Defaults to `false`; must be false in `governed-tools-only` mode. |
| `allowLiveUpstreamApis` | boolean | Defaults to `false`. |
| `harnessOwnedActions` | list | `provision_carve_out`, `pull_upstream_snapshots`, `apply_guardrails`, `teardown_carve_out`, `sweep_orphans`. |
| `allowedAgentTools` | list | `inspect_upstream_snapshot`, `run_transform`, `run_tests`, `diff_schema`, `diff_data`, `preview_sample`, `lint_sql`, `checkpoint_save`, `checkpoint_restore`, `bounded_readonly_query`. |
| `maxPreviewRows` | integer | Defaults to `50`; at least 1. |
| `untrustedBoundary` | boolean | Defaults to `true`. |
| `spillMaxBytes` / `spillDir` | integer / path | Defaults to `32768` and `/artifacts/spill`; size at least 1024. |
| `failLoopThreshold` / `antiPollThreshold` | integer | Defaults to `3` and `5`; each at least 2. |
| `requireReceiptsForCompletion` | boolean | Defaults to `true`. |
| `receiptsDir` / `auditLogPath` | paths | Defaults to `/artifacts/receipts` and `/artifacts/tool-audit.jsonl`. |

### `agents`

- `topology`: `single-agent` or `dual-layer` (default `dual-layer`).
- `director`: optional role with required `model`; optional `provider` (default `host-default`), `options`, `fallbackModels`, `operations`, `allowedTools`, `writablePaths`, `maxConcurrentWorkers` (default 3, minimum 1), `maxDelegationDepth` (default 1, range 0–2), and `prompt`.
- `workers`: map of named workers. Each has required `model` and non-empty `operations`; optional `provider`, `options`, `fallbackModels`, `description`, `allowedTools`, `writablePaths`, and `prompt`.
- Worker operations: `retrieve`, `read`, `write`, `verify`. Director operations: `plan`, `read`, `retrieve`, `write`, `verify`, `review`, `delegate`.
- Agent `allowedTools` must be a subset of `toolPolicy.allowedAgentTools` when that policy list is set. A worker without `write` cannot declare `writablePaths` or the mutating tools `run_transform`, `checkpoint_save`, and `checkpoint_restore`.
- `budgets`: `taskMaxTokens` (default 500000, minimum 1000), `taskMaxTurns` (60, minimum 1), `intentMaxTokens` (80000, minimum 500), `intentMaxTurns` (15, minimum 1), `wrapUpReserveTokens` (40000), `wrapUpReserveTurns` (5). Nonzero reserves must be below the corresponding task caps.
- `projection`: `lineageDepth` (default 1, range 0–5), `maxFacts` (12, minimum 1), and `maxSnapshots` (8, minimum 1).

### Prompt configuration

`prompt` accepts `base`, `mode` (`append` or `replace`, default `append`), `path`, `inline`, and a string-to-string `variables` map. Replace mode needs `path` or `inline`. See [Agents & prompts](../agents-and-prompts.md).

## Profiles

Every entry under `profiles` requires `engine` and `mode`.

| Field | Type | Values / notes |
| --- | --- | --- |
| `engine` | string | `duckdb`, `postgres`, `bigquery`, `snowflake`, `databricks`, `iceberg`, or `custom`. |
| `mode` | string | `hermetic`, `clone`, or `hybrid`. DuckDB adapter requires `hermetic`; cloud planner adapters require `clone` or `hybrid`. |
| `dialectShim` | string | Optional SQL dialect emulation name. |
| `targetNamespace` | string | Required for the current cloud carve-out planner; may include `${RUN_ID}`. |
| `readOnlyNamespaces` | list of strings | Upstream namespaces that must remain read-only. |
| `ttlMinutes` | positive integer | Required by cloud carve-out adapters. |
| `orphanSweep` | object | `enabled` (true), `namespacePrefix`, `maxAgeMinutes` (180, minimum 1). |
| `network` | string | `none` (default), `proxy-only`, or `allowlist`. |
| `allowlist` | list of strings | Explicit egress hosts for allowlist networking. |
| `auth` | string | `none` (default), `host-broker`, `proxy-injected`, or `spcs-oauth`. |
| `spcs` | object | Snowflake-only service configuration, detailed below. |
| `limits` | object | Optional memory, thread, timeout, bytes-billed, and query caps. |
| `engineOptions` | object | Backend-specific options; accepted as an open object. |

`limits` fields are `memoryMb` (minimum 64), `threads`, `timeoutSeconds`, `maxBytesBilled`, `maxTotalBytesBilled`, and `maxQueries` (each positive if set). When both BigQuery byte caps are set, `maxBytesBilled` must not exceed `maxTotalBytesBilled`.

`spcs` fields are `topology` (`single-service` or `two-service`, default `two-service`), `executionMode` (`job-service` or `long-running`, default `job-service`), `computePool` (`GLOVEBOX_POOL`), optional `imageRepository`, optional `warehouse`, `fixturesStage`, `artifactsStage`, `workspaceStage`, `serviceRole`, `sandboxRole`, `externalAccessIntegrations`, and `useCortexInference` (default `true`). SPCS is valid only with a Snowflake engine; configured EAIs require network mode `allowlist` or `proxy-only`, not `none`.

## Verification gates

Each `verify[]` item requires `type` and may specify `name`, `command`, `against`, `failOnSchemaBreak`, `maxBytesDeltaPct`, and open `config`. Types: `sqlfluff`, `dbt-test`, `pytest`, `idempotency`, `data-diff`, `schema-contract`, `cost-gate`, and `command`.

## Inheritance semantics

```yaml
specVersion: v1alpha1
name: orders-work
extends:
  - ./glovebox.core.yaml
  - ./glovebox.organization-policy.yaml
profiles:
  local:
    engine: duckdb
    mode: hermetic
```

Files resolve from the manifest that declares each path. Cycles are rejected. The loader applies overlays left-to-right: mappings merge recursively, while lists and all non-mapping values replace the previous value. The final merged object is validated once against the closed JSON Schema and then the typed Pydantic model.
