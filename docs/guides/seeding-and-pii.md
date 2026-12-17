# Fixture seeding and PII masking

`glovebox seed` and `glovebox.seeder` materialize deterministic, PII-safe, read-only Parquet fixture snapshots before agent or pipeline code runs.

## Seeding with `glovebox seed`

Seed from either a local DuckDB database (`--source-duckdb`) or a directory of `.parquet`/`.csv` files (`--source-dir`):

```bash
export GLOVEBOX_SEED_SALT="run-specific-or-ci-salt"
glovebox seed \
  --source-dir ./raw-exports \
  --out-dir ./fixtures/seeded \
  --tables customers,orders,order_items \
  --pii-rules ./pii-rules.json \
  --foreign-keys ./foreign-keys.json \
  --sample-rows 1000 \
  --max-staleness-seconds 3600 \
  --json
```

When `--source-duckdb` is used, `FixtureSeeder` opens the source DuckDB database in `read_only=True` mode. For `--source-dir`, it looks up `<table_name>.parquet` first and falls back to `<table_name>.csv`.

## Deterministic PII sanitization

`DeterministicSanitizer` implements `glovebox.protocols.seeder.Sanitizer` using keyed HMAC-SHA256 (`hashlib.sha256`). Using the same salt across tables preserves referential join keys while preventing reverse lookups against raw production values.

- **Salt configuration:** pass `--salt-env GLOVEBOX_SEED_SALT` (default) or construct `DeterministicSanitizer(salt=..., salt_env=...)`. When neither an explicit salt nor a populated environment variable is supplied, `DeterministicSanitizer` generates an ephemeral per-run 32-byte cryptographic salt (`secrets.token_hex(32)`).
- **Supported `PiiTransform` actions:**

| Transform | Behavior | Parameters (`params`) |
| --- | --- | --- |
| `pass` | Keep original value unchanged. | None |
| `redact` | Replace non-null values with a constant marker. | `replacement` (default `"[REDACTED]"`) |
| `salted_hash` | Deterministic HMAC-SHA256 hex digest truncated to `length`. | `length` (`1`–`64`, default `16`), `domain` |
| `format_preserving_fake` | Deterministic synthetic value matching expected format. | `kind`: `email`, `phone`, `name`, `ssn`, `uuid`, `text` (default); optional `domain` |
| `date_shift` | Shift `date`, `datetime`, or ISO-8601 strings deterministically by `[-max_days, +max_days]`. | `max_days` (default `30`), optional `entity_key`, `domain` |
| `drop` | Remove the column completely from the materialized Parquet schema. | None |

Example `--pii-rules` JSON:

```json
[
  {"table": "customers", "column": "customer_id", "transform": "salted_hash", "params": {"length": 16, "domain": "customer_id"}},
  {"table": "customers", "column": "email", "transform": "format_preserving_fake", "params": {"kind": "email"}},
  {"table": "customers", "column": "full_name", "transform": "format_preserving_fake", "params": {"kind": "name"}},
  {"table": "customers", "column": "signup_date", "transform": "date_shift", "params": {"max_days": 14}},
  {"table": "customers", "column": "ssn", "transform": "drop"},
  {"table": "orders", "column": "customer_id", "transform": "salted_hash", "params": {"length": 16, "domain": "customer_id"}},
  {"table": "orders", "column": "internal_notes", "transform": "redact", "params": {"replacement": "[REDACTED]"}}
]
```

Because `customers.customer_id` and `orders.customer_id` use the same `salted_hash` transform, salt, and `domain`, joins between `orders` and `customers` remain intact in the sanitized snapshot.

## Foreign-key-preserving slicing

`FixtureSeeder` accepts `ForeignKeyRelation` definitions (`--foreign-keys`) to sample connected slices without creating orphan child rows:

```json
[
  {
    "child_table": "orders",
    "child_column": "customer_id",
    "parent_table": "customers",
    "parent_column": "customer_id"
  },
  {
    "child_table": "order_items",
    "child_column": "order_id",
    "parent_table": "orders",
    "parent_column": "order_id"
  }
]
```

How `FixtureSeeder` executes slicing:

1. **Topological sort:** tables are ordered parent-first from `foreign_keys` (cyclic foreign-key graphs raise a `ValueError`).
2. **Parent sampling:** parent tables are sampled up to `sample_rows`, and surviving original (pre-sanitization) key values are recorded.
3. **Child filtering:** child tables are filtered to rows whose foreign-key values appear in the sampled parent key sets (null foreign keys are preserved), then capped at `sample_rows`.
4. **Column dropping & PII transforms:** `drop` columns are omitted from output; all remaining columns pass through `DeterministicSanitizer` before any Parquet write occurs. If every column in a table is dropped, `FixtureSeeder` emits a boolean `_empty` column so DuckDB can materialize a valid Parquet file.

In Python, `FixtureSeeder` also accepts a custom `table_fetcher(table, limit)` callback to stream rows from a warehouse cursor or custom extractor without writing raw unmasked data to disk.

## Read-only `0o444` Parquet outputs and freshness attestations

Each table is written atomically via a temporary file, checksummed (`sha256` and `size_bytes`), `chmod`ed to read-only `0o444`, and renamed to `<out_dir>/<table>.parquet`.

By default (`emit_attestation=True`, disabled with `--no-attestation`), `FixtureSeeder` calls `build_snapshot_attestation()` and `write_snapshot_attestation()` to emit `<out_dir>/snapshot-attestation.json` containing:

- `snapshot_id` and `source`
- `collected_at` UTC timestamp and optional `max_staleness_seconds` (`--max-staleness-seconds`)
- per-file SHA-256 digests and sizes for every seeded `.parquet` file

Downstream verification (`glovebox verify --fixtures <out_dir>` and `glovebox verify-bundle --max-snapshot-age <sec>`) checks both file digests and snapshot freshness before a bundle can pass release gating.
