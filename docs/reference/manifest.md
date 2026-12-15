# Manifest reference

The `glovebox.yaml` file is a closed `v1alpha1` document. The normative JSON Schema is `spec/glovebox.schema.json`; the Python loader validates it and then validates the same values with Pydantic models. Unknown fields are rejected except where a field explicitly accepts arbitrary mappings. Field names use the YAML/schema aliases shown below.

## Root fields

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `specVersion` | string, `v1alpha1` | Yes | Manifest schema version. |
| `name` | string | Yes | Identifier matching `^[a-z0-9][a-z0-9._-]{0,62}$`. |
| `description` | string | No | Human-readable workload summary. |
| `extends` | string array | No | Local base manifest paths, resolved in listed order. |
| `runtime` | object | No | OCI base, opt-in features, mount paths, and optional agent slot. |
| `time` | object | No | Frozen logical clock and ordered replay ticks. |
| `data` | object | No | Schema source, seeding strategy, fixtures, and PII policy. |
| `shims` | object | No | Orchestrator, storage, and HTTP replay shim configuration. |
| `upstreamSnapshots` | object array | No | Bounded, redacted upstream context to collect before launch. |
| `transform` | object | No | Transform engine selection, state deferral, SQLMesh environment, and slim-selection policy. |
| `toolPolicy` | object | No | Harness and governed-tool boundary, output handling, and receipts. |
| `agents` | object | No | Single-agent or Director/Worker configuration. |
| `defaultProfile` | string | No | Profile selected when a command does not receive `--profile`. |
| `profiles` | map of profile objects | Yes | At least one named execution profile. |
| `verify` | gate array | No | Ordered verification gates. |

Unless noted, nested objects are closed (`additionalProperties: false`). List fields accept strings or objects as described and are replaced as a whole when overridden through inheritance.

## Runtime and clock

| Field | Type | Constraint or default |
| --- | --- | --- |
| `runtime.base` | string | Optional OCI image reference. |
| `runtime.features` | string array | Optional feature names such as `dbt-core`, `dbt-fusion`, `sqlmesh`, `dbt-bigquery`, or `sqlfluff`. |
| `runtime.mounts.workspace` | string | Default `/workspace`. |
| `runtime.mounts.fixtures` | string | Default `/fixtures`. |
| `runtime.mounts.state` | string | Default `/state`. |
| `runtime.mounts.artifacts` | string | Default `/artifacts`. |
| `runtime.agentSlot.enabled` | boolean | Default `false`. |
| `runtime.agentSlot.readOnlyPaths` | string array | Paths visible read-only to an agent slot. |
| `runtime.agentSlot.writablePaths` | string array | Paths writable by an agent slot. |
| `time.asOf` | date-time string | Optional ISO-8601 initial timestamp. |
| `time.timezone` | string | IANA timezone; default `UTC`. |
| `time.ticks` | tick array | Ordered replay timestamps and optional incremental fixture names. |
| `time.ticks[].id` | string | Required identifier matching the manifest name pattern. |
| `time.ticks[].at` | date-time string | Required ISO-8601 tick timestamp. |
| `time.ticks[].fixtures` | string array | Optional fixture drops for the tick. |
| `time.ticks[].description` | string | Optional explanation of the tick. |

## Data, shims, and snapshots

| Field | Type | Allowed values or meaning |
| --- | --- | --- |
| `data.schemaSource` | string | `ddl`, `dbt-manifest`, `information-schema`, `iceberg-metadata`, or `custom`. |
| `data.schemaPath` | string | Optional schema or metadata path. |
| `data.piiPolicy.default` | string | `pass`, `redact`, `salted_hash`, `format_preserving_fake`, or `drop`; defaults to `pass`. |
| `data.piiPolicy.rules[]` | object | Each rule requires `match` (string) and `action`; optional `params` is an arbitrary object. |
| `data.piiPolicy.rules[].action` | string | `pass`, `redact`, `salted_hash`, `format_preserving_fake`, `date_shift`, or `drop`. |
| `data.seeding.strategy` | string | `golden-slices`, `referential-sample`, `profiled-synthetic`, `empty`, or `custom`. |
| `data.seeding.immutableSnapshot` | boolean | Defaults to `true`. |
| `data.seeding.anchor.table` | string | Optional sampling anchor table. |
| `data.seeding.anchor.filter` | string | Optional anchor filter expression. |
| `data.seeding.anchor.limit` | integer | Optional positive row limit. |
| `data.seeding.fixtures` | string array | Optional fixture paths or names. |
| `shims.orchestrator.kind` | string | `none`, `airflow`, `dagster`, or `prefect`. |
| `shims.orchestrator.config` | object | Arbitrary adapter-specific values. |
| `shims.storage.kind` | string | `none`, `local-fs`, or `minio-ephemeral`. |
| `shims.storage.buckets[]` | object | Requires `name` and `mode`; optional `seedPath`. |
| `shims.storage.buckets[].mode` | string | `ro` or `rw`. |
| `shims.httpReplay.mode` | string | `disabled`, `replay`, or `record`. |
| `shims.httpReplay.cassetteDir` | string | Optional cassette directory. |
| `upstreamSnapshots[].id` | string | Required unique-style identifier using the manifest name pattern. |
| `upstreamSnapshots[].source` | string | `airflow-runs`, `dagster-runs`, `prefect-runs`, `dbt-artifacts`, `warehouse-metadata`, `catalog-lineage`, or `custom`. |
| `upstreamSnapshots[].mountPath` | string | Required path, usually below `/fixtures/snapshots/`. |
| `upstreamSnapshots[].readOnly` | boolean | Must be `true`; default `true`. |
| `upstreamSnapshots[].artifacts` | string array | Optional selected artifact names. |
| `upstreamSnapshots[].lookbackHours` | integer | Optional positive lookback. |
| `upstreamSnapshots[].maxItems` | integer | Optional positive maximum record count. |
| `upstreamSnapshots[].maxStalenessSeconds` | integer | Optional minimum 1; maximum age accepted for a collected snapshot attestation. |
| `upstreamSnapshots[].redactFields` | string array | Fields removed or masked by the trusted collector. |
| `upstreamSnapshots[].config` | object | Arbitrary source-specific collector configuration. |

## Transform execution

`transform` is a closed object. It selects the transformation engine and the state or environment semantics used by governed execution. Engine-specific fields are still declared in the same manifest object; hosts must reject combinations their executor cannot enforce.

| Field | Type | Constraint or default |
| --- | --- | --- |
| `transform.engine` | string | `dbt` (default), `dbt-fusion`, `sqlmesh`, `sql`, or `custom`. |
| `transform.projectDir` | string | Transform project root; default `/workspace`. |
| `transform.executable` | string | Optional safe executable basename resolved by the host image, such as `dbt`, `dbtf`, or `sqlmesh`; paths and shell fragments are not part of the contract. |
| `transform.stateSnapshotId` | string | Optional upstream snapshot ID containing the pinned dbt state/manifest used for selection or comparison. |
| `transform.deferStateSnapshotId` | string | Optional upstream snapshot ID supplying dbt Fusion `--defer-state`; distinct from the general state snapshot when an executor needs both. |
| `transform.defer` | boolean | Default `true`; request state deferral for unmodified upstream nodes when supported. |
| `transform.favorState` | boolean | Default `true`; prefer deferred state relations when resolving unmodified upstream nodes. |
| `transform.staticAnalysis` | string | Optional dbt Fusion analysis mode: `baseline`, `strict`, or `off`. `strict` performs pre-warehouse semantic validation before execution. |
| `transform.selection` | string | Slim selection expression; default `state:modified+`. |
| `transform.excludeTags` | string array | Tags removed from slim selection; default `[]`. |
| `transform.keepModifiedExcludedTags` | boolean | Default `true`; directly modified nodes remain eligible even when one of their tags is excluded. |
| `transform.requiresFullTriggers` | trigger array | Conservative slim-to-full escalation triggers: `removed_models`, `removed_macros`, `changed_external_sources`, `package_lock_drift`, `vars_drift`, `dbt_version_drift`, or `missing_baseline_coverage`; defaults to all listed triggers. |
| `transform.gateway` | string | Optional SQLMesh gateway name. |
| `transform.baselineEnvironment` | string | SQLMesh baseline Virtual Data Environment used for comparison; default `prod`. It is never a writable sandbox target. |
| `transform.includeUnmodified` | boolean | Default `false`; controls SQLMesh `--include-unmodified` behavior for unchanged models. |

For dbt Core and dbt Fusion, `defer` and `favorState` describe slim deferral against pinned state. Fusion executors can use `deferStateSnapshotId` to make the `--defer-state` artifact explicit and record `staticAnalysis` in the execution receipt. For SQLMesh, Glovebox fails closed if a plan or run attempts to target `prod` or the configured `baselineEnvironment`; the host must target an isolated non-production environment instead.

## Tool policy

| Field | Type | Constraint or default |
| --- | --- | --- |
| `toolPolicy.mode` | string | `governed-tools-only` (default), `bounded-sql`, or `unrestricted-dev`. |
| `toolPolicy.allowRawSql` | boolean | Default `false`; must remain false in `governed-tools-only`. |
| `toolPolicy.allowLiveUpstreamApis` | boolean | Default `false`. |
| `toolPolicy.harnessOwnedActions` | string array | Any of `provision_carve_out`, `pull_upstream_snapshots`, `apply_guardrails`, `teardown_carve_out`, `sweep_orphans`. |
| `toolPolicy.allowedAgentTools` | string array | Any of `inspect_upstream_snapshot`, `run_transform`, `run_tests`, `diff_schema`, `diff_data`, `preview_sample`, `lint_sql`, `checkpoint_save`, `checkpoint_restore`, `bounded_readonly_query`. |
| `toolPolicy.maxPreviewRows` | integer | At least 1; default `50`. |
| `toolPolicy.untrustedBoundary` | boolean | Enable code-owned random-nonce framing; default `true`. |
| `toolPolicy.spillMaxBytes` | integer | At least 1024; default `32768`. |
| `toolPolicy.spillDir` | string | Default `/artifacts/spill`. |
| `toolPolicy.failLoopThreshold` | integer | At least 2; default `3`. |
| `toolPolicy.antiPollThreshold` | integer | At least 2; default `5`. |
| `toolPolicy.requireReceiptsForCompletion` | boolean | Default `true`. |
| `toolPolicy.receiptsDir` | string | Default `/artifacts/receipts`. |
| `toolPolicy.auditLogPath` | string | Default `/artifacts/tool-audit.jsonl`. |

## Sessions and patch scope

| Field | Type | Constraint or default |
| --- | --- | --- |
| `sessions.protectedPaths` | string array | Additional paths blocked by the patch-scope airlock; default `[]`. |
| `sessions.allowProtectedPaths` | string array | Explicit paths or globs exempted from protected-path checks; default `[]`. |

The patch airlock also applies the built-in protected-path patterns. Allowlist entries are intended for deliberate, reviewed exceptions.

## Agents and prompts

| Field | Type | Constraint or default |
| --- | --- | --- |
| `agents.topology` | string | `single-agent` or `dual-layer`; default `dual-layer`. |
| `agents.budgets.taskMaxTokens` | integer | At least 1,000; default `500000`. |
| `agents.budgets.taskMaxTurns` | integer | At least 1; default `60`. |
| `agents.budgets.intentMaxTokens` | integer | At least 500; default `80000`. |
| `agents.budgets.intentMaxTurns` | integer | At least 1; default `15`. |
| `agents.budgets.wrapUpReserveTokens` | integer | At least 0; default `40000`, and less than task token cap when nonzero. |
| `agents.budgets.wrapUpReserveTurns` | integer | At least 0; default `5`, and less than task turn cap when nonzero. |
| `agents.projection.lineageDepth` | integer | 0–5; default `1`. |
| `agents.projection.maxFacts` | integer | At least 1; default `12`. |
| `agents.projection.maxSnapshots` | integer | At least 1; default `8`. |
| `agents.director.model` | string | Required when a Director object is present. |
| `agents.director.provider` | string | Default `host-default`. |
| `agents.director.fallbackModels` | string array | Ordered optional failover model names. |
| `agents.director.options` | object | Arbitrary provider/model options. |
| `agents.director.operations` | string array | `plan`, `read`, `retrieve`, `write`, `verify`, `review`, or `delegate`; defaults to `[plan, read, review, delegate]`. |
| `agents.director.allowedTools` | string array | Must be a subset of `toolPolicy.allowedAgentTools` when that policy list is non-empty. |
| `agents.director.writablePaths` | string array | Writable path scope. |
| `agents.director.maxConcurrentWorkers` | integer | At least 1; default `3`. |
| `agents.director.maxDelegationDepth` | integer | 0–2; default `1`. |
| `agents.director.prompt` | prompt object | Optional prompt configuration described below. |
| `agents.workers.<name>.model` | string | Required per worker. |
| `agents.workers.<name>.provider` | string | Default `host-default`. |
| `agents.workers.<name>.fallbackModels` | string array | Ordered optional fallback names. |
| `agents.workers.<name>.options` | object | Arbitrary provider/model options. |
| `agents.workers.<name>.description` | string | Optional worker purpose. |
| `agents.workers.<name>.operations` | string array | Required, non-empty; values are `retrieve`, `read`, `write`, or `verify`. |
| `agents.workers.<name>.allowedTools` | string array | Must be policy-allowed and compatible with the role. |
| `agents.workers.<name>.writablePaths` | string array | Defaults to `[]`; a worker without `write` cannot declare writable paths. |
| `agents.workers.<name>.prompt` | prompt object | Optional prompt configuration. |
| `prompt.base` | string | Built-in URI (`builtin://director`, `builtin://worker`, `builtin://worker-retriever`, `builtin://worker-writer`, `builtin://worker-verifier`) or resolvable file/path. |
| `prompt.mode` | string | `append` (default) or `replace`; replace requires `path` or `inline`. |
| `prompt.path` | string | Optional custom text file, relative to the manifest. |
| `prompt.inline` | string | Optional inline prompt content. |
| `prompt.variables` | string map | Values substituted into `{{name}}` template variables. |

The Pydantic model prevents a read-only worker from receiving `run_transform`, `checkpoint_save`, or `checkpoint_restore`, and prevents an agent role from receiving tools outside the policy allowlist.

## Profiles

Each named profile requires `engine` and `mode`. Profile objects are closed.

| Field | Type | Constraint or default |
| --- | --- | --- |
| `profiles.<name>.engine` | string | `duckdb`, `postgres`, `bigquery`, `snowflake`, `databricks`, `iceberg`, or `custom`. The current adapter factory implements DuckDB, BigQuery, Snowflake, and Databricks only. |
| `profiles.<name>.mode` | string | `hermetic`, `clone`, or `hybrid`. DuckDB requires `hermetic`; cloud carve-out planners require `clone` or `hybrid`. |
| `profiles.<name>.dialectShim` | string | Optional local SQL dialect name such as `bigquery`, `snowflake`, or `postgres`. |
| `profiles.<name>.targetNamespace` | string | Ephemeral target pattern, often `_sandbox_${RUN_ID}`. Cloud adapters require it; supported placeholders are `${RUN_ID}`, `${run_id}`, and `{run_id}`. |
| `profiles.<name>.readOnlyNamespaces` | string array | Shared sources the run must not modify. |
| `profiles.<name>.ttlMinutes` | integer | Positive; required by cloud carve-out planners. |
| `profiles.<name>.orphanSweep.enabled` | boolean | Default `true`. |
| `profiles.<name>.orphanSweep.namespacePrefix` | string | Optional namespace prefix for scheduled cleanup. |
| `profiles.<name>.orphanSweep.maxAgeMinutes` | integer | Positive; default `180`. |
| `profiles.<name>.network` | string | `none` (default), `proxy-only`, or `allowlist`. |
| `profiles.<name>.allowlist` | string array | Optional allowed destinations. |
| `profiles.<name>.auth` | string | `none` (default), `host-broker`, `proxy-injected`, or `spcs-oauth`. |
| `profiles.<name>.spcs.topology` | string | `single-service` or `two-service`; default `two-service`. Snowflake profiles only. |
| `profiles.<name>.spcs.executionMode` | string | `job-service` or `long-running`; default `job-service`. |
| `profiles.<name>.spcs.computePool` | string | Default `GLOVEBOX_POOL`. |
| `profiles.<name>.spcs.imageRepository` | string | Optional image repository. |
| `profiles.<name>.spcs.warehouse` | string | Optional Snowflake warehouse. |
| `profiles.<name>.spcs.fixturesStage` | string | Default `@GLOVEBOX_FIXTURES`. |
| `profiles.<name>.spcs.artifactsStage` | string | Default `@GLOVEBOX_ARTIFACTS`. |
| `profiles.<name>.spcs.workspaceStage` | string | Default `@GLOVEBOX_WORKSPACES`. |
| `profiles.<name>.spcs.serviceRole` | string | Default `GLOVEBOX_SERVICE_ROLE`. |
| `profiles.<name>.spcs.sandboxRole` | string | Default `GLOVEBOX_SANDBOX_ROLE`. |
| `profiles.<name>.spcs.externalAccessIntegrations` | string array | Default `[]`; if non-empty, network cannot be `none`. |
| `profiles.<name>.spcs.useCortexInference` | boolean | Default `true`. |
| `profiles.<name>.limits.memoryMb` | integer | At least 64. |
| `profiles.<name>.limits.threads` | integer | At least 1. |
| `profiles.<name>.limits.timeoutSeconds` | integer | At least 1. |
| `profiles.<name>.limits.maxBytesBilled` | integer | At least 1. |
| `profiles.<name>.limits.maxTotalBytesBilled` | integer | At least 1 and cannot be less than `maxBytesBilled`. |
| `profiles.<name>.limits.maxQueries` | integer | At least 1. |
| `profiles.<name>.engineOptions` | object | Arbitrary backend-specific configuration. |

SPCS settings are rejected on non-Snowflake profiles, and `auth: spcs-oauth` is valid only for Snowflake. The schema permits several engines beyond the currently executable adapters; use `glovebox plan` to inspect a supported adapter's intended plan and do not assume a manifest field provisions resources.

## Verification gates

`verify` is an ordered list; each item requires `type` and may include the following:

| Field | Type | Meaning |
| --- | --- | --- |
| `name` | string | Optional gate label. |
| `type` | string | `sqlfluff`, `dbt-test`, `dbt-dry-run`, `sqlmesh-plan`, `sqlmesh-test`, `sqlmesh-audit`, `pytest`, `idempotency`, `data-diff`, `prod-diff`, `schema-contract`, `cost-gate`, `lock-check`, or `command`. |
| `command` | string | Optional command used by command-style verifier. |
| `against` | string | Optional comparison target. |
| `failOnSchemaBreak` | boolean | Optional schema-break policy. |
| `maxBytesDeltaPct` | number | Optional non-negative cost-delta threshold. |
| `config` | object | Arbitrary gate-specific options. |

The SQLMesh gates are engine-specific evidence producers:

| Gate | Meaning |
| --- | --- |
| `sqlmesh-plan` | Validates a SQLMesh plan for an isolated non-production environment and records the gateway, target environment, baseline environment, and unmodified-model policy in its receipt. |
| `sqlmesh-test` | Executes SQLMesh unit tests for the selected project or model slice. |
| `sqlmesh-audit` | Evaluates SQLMesh model audits that gate release evidence after a plan is applied. |

Use `glovebox verify PATH --workspace . --artifacts .glovebox/artifacts --sign-key-env GLOVEBOX_RECEIPT_HMAC_KEY` to execute configured gates and emit a signed `ChangeBundle` (automatically binding `changed_paths`, hash-chained `tool-audit.jsonl` root, discovered snapshot attestations, and optional runtime attestation).

## `extends` inheritance

Relative entries resolve from the file that declares them. Files are loaded recursively in order; each base is deep-merged into the accumulated result, then the declaring manifest overrides that result. Nested mappings merge recursively. Scalars and arrays replace the prior value in full, so an overlay's `profiles`, `features`, `ticks`, or tool list replaces the corresponding list/map value only according to normal mapping merge rules: a named profile merges as an object, but an array replaces as a whole. Circular local chains are rejected.

The loader supports local paths and `file:` URIs only. Remote URLs are rejected. `extends` is removed during resolution and does not remain as a provenance chain on the final model. A minimal layered example:

```yaml
specVersion: v1alpha1
name: orders-ci
extends:
  - ./glovebox-base.yaml
  - ./organization-policy.yaml
defaultProfile: local
profiles:
  local:
    engine: duckdb
    mode: hermetic
    network: none
    auth: none
```

Validate the effective result with `glovebox validate PATH`; errors include the invalid field path.
