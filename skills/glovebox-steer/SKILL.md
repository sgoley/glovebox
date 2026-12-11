---
name: glovebox-steer
description: Use this skill whenever a user asks to configure or steer Glovebox Director/Worker agents, adjust their prompts, permissions, projections, budgets, trust boundaries, failure breakers, or sequential session handoffs. Trigger even when they ask only to “make the agent safer,” “reduce context,” or “continue the task in another session.”
---

# Steer Director and Worker agents safely

Keep the Director + Worker split operational: the Director plans, delegates, and reviews; Workers receive one intent, a narrow tool set, bounded evidence, and only the write paths needed for that operation. Read [prompt-and-guardrails.md](references/prompt-and-guardrails.md) before changing prompts, tool policy, or chain artifacts.

## Set permissions from the outer boundary inward

1. Keep `toolPolicy.mode: governed-tools-only`, `allowRawSql: false`, and `allowLiveUpstreamApis: false`. Allow only named typed tools that the run needs.
2. Treat `harnessOwnedActions` as control-plane-only. Neither Director nor Worker can receive those actions; each role's `allowedTools` must be a subset of global `toolPolicy.allowedAgentTools`.
3. Keep `untrustedBoundary: true`. Let code wrap untrusted tool results, snapshots, and worker handbacks in nonce-delimited data envelopes. Prompts must never mint or reinterpret those trust markers.
4. Bound output with `spillMaxBytes` and put full spill artifacts under `/artifacts/spill`; do not silently truncate evidence.
5. Set `failLoopThreshold` for identical failed calls and `antiPollThreshold` for unchanged polling. On a breaker, change strategy or stop and report the evidence gap; do not loop around the breaker.

## Bound the Director, projection, and workers

Use `agents.topology: dual-layer`. Give the Director planning/review/delegation operations and few concurrent workers. Give retrievers and verifiers `writablePaths: []`; give writers only explicit workspace subpaths. Keep every role's tools inside the global allowlist and disallow harness actions.

Set `agents.projection` to the smallest useful `lineageDepth`, `maxFacts`, and `maxSnapshots`; preserve omitted counts as a coverage/evidence limitation. Set two-tier `agents.budgets`: task limits, per-intent limits, and a wrap-up token/turn reserve. When the reserve is reached, stop new delegation, verify what exists, and produce a bounded handoff.

## Customize prompts without losing the contract

Use the built-in role prompt as `base` (`builtin://director`, `builtin://worker-retriever`, `builtin://worker-writer`, `builtin://worker-verifier`, or `builtin://worker`). Prefer `mode: append` with concise project-specific constraints. Use `replace` only when the custom prompt explicitly preserves the role, evidence requirements, trust boundary, tool allowlist, and writable-path restrictions. `path` is relative to the manifest; `inline` is prompt text; `variables` supplies string values for `{{key}}` placeholders.

Render the final inherited prompt before execution with `uv run glovebox prompt glovebox.yaml --role director --profile PROFILE` or `--role worker:NAME`. Inspect the rendered text for leaked secrets, missing policy, and variable interpolation. Rendering does not launch an agent; runtime integration is still a separate capability.

## Chain sequential work with evidence

Set `sessions.mode: chain` only when the host runtime supports sequential chaining. Apply `parentChangePatch` only after checking it applies cleanly. Emit `change.patch`, `handoff.md`, and `sandbox-check.json` with receipts, verification outcomes, remaining gaps, and next steps. Bound chain length with `maxChainDepth`; reject a handoff whose `sandbox-check.json` says failed or whose patch digest does not match. The current CLI has no `session` subcommand.
