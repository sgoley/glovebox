CREATE OR REPLACE TABLE stg_orders AS
WITH ranked_orders AS (
    SELECT
        order_id,
        customer_id,
        store_id,
        ordered_at,
        order_date,
        status,
        subtotal_cents,
        tax_cents,
        updated_at,
        row_number() OVER (
            PARTITION BY order_id
            ORDER BY
                updated_at DESC,
                ordered_at DESC,
                customer_id,
                store_id,
                status,
                subtotal_cents,
                tax_cents
        ) AS duplicate_rank
    FROM raw_orders
)
SELECT
    order_id,
    customer_id,
    store_id,
    ordered_at,
    order_date,
    status,
    subtotal_cents,
    tax_cents,
    subtotal_cents + tax_cents AS order_total_cents,
    updated_at
FROM ranked_orders
WHERE duplicate_rank = 1;
