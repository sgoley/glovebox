# Prior art and inspiration

Glovebox combines established patterns from data-engineering sandboxes, governed execution, and agent safety research. These projects and products are independent prior art; Glovebox's manifest, adapters, and conformance workload define its own behavior.

| Project | Related ideas | How Glovebox applies the pattern |
| --- | --- | --- |
| [Snowflake Labs `data-eng-bench`](https://github.com/Snowflake-Labs/data-eng-bench) | Data-engineering benchmark environments, reproducible workload setup, warehouse state management, and cleanup | Informs the repeatable benchmark/lifecycle framing and substrate-specific state cleanup. |
| [TextQL Sandcastles](https://www.textql.com/products/sandcastles) | Isolated warehouse sandboxes, controlled data access, Arrow interchange, least-privilege connectors, and lifecycle management | Motivates explicit carve-outs, read-only upstream boundaries, bounded data exchange, and host-owned provisioning/cleanup. |
| [`BaaRai/ARTEX`](https://github.com/BaaRai/ARTEX) | Agent security, indirect prompt-injection defenses, evidence graphs, scoped context, and startup/runtime checks | Inspires code-owned nonce envelopes, dual asset/intent graphs, bounded worker projections, receipts, circuit breakers, and fail-closed self-tests. |

These references are design inputs, not dependencies. The implementation status and authoritative contracts live in the [architecture](architecture.md), [manifest reference](reference/manifest.md), and [conformance suite](conformance.md).
