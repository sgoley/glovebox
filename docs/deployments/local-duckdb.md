# Local DuckDB

Local DuckDB is the runnable reference for Glovebox's hermetic state lifecycle. It is designed for deterministic development and CI where a sanitized fixture set fits in a local database file.

## Carve-out model

Treat every run as a copy of a protected baseline. The adapter stores its files beneath `.glovebox/state/duckdb/` by default:

```text
.glovebox/state/duckdb/
├── baseline.duckdb       # created once and made read-only
├── main.duckdb           # active writable copy
└── checkpoints/
    └── <name>.duckdb     # named copy-on-checkpoint
```

`up` creates the directory, creates an empty baseline if one is absent, marks that baseline read-only, and copies it to `main.duckdb`. An upstream harness can seed before making its own immutable snapshot; the current CLI's `seed` command is a placeholder and does not load fixtures. `reset` replaces the working database from the baseline. `checkpoint(name)` flushes DuckDB and copies the active database; `restore(name)` copies that checkpoint back. `down` removes the adapter-owned DuckDB directory.

The four lockdown settings are applied when the adapter opens DuckDB:

| Setting | Value | Boundary |
| --- | --- | --- |
| `enable_external_access` | `false` | Disables access to external files and services through DuckDB |
| `autoload_known_extensions` | `false` | Prevents automatic loading of known extensions |
| `autoinstall_known_extensions` | `false` | Prevents automatic extension installation |
| `lock_configuration` | `true` | Prevents later SQL from changing the locked settings |

The startup self-test checks all four values and tries to re-enable external access to confirm the lock. Resource limits are separate: `memoryMb` and `threads` configure local DuckDB, while the sandbox/container runtime should enforce the process and filesystem boundary too. The package currently declares `duckdb>=1.2`; “DuckDB 2.0 carve-out” describes the target lifecycle pattern and does not mean this repository pins DuckDB 2.0.

## Logical time and multi-tick replay

Set `time.asOf` to the initial ISO-8601 timestamp, select an IANA `time.timezone`, and list tick records in execution order. Each tick has an `id`, timestamp `at`, and optional incremental `fixtures` and description. The runtime contract exposes the clock through `GLOVEBOX_AS_OF` and `GLOVEBOX_TIMEZONE`; a clock controller can freeze the initial value and advance to each tick.

For a replay, seed the immutable input and create a clean checkpoint, then advance one tick at a time and capture results:

```text
restore baseline
run T0 at asOf
checkpoint after-t0
apply T1 fixtures and run incrementals
checkpoint after-t1
rerun T1 at the same timestamp; compare state for idempotency
apply T2 backfill fixtures; compare the exact expected state
```

`glovebox` does not yet execute a manifest's tick list by itself. The conformance suite exercises this sequence against the canonical Jaffle workload.

## Run it

```bash
uv run glovebox up examples/minimal-duckdb/glovebox.yaml --profile local
uv run glovebox reset examples/minimal-duckdb/glovebox.yaml --profile local
uv run glovebox down examples/minimal-duckdb/glovebox.yaml --profile local
```

Pass `--state-dir PATH` to change the root directory. The default is `.glovebox/state`. `glovebox plan` prints intended lifecycle steps without mutating state. `glovebox seed` and `glovebox verify` currently print a not-implemented message and return zero; do not count those commands as completed work or passing checks.

For an exact acceptance run, see the [conformance suite](../conformance.md). For cloud namespaces that cannot be reclaimed through `down`, use both TTL metadata and a scheduled orphan sweep.
