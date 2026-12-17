# CLI reference

The `glovebox` command is installed by the package entry point `glovebox.cli:main`. Commands that accept `[manifest]` default to `glovebox.yaml` in the current directory. The profile selector defaults to the manifest's `defaultProfile`, or otherwise the first profile in file order.

```text
glovebox {validate,info,plan,prompt,mcp,run,launch,seed,verify,verify-bundle,inspect,spcs,init,selftest,sweep,hold,lock-check,session,snapshot,up,reset,down} ...
```

## Manifest inspection

### `glovebox validate [manifest]`

Resolve local `extends` files, validate the effective manifest against the JSON Schema and typed model, then print the file path and manifest name. Returns `1` for an unreadable or invalid manifest.

### `glovebox info [manifest]`

Prints the manifest name and version, default profile, runtime features, logical clock and tick count, upstream snapshot definitions, effective tool policy, agent roles, profiles, and verification-gate names. It does not connect to an engine.

### `glovebox plan [manifest] [--profile PROFILE]`

Prints the intended harness lifecycle and governed agent boundary. For implemented primary cloud planners, it also prints deterministic provision, teardown, and orphan-sweep steps. The command does not execute those cloud operations. Returns `1` if the manifest/profile is invalid or the adapter cannot be constructed.

### `glovebox prompt [manifest] --role ROLE [--profile PROFILE]`

Resolve and print a role prompt. `--role` is required and accepts `director` or `worker:<name>`. The optional profile name is exposed in template variables. Prompt paths resolve relative to the manifest. Returns `1` for an unknown role or unreadable prompt.

## Isolated container launch

### `glovebox launch`

```text
glovebox launch [manifest] [--profile PROFILE] [--image IMAGE]
  [--runtime docker|podman|apple-container]
  [--workspace DIR] [--fixtures DIR] [--state-dir DIR]
  [--broker-socket PATH] [--readonly-workspace] [--allow-network]
  [--no-selftest] [--dry-run] [--provision] [--no-teardown]
  [--host-executor] [--json]
```

Launch an isolated sandbox container with hardened runtime flags (`--rm`, `--read-only`, `--network none` by default, `--cap-drop ALL` and `--security-opt no-new-privileges` on Docker/Podman, `--tmpfs /tmp`), fail-closed environment validation, and a host-side `HostBrokerBridge` Unix domain socket mounted at `/run/glovebox/broker.sock`.

| Flag | Description |
| --- | --- |
| `--profile` | Profile to select (defaults to `defaultProfile` or first profile). |
| `--image` | Container image override (defaults to manifest `runtime.base` or `ghcr.io/sgoley/glovebox:core`). |
| `--runtime` | Container runtime CLI: `docker`, `podman`, or `apple-container` (`container`). Auto-detected if omitted. |
| `--workspace` | Host workspace directory mounted at `/workspace` (`rw`, or `ro` with `--readonly-workspace`). |
| `--fixtures` | Host fixtures directory mounted read-only at `/fixtures`. |
| `--state-dir` | Host state directory mounted read-write at `/state`. |
| `--broker-socket` | Explicit host Unix socket path (must fit within 103 bytes); auto-created in `/tmp/gbx-*` when omitted. |
| `--readonly-workspace` | Mount `/workspace` as read-only (`:ro`). |
| `--allow-network` | Omit `--network none` (default keeps network disabled). |
| `--no-selftest` | Set `GLOVEBOX_SELFTEST=0` instead of `1` inside the sandbox. |
| `--dry-run` | Validate env and emit the resolved `LaunchResult` and container command without running the container. |
| `--provision` | Run `adapter.provision()` before container startup. |
| `--no-teardown` | Skip `adapter.teardown()` after container exit. |
| `--host-executor` | Opt in to binding host-side cloud executors (`GLOVEBOX_HOST_EXECUTOR=1`); refused inside sandboxes. |
| `--json` | Print the structured `LaunchResult` as JSON. |

See [Launching sandboxes and agent drivers](../guides/launching-sandboxes.md) for the full runtime matrix and UDS bridge protocol.

## Fixture seeding and PII masking

### `glovebox seed`

```text
glovebox seed [--source-duckdb PATH | --source-dir PATH] --out-dir DIR
  [--tables t1,t2] [--pii-rules JSON_OR_PATH] [--foreign-keys JSON_OR_PATH]
  [--sample-rows 1000] [--salt-env GLOVEBOX_SEED_SALT]
  [--no-attestation] [--max-staleness-seconds SEC] [--json]
```

Materialize deterministic, PII-masked, read-only (`0o444`) Parquet snapshots into `--out-dir` using `FixtureSeeder` and `DeterministicSanitizer`.

| Flag | Description |
| --- | --- |
| `--source-duckdb` | Source DuckDB database path (opened `read_only=True`). Mutually exclusive with `--source-dir`. |
| `--source-dir` | Source directory containing `<table_name>.parquet` or `<table_name>.csv` files. |
| `--out-dir` | Output directory for read-only `.parquet` files and `snapshot-attestation.json` (required). |
| `--tables` | Comma-separated list of table names to seed. |
| `--pii-rules` | JSON string or path to a JSON file listing `{table, column, transform, params}` rules (`pass`, `redact`, `salted_hash`, `format_preserving_fake`, `date_shift`, `drop`). |
| `--foreign-keys` | JSON string or path to a JSON file listing `{child_table, child_column, parent_table, parent_column}` relationships for topological FK-preserving slicing. |
| `--sample-rows` | Maximum sampled rows per table after parent-key filtering (default `1000`). |
| `--salt-env` | Environment variable holding the HMAC-SHA256 salt (default `GLOVEBOX_SEED_SALT`; generates an ephemeral cryptographic salt if unset). |
| `--no-attestation` | Skip writing `snapshot-attestation.json`. |
| `--max-staleness-seconds` | Freshness TTL recorded in `snapshot-attestation.json`. |
| `--json` | Emit the `SeedReport` as JSON. |

See [Fixture seeding and PII masking](../guides/seeding-and-pii.md) for transform options and FK slicing details.

## Agent runtime and MCP server

### `glovebox run`

```text
glovebox run [manifest] --goal GOAL [--profile PROFILE]
  [--driver subprocess|claude|openai|gemini|litellm|openai-compatible]
  [--driver-model MODEL] [--driver-base-url URL] [--driver-api-key-env ENV]
  [--dry-run] [--workspace DIR] [--fixtures DIR] [--artifacts DIR]
  [--host-executor]
```

Execute the Director + Worker `AgentLoopRunner` against a `HostBroker` and governed tool allowlists.

| Flag | Description |
| --- | --- |
| `--goal` | Task goal for the Director (required). |
| `--profile` | Profile to use. |
| `--driver` | Agent turn driver: `subprocess`, `claude`, `openai`, `gemini`, `litellm`, or `openai-compatible`. |
| `--driver-model` | Model identifier passed to the selected driver (for example `gpt-4o-mini` or `gemini-2.5-flash`). |
| `--driver-base-url` | Endpoint base URL override for `openai`, `litellm`, `openai-compatible`, or `gemini`. |
| `--driver-api-key-env` | Environment variable name holding the driver API key (defaults: `OPENAI_API_KEY`, `LITELLM_API_KEY`, or `GEMINI_API_KEY`). |
| `--dry-run` | Print resolved Director prompt, worker roster, runtime binding, MCP tool surface, budgets, and session config without calling a model. |
| `--workspace`, `--fixtures`, `--artifacts` | Host workspace, read-only fixtures, and artifact output directories. |
| `--host-executor` | Bind host-side cloud executors (`GLOVEBOX_HOST_EXECUTOR=1`); refused inside sandboxes. |

### `glovebox mcp`

```text
glovebox mcp [manifest] [--profile PROFILE] [--role ROLE]
  [--transport stdio|uds] [--socket PATH]
  [--workspace DIR] [--fixtures DIR] [--artifacts DIR] [--host-executor]
```

Serve governed host tools over MCP (`stdio` by default, or `uds` Unix domain socket at `--socket` / `<artifacts>/glovebox-mcp.sock`). `--role` restricts exposed tools to `director` or `worker:<name>`.

## Verification, bundle gating, and inspection

### `glovebox verify`

```text
glovebox verify [manifest] [--profile PROFILE] [--format text|json|markdown]
  [--workspace DIR] [--fixtures DIR] [--artifacts DIR] [--audit-log PATH]
  [--sign-key-env ENV] [--attest-runtime] [--outer-sandbox NAME]
  [--outer-sandbox-version VER] [--image-digest DIGEST]
  [--emit-check] [--emit-patch]
```

Execute the manifest's declared verification gates, write individual receipts and `receipts/bundle.json` under `--artifacts`, and optionally sign receipts/bundle (`--sign-key-env`), attach runtime attestation, commit the `tool-audit.jsonl` chain root, and emit `sandbox-check.json` / `change.patch`. Exits `0` only when all gates pass.

### `glovebox verify-bundle`

```text
glovebox verify-bundle --bundle PATH [--audit-log PATH]
  [--signing-key-env GLOVEBOX_SIGNING_KEY] [--require-audit-chain]
  [--require-runtime-attestation] [--required-image-digest sha256:...]
  [--max-snapshot-age SEC] [--expected-git-sha SHA]
  [--manifest PATH] [--markdown-out PATH] [--json]
```

Fail-closed release-gate verifier for a `ChangeBundle` (backed by `glovebox.receipts.verify_bundle`). Returns `0` only when all signature, receipt-fingerprint, required-gate, audit-chain, runtime-attestation, snapshot-freshness, and Git-binding checks pass; returns `1` otherwise.

| Flag | Description |
| --- | --- |
| `--bundle` | Path to `bundle.json` (required). |
| `--audit-log` | Path to hash-chained `tool-audit.jsonl`. |
| `--signing-key-env` | Environment variable containing the HMAC signing key (default `GLOVEBOX_SIGNING_KEY`). |
| `--require-audit-chain` | Fail if the bundle lacks a valid `audit_chain_root` or `--audit-log` verification fails. |
| `--require-runtime-attestation` | Require `runtime_attestation` metadata in the bundle. |
| `--required-image-digest` | Pin the expected `sha256:...` container image digest in `runtime_attestation`. |
| `--max-snapshot-age` | Maximum allowed snapshot attestation age in seconds. |
| `--expected-git-sha` | Expected Git tree/commit SHA bound to the bundle. |
| `--manifest` | Manifest path used to resolve required verification gates. |
| `--markdown-out` | Write a Markdown verification summary to this path (used by `.github/actions/verify-bundle`). |
| `--json` | Output the `GateVerdict` as JSON. |

### `glovebox inspect`

```text
glovebox inspect [--bundle PATH] [--audit-log PATH]
  [--signing-key-env GLOVEBOX_SIGNING_KEY] [--format text|markdown|json]
```

Summarize a `ChangeBundle`, hash-chained `tool-audit.jsonl`, or both—reporting run ID, signature status, audit-chain validity, per-tool and per-actor call counts, policy denials, worker delegations, cost summary, prod-diff status, changed paths, and warnings. Supports `text` (default), `markdown`, and `json` output via `glovebox.inspector`.

## SPCS renderer

```text
glovebox spcs render [manifest] --profile PROFILE [--image-ref IMAGE] [--out-dir DIR]
```

`--profile` is required. Render a Snowpark Container Services bundle from that Snowflake profile. `--image-ref` overrides the rendered image reference. With `--out-dir`, write one or two YAML service specs and `deploy.sql` to that directory, creating it if needed; otherwise print the bundle to stdout. Rendering is deterministic planning output and does not upload, create, or start Snowflake resources. Returns `1` for an invalid manifest/profile, unsafe identifiers, or filesystem errors.

## Create a starter manifest

```text
glovebox init [--name NAME]
```

Creates `glovebox.yaml` in the current directory. `--name` defaults to `glovebox-sandbox`. The generated file has a local hermetic DuckDB profile, default tool policy, empty seeding strategy, and no verification gates. If `glovebox.yaml` already exists, the command returns `1` without overwriting it.

## Runtime self-test

```text
glovebox selftest [--require-non-root] [--require-ro-fixtures] [--require-clean-home] [--require-no-network] [--require-hardened-proc] [--json]
```

Checks that DuckDB disables external access and automatic extension loading, locks configuration, and rejects an attempt to re-enable external access. It also rejects a fixed set of leaked cloud/scheduler credential environment variables. Optional flags require a non-root UID (`GLOVEBOX_SELFTEST_NON_ROOT=1`), read-only `GLOVEBOX_FIXTURES` (`GLOVEBOX_REQUIRE_RO_FIXTURES=1`), clean home credential files (`GLOVEBOX_SELFTEST_CLEAN_HOME=1`), no network egress (`GLOVEBOX_REQUIRE_NO_NETWORK=1`), or hardened Linux `/proc/self/status` `NoNewPrivs=1` and `CapEff=0` (`GLOVEBOX_REQUIRE_HARDENED_PROC=1`). `--json` prints a JSON result object. Exit status is `0` only when all enabled checks pass; otherwise it is `1`.

## Lifecycle, cleanup, and session utilities

### Local and cloud lifecycle (`up`, `reset`, `down`)

```text
glovebox {up,reset,down} [manifest] [--profile PROFILE] [--state-dir DIR] [--host-executor]
```

`--state-dir` defaults to `.glovebox/state`. `up` provisions state (DuckDB creates an immutable baseline and active copy; cloud adapters require `--host-executor` or `GLOVEBOX_HOST_EXECUTOR=1`), `reset` restores the active local DuckDB copy from baseline, and `down` tears down adapter-owned state. Cloud adapters raise `AdapterNotBoundError` without `--host-executor`. For executable local usage, see [Local DuckDB](../deployments/local-duckdb.md).

### Orphan sweep and retention holds (`sweep`, `hold`)

- `glovebox sweep [manifest] --profile PROFILE [--prefix PREFIX] [--max-age-minutes N] [--execute] [--host-executor]` — prints planned orphan cleanup candidates by default; pass `--execute` (and `--host-executor` for cloud adapters) to delete expired unheld namespaces.
- `glovebox hold [manifest] --profile PROFILE --run-id RUN_ID --retain-hours HOURS [--host-executor]` — applies or displays a review retention hold on a run's namespace family.

### Lockfile drift, sessions, and snapshots

- `glovebox lock-check [manifest] [--repo-dir DIR] [--base-ref REF] [--mode strict|warn]` — check dependency lockfile drift against `--base-ref`.
- `glovebox session {init,handoff,check} [manifest] [--workspace DIR] [--artifacts DIR] ...` — manage sequential workspace patches, `handoff.md`, and `sandbox-check.json`.
- `glovebox snapshot pull [manifest] [--id ID] [--out-dir DIR]` — collect configured read-only upstream snapshots.

## Exit behavior

Successful commands return `0`. Handled manifest, adapter, verification, and filesystem failures return `1`. `argparse` returns `2` for invalid command syntax or missing required arguments.
