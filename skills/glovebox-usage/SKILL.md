---
name: glovebox-usage
description: Use this skill whenever an engineer or coding agent needs to add Glovebox to a data repository, compose `glovebox.yaml` overlays, validate or inspect a manifest, plan or run the local lifecycle, or reason about verification, pins, lock checks, holds, sweeps, sessions, and dbt slim runs. Apply it even when the request says only “sandbox this pipeline” or “make a safe preview environment.”
---

# Use Glovebox in a downstream repository

Help the user instantiate and operate Glovebox while keeping the distinction between the current scaffold and the `v1alpha1` contract clear. Read [manifest-patterns.md](references/manifest-patterns.md) when composing overlays, setting lifecycle fields, or choosing which commands are executable today.

## Start from the downstream repository

1. Read the repository's existing pipeline layout and determine whether it needs local hermetic execution, a cloud-shaped profile, or both.
2. Use the published OCI image closest to its adapter, such as `ghcr.io/<owner>/glovebox:dbt-bigquery`; add only project dependencies and project files in a downstream Dockerfile. Keep credentials out of the image, manifest, and workspace.
3. Create `glovebox.yaml` with `specVersion: v1alpha1`, a stable project name, a local profile, and policy overlays. Use `extends` for shared manifests. Paths are relative to the manifest that declares them; overlays merge left to right, nested objects merge recursively, and lists replace earlier lists.
4. Validate the effective manifest before planning it:

   ```bash
   uv run glovebox validate glovebox.yaml
   uv run glovebox info glovebox.yaml
   uv run glovebox plan glovebox.yaml --profile local
   ```

   The schema rejects unknown properties. Read `info` for resolved inheritance and `plan` for the trusted-harness versus agent boundary; neither command provisions cloud resources.

## Operate the local lifecycle honestly

Use `uv run glovebox up glovebox.yaml --profile local`, `reset`, and `down` for the executable DuckDB local adapter. The lifecycle commands accept `--profile` and `--state-dir`; the state directory defaults to `.glovebox/state`. Run `uv run glovebox selftest --require-non-root --require-ro-fixtures` in a container when those conditions are required, and add `--json` for machine-readable results.

Treat `seed` and `verify` as extension points in this scaffold. The CLI currently reports that their execution is not implemented; a declared `verify` list describes intended gates but does not mean those gates ran. Cloud profile lifecycle operations also need a concrete backend implementation. Do not claim a passing verification result from manifest validation, a dry-run plan, or a stub command.

## Configure intent, time, and evidence

Use one immutable pin `T` across source, production manifest, and warehouse state when comparing a candidate. Populate `pin.gitCommitSha` and/or `pin.gitTreeSha`, manifest identity fields, and `pin.timeTravelAt` as available. A profile's `timeTravelAt` can override the global timestamp. Use a Git tree digest to identify source content when merge commits may differ.

For dbt, set `transform.stateSnapshotId` and keep `defer: true`, `favorState: true`, and the default `selection: state:modified+` when state is valid. The contract maps those settings to dbt `--defer --favor-state` slim behavior. Escalate to a full run when a configured `requiresFullTriggers` condition occurs or baseline coverage is missing. Do not invent a working state path or claim that the present CLI executes this transform: the CLI has no transform subcommand.

## Route lifecycle requests to the right surface

- `lockCheck` configures dependency drift policy; `verify` may declare a `lock-check` gate. There is no `glovebox lock-check` subcommand in the current CLI.
- `profiles.<name>.orphanSweep` describes the trusted harness cleanup policy. `sweep_orphans` is a harness-owned action; there is no `glovebox sweep` subcommand.
- `profiles.<name>.retainHours` requests review retention. It is not a CLI `hold` command; check whether the selected backend/runtime implements the hold operation.
- `sessions.mode: chain` and the session artifact paths describe sequential handoff. There is no `glovebox session` subcommand; use only a runtime that implements `SessionChainManager`.

When the request concerns SPCS rendering, Director/Worker policy, or objective acceptance checks, hand off to `glovebox-deploy`, `glovebox-steer`, or `glovebox-eval` respectively. Report the exact manifest file, profile, commands actually executed, and any unimplemented step.
