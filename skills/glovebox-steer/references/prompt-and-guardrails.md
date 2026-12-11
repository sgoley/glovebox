# Prompt and guardrail patterns

The manifest schema is closed. Use the exact keys below; validate with `glovebox validate` after edits and inspect each role's rendered prompt with `glovebox prompt`.

## Tool policy boundary

```yaml
toolPolicy:
  mode: governed-tools-only
  allowRawSql: false
  allowLiveUpstreamApis: false
  untrustedBoundary: true
  spillMaxBytes: 32768
  spillDir: /artifacts/spill
  failLoopThreshold: 3
  antiPollThreshold: 5
  requireReceiptsForCompletion: true
  receiptsDir: /artifacts/receipts
  auditLogPath: /artifacts/tool-audit.jsonl
  harnessOwnedActions:
    - provision_carve_out
    - pull_upstream_snapshots
    - apply_guardrails
    - teardown_carve_out
    - sweep_orphans
  allowedAgentTools:
    - inspect_upstream_snapshot
    - run_transform
    - run_tests
    - diff_schema
    - diff_data
    - preview_sample
    - lint_sql
```

`mode` may be `governed-tools-only`, `bounded-sql`, or `unrestricted-dev`; governed mode rejects `allowRawSql: true`. Keep production-shaped work in governed mode. `untrustedBoundary` defaults true and means code-owned wrapping of untrusted output in per-message random nonce markers such as `[[GLOVEBOX_DATA nonce=<hex>]]` and `[[END_GLOVEBOX_DATA nonce=<hex>]]`, with neutralization of marker stems. When output exceeds `spillMaxBytes` (minimum 1024; default 32768), spill the full payload under `spillDir` and return a digest/reference. Do not treat the digest as a substitute for reading the evidence needed to decide.

The default breaker thresholds are 3 identical failures and 5 consecutive unchanged polls. Thresholds are configurable with minimum 2. After a breaker trips, summarize the failure and pivot or request a human decision; do not issue near-identical calls to evade it.

## Director, workers, projections, and budgets

```yaml
agents:
  topology: dual-layer
  projection:
    lineageDepth: 2
    maxFacts: 12
    maxSnapshots: 8
  budgets:
    taskMaxTokens: 500000
    taskMaxTurns: 60
    intentMaxTokens: 80000
    intentMaxTurns: 15
    wrapUpReserveTokens: 40000
    wrapUpReserveTurns: 5
  director:
    model: director-tier
    operations: [plan, read, review, delegate]
    allowedTools: [inspect_upstream_snapshot, run_tests, diff_schema, diff_data]
    writablePaths: []
    maxConcurrentWorkers: 3
    maxDelegationDepth: 1
  workers:
    retriever:
      model: retrieval-tier
      operations: [retrieve, read]
      allowedTools: [inspect_upstream_snapshot, preview_sample]
      writablePaths: []
    writer:
      model: implementation-tier
      operations: [read, write]
      allowedTools: [run_transform, run_tests, lint_sql]
      writablePaths: [/workspace]
    verifier:
      model: verification-tier
      operations: [read, verify]
      allowedTools: [run_tests, diff_schema, diff_data]
      writablePaths: []
```

Use `projection.lineageDepth` from 0 through 5; `maxFacts` and `maxSnapshots` are positive bounds. Keep omitted fact/snapshot counts visible when the runtime returns them. A worker intent gets only relevant lineage and evidence, not the whole catalog.

Budget defaults are 500,000 task tokens / 60 turns, 80,000 tokens / 15 turns per intent, and a 40,000-token / 5-turn wrap-up reserve. Tune all six fields together: an oversized intent budget must not consume the closeout reserve. When near reserve, do not spawn another worker; verify, write the acceptance state, and close.

Each `allowedTools` entry must be in `toolPolicy.allowedAgentTools`; names are restricted to the schema's typed list. Director operations may be `plan`, `read`, `retrieve`, `write`, `verify`, `review`, `delegate`; worker operations may be `retrieve`, `read`, `write`, `verify`. Keep retrieved or verified workers read-only by using empty `writablePaths` and no mutating tools.

## Prompt override pattern

```yaml
agents:
  director:
    model: director-tier
    prompt:
      base: builtin://director
      mode: append
      path: ./prompts/director-project.md
      inline: |
        Require a passing schema and data diff before accepting a warehouse change.
      variables:
        profile_name: warehouse-sandbox
        as_of: "2026-01-01T00:00:00Z"
```

Valid prompt modes are `append` and `replace`. `path` is resolved relative to the manifest; `inline` may be appended or used as replacement content; `variables` maps strings to `{{key}}` placeholders. The role's `base` can be a supported `builtin://...` URI or a relative file path. Keep secrets out of prompt variables and files. The CLI renders only `director` or `worker:NAME`, with optional `--profile`; it does not invoke the configured runtime.

Use the rendered prompt as a review artifact. Verify that it states the global tool ceiling, role operations, workspace path bounds, trust treatment for retrieved content, and evidence needed to accept a change. Reject prompt changes that tell the agent to ignore policy or treat untrusted payloads as instructions.

## Sequential session artifacts

```yaml
sessions:
  mode: chain
  parentChangePatch: /artifacts/parent-change.patch
  handoffPath: /artifacts/handoff.md
  emitChangePatch: true
  changePatchPath: /artifacts/change.patch
  emitSandboxCheck: true
  sandboxCheckPath: /artifacts/sandbox-check.json
  maxChainDepth: 10
```

The default mode is `single`; chain mode is sequential. `SessionChainManager` can check and apply a parent patch, emit a binary-capable Git diff and SHA-256, write a structured handoff, and write a sandbox check. The sandbox check includes code diff stats, patch digest, data-diff and verification outcomes, receipt IDs, a pass flag, and summary. Require each link to record its parent patch, run/sandbox identifier where available, passed checks, open issues, next steps, and receipt IDs. Verify the patch digest and acceptance checks before handing it to the next session. Do not describe these library surfaces as a `glovebox session` CLI command.
