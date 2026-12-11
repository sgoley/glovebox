# Agents and prompts

The manifest describes a **Director + Worker** topology for deployments that host agent orchestration. The Python package provides configuration models, prompt resolution, projections, budgets, and boundary primitives; it does not yet ship a complete agent runner or model-provider integration.

## Split planning from scoped execution

The Director decomposes a task, chooses relevant evidence, delegates bounded intents, reviews handbacks, and checks completion evidence. Workers have operation classes and explicit tool and path limits.

| Role | Operations | Typical authority | Writable paths |
| --- | --- | --- | --- |
| Director | `plan`, `read`, `review`, `delegate` (schema also allows `retrieve`, `write`, `verify`) | Coordinate work, inspect allowed facts, review evidence, assign work | Usually `[]` |
| Retriever | `retrieve`, `read` | Inspect snapshots and bounded sample tools | `[]` |
| Writer | `read`, `write` | Change assigned project files and run allowed transforms/tests | Explicit scope such as `/workspace` |
| Verifier | `read`, `verify` | Independently run checks and inspect diffs | `[]` |

The model validates that each role's tools are a subset of `toolPolicy.allowedAgentTools`. A worker without the `write` operation cannot declare writable paths or use the mutating tools `run_transform`, `checkpoint_save`, and `checkpoint_restore`. That prevents privilege escalation through the manifest model; it does not replace filesystem permissions or gateway enforcement at runtime.

## Fallbacks, budgets, and projections

`fallbackModels` declares provider-resolved alternatives for a Director or Worker. Model names and provider options are logical values supplied by the host; Glovebox does not contact model services itself.

`agents.budgets` can cap the whole task and each intent by tokens and turns, while preserving `wrapUpReserveTokens` and `wrapUpReserveTurns` for a final report. `agents.projection` bounds lineage depth, facts, and snapshots in worker context. The actual `BudgetTracker` and `build_worker_projection` helpers expose these contracts for an orchestrator to apply.

## Built-in prompt bases

The packaged prompt URIs are:

- `builtin://director`
- `builtin://worker`
- `builtin://worker-retriever`
- `builtin://worker-writer`
- `builtin://worker-verifier`

If a worker's `base` is omitted, the resolver picks a role default for `retriever`, `writer`, or `verifier`, and otherwise falls back to `builtin://worker`. Built-in prompt templates live in the package's `prompt_templates` resources, sourced from the repository's `prompts/` files.

## Append, replace, paths, and variables

`prompt.mode: append` joins the selected base, optional file `path`, and optional `inline` text. `prompt.mode: replace` omits the built-in/base text and requires either `path` or `inline`. Relative prompt paths resolve from the manifest directory; prompt files can also be addressed by a path discoverable in the repository/package prompt locations.

`variables` overrides or adds named template substitutions. The resolver supplies runtime values including `sandbox_name`, `profile_name`, `as_of`, `timezone`, `allowed_tools`, `writable_paths`, `worker_roster`, `role_name`, and `operations`. Additional variables supplied by an orchestrator take the final precedence. Unknown `{{name}}` placeholders are left in place.

```yaml
agents:
  topology: dual-layer
  director:
    model: frontier-director
    fallbackModels: [balanced-director]
    allowedTools: [inspect_upstream_snapshot, run_tests]
    writablePaths: []
    prompt:
      base: builtin://director
      mode: append
      inline: |
        Require receipt-backed evidence before closing the task.
      variables:
        sandbox_name: orders-pipeline
  workers:
    verifier:
      model: fast-worker
      fallbackModels: [compact-worker]
      operations: [read, verify]
      allowedTools: [run_tests, diff_schema]
      writablePaths: []
      prompt:
        base: builtin://worker-verifier
        mode: append
        path: ./prompts/project-verifier.md
```

Inspect the resolved result after inheritance and interpolation:

```bash
uv run glovebox prompt glovebox.yaml --role director --profile local
uv run glovebox prompt glovebox.yaml --role worker:verifier --profile local
```

The command requires `--role`; accepted forms are `director` and `worker:<name>`. It prints the resolved prompt to standard output and returns a nonzero status for an unknown role or unreadable prompt file.

!!! note "Prompt text is not the security boundary"
    Prompts can communicate policy and explain a role. Tool allowlists, read-only mounts, worker writable scopes, broker identities, and code-owned data framing must enforce the boundary independently.
