# Glovebox Specification (`v1alpha1`)

**Glovebox** is an open, composable sandbox definition for data engineering workloads and AI coding agents.

Unlike general-purpose code sandboxes—where all state lives inside a Git repository—data engineering requires explicit abstractions for **out-of-band state**, **logical time**, **representative & sanitized data**, **blast-radius guardrails**, and **data-aware verification**.

This document defines the abstract object model and contract for Glovebox manifests (`glovebox.yaml`), OCI images, and pluggable adapters.

---

## Design Principles

1. **Abstract core, concrete overlays.** The public specification and base OCI images contain zero organization-specific logic. Downstream repositories extend the core image and provide their own `glovebox.yaml` (plus optional private overlays).
2. **Hermetic by default.** Network access is disabled (`network: none`), credentials never live inside the sandbox container, and local engines run with locked-down security settings.
3. **Engine-agnostic carve-out lifecycle.** Every backend—whether an in-container DuckDB carve-out or a zero-copy cloud warehouse clone—implements the same lifecycle contract:
   `provision → seed → checkpoint → reset → teardown` plus scheduled `sweep_orphans` to reclaim namespaces left behind by crashes or timeouts.
4. **Governed tools over unilateral execution.** Agents do not receive unconstrained raw SQL execution or live credentials to upstream control planes. Deterministic lifecycle steps stay in the trusted harness; agents interact through typed, auditable tools (`toolPolicy`).
5. **Pre-launch read-only upstream snapshots.** Instead of granting live API access to Airflow, Dagster, Prefect, dbt Cloud, or metadata catalogs, the host harness pulls bounded, sanitized snapshots at launch time and mounts them read-only under `/fixtures/snapshots/` (`upstreamSnapshots`).
6. **Time is a first-class input.** Pipelines depend on execution dates, watermarks, and late-arriving data. A sandbox must make logical time explicit and replayable.
7. **Same sandbox for humans, CI, and agents.** The runtime is decoupled from any specific agent harness via a well-defined mount, tool, and environment contract.

---

## The 8 Abstraction Layers

### 1. Runtime & Composable Features (`runtime`)
- **Slim core image:** Minimal Linux userland, non-root user, `uv` + slim Python, hardened DuckDB, `sqlglot`, and the `glovebox` CLI.
- **Composable features:** Transformation engines (`dbt-core`, `sqlmesh`), dialect adapters (`dbt-bigquery`, `dbt-snowflake`, `dbt-postgres`), linters (`sqlfluff`), and orchestrator shims are added as opt-in layers.
- **Standard mount contract:**
  - `/workspace` — project repository (read-write or scoped per `agentSlot`)
  - `/fixtures` — immutable seed data and schema artifacts (read-only)
  - `/state` — ephemeral sandbox databases, checkpoints, and shim state (read-write)
  - `/artifacts` — structured audit logs, query plans, and data diffs (append/write)

### 2. State & Engine Virtualization (`profiles`)
Each profile selects an `engine` (`duckdb`, `postgres`, `bigquery`, `snowflake`, `databricks`, `iceberg`, `custom`) and a fidelity `mode`:
- **`hermetic`:** Completely local, offline execution with sub-second snapshot/reset. Supports optional `dialectShim` for local SQL dialect emulation.
- **`clone`:** Ephemeral isolated cloud state (e.g., zero-copy warehouse clones, Iceberg/LakeFS branches) tagged with a mandatory `ttlMinutes`.
- **`hybrid`:** Read-only access to approved upstream/staging namespaces (`readOnlyNamespaces`) with all writes jailed to an ephemeral `targetNamespace`.

### 3. Data Seeding & PII Sanitization (`data`)
- **Schema sources:** `ddl`, `dbt-manifest`, `information-schema`, `iceberg-metadata`, or `custom`.
- **Seeding strategies:**
  - `golden-slices` — small, deterministic checked-in Parquet/CSV/JSONL edge-case datasets.
  - `referential-sample` — anchor-entity + time-window sampling cascaded along foreign keys.
  - `profiled-synthetic` — synthetic generation matching statistical profiles without copying production rows.
  - `empty` — schema-only provisioning.
- **PII policy:** Declarative column rules (`salted_hash`, `redact`, `format_preserving_fake`, `date_shift`, `drop`) enforced *prior* to data materialization in the sandbox.

### 4. Logical Clock & Multi-Tick Replay (`time`)
- **`asOf` & `timezone`:** Sets a deterministic logical clock exposed via `GLOVEBOX_AS_OF` and `GLOVEBOX_TIMEZONE`, propagated to orchestrator shims and SQL macro overrides.
- **`ticks`:** Ordered list of logical timestamps paired with incremental fixture drops, enabling tests of incremental models, SCD Type 2 snapshots, late-arriving facts, and backfill idempotency.

### 5. Orchestrator & External Dependency Shims (`shims`)
- **Orchestrators (`airflow`, `dagster`, `prefect`):** Lightweight local shims that mock metadata stores, connections/variables, IO managers, and sensors without requiring a full distributed cluster.
- **Object storage (`local-fs`, `minio-ephemeral`):** Local read-only/read-write bucket remapping.
- **HTTP replay (`httpReplay`):** VCR-style cassette playback for deterministic ingestion testing with zero outbound network access.

### 6. Security, Credentials, Governed Tools & Cost Guardrails (`toolPolicy`, `upstreamSnapshots`, `profiles.<name>.limits`)
- **Zero-secret container boundary:** `auth: host-broker` or `proxy-injected` keeps warehouse credentials outside the sandbox container.
- **Governed tool boundary (`toolPolicy`):** Defaults to `mode: governed-tools-only` (`allowRawSql: false`, `allowLiveUpstreamApis: false`, `untrustedBoundary: true`, `requireReceiptsForCompletion: true`). Deterministic provisioning, snapshot collection, teardown, and orphan sweeps are owned exclusively by the trusted harness (`harnessOwnedActions`); agents only invoke allowlisted, typed, audited tools (`allowedAgentTools`, e.g., via MCP / Gateway).
- **Code-owned untrusted data envelopes (`untrustedBoundary`):** Untrusted tool outputs, warehouse samples, upstream snapshots, and worker handbacks are framed by application code—never inside editable prompts—between per-message random-nonce markers (`[[GLOVEBOX_DATA nonce=<hex>]] ... [[END_GLOVEBOX_DATA nonce=<hex>]]`) with stem neutralization, hardening against indirect prompt injection. Large outputs exceeding `spillMaxBytes` spill to `/artifacts/spill/` with a compact digest returned inline.
- **Behavioral circuit breakers (`failLoopThreshold`, `antiPollThreshold`):** Identical repeated tool failures trip a fail-loop breaker (`FailLoopError`), and excessive unchanged status polling trips an anti-poll guard (`AntiPollError`).
- **Fail-closed startup self-test (`glovebox selftest`):** Container entrypoints verify non-root execution, DuckDB's 4 lock flags, zero leaked credential environment variables, and (when configured) read-only `/fixtures` before launching workloads.
- **Pre-launch read-only upstream snapshots (`upstreamSnapshots`):** At launch time, the host harness pulls bounded operational context (e.g., recent Airflow/Dagster/Prefect runs, dbt `manifest.json`/`run_results.json`/`catalog.json`, warehouse `information_schema` metadata), redacts sensitive fields, and mounts them read-only under `/fixtures/snapshots/`.
- **Carve-out TTL & orphan sweeps (`orphanSweep`):** Ephemeral clones/namespaces carry mandatory TTLs and a namespace prefix so scheduled sweeps reclaim leaked resources after container crashes or timeouts.
- **Hard limits:** Memory, CPU threads, statement timeout, `maxBytesBilled`, `maxTotalBytesBilled`, and `maxQueries`.
- **DuckDB defense-in-depth:** `enable_external_access = false`, `autoload_known_extensions = false`, `autoinstall_known_extensions = false`, and `lock_configuration = true` applied before user or agent code executes.

### 7. Verification, Receipts & Data Contracts (`verify`, `receiptsDir`)
Declarative verification gates:
- Static/structural: `sqlfluff`, `schema-contract`.
- Functional: `dbt-test`, `pytest`, `command`.
- Data-aware: `idempotency` (re-run at same logical clock and assert zero diff), `data-diff` (row count, PK overlap, null/distribution drift vs. baseline), and `cost-gate` (bytes scanned delta threshold).
- **Machine-bound receipts (`requireReceiptsForCompletion`):** Every verification and transform execution emits a fingerprinted JSON receipt under `/artifacts/receipts/` linked to its `tool-audit.jsonl` invocation ID and target assets. When `requireReceiptsForCompletion` is enabled, a run cannot close as complete on prose claims alone—every required gate must have a passing receipt.

### 8. Checkpointing, Dual-Graph Coverage & Dual-Layer Agent Orchestration (`agents`)
- **Checkpointing:** Adapters support named checkpoints (`checkpoint(name)` / `restore(name)`) over an immutable seeded baseline so humans, CI jobs, or iterative agents can branch and rewind state cheaply.
- **Dual-graph model & intent-scoped projections (`agents.projection`):** Glovebox separates the **program-owned Catalog/Lineage Asset Graph** (models, tables, columns, DAGs) from the **per-run Intent/Evidence Graph** (`goal → intent → fact → receipt`), linked via asset anchors to maintain an objective coverage ledger (tested vs. uncovered downstream assets). Workers launch with bounded, intent-scoped lineage projections (`lineageDepth`, `maxFacts`, `maxSnapshots`, plus explicit `omitted` counts) rather than dumping the entire catalog.
- **Two-tier budgets & wrap-up reserve (`agents.budgets`):** Caps both total task spend (`taskMaxTokens`, `taskMaxTurns`) and individual worker intents (`intentMaxTokens`, `intentMaxTurns`), holding a wrap-up reserve (`wrapUpReserveTokens`, `wrapUpReserveTurns`) so the Director cleanly verifies and closes instead of spawning new workers near exhaustion.
- **Dual-layer topology (`agents`):** Glovebox models an opinionated **Director + Worker** orchestration layer (`topology: dual-layer`):
  - **Director:** A high-reasoning frontier model (`plan`, `read`, `review`, `delegate`, with optional `fallbackModels`) that decomposes pipeline tasks, inspects diffs/contracts, manages checkpoints, and dispatches scoped workers—without spending frontier context on bulk retrieval or repetitive edits.
  - **Operation-scoped Workers:** Lighter or specialized models (`retrieve`, `read`, `write`, `verify`, with optional `fallbackModels`) bound to narrow tool allowlists and `writablePaths` (read/retrieve/verify workers default to `writablePaths: []` and cannot invoke mutating tools).
  - **Zero privilege escalation:** Every tool granted to the Director or any Worker MUST be a subset of `toolPolicy.allowedAgentTools`, and neither layer may invoke `harnessOwnedActions`.
  - **Configurable & overridable system prompts (`prompt`):** Each role ships with a strong built-in Glovebox prompt (`builtin://director`, `builtin://worker-retriever`, `builtin://worker-writer`, `builtin://worker-verifier`, `builtin://worker`) that downstream manifests and overlays can extend (`mode: append`) or fully replace (`mode: replace`) via `path`, `inline`, and `variables`.

---

## Snowpark Container Services (SPCS) Compatibility (`profiles.<name>.spcs`)

Glovebox supports zero-egress deployment inside **Snowpark Container Services (SPCS)** via `auth: spcs-oauth` and an optional `spcs` profile block:
- **Authentication & token boundary:** SPCS injects `/snowflake/session/token`, `SNOWFLAKE_HOST`, and `SNOWFLAKE_ACCOUNT` scoped to the service's Snowflake role (never static private keys or passwords). Two topologies are supported:
  - `two-service` *(recommended default)* — separates a privileged `glovebox-harness` service (clone/snapshot/teardown/Cortex role) from an unprivileged `glovebox-sandbox` service whose Snowflake role holds zero direct warehouse grants, routing all agent operations through the governed tool gateway.
  - `single-service` — runs under one tightly scoped Snowflake role (`USAGE/SELECT` on `readOnlyNamespaces`, `CREATE DATABASE` / write solely on `targetNamespace`, statement timeout & resource monitor caps).
- **Stage & ephemeral volume mapping:** `/fixtures` mounts a Snowflake Stage read-only (`fixturesStage`), `/artifacts` persists audit logs, receipts, and spill output to a Snowflake Stage (`artifactsStage`), `/workspace` binds `workspaceStage`, and `/state` uses ephemeral container memory/local storage.
- **Zero-egress networking:** SPCS denies outbound internet access by default (`externalAccessIntegrations: []`). When `useCortexInference: true`, Director and Worker inference targets Snowflake Cortex inside the account with zero data egress; external model APIs require an explicit allowlisted External Access Integration (`network: allowlist`).
- **Execution & orphan reclamation:** Supports ephemeral `EXECUTE JOB SERVICE` (`job-service`) or `CREATE SERVICE` (`long-running`), paired with a native Snowflake `TASK` that drops expired carve-out clones matching `orphanSweep.namespacePrefix` and `maxAgeMinutes`.

---

## Manifest Inheritance (`extends`)

Downstream projects can compose manifests using `extends`:

```yaml
specVersion: v1alpha1
name: my-pipeline-work
extends:
  - ./glovebox.yaml
  - ./glovebox.org-policy.yaml
```

Overlay files are deep-merged left-to-right (lists replace by default; nested mappings merge recursively), allowing teams to layer private registry mirrors, corporate PII policies, or credential brokers on top of a shared public definition.

---

## Prior art & inspiration

Glovebox's dual-backend parity and orphan sweeping draw on [Snowflake Labs `data-eng-bench`](https://github.com/Snowflake-Labs/data-eng-bench/); its zero-secret egress isolation, Arrow interchange, connector RBAC, and lifecycle semantics draw on [TextQL Sandcastles](https://www.textql.com/products/sandcastles); and its nonce envelopes, dual-graph coverage, scoped projections, receipts, behavioral breakers, and fail-closed startup self-tests draw on [`BaaRai/ARTEX`](https://github.com/BaaRai/ARTEX). The README's **Prior art & inspiration** section is the human-readable citation index.

