# CLI reference

Install the package with `uv sync`, then use `uv run glovebox ...`. For commands that accept a manifest, the positional argument is optional and defaults to `glovebox.yaml` in the current directory.

## Commands

| Command | Flags / arguments | Behavior and exit status |
| --- | --- | --- |
| `validate [manifest]` | None | Loads inheritance and validates schema/model. Prints `manifest valid: <path> (<name>)`. Returns 1 for file/manifest errors, 0 on valid input. |
| `info [manifest]` | None | Prints resolved name, version, features, clock, snapshots, effective policy, agents, profiles, and verification gates. Returns 1 on load error, otherwise 0. |
| `plan [manifest]` | `--profile NAME` | Prints lifecycle responsibilities and, for a primary adapter, deterministic dry-run provision/teardown/sweep steps. Makes no resources. Returns 1 on manifest/profile/adapter setup error, otherwise 0. |
| `prompt [manifest]` | Required `--role director\|worker:<name>`; optional `--profile NAME` | Prints resolved role prompt. Returns 1 for load, role, or prompt errors; otherwise 0. |
| `init` | `--name NAME` (default `glovebox-sandbox`) | Creates `glovebox.yaml` in the current directory with a minimal local profile. Returns 1 if that file already exists, 0 when created. |
| `selftest` | `--require-non-root`, `--require-ro-fixtures`, `--json` | Runs DuckDB lockdown and credential-environment checks; optional UID and fixture-write checks. Returns 1 if an enabled check fails, else 0. JSON mode prints one object with `passed` and `checks`. |
| `up [manifest]` | `--profile NAME`; `--state-dir PATH` (default `.glovebox/state`) | Provisions the selected adapter. Local DuckDB is executable; unbound cloud adapter returns 1. |
| `seed [manifest]` | Same lifecycle options | Currently prints `seed execution is not yet implemented` after manifest/profile/adapter resolution, then returns 0. This is a placeholder, not a seed result. |
| `reset [manifest]` | Same lifecycle options | Restores the local DuckDB immutable baseline. Unbound cloud adapter returns 1. |
| `verify [manifest]` | Same lifecycle options | Currently prints `verification execution is not yet implemented` after manifest/profile/adapter resolution, then returns 0. This is a placeholder, not a passing gate. |
| `down [manifest]` | Same lifecycle options | Tears down local adapter-owned state. Unbound cloud adapter returns 1. |
| `spcs render [manifest]` | Required `--profile NAME`; optional `--image-ref REF`, `--out-dir PATH` | Renders service YAML and deployment SQL. `--out-dir` writes named files and prints their paths; without it, artifacts print to stdout. Returns 1 for manifest/profile/render/write errors, 0 otherwise. |

`argparse` handles missing commands, invalid flags, and missing required options with exit status 2. Handler-level errors are written to standard error. The CLI does not implement a `--version` or global JSON output mode.

## Examples

```bash
uv run glovebox validate examples/minimal-duckdb/glovebox.yaml
uv run glovebox info examples/hybrid-warehouse/glovebox.yaml
uv run glovebox plan examples/hybrid-warehouse/glovebox.yaml --profile warehouse-sandbox
uv run glovebox prompt examples/hybrid-warehouse/glovebox.yaml --role worker:retriever
uv run glovebox selftest --json
uv run glovebox up examples/minimal-duckdb/glovebox.yaml --profile local --state-dir /tmp/glovebox-state
uv run glovebox reset examples/minimal-duckdb/glovebox.yaml --profile local
uv run glovebox down examples/minimal-duckdb/glovebox.yaml --profile local
uv run glovebox spcs render examples/snowflake-spcs/glovebox.yaml \
  --profile snowflake-spcs --out-dir ./spcs-out
```

### Example output

Successful validation prints:

```text
manifest valid: examples/minimal-duckdb/glovebox.yaml (minimal-duckdb)
```

The start of `info` output looks like this (remaining policy, agent, and gate rows depend on the selected manifest):

```text
name: hybrid-warehouse
specVersion: v1alpha1
defaultProfile: local
features: dbt-core, dbt-bigquery, sqlfluff, orchestrator-shim/airflow
logicalClock: asOf=2024-03-31T00:00:00Z timezone=UTC
ticks: 3
```

`spcs render --out-dir ./spcs-out` prints either `service_spec.yaml` or the two topology-specific specs, followed by `deploy.sql`. See [Snowflake SPCS](../deployments/snowflake-spcs.md) before applying generated infrastructure.
