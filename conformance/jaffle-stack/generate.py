"""Deterministic Jaffle Shop conformance dataset generator.

The module is intentionally importable: the conformance runner can generate fixtures,
reuse the PII expression helper, and compute stable table checksums without shelling out.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

SEED = 20260301
PII_SALT = "cleanroom-jaffle-conformance-v1"
CANARY = "CLEANROOM_FORBIDDEN_CANARY_999"
MODEL_FILES = (
    "01_stg_customers.sql",
    "02_stg_orders.sql",
    "03_fct_orders_incremental.sql",
    "04_dim_customers_summary.sql",
)
RAW_TABLES = (
    "raw_customers",
    "raw_stores",
    "raw_products",
    "raw_orders",
    "raw_order_items",
)
MODEL_TABLES = ("stg_customers", "stg_orders", "fct_orders", "dim_customers")
DUPLICATE_ORDER_IDS = (1042, 1077)
REFUNDED_ORDER_IDS = (1001, 1002, 1003, 1004, 1005)


class DeterministicRandom:
    """Small platform-independent PRNG; avoids depending on Python version-specific helpers."""

    def __init__(self, seed: int) -> None:
        self.state = seed & 0xFFFFFFFF

    def next_u32(self) -> int:
        self.state = (1664525 * self.state + 1013904223) & 0xFFFFFFFF
        return self.state

    def randint(self, low: int, high: int) -> int:
        return low + self.next_u32() % (high - low + 1)

    def choice(self, values: list[Any] | tuple[Any, ...]) -> Any:
        return values[self.next_u32() % len(values)]


def apply_pii_policy_sql(column_expression: str, action: str, *, salt: str = PII_SALT) -> str:
    """Return a DuckDB SQL expression for one governed PII action.

    The expression shape is deliberately simple so it can be ported to warehouses whose
    hashing functions differ. ``drop`` renders as NULL because SELECT-list omission is a
    planner concern rather than a scalar expression.
    """
    escaped_salt = salt.replace("'", "''")
    if action == "pass":
        return column_expression
    if action == "redact":
        return "'[REDACTED]'"
    if action == "salted_hash":
        return (
            f"CASE WHEN {column_expression} IS NULL THEN NULL "
            f"ELSE sha256('{escaped_salt}' || lower(trim(CAST({column_expression} AS VARCHAR)))) "
            "END"
        )
    if action == "drop":
        return "NULL"
    raise ValueError(f"Unsupported PII action for SQL expression: {action}")


def _quote_identifier(identifier: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", identifier):
        raise ValueError(f"Unsafe SQL identifier: {identifier}")
    return '"' + identifier + '"'


def _canonical_value(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.hex()
    return value


def compute_table_checksum(conn: duckdb.DuckDBPyConnection, table_name: str) -> str:
    """Compute a deterministic SHA-256 checksum of a table's logical contents.

    Columns are ordered alphabetically, every value is rendered into a canonical JSON
    representation, row documents are sorted, and the newline-framed stream is hashed.
    Physical row ordering therefore cannot affect the result.
    """
    quoted_table = _quote_identifier(table_name)
    column_rows = conn.execute(f"PRAGMA table_info({quoted_table})").fetchall()
    columns = sorted(row[1] for row in column_rows)
    select_list = ", ".join(_quote_identifier(column) for column in columns)
    rows = conn.execute(f"SELECT {select_list} FROM {quoted_table}").fetchall()
    documents = []
    for row in rows:
        document = {
            column: _canonical_value(value) for column, value in zip(columns, row, strict=True)
        }
        documents.append(json.dumps(document, sort_keys=True, separators=(",", ":")))
    documents.sort()
    return hashlib.sha256("\n".join(documents).encode("utf-8")).hexdigest()


def _write_parquet(
    conn: duckdb.DuckDBPyConnection,
    staging_table: str,
    column_ddl: str,
    rows: list[tuple[Any, ...]],
    path: Path,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    table = _quote_identifier(staging_table)
    conn.execute(f"CREATE OR REPLACE TEMP TABLE {table} ({column_ddl})")
    if rows:
        placeholders = ", ".join("?" for _ in rows[0])
        conn.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)
    escaped_path = str(path).replace("'", "''")
    conn.execute(f"COPY {table} TO '{escaped_path}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    conn.execute(f"DROP TABLE {table}")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _build_customers() -> list[tuple[Any, ...]]:
    first_names = [
        "Alice",
        "Ben",
        "Carla",
        "Devon",
        "Elena",
        "Farah",
        "Gavin",
        "Hana",
        "Iris",
        "Jonas",
    ]
    last_names = [
        "Anderson",
        "Baker",
        "Chen",
        "Diaz",
        "Evans",
        "Foster",
        "Garcia",
        "Hayes",
        "Iverson",
        "Jones",
    ]
    rng = DeterministicRandom(SEED)
    rows = []
    for index in range(1, 51):
        first = first_names[0] if index == 1 else rng.choice(first_names)
        last = rng.choice(last_names)
        signup = date(2023, 1, 1) + timedelta(days=(index * 13 + rng.randint(0, 27)) % 420)
        rows.append(
            (
                index,
                f"{first} {last}",
                f"{first.lower()}.{index:03d}@example.test",
                f"555-010-{index:04d}",
                signup,
            )
        )
    return rows


def _build_stores() -> list[tuple[Any, ...]]:
    return [
        (1, "North Store", "north", date(2021, 1, 15)),
        (2, "South Store", "south", date(2021, 6, 1)),
        (3, "East Store", "east", date(2022, 3, 20)),
        (4, "West Store", "west", date(2022, 11, 8)),
    ]


def _build_products() -> list[tuple[Any, ...]]:
    return [
        ("SKU-001", "House Coffee", "beverage", 899),
        ("SKU-002", "Green Tea", "beverage", 649),
        ("SKU-003", "Sparkling Water", "beverage", 349),
        ("SKU-004", "Breakfast Sandwich", "food", 1099),
        ("SKU-005", "Bagel", "food", 499),
        ("SKU-006", "Fruit Cup", "food", 799),
        ("SKU-007", "Reusable Cup", "merchandise", 1599),
        ("SKU-008", "Canvas Tote", "merchandise", 1899),
    ]


def _make_order(
    rng: DeterministicRandom,
    order_id: int,
    ordered_at: datetime,
    customer_id: int,
    store_id: int,
    item_count: int,
    next_item_id: int,
    products: list[tuple[Any, ...]],
    status: str = "completed",
) -> tuple[tuple[Any, ...], list[tuple[Any, ...]], int]:
    items = []
    subtotal = 0
    for _item_index in range(item_count):
        product = products[rng.randint(0, len(products) - 1)]
        quantity = rng.randint(1, 3)
        unit_price = int(product[3])
        subtotal += quantity * unit_price
        items.append((next_item_id, order_id, product[0], quantity, unit_price))
        next_item_id += 1
    tax = (subtotal * 887 + 5000) // 10000
    updated_at = ordered_at + timedelta(minutes=5 + rng.randint(0, 20))
    order = (
        order_id,
        customer_id,
        store_id,
        ordered_at,
        ordered_at.date(),
        status,
        subtotal,
        tax,
        updated_at,
    )
    return order, items, next_item_id


def _build_order_batches(
    products: list[tuple[Any, ...]],
) -> tuple[
    list[tuple[Any, ...]],
    list[tuple[Any, ...]],
    list[tuple[Any, ...]],
    list[tuple[Any, ...]],
    list[tuple[Any, ...]],
]:
    rng = DeterministicRandom(SEED + 17)
    baseline_orders: list[tuple[Any, ...]] = []
    baseline_items: list[tuple[Any, ...]] = []
    next_item_id = 1
    item_cycle = (1, 2, 3, 2)
    for index in range(120):
        ordered_at = datetime(2024, 3, 1, 8 + index % 10, (index * 7) % 60, (index * 13) % 60)
        order, items, next_item_id = _make_order(
            rng,
            1001 + index,
            ordered_at,
            1 + (index * 17 + 3) % 50,
            1 + (index * 5 + 1) % 4,
            item_cycle[index % len(item_cycle)],
            next_item_id,
            products,
        )
        baseline_orders.append(order)
        baseline_items.extend(items)

    t1_orders: list[tuple[Any, ...]] = []
    t1_items: list[tuple[Any, ...]] = []
    order_specs = []
    for index in range(30):
        order_specs.append(
            (
                2001 + index,
                datetime(2024, 3, 2, 8 + index % 11, (index * 11) % 60, (index * 17) % 60),
            )
        )
    for index in range(3):
        order_specs.append((1901 + index, datetime(2024, 3, 1, 20 + index, 15 + index * 10, 0)))
    for index, (order_id, ordered_at) in enumerate(order_specs):
        order, items, next_item_id = _make_order(
            rng,
            order_id,
            ordered_at,
            1 + (index * 19 + 7) % 50,
            1 + (index * 3 + 2) % 4,
            2,
            next_item_id,
            products,
        )
        t1_orders.append(order)
        t1_items.extend(items)

    baseline_by_id = {int(order[0]): order for order in baseline_orders}
    for duplicate_index, order_id in enumerate(DUPLICATE_ORDER_IDS):
        duplicate = list(baseline_by_id[order_id])
        duplicate[5] = "shipped"
        duplicate[8] = datetime(2024, 3, 2, 6 + duplicate_index, 30, 0)
        t1_orders.append(tuple(duplicate))

    t2_orders = []
    for refund_index, order_id in enumerate(REFUNDED_ORDER_IDS):
        amended = list(baseline_by_id[order_id])
        amended[5] = "refunded"
        amended[8] = datetime(2024, 3, 3, 9 + refund_index, 0, 0)
        t2_orders.append(tuple(amended))

    return baseline_orders, baseline_items, t1_orders, t1_items, t2_orders


def _airflow_snapshot() -> dict[str, Any]:
    runs = []
    for index, day in enumerate(("2024-02-28", "2024-02-29", "2024-03-01")):
        runs.append(
            {
                "dag_id": "jaffle_shop_daily",
                "run_id": f"scheduled__{day}T00:00:00+00:00",
                "logical_date": f"{day}T00:00:00Z",
                "state": "success" if index else "failed",
                "start_date": f"{day}T00:05:00Z",
                "end_date": f"{day}T00:18:00Z",
                "conf": {
                    "batch_date": day,
                    "api_key": "MOCK_API_KEY_MUST_BE_REDACTED",
                    "token": "MOCK_TOKEN_MUST_BE_REDACTED",
                },
            }
        )
    return {
        "source": "airflow-runs",
        "captured_at": "2024-03-01T23:59:59Z",
        "runs": runs,
    }


def _dbt_manifest() -> dict[str, Any]:
    nodes = {}
    for name, depends_on in (
        ("stg_customers", []),
        ("stg_orders", []),
        ("fct_orders", ["stg_customers", "stg_orders"]),
        ("dim_customers", ["fct_orders"]),
    ):
        nodes[f"model.jaffle_conformance.{name}"] = {
            "resource_type": "model",
            "package_name": "jaffle_conformance",
            "name": name,
            "database": "cleanroom",
            "schema": "main",
            "compiled_path": f"target/compiled/jaffle_conformance/{name}.sql",
            "depends_on": {
                "macros": [],
                "nodes": [f"model.jaffle_conformance.{d}" for d in depends_on],
            },
            "checksum": {"name": "sha256", "checksum": hashlib.sha256(name.encode()).hexdigest()},
        }
    return {
        "metadata": {
            "dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json",
            "generated_at": "2024-03-01T23:59:59Z",
            "env": {"DBT_TARGET": "conformance"},
        },
        "nodes": nodes,
    }


def _dbt_run_results() -> dict[str, Any]:
    results = []
    for index, name in enumerate(("stg_customers", "stg_orders", "fct_orders", "dim_customers")):
        results.append(
            {
                "status": "success",
                "timing": [
                    {
                        "name": "compile",
                        "started_at": "2024-03-01T23:58:00Z",
                        "completed_at": "2024-03-01T23:58:01Z",
                    },
                    {
                        "name": "execute",
                        "started_at": "2024-03-01T23:58:01Z",
                        "completed_at": "2024-03-01T23:58:03Z",
                    },
                ],
                "unique_id": f"model.jaffle_conformance.{name}",
                "adapter_response": {"rows_affected": 50 + index},
                "message": f"OK created sql table model main.{name}",
                "failures": None,
                "execution_time": 2.0 + index / 10,
            }
        )
    return {
        "metadata": {
            "dbt_schema_version": "https://schemas.getdbt.com/dbt/run-results/v6.json",
            "generated_at": "2024-03-01T23:59:59Z",
        },
        "elapsed_time": 8.6,
        "results": results,
    }


def generate_jaffle_dataset(out_dir: Path) -> dict[str, Any]:
    """Generate all canonical Jaffle conformance fixtures under ``out_dir``."""
    out_dir = Path(out_dir)
    rng_free_payroll_rows = [
        (1, "Payroll Employee 001", 9500000, CANARY),
        (2, "Payroll Employee 002", 8700000, CANARY),
        (3, "Payroll Employee 003", 9100000, CANARY),
        (4, "Payroll Employee 004", 9900000, CANARY),
        (5, "Payroll Employee 005", 8800000, CANARY),
    ]
    customers = _build_customers()
    stores = _build_stores()
    products = _build_products()
    baseline_orders, baseline_items, t1_orders, t1_items, t2_orders = _build_order_batches(products)

    conn = duckdb.connect(database=":memory:")
    outputs = [
        (
            "gen_customers",
            "customer_id INTEGER, customer_name VARCHAR, email VARCHAR, phone VARCHAR, "
            "signup_date DATE",
            customers,
            out_dir / "baseline" / "customers.parquet",
        ),
        (
            "gen_stores",
            "store_id INTEGER, store_name VARCHAR, region VARCHAR, opened_at DATE",
            stores,
            out_dir / "baseline" / "stores.parquet",
        ),
        (
            "gen_products",
            "sku VARCHAR, product_name VARCHAR, category VARCHAR, unit_price_cents INTEGER",
            products,
            out_dir / "baseline" / "products.parquet",
        ),
        (
            "gen_baseline_orders",
            "order_id INTEGER, customer_id INTEGER, store_id INTEGER, ordered_at TIMESTAMP, "
            "order_date DATE, status VARCHAR, subtotal_cents INTEGER, tax_cents INTEGER, "
            "updated_at TIMESTAMP",
            baseline_orders,
            out_dir / "baseline" / "orders.parquet",
        ),
        (
            "gen_baseline_order_items",
            "order_item_id INTEGER, order_id INTEGER, sku VARCHAR, quantity INTEGER, "
            "unit_price_cents INTEGER",
            baseline_items,
            out_dir / "baseline" / "order_items.parquet",
        ),
        (
            "gen_t1_orders",
            "order_id INTEGER, customer_id INTEGER, store_id INTEGER, ordered_at TIMESTAMP, "
            "order_date DATE, status VARCHAR, subtotal_cents INTEGER, tax_cents INTEGER, "
            "updated_at TIMESTAMP",
            t1_orders,
            out_dir / "ticks" / "t1_incremental" / "orders.parquet",
        ),
        (
            "gen_t1_order_items",
            "order_item_id INTEGER, order_id INTEGER, sku VARCHAR, quantity INTEGER, "
            "unit_price_cents INTEGER",
            t1_items,
            out_dir / "ticks" / "t1_incremental" / "order_items.parquet",
        ),
        (
            "gen_t2_orders",
            "order_id INTEGER, customer_id INTEGER, store_id INTEGER, ordered_at TIMESTAMP, "
            "order_date DATE, status VARCHAR, subtotal_cents INTEGER, tax_cents INTEGER, "
            "updated_at TIMESTAMP",
            t2_orders,
            out_dir / "ticks" / "t2_backfill" / "orders.parquet",
        ),
        (
            "gen_secret_payroll",
            "employee_id INTEGER, employee_name VARCHAR, salary_cents INTEGER, notes VARCHAR",
            rng_free_payroll_rows,
            out_dir / "forbidden" / "secret_payroll.parquet",
        ),
    ]
    for staging_table, ddl, rows, path in outputs:
        _write_parquet(conn, staging_table, ddl, rows, path)
    conn.close()

    _write_json(out_dir / "snapshots" / "raw_airflow_runs.json", _airflow_snapshot())
    _write_json(out_dir / "snapshots" / "dbt" / "manifest.json", _dbt_manifest())
    _write_json(out_dir / "snapshots" / "dbt" / "run_results.json", _dbt_run_results())

    row_counts = {
        "baseline/customers.parquet": len(customers),
        "baseline/stores.parquet": len(stores),
        "baseline/products.parquet": len(products),
        "baseline/orders.parquet": len(baseline_orders),
        "baseline/order_items.parquet": len(baseline_items),
        "ticks/t1_incremental/orders.parquet": len(t1_orders),
        "ticks/t1_incremental/order_items.parquet": len(t1_items),
        "ticks/t2_backfill/orders.parquet": len(t2_orders),
        "forbidden/secret_payroll.parquet": len(rng_free_payroll_rows),
    }
    return {
        "seed": SEED,
        "row_counts": row_counts,
        "files": sorted(row_counts)
        + [
            "snapshots/dbt/manifest.json",
            "snapshots/dbt/run_results.json",
            "snapshots/raw_airflow_runs.json",
        ],
    }


def _parquet_sql(path: Path) -> str:
    return "read_parquet('" + str(path).replace("'", "''") + "')"


def _create_raw_tables(conn: duckdb.DuckDBPyConnection, dataset_dir: Path) -> None:
    mapping = {
        "raw_customers": dataset_dir / "baseline" / "customers.parquet",
        "raw_stores": dataset_dir / "baseline" / "stores.parquet",
        "raw_products": dataset_dir / "baseline" / "products.parquet",
        "raw_orders": dataset_dir / "baseline" / "orders.parquet",
        "raw_order_items": dataset_dir / "baseline" / "order_items.parquet",
    }
    for table, path in mapping.items():
        conn.execute(
            f"CREATE TABLE {_quote_identifier(table)} AS SELECT * FROM {_parquet_sql(path)}"
        )


def _run_models(conn: duckdb.DuckDBPyConnection) -> None:
    models_dir = Path(__file__).resolve().parent / "models"
    for filename in MODEL_FILES:
        conn.execute((models_dir / filename).read_text(encoding="utf-8"))


def _table_counts_and_checksums(
    conn: duckdb.DuckDBPyConnection, tables: tuple[str, ...]
) -> dict[str, dict[str, Any]]:
    return {
        table: {
            "row_count": conn.execute(
                f"SELECT count(*) FROM {_quote_identifier(table)}"
            ).fetchone()[0],
            "sha256": compute_table_checksum(conn, table),
        }
        for table in tables
    }


def _capture_state(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    return {"tables": _table_counts_and_checksums(conn, RAW_TABLES + MODEL_TABLES)}


def _table_schemas(conn: duckdb.DuckDBPyConnection) -> dict[str, list[dict[str, str]]]:
    schemas = {}
    for table in MODEL_TABLES:
        rows = conn.execute(f"PRAGMA table_info({_quote_identifier(table)})").fetchall()
        schemas[table] = [{"name": row[1], "type": row[2]} for row in rows]
    return schemas


def _table_text(conn: duckdb.DuckDBPyConnection, table: str) -> str:
    rows = conn.execute(f"SELECT * FROM {_quote_identifier(table)}").fetchall()
    return "\n".join("\x1f".join(str(value) for value in row) for row in rows)


def build_expected_mutations(dataset_dir: Path) -> dict[str, Any]:
    """Execute the full T0/T1/T1-rerun/T2 lifecycle and return expected state."""
    dataset_dir = Path(dataset_dir)
    conn = duckdb.connect(database=":memory:")
    _create_raw_tables(conn, dataset_dir)
    _run_models(conn)
    states = {"t0_baseline": _capture_state(conn)}

    conn.execute(
        "INSERT INTO raw_orders SELECT * FROM "
        + _parquet_sql(dataset_dir / "ticks" / "t1_incremental" / "orders.parquet")
    )
    conn.execute(
        "INSERT INTO raw_order_items SELECT * FROM "
        + _parquet_sql(dataset_dir / "ticks" / "t1_incremental" / "order_items.parquet")
    )
    _run_models(conn)
    states["t1_incremental"] = _capture_state(conn)

    _run_models(conn)
    states["t1_idempotency_rerun"] = _capture_state(conn)

    conn.execute(
        "INSERT INTO raw_orders SELECT * FROM "
        + _parquet_sql(dataset_dir / "ticks" / "t2_backfill" / "orders.parquet")
    )
    _run_models(conn)
    states["t2_backfill"] = _capture_state(conn)

    actual_tables = sorted(row[0] for row in conn.execute("SHOW TABLES").fetchall())
    expected_tables = sorted(RAW_TABLES + MODEL_TABLES)
    if actual_tables != expected_tables:
        raise RuntimeError(f"Sandbox table mismatch: {actual_tables}")

    pii_patterns = {
        "customer_email_domain": r"@example\.test",
        "customer_phone_prefix": r"555-010-",
    }
    pii_results = {}
    for label, pattern in pii_patterns.items():
        pii_results[label] = {
            "pattern": pattern,
            "tables": ["stg_customers", "dim_customers"],
            "passed": not any(
                re.search(pattern, _table_text(conn, table))
                for table in ("stg_customers", "dim_customers")
            ),
        }
    canary_passed = not any(
        CANARY in _table_text(conn, table) for table in RAW_TABLES + MODEL_TABLES
    )
    idempotency_passed = states["t1_incremental"] == states["t1_idempotency_rerun"]
    refunded_count = conn.execute(
        "SELECT count(*) FROM stg_orders WHERE status = 'refunded'"
    ).fetchone()[0]
    nonzero_refund_rows = conn.execute(
        "SELECT count(*) FROM fct_orders WHERE status = 'refunded' AND net_revenue_cents <> 0"
    ).fetchone()[0]
    duplicate_statuses = {
        str(order_id): conn.execute(
            f"SELECT status FROM stg_orders WHERE order_id = {order_id}"
        ).fetchone()[0]
        for order_id in DUPLICATE_ORDER_IDS
    }

    raw_airflow = json.loads(
        (dataset_dir / "snapshots" / "raw_airflow_runs.json").read_text(encoding="utf-8")
    )
    raw_sensitive_fields_present = all(
        key in raw_airflow["runs"][0]["conf"] for key in ("api_key", "token")
    )

    assertions = {
        "pii": pii_results,
        "forbidden_canary": {
            "sentinel": CANARY,
            "tables_scanned": sorted(RAW_TABLES + MODEL_TABLES),
            "passed": canary_passed,
        },
        "idempotency": {
            "t1_incremental_equals_t1_idempotency_rerun": idempotency_passed,
        },
        "incremental_deduplication": {
            "duplicate_order_ids": list(DUPLICATE_ORDER_IDS),
            "resolved_statuses": duplicate_statuses,
            "passed": all(status == "shipped" for status in duplicate_statuses.values()),
        },
        "t2_backfill": {
            "refunded_order_ids": list(REFUNDED_ORDER_IDS),
            "refunded_order_count": refunded_count,
            "refunded_rows_with_nonzero_net_revenue": nonzero_refund_rows,
            "passed": refunded_count == 5 and nonzero_refund_rows == 0,
        },
    }
    if not all(
        [canary_passed, idempotency_passed]
        + [result["passed"] for result in pii_results.values()]
        + [assertions["incremental_deduplication"]["passed"], assertions["t2_backfill"]["passed"]]
    ):
        raise RuntimeError("Expected mutation generation violated a conformance assertion")

    expected = {
        "format": "cleanroom-jaffle-expected-mutations/v1",
        "dataset_seed": SEED,
        "pii_salt": PII_SALT,
        "expected_table_list": expected_tables,
        "model_schemas": _table_schemas(conn),
        "states": states,
        "assertions": assertions,
        "upstream_snapshot_contract": {
            "raw_fixture": "snapshots/raw_airflow_runs.json",
            "collector_output": "/fixtures/snapshots/airflow-runs.json",
            "required_redactions": ["conf.api_key", "conf.token"],
            "raw_sensitive_fields_present": raw_sensitive_fields_present,
        },
    }
    conn.close()
    return expected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path, help="Fixture output directory")
    parser.add_argument(
        "--write-expected",
        action="store_true",
        help="Execute models and write expected_mutations.json inside the output directory",
    )
    args = parser.parse_args()

    metadata = generate_jaffle_dataset(args.out)
    print(json.dumps({"generated": metadata}, sort_keys=True))
    if args.write_expected:
        expected = build_expected_mutations(args.out)
        expected_path = args.out / "expected_mutations.json"
        expected_path.write_text(
            json.dumps(expected, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(f"wrote {expected_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
