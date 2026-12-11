<p align="center">
  <img src="assets/banner.svg" alt="Clean Room — isolated data-engineering sandbox" width="100%">
</p>

<p align="center">
  <strong>A data-engineering sandbox definition with state, time, and guardrails wired in.</strong>
</p>

<p align="center">
  <a href="spec/SPEC.md"><img src="https://img.shields.io/badge/spec-v1alpha1-58A6FF?style=flat&colorA=222222" alt="Spec v1alpha1"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-3FB950?style=flat&colorA=222222" alt="Apache-2.0 license"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.12%2B-3776AB?style=flat&colorA=222222" alt="Python 3.12+"></a>
  <a href="docker/duckdb_init.sql"><img src="https://img.shields.io/badge/duckdb-2.0-B45309?style=flat&colorA=222222" alt="DuckDB 2.0"></a>
  <a href="docker/Dockerfile"><img src="https://img.shields.io/badge/OCI-linux%2Famd64%20%C2%B7%20arm64-6E7681?style=flat&colorA=222222" alt="OCI linux/amd64 and arm64"></a>
  <a href="#the-full-project-arc"><img src="https://img.shields.io/badge/status-abstract%20scaffold-CB3837?style=flat&colorA=222222" alt="Status: abstract scaffold"></a>
</p>

Code sandboxes can treat Git as the universe because their state, inputs, and outputs usually live in the repository. Data engineering cannot: correctness depends on mutable warehouse state, logical time, sanitized representative data, blast-radius controls, and upstream operational context that should never become a live credential inside the container.

<p align="center">
  <strong>8</strong> abstraction layers ·
  <strong>4</strong> primary database adapters ·
  <strong>3</strong> orchestrator shims ·
  <strong>0</strong> credentials inside the container ·
  <strong>100%</strong> open-source abstract spec
</p>

---

## Quickstart

### Run locally with `uv`

```bash
uv sync
uv run cleanroom validate examples/minimal-duckdb/cleanroom.yaml
uv run cleanroom info examples/hybrid-warehouse/cleanroom.yaml
uv run cleanroom plan examples/hybrid-warehouse/cleanroom.yaml --profile warehouse-sandbox
```

`validate` checks the manifest against the closed [`v1alpha1` JSON Schema](spec/cleanroom.schema.json). `info` resolves inheritance and prints the effective runtime, clock, snapshots, tool policy, profiles, and verification gates. `plan` is the dry-run lifecycle contract: what the trusted harness owns, what the agent may invoke, and how state is reclaimed.

The executable local lifecycle is intentionally small today:

```bash
uv run cleanroom up examples/minimal-duckdb/cleanroom.yaml --profile local
uv run cleanroom reset examples/minimal-duckdb/cleanroom.yaml --profile local
uv run cleanroom down examples/minimal-duckdb/cleanroom.yaml --profile local
```

### Pull and run the OCI layers

Replace `<owner>` with the GitHub user or organization publishing the images.

```bash
docker pull ghcr.io/<owner>/clean-room:core
docker pull ghcr.io/<owner>/clean-room:dbt
docker pull ghcr.io/<owner>/clean-room:dbt-bigquery
docker pull ghcr.io/<owner>/clean-room:dbt-snowflake
docker pull ghcr.io/<owner>/clean-room:dbt-databricks

docker run --rm ghcr.io/<owner>/clean-room:dbt-bigquery cleanroom --help
```

Build the same targets locally from [`docker/Dockerfile`](docker/Dockerfile):

```bash
docker build -f docker/Dockerfile --target core -t clean-room:core .
docker build -f docker/Dockerfile --target dbt-bigquery -t clean-room:dbt-bigquery .
```

### Zero-egress deployment inside Snowpark Container Services (SPCS)

Clean Room can run inside Snowflake with no outbound internet path: SPCS supplies per-service OAuth identity at `/snowflake/session/token`, Snowflake stages back `/fixtures`, `/workspace`, and `/artifacts`, and Snowflake Cortex can serve Director/Worker inference in-account. The recommended `two-service` topology keeps privileged clone/teardown work in a harness service while the untrusted sandbox role receives no direct warehouse grants.

```bash
./deploy/spcs/push-to-spcs.sh \
  --source ghcr.io/<owner>/clean-room:dbt-snowflake \
  --target <org>-<account>.registry.snowflakecomputing.com/cleanroom_db/cleanroom_schema/cleanroom_images/clean-room:dbt-snowflake

uv run cleanroom spcs render examples/snowflake-spcs/cleanroom.yaml \
  --profile snowflake-spcs \
  --out-dir ./spcs-out
```

See the [SPCS operator guide](deploy/spcs/README.md) for image mirroring, rendered service specs, least-privilege roles, job-service execution, and hourly orphan sweeps. The abstract zero-egress manifest is [`examples/snowflake-spcs/cleanroom.yaml`](examples/snowflake-spcs/cleanroom.yaml).

### Instantiate it downstream — no fork required

Compose manifest overlays with `extends` in the downstream repository:

```yaml
# cleanroom.yaml
specVersion: v1alpha1
name: orders-pipeline
extends:
  - ./cleanroom.core.yaml
  - ./cleanroom.policy.yaml

defaultProfile: local
profiles:
  local:
    engine: duckdb
    mode: hermetic
    network: none
    auth: none
```

Layer project dependencies onto the closest published image:

```dockerfile
FROM ghcr.io/<owner>/clean-room:dbt-bigquery

USER root
RUN uv pip install --system --no-cache <additional-package>
USER cleanroom

COPY dbt /workspace/dbt
COPY fixtures /fixtures
```

Manifest inheritance deep-merges nested mappings left-to-right while lists replace prior lists. Image layering keeps adapter installation, hardening, mount contracts, and non-root execution in the public base; downstream repositories own only their pipelines, fixtures, policies, and narrowly-scoped additions.

---

## Architecture at a glance

The boundary is the product. Deterministic control-plane work stays outside the sandbox; the agent receives a typed, audited tool surface inside it.

```mermaid
flowchart LR
  subgraph HOST["Trusted Host Harness"]
    H1["provision_carve_out<br/>teardown_carve_out"]
    H2["pull_upstream_snapshots"]
    H3["apply_guardrails<br/>sweep_orphans"]
    H4["Host Credential Broker<br/>Egress Proxy"]
  end

  subgraph FIXTURES["Read-Only Mounts"]
    F1["/fixtures<br/>schemas · golden slices · cassettes"]
    F2["/fixtures/snapshots/<br/>airflow-runs.json<br/>dbt/manifest.json · run_results.json<br/>warehouse-metadata.json"]
    F3["verification baselines<br/>outside agent-writable paths"]
  end

  subgraph SANDBOX["Non-Root Sandbox Container"]
    W["/workspace<br/>pipeline repository"]
    S["/state<br/>ephemeral databases · checkpoints"]
    A["/artifacts<br/>audit logs · plans · diffs"]
    E["hardened DuckDB<br/>dbt · sqlfluff · shims"]
  end

  subgraph GOV["Governed Tool Surface"]
    G1["toolPolicy<br/>governed-tools-only"]
    G2["MCP / Gateway<br/>typed tools"]
    G3["append-only audit log<br/>/artifacts/tool-audit.jsonl"]
  end

  subgraph BACKENDS["Ephemeral Carve-Out Backends"]
    B1["DuckDB local"]
    B2["BigQuery<br/>_sandbox_* datasets"]
    B3["Snowflake<br/>CLONE"]
    B4["Databricks Unity Catalog<br/>SHALLOW CLONE"]
  end

  H1 --> B1
  H1 --> B2
  H1 --> B3
  H1 --> B4
  H2 --> F2
  H3 --> E
  H3 --> B1
  H3 --> B2
  H3 --> B3
  H3 --> B4
  H4 -->|brokered short-lived access| B2
  H4 -->|brokered short-lived access| B3
  H4 -->|brokered short-lived access| B4
  F1 --> W
  F2 --> E
  F3 --> E
  W --> G1
  G1 --> G2
  G2 --> E
  G2 --> G3
  E --> S
  E --> A
  B1 --> E
  B2 -->|zero-copy or Arrow/Parquet extraction| E
  B3 -->|zero-copy or Arrow/Parquet extraction| E
  B4 -->|zero-copy or Arrow/Parquet extraction| E
```

The standard contract is fixed even when the backend changes: `/workspace` for code, `/fixtures` for immutable inputs, `/state` for disposable engine state, and `/artifacts` for evidence. Humans, CI jobs, and agents all enter through the same shape.

---

## The engineering tour

### 01 · State isolation & carve-out lifecycle

One lifecycle governs four very different kinds of state: `provision → seed → checkpoint → reset → teardown`, plus scheduled `sweep_orphans`. Local DuckDB profiles are hermetic file carve-outs with fast copy-based checkpoints; BigQuery, Snowflake, and Databricks profiles are ephemeral zero-copy namespaces designed to be cheap to create and expensive to forget.

Cloud carve-outs carry an explicit `targetNamespace`, `ttlMinutes`, and `orphanSweep` policy. If a container crashes or an agent run times out, the harness sweeps namespaces by prefix and age instead of letting billable state accumulate silently.

### 02 · Governed tools, never unilateral SQL

`toolPolicy` defaults to `governed-tools-only`, `allowRawSql: false`, and `allowLiveUpstreamApis: false`. That is not a UX preference; it is the security model. Deterministic control-plane actions remain harness-owned:

- `provision_carve_out`
- `pull_upstream_snapshots`
- `apply_guardrails`
- `teardown_carve_out`
- `sweep_orphans`

Agents receive only the explicit `allowedAgentTools` registry: typed operations such as `run_transform`, `run_tests`, `diff_schema`, `diff_data`, `preview_sample`, `checkpoint_save`, and `checkpoint_restore`. Invocations are policy-checked before dispatch and appended to `/artifacts/tool-audit.jsonl`. Free-form query freedom is a deliberate opt-in mode, never the default.

Code frames untrusted tool results, snapshots, and worker handbacks in per-message nonce envelopes (`[[CLEANROOM_DATA nonce=...]] ... [[END_CLEANROOM_DATA nonce=...]]`); prompts cannot mint trusted envelopes. Oversized output spills to `/artifacts/spill/`, with a compact digest kept inline.

### 03 · Pre-launch read-only upstream snapshots

Operational context matters, but live control-plane tokens do not belong in a sandbox. Before launch, the trusted host pulls bounded snapshots of Airflow, Dagster, or Prefect run history plus dbt artifacts such as `manifest.json`, `run_results.json`, and `catalog.json`; redacts configured fields; and mounts the results read-only under `/fixtures/snapshots/`.

The agent can answer “what failed upstream?” through `inspect_upstream_snapshot` without receiving a live Airflow token, a dbt Cloud credential, or catalog write access. Frozen context is a feature: it keeps the run reproducible and the blast radius small.

### 04 · Deterministic logical time & multi-tick replay

Pipelines are functions of state **and time**. Clean Room makes the clock explicit through `asOf`, a locked `timezone`, and ordered `ticks` that pair logical timestamps with incremental fixture drops. The runtime exposes the same clock through `CLEANROOM_AS_OF` and `CLEANROOM_TIMEZONE` so SQL macros, orchestrator shims, and test harnesses do not silently read wall-clock time.

Replay `T0 → T1 → T2` to exercise incremental models, SCD Type 2 snapshots, late-arriving facts, correction backfills, watermark logic, and idempotent reruns. If time is implicit, the test is not deterministic.

### 05 · Representative, sanitized data & Arrow/Parquet interchange

Small data is not automatically representative data. Clean Room supports four seeding strategies with distinct tradeoffs:

- `golden-slices` — deterministic checked-in edge cases.
- `referential-sample` — anchor-entity and time-window sampling cascaded along foreign keys.
- `profiled-synthetic` — statistical shape without copying production rows.
- `empty` — schema-only provisioning.

PII rules such as `salted_hash`, `redact`, `format_preserving_fake`, `date_shift`, and `drop` are applied before materialization, not as a cleanup step after sensitive rows already entered the sandbox. Arrow and Parquet are the canonical interchange formats for extraction because they preserve type fidelity, compress well, and scan directly into local DuckDB carve-outs.

### 06 · Defense-in-depth by default

The safest credential is the one the container never sees. Warehouse authentication uses `host-broker` or `proxy-injected` modes; network policy starts at `network: none` and escalates only to `proxy-only` or an explicit allowlist. Writes are jailed to ephemeral target namespaces while approved upstream namespaces stay read-only.

Local execution is hardened before user or agent SQL runs. The DuckDB baseline applies four lockdown flags — `enable_external_access=false`, `autoload_known_extensions=false`, `autoinstall_known_extensions=false`, and `lock_configuration=true` — alongside memory, thread, timeout, bytes-billed, total-bytes-billed, and query-count caps. See [`docker/duckdb_init.sql`](docker/duckdb_init.sql).

The container entrypoint runs `cleanroom selftest` before workloads and fails closed if isolation checks fail. Startup requires non-root execution and checks DuckDB lockdown and credential leakage; read-only fixture enforcement can also be required.

### 07 · Data-aware, tamper-proof verification

Passing unit tests does not prove a pipeline correct. Verification is therefore declarative, ordered, and data-aware:

| Gate | What it proves |
| --- | --- |
| `sqlfluff` | SQL parses and follows style constraints. |
| `dbt-test` | Model-level tests pass in the selected profile. |
| `idempotency` | Re-running at the same logical clock produces zero diff. |
| `data-diff` | Row counts, primary-key overlap, nulls, and distributions match a baseline. |
| `schema-contract` | Columns, types, and contract shape do not break consumers. |
| `cost-gate` | Bytes-scanned deltas stay inside an explicit budget. |

Baselines live outside the agent-writable workspace; evidence lands in `/artifacts`. Agents can consume the standard they are measured against, but they cannot mutate it.

Executions emit machine-generated receipts in `/artifacts/receipts/`. With `requireReceiptsForCompletion` enabled, closure requires passing receipts for required gates and every impacted downstream model; prose alone cannot mark a run complete.

### 08 · Composable OCI layers & thin orchestrator shims

The image graph is deliberately boring: `core → dbt → adapter`. `core` carries the non-root runtime, `uv`, the `cleanroom` CLI, hardened DuckDB support, and SQL parsing. `dbt` adds transformation tooling. Warehouse adapter images add exactly one dependency family each. Pick the smallest layer that can run the work.

Airflow, Dagster, and Prefect shims are intentionally thin. They provide metadata-store environment shape, connections/variables, IO-manager seams, and deterministic task invocation points without pretending a distributed production cluster exists inside the container. Private behavior enters through manifest overlays, not by forking the core.

### 09 · Dual-layer orchestration & configurable role prompts

`agents.topology: dual-layer` separates high-stakes reasoning from bounded execution. The **Director** is a high-reasoning planner and reviewer (`plan`, `read`, `review`, `delegate`) that orients from snapshots, manages checkpoints, decomposes blast radius, and accepts work only with evidence. **Workers** are operation-scoped executors: `retrieve`/`read` specialists extract compact facts, `read`/`write` specialists mutate only assigned files, and `read`/`verify` specialists independently test, diff, and gate the result.

The privilege model is deliberately asymmetric. Retrieval and verification workers default to `writablePaths: []`; writers are confined to explicit paths such as `/workspace`; and every Director or Worker tool must remain a subset of `toolPolicy.allowedAgentTools`. Neither layer can invoke harness-owned lifecycle actions, mutate fixtures or verification baselines, or escalate a worker beyond its operation class.

The catalog/lineage graph stays distinct from the per-run intent/evidence graph. Workers receive bounded projections for target assets and relevant lineage, with omitted facts and snapshots made explicit. Two-tier task and worker budgets preserve a wrap-up reserve; fail-loop and anti-poll breakers stop unproductive retries, and the Director pivots or escalates when a worker trips a breaker.

Model binding stays logical and host-resolved rather than vendor-specific: a manifest can pair a `frontier-director` tier with `fast-worker` retrieval/verification and `code-worker` implementation tiers. The comprehensive example in [`examples/hybrid-warehouse/cleanroom.yaml`](examples/hybrid-warehouse/cleanroom.yaml) demonstrates the pattern.

Strong built-in system prompts live under [`prompts/`](prompts/director.md): [`builtin://director`](prompts/director.md), [`builtin://worker`](prompts/worker.md), [`builtin://worker-retriever`](prompts/worker_retriever.md), [`builtin://worker-writer`](prompts/worker_writer.md), and [`builtin://worker-verifier`](prompts/worker_verifier.md). They use `{{variable}}` placeholders for runtime context such as sandbox, profile, logical clock, allowed tools, writable paths, and worker roster. Manifests keep the defaults and append project policy with `prompt.mode: append`, or replace a role prompt entirely with `mode: replace`; `inline`, `path`, and `variables` compose the override. The `cleanroom prompt` rendering surface is the contract for inspecting the effective role prompt after inheritance and variable interpolation; in the current scaffold the templates, schema, and example manifest are present while agent-runtime integration remains roadmap work.

---

## Primary database adapters

The specification defines four primary adapter contracts. The hardened local DuckDB adapter is executable today; cloud adapters are abstract contracts and dry-run planned surfaces until their Phase 2 executors land.

| Adapter | Modes | Carve-out mechanism | Guardrails | Orphan sweep |
| --- | --- | --- | --- | --- |
| **DuckDB** | `hermetic` | Local database-file carve-out with immutable baseline and copy checkpoints | `network: none`, memory/thread/timeout limits, four-flag DuckDB lockdown | Removes expired prefixed local state directories |
| **BigQuery** | `clone`, `hybrid` | Ephemeral `_sandbox_*` datasets with zero-copy table clones or snapshots | `maxBytesBilled`, `maxTotalBytesBilled`, query caps, TTL, host-broker auth | Deletes expired `_sandbox_*` datasets |
| **Snowflake** | `clone`, `hybrid` | Zero-copy `CREATE DATABASE ... CLONE` or schema-level clones | Least-privilege read-only baseline, statement/warehouse caps, TTL | Drops expired clone databases/schemas |
| **Databricks** | `clone`, `hybrid` | Unity Catalog schema or catalog carve-outs using Delta/Iceberg `SHALLOW CLONE` | Query caps, TTL, read-only upstream namespaces, host-broker auth | Drops expired catalog/schema carve-outs |

---

## OCI image variants

| Image target | Contents | Use it for |
| --- | --- | --- |
| `core` | Python 3.12 slim, `uv`, non-root `cleanroom` user, `cleanroom` CLI, hardened DuckDB support, `sqlglot` | Manifest validation, lifecycle planning, hermetic local state |
| `dbt` | `core` plus `dbt-core`, `dbt-duckdb`, and `sqlfluff` | Local dbt execution and SQL linting |
| `dbt-bigquery` | `dbt` plus `dbt-bigquery` | BigQuery dialect work and downstream BigQuery overlays |
| `dbt-snowflake` | `dbt` plus `dbt-snowflake` | Snowflake dialect work and downstream Snowflake overlays |
| `dbt-databricks` | `dbt` plus `dbt-databricks` | Databricks/Unity Catalog dialect work |
| `dbt-postgres` | `dbt` plus `dbt-postgres` | Postgres-compatible transformation work |

All variants are multi-architecture (`linux/amd64`, `linux/arm64`), run as a non-root user, and expose the same mounts:

| Mount | Mode | Purpose |
| --- | --- | --- |
| `/workspace` | read-write or scoped by `agentSlot` | Project repository and pipeline code |
| `/fixtures` | read-only | Immutable schemas, seed data, snapshots, cassettes, shim configuration |
| `/state` | read-write, ephemeral | Engine state, checkpoints, shim state |
| `/artifacts` | append/write | Audit logs, query plans, data diffs, verification output |

Standard environment variables include `CLEANROOM_WORKSPACE`, `CLEANROOM_FIXTURES`, `CLEANROOM_STATE`, `CLEANROOM_ARTIFACTS`, `CLEANROOM_TIMEZONE`, and optionally `CLEANROOM_AS_OF`.

---

## The full project arc

**Reality check:** Clean Room is currently a `v1alpha1` abstract scaffold, not a finished cloud control plane. The executable surface today includes schema validation, manifest inheritance, `validate` / `info` / `plan`, a hardened local DuckDB adapter with provision/reset/teardown and checkpoint primitives, a policy-enforcing governed-tool registry, orchestrator shim skeletons, and multi-architecture OCI build workflows. `seed` and `verify` are explicit extension points in the CLI; cloud executors, snapshot collectors, Arrow extraction, multi-tick execution, and the MCP surface are roadmap work.

### Phase 1 — `v1alpha1` Abstract Spec & Core Scaffold — **current**

- Normative specification and machine-validated JSON Schema.
- Pydantic manifest model with closed-object validation and `extends` inheritance.
- Abstract protocols for all 8 layers: runtime, state virtualization, seeding, logical time, shims, security/tooling, verification, and checkpointing.
- Four primary database adapter contracts (`duckdb`, `bigquery`, `snowflake`, `databricks`) with a dry-run lifecycle planner; DuckDB is executable locally while cloud executors remain Phase 2 work.
- Dual-layer Director + Worker orchestration schema and built-in role prompt templates under `prompts/`.
- Runtime defense contracts for code-owned nonce envelopes, spill bounds, dual-graph intent projections, two-tier budgets, fail-loop and anti-poll breakers, receipt-backed completion, and fail-closed `cleanroom selftest` startup.
- Governed-tool registry with policy enforcement and append-only audit records.
- Airflow, Dagster, and Prefect shim skeletons.
- Slim multi-architecture OCI image targets and GHCR publishing workflows.

### Phase 2 — Concrete Cloud Brokers & Snapshot Collectors — `v0.2`

- Host-side credential broker and egress proxy implementations.
- Live carve-out executors for BigQuery, Snowflake, and Databricks.
- Scheduled orphan-sweeper CLI for expired cloud namespaces.
- Pre-launch collectors for Airflow, Dagster, Prefect, dbt artifacts, warehouse metadata, and catalog lineage.
- Redaction pipelines that enforce `redactFields` before snapshots cross the container boundary.

### Phase 3 — Arrow Carve-Out Extraction & Multi-Tick Seeding — `v0.3`

- Referential-sampling extractor that streams Arrow/Parquet slices into local DuckDB carve-outs.
- Pre-materialization PII transforms enforced by the extraction pipeline.
- Multi-tick replay runner for incremental models, snapshots, late data, and backfills.
- Baseline `data-diff` and `cost-gate` verifier implementations.
- Checkpoint-aware fixture and baseline storage formats.

### Phase 4 — Governed MCP / Control-Plane Surface — `v1.0`

- Standardized MCP server exposing Clean Room's typed tools to any coding agent or evaluation harness, including Harbor.
- Optional local REST lifecycle API for harnesses that cannot host MCP directly.
- Typed implementations of `run_transform`, `run_tests`, `diff_schema`, `diff_data`, `inspect_upstream_snapshot`, `checkpoint_save`, and `checkpoint_restore`.
- Signed verification evidence and portable run bundles under `/artifacts`.

---

## Philosophy

**Abstract core, concrete overlays.** The public specification and images carry no organization-specific namespaces, credentials, pipeline logic, or infrastructure assumptions. Downstream projects provide those as overlays.

**Deterministic harness, governed agent.** Provisioning, snapshot collection, guardrails, teardown, and sweeping are deterministic control-plane work. Agents receive typed tools and evidence, not raw credentials and unilateral execution.

**Small local loops, honest cloud fidelity.** Hermetic DuckDB should be the fast path; zero-copy warehouse carve-outs should exist only when dialect, optimizer, or integration fidelity truly requires cloud state.

---

## Repository layout

```text
assets/                       Vector README assets
spec/                         Human-readable specification and JSON Schema
prompts/                      Built-in Director and Worker system prompt templates
docker/                       Multi-stage OCI image, entrypoint, DuckDB hardening
deploy/spcs/                  Snowpark Container Services operator guide and image mirroring
examples/                     Abstract example manifests
src/cleanroom/                Python implementation, protocols, adapters, shims, CLI
tests/                        Schema, manifest, CLI, adapter, and tooling tests
.github/workflows/            CI and multi-architecture image publishing
```

Start with [`spec/SPEC.md`](spec/SPEC.md), then read [`examples/minimal-duckdb/cleanroom.yaml`](examples/minimal-duckdb/cleanroom.yaml) and [`examples/hybrid-warehouse/cleanroom.yaml`](examples/hybrid-warehouse/cleanroom.yaml) to see the contract at small and comprehensive scale.

---

## Development

```bash
uv sync
uv run ruff check src tests
uv run pytest -v
```

Useful validation loop:

```bash
uv run cleanroom validate examples/minimal-duckdb/cleanroom.yaml
uv run cleanroom validate examples/hybrid-warehouse/cleanroom.yaml
uv run cleanroom info examples/hybrid-warehouse/cleanroom.yaml
uv run cleanroom plan examples/hybrid-warehouse/cleanroom.yaml --profile warehouse-sandbox
```

Contributions should preserve the core invariant: no private namespaces, credentials, orchestrator endpoints, organization policy, or production data in the public abstract core.

---

## License

Clean Room is licensed under the [Apache License 2.0](LICENSE).
