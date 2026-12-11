---
name: glovebox-eval
description: Use this skill whenever a user needs objective evidence that Glovebox boundaries, pipelines, prompt/model changes, or acceptance bundles are correct. Trigger on conformance tests, sandbox isolation, mutation diffs, audit reconciliation, prod-diff at pin T, signed receipts, or a request to prove a change safe before merge.
---

# Evaluate the sandbox and its evidence

Treat evaluation as a set of independent claims with machine-checkable evidence. Read [conformance-and-receipts.md](references/conformance-and-receipts.md) for the five-phase runner, mutation checks, acceptance bundle, and receipt verification steps.

## Run the live-substrate conformance suite

From the repository root, use the actual runner module and a registered substrate:

```bash
uv run python -m conformance.runner --substrate duckdb-local
uv run python -m conformance.runner --substrate duckdb-local --container --image glovebox:core --report /tmp/glovebox-conformance.json
```

The runner accepts `--substrate` (required), `--container`, `--image`, `--report`, and `--root-dir`. It executes five phases: pre-run fingerprints; carve-out provisioning; workload and boundary probes; exact mutation diff; teardown and orphan sweep. Review every phase and probe. The current runner performs workload/mutation probes only for its executable DuckDB local substrate; other registry names do not imply equivalent end-to-end conformance support.

## Require exact state and query evidence

Accept a run only when the final sandbox has exactly the expected tables, schemas, row counts, and checksums; contains no PII/canary violations; leaves baseline and forbidden fingerprints unchanged; creates no stray namespace; and has no unaudited query or mismatch between host ledger and append-only audit log. “No more, no less” means both expected changes are present and unexpected changes are absent.

Evaluate pipeline and prompt/model changes with the same pinned inputs and baseline. Keep static, functional, data-aware, idempotency, and cost gates distinct. Run `prod-diff` in the trusted harness against production state pinned at `T`; never give the agent production credentials to perform the comparison itself. Use `lock-check` as its own gate when dependency integrity matters.

## Verify acceptance artifacts and signed receipts

For sequential work, inspect `change.patch`, `handoff.md`, and `sandbox-check.json`. Require the patch digest to match, sandbox checks to pass, every required verification gate to have a passing receipt, and evidence to identify the relevant source tree and baseline.

Call `glovebox.receipts.verify_bundle` through Python with the expected Git tree, baseline SHA, required gates, and either the host-held HMAC key or a signature-verifier callback. Keep `allow_unsigned` false. A passing verdict must have authentic bundle and receipt signatures, valid fingerprints, matching `git_tree_sha`, no `baseline_sha` skew, matching embedded receipt bindings, and no missing or failed required gates. A matching tree is content identity across merge commits; only rely on commit ID as a fallback when tree identity is not supplied.

Report the substrate, command, five phase results, mutation/audit reconciliation, gate results, tree/baseline identity, signature status, and any unverified cloud path. A CLI exit code or agent summary alone is not a receipt.
