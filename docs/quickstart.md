# Quickstart

This walkthrough uses the checked-in examples and the local `uv` environment. Glovebox requires Python 3.12 or newer. The CLI includes manifest inspection, planning, the agent loop, governed MCP tools, verification, startup self-tests, and the local DuckDB lifecycle. Cloud execution depends on an explicitly configured host adapter and its trusted host credentials.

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
uv run glovebox selftest --require-non-root --require-ro-fixtures --require-clean-home --json
```

The second form is intended for a hardened container, where the entrypoint supplies a non-root UID and read-only `/fixtures`. Locally, the default self-test checks DuckDB's four lock settings and rejects known credential environment variables. The clean-home file check is opt-in on a developer host and automatic in a Glovebox sandbox container.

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

The default state path is `.glovebox/state`; override it with `--state-dir`. `reset` restores the immutable local baseline. `down` removes adapter-owned local state. The `seed` lifecycle hook remains unimplemented. The top-level `glovebox verify` command runs configured verification gates and writes receipts and a bundle under the artifacts directory.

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

## Connect an MCP agent (Claude Code, Pi, or custom host)

Run the trusted broker on the host, where any required credentials remain available, and give the agent only the governed MCP tools allowed by the manifest. An MCP client running on the host can launch the stdio server directly:

```bash
glovebox mcp glovebox.yaml --transport stdio
```

For an agent inside a container, run `glovebox mcp` on the trusted host with `--transport uds --socket /path/to/glovebox-mcp.sock` and expose only that socket to the agent. The socket grants the configured tool surface; it does not require mounting host credential files into the container. Claude Code, Pi, or another MCP-capable client can use the stdio process or an MCP client bridge for the Unix domain socket transport.

## Container hardening checklist

This example runs the container with no network, read-only project inputs, separate writable state and artifacts, a named container-local agent home, and Glovebox's required identity and home checks:

```bash
docker volume create glovebox-agent-home
mkdir -p .glovebox/state .glovebox/artifacts
docker run --rm \
  --network none \
  --read-only \
  --tmpfs /tmp \
  --user 10001:10001 \
  -v "$PWD:/workspace:ro" \
  -v "$PWD/fixtures:/fixtures:ro" \
  -v "$PWD/.glovebox/state:/state:rw" \
  -v "$PWD/.glovebox/artifacts:/artifacts:rw" \
  -v glovebox-agent-home:/home/glovebox/.pi/agent:rw \
  glovebox:core \
  glovebox selftest --require-non-root --require-clean-home
```

The entrypoint runs the same checks before normal workloads. Do not bind mount host `~/.claude`, `~/.codex`, `~/.pi/agent`, `~/.aws`, or `~/.config/gcloud`; do not pass provider keys through `-e`; and do not run an interactive `/login` inside the sandbox. Keep credentials on the trusted host and let the MCP broker or a policy-controlled proxy provide only the operations and network paths the agent needs. For work that must not write through to the host checkout, copy files into `/workspace` and export the reviewed `change.patch` from `/artifacts`.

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
