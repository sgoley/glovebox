# Manifest patterns and operating checklist

Use this reference when writing a downstream manifest or explaining a lifecycle field. `spec/glovebox.schema.json` is closed: do not add unrecognized properties and do not treat example values as required fields.

## Compose a manifest

```yaml
specVersion: v1alpha1
name: pipeline-sandbox
extends:
  - ./glovebox.core.yaml
  - ./glovebox.policy.yaml
defaultProfile: local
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

`extends` entries resolve relative to the declaring manifest. Resolution is left-to-right: nested mappings merge, while lists replace. Keep private registry names, credentials, and organization-specific endpoints in downstream overlays, never in Glovebox's public core.

For a downstream image, inherit the adapter layer and return to the non-root runtime user after installing a package:

```dockerfile
FROM ghcr.io/<owner>/glovebox:dbt-bigquery
USER root
RUN uv pip install --system --no-cache <additional-package>
USER glovebox
COPY dbt /workspace/dbt
COPY fixtures /fixtures
```

Choose the nearest image target (`core`, `dbt`, `dbt-bigquery`, `dbt-snowflake`, `dbt-databricks`, or `dbt-postgres`). Do not copy secrets into image layers.

## CLI inventory and truthful status

The current `glovebox` CLI accepts these forms (the manifest argument defaults to `glovebox.yaml` where shown):

| Command | Form | What it proves or does |
| --- | --- | --- |
| `init` | `glovebox init [--name NAME]` | Writes a minimal `glovebox.yaml` only if one does not already exist. |
| `validate` | `glovebox validate [MANIFEST]` | Loads the manifest, inheritance, and closed schema. |
| `info` | `glovebox info [MANIFEST]` | Prints resolved manifest settings; it does not provision. |
| `plan` | `glovebox plan [MANIFEST] [--profile NAME]` | Prints a dry-run lifecycle boundary and adapter plan. |
| `prompt` | `glovebox prompt [MANIFEST] --role director\|worker:NAME [--profile NAME]` | Renders the resolved prompt; it does not launch an agent. |
| `spcs render` | `glovebox spcs render [MANIFEST] --profile NAME [--image-ref REF] [--out-dir DIR]` | Renders SPCS service specs and `deploy.sql`; it does not apply them. |
| `selftest` | `glovebox selftest [--require-non-root] [--require-ro-fixtures] [--json]` | Checks DuckDB lockdown and credential environment; optional flags require non-root and read-only fixtures. |
| `up`, `reset`, `down` | `glovebox COMMAND [MANIFEST] [--profile NAME] [--state-dir DIR]` | Executes the local DuckDB lifecycle. `--state-dir` defaults to `.glovebox/state`. |
| `seed`, `verify` | Same lifecycle arguments | Present as extension points; current handlers print that execution is not implemented. |

There are no current top-level `sweep`, `hold`, `session`, `lock-check`, or `transform` CLI commands. In particular, a successful `verify` process exit in this scaffold is not evidence that verification ran. Use the declarative policy or a runtime implementation and describe the gap explicitly.

## Guardrail defaults and supported values

- `toolPolicy.mode` is `governed-tools-only` by default. Keep `allowRawSql: false` and `allowLiveUpstreamApis: false`; allow only the typed names in `allowedAgentTools`.
- `untrustedBoundary` defaults to `true`; code should add nonce framing around untrusted results. `spillMaxBytes` defaults to `32768` (minimum `1024`), and larger outputs use `spillDir` (default `/artifacts/spill`).
- `failLoopThreshold` defaults to `3` (minimum `2`); `antiPollThreshold` defaults to `5` (minimum `2`). They are circuit-breaker policy, not retry budgets.
- `requireReceiptsForCompletion` defaults to `true`. Receipt and audit locations default to `/artifacts/receipts` and `/artifacts/tool-audit.jsonl`.
- A profile requires `engine` and `mode`. Engines include `duckdb`, `postgres`, `bigquery`, `snowflake`, `databricks`, `iceberg`, and `custom`; modes are `hermetic`, `clone`, or `hybrid`. Network values are `none`, `proxy-only`, or `allowlist`; auth values are `none`, `host-broker`, `proxy-injected`, or `spcs-oauth`.

## Time pin and dbt slim behavior

`pin` can bind `gitCommitSha`, `gitTreeSha`, `baseRef` (default `main`), `manifestUri`, `manifestEtag`, `manifestSha256`, and ISO-8601 `timeTravelAt`. Use a single timestamp `T`; only use profile `timeTravelAt` as an intentional backend override.

`transform` supports `engine`, `projectDir` (default `/workspace`), `stateSnapshotId`, `defer`, `favorState`, `selection` (default `state:modified+`), `excludeTags`, `keepModifiedExcludedTags`, and `requiresFullTriggers`. With a valid state snapshot, `defer: true` and `favorState: true` express dbt's `--defer --favor-state` behavior for unchanged upstream nodes. The default full-run escalation triggers are `removed_models`, `removed_macros`, `changed_external_sources`, `package_lock_drift`, `vars_drift`, `dbt_version_drift`, and `missing_baseline_coverage`. Do not assume a transform runner exists just because this configuration validates.

## Lock checks, review retention, cleanup, and sessions

```yaml
lockCheck:
  enabled: true
  mode: strict
  baseRef: main
  files:
    - uv.lock

profiles:
  warehouse:
    engine: bigquery
    mode: clone
    targetNamespace: "_sandbox_${RUN_ID}"
    namespaceSuffixes: ["", "_cleansed", "_modeled", "_output"]
    ttlMinutes: 180
    retainHours: 24
    orphanSweep:
      enabled: true
      namespacePrefix: "_sandbox_"
      maxAgeMinutes: 180

sessions:
  mode: chain
  parentChangePatch: /artifacts/parent-change.patch
  handoffPath: /artifacts/handoff.md
  changePatchPath: /artifacts/change.patch
  sandboxCheckPath: /artifacts/sandbox-check.json
  maxChainDepth: 5
```

`lockCheck.mode` is `strict` or `warn`; a `lock-check` gate can report the outcome in the intended receipt flow. `namespaceSuffixes` makes a namespace family atomic for provision, TTL, teardown, and sweep. For BigQuery, preserve `default_partition_expiration_ms = NULL`; use table expiry and the harness lifecycle, not a partition expiry that could delete retained or baseline data.

`retainHours` is a review hold policy field. `orphanSweep` defines enabled state, prefix, and age; `sweep_orphans` belongs to the trusted harness. The session chain can apply `parentChangePatch` and emit `handoff.md`, `change.patch`, and `sandbox-check.json`; `maxChainDepth` bounds sequential work. These fields do not add CLI subcommands.
