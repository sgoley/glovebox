# CLI reference

The `glovebox` command is installed by the package entry point `glovebox.cli:main`. Commands that accept `[manifest]` default to `glovebox.yaml` in the current directory. The profile selector defaults to the manifest's `defaultProfile`, or otherwise the first profile in file order.

```text
glovebox {validate,info,plan,prompt,spcs,init,selftest,up,seed,reset,verify,down} ...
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
glovebox selftest [--require-non-root] [--require-ro-fixtures] [--json]
```

Checks that DuckDB disables external access and automatic extension loading, locks configuration, and rejects an attempt to re-enable external access. It also rejects a fixed set of leaked cloud/scheduler credential environment variables. Optional flags require a non-root UID or a read-only `GLOVEBOX_FIXTURES` directory (default `/fixtures`). Equivalent environment switches are `GLOVEBOX_SELFTEST_NON_ROOT=1` and `GLOVEBOX_REQUIRE_RO_FIXTURES=1`. `--json` prints a JSON result object. Exit status is `0` only when all enabled checks pass; otherwise it is `1`.

## Local lifecycle commands

These commands share the following form:

```text
glovebox {up,seed,reset,verify,down} [manifest] [--profile PROFILE] [--state-dir DIR]
```

`--state-dir` defaults to `.glovebox/state` and selects the local state root.

| Command | Implemented behavior |
| --- | --- |
| `up` | Select the profile's adapter and provision its state. Local DuckDB creates a protected baseline and active copy. |
| `reset` | Restore the active local DuckDB file from its immutable baseline. |
| `down` | Remove the adapter-owned local state. |
| `seed` | Prints `seed execution is not yet implemented` and exits `0`; it does not load fixtures. |
| `verify` | Prints `verification execution is not yet implemented` and exits `0`; it does not run gates or emit receipts. |

The cloud adapters are dry-run planners: live `up`, `reset`, `down`, and engine operations raise `AdapterNotBoundError` until a trusted host executor binds a client. For executable local usage, see [Local DuckDB](../deployments/local-duckdb.md).

## Exit behavior

Successful commands return `0`. Handled manifest, adapter, and filesystem failures generally return `1`. `argparse` returns `2` for invalid command syntax or missing required arguments. `seed` and `verify` are the exception: their current placeholder output still exits successfully, so their exit code is not evidence of completed work.
