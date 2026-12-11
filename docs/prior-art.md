# Prior art and attribution

Glovebox is an open, abstract specification that maps ideas from earlier systems into a data-engineering sandbox contract. This page records the architectural inspirations and where each idea appears in Glovebox; it does not imply endorsement or code reuse.

| Project | Ideas that informed Glovebox | Glovebox mapping |
| --- | --- | --- |
| [Snowflake Labs `data-eng-bench`](https://github.com/Snowflake-Labs/data-eng-bench/) | Local DuckDB and ephemeral Snowflake clone parity; age-based clone cleanup; verification owned outside the agent-writable area | `profiles`, `orphanSweep`, adapter lifecycle contract, protected baselines, and the conformance stack |
| [TextQL Sandcastles](https://www.textql.com/products/sandcastles) | Credential isolation through an egress proxy; Arrow as a columnar interchange; connector-level RBAC and lifecycle semantics | `auth: host-broker` / `proxy-injected`, `network`, typed `toolPolicy`, and the Arrow/Parquet extraction direction |
| [`BaaRai/ARTEX`](https://github.com/BaaRai/ARTEX) | Nonce-framed untrusted data, asset and intent graphs, receipt-anchored coverage, scoped worker context, budgets, breakers, output spills, and fail-closed startup checks | `DataEnvelope`, `AssetGraph`, `IntentGraph`, `CoverageLedger`, `WorkerIntentProjection`, `ExecutionReceipt`, `BudgetTracker`, `FailLoopGuard`, `AntiPollGuard`, `OutputSpiller`, and `glovebox selftest` |

The implementation status varies by feature. Glovebox currently includes the reusable contracts and selected local primitives described in the [Python API reference](reference/python-api.md); it is not a packaged copy of these systems or a complete cloud control plane.
