# Quickstart

This walkthrough uses the checked-in examples and the local `uv` environment. Glovebox requires Python 3.12 or newer. At this stage, `validate`, `info`, `plan`, `prompt`, `selftest`, and local DuckDB `up`/`reset`/`down` are useful executable surfaces. `seed` and `verify` are declared lifecycle hooks whose CLI handlers currently report that execution is not implemented.

## Install and inspect a manifest

```bash
uv sync
uv run glovebox validate examples/minimal-duckdb/glovebox.yaml
uv run glovebox info examples/hybrid-warehouse/glovebox.yaml
uv run glovebox plan examples/hybrid-warehouse/glovebox.yaml --profile warehouse-sandbox
```

`validate` resolves `extends` and checks the resulting object against the closed `v1alpha1` schema and typed model. `info` prints the effective profile, time, snapshots, policy, agents, and gates. `plan` describes the harness and agent lifecycle; for primary cloud adapters it also prints their planned provision, teardown, and orphan-sweep operations without executing them.

To validate the image's security assumptions in the current environment:

```bash
uv run glovebox selftest
uv run glovebox selftest --require-non-root --require-ro-fixtures --json
```

The second form is intended for the hardened container, where the entrypoint supplies a non-root UID and read-only `/fixtures`. Locally, the default self-test checks DuckDB's four lock settings and rejects a list of known credential environment variables.

## Resolve a role prompt

The role must exist in `agents`; the hybrid example defines a Director and `retriever`, `writer`, and `verifier` workers.

```bash
uv run glovebox prompt examples/hybrid-warehouse/glovebox.yaml \
  --role worker:retriever \
  --profile warehouse-sandbox
```

The result combines the built-in prompt with the manifest's append or replacement content and interpolated variables. See [Agents & prompts](agents-and-prompts.md) for resolution details.

## Run the local DuckDB lifecycle

The minimal example selects the hermetic DuckDB adapter. It creates the state directory when needed and stores the local baseline and working database there.

```bash
uv run glovebox up examples/minimal-duckdb/glovebox.yaml --profile local
uv run glovebox reset examples/minimal-duckdb/glovebox.yaml --profile local
uv run glovebox down examples/minimal-duckdb/glovebox.yaml --profile local
```

The default state path is `.glovebox/state`; override it with `--state-dir`. `reset` restores the immutable local baseline. `down` removes adapter-owned local state. On this CLI surface, `seed` and `verify` are placeholders: they print an explicit not-implemented message and return success, so do not treat that output as evidence that a gate ran.

## Image targets

The multi-stage Dockerfile layers the standard image variants from the same base. Use the narrowest target that includes your needed toolchain.

| Target | Intended contents |
| --- | --- |
| `core` | Glovebox CLI, hardened DuckDB support, Python runtime, and SQL parsing. |
| `dbt` | `core` plus dbt Core, dbt DuckDB, and SQLFluff. |
| `dbt-bigquery` | `dbt` plus the BigQuery adapter. |
| `dbt-snowflake` | `dbt` plus the Snowflake adapter. |
| `dbt-databricks` | `dbt` plus the Databricks adapter. |
| `dbt-postgres` | `dbt` plus the Postgres adapter. |

Pull published images using the placeholder owner for your registry namespace:

```bash
docker pull ghcr.io/<owner>/glovebox:core
docker pull ghcr.io/<owner>/glovebox:dbt
docker pull ghcr.io/<owner>/glovebox:dbt-bigquery
docker pull ghcr.io/<owner>/glovebox:dbt-snowflake
docker pull ghcr.io/<owner>/glovebox:dbt-databricks
docker pull ghcr.io/<owner>/glovebox:dbt-postgres
```

Or build a target locally:

```bash
docker build -f docker/Dockerfile --target core -t glovebox:core .
docker build -f docker/Dockerfile --target dbt-bigquery -t glovebox:dbt-bigquery .
```

All targets share the same standard mount contract:

| Path | Purpose | Expected access |
| --- | --- | --- |
| `/workspace` | Project repository and pipeline code | Scoped read/write |
| `/fixtures` | Immutable seeds, schema inputs, snapshots, and cassettes | Read-only |
| `/state` | Disposable engine files and checkpoints | Read/write |
| `/artifacts` | Audits, receipts, plans, diffs, and spills | Write/append |

The image contract also standardizes `GLOVEBOX_WORKSPACE`, `GLOVEBOX_FIXTURES`, `GLOVEBOX_STATE`, `GLOVEBOX_ARTIFACTS`, `GLOVEBOX_TIMEZONE`, and optional `GLOVEBOX_AS_OF` environment variables.

## Instantiate downstream with `extends` and `FROM`

Keep the reusable base and organization policy in separate files. Relative `extends` paths resolve from the manifest that declares them. Mappings merge recursively from left to right; arrays and scalar values from a later layer replace earlier values.

```yaml
# glovebox.yaml in the downstream project
specVersion: v1alpha1
name: orders-pipeline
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
```

Layer project files onto the nearest base image without forking Glovebox:

```dockerfile
FROM ghcr.io/<owner>/glovebox:dbt-bigquery

USER root
RUN uv pip install --system --no-cache <additional-package>
USER glovebox

COPY dbt /workspace/dbt
COPY fixtures /fixtures
```

Downstream overlays own their pipeline, fixtures, private policy, and narrowly scoped additions. Keep secrets out of manifests, images, and checked-in fixtures.
