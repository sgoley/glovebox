CREATE OR REPLACE TABLE fct_orders AS
WITH item_rollup AS (
    SELECT
        order_id,
        count(*) AS item_count,
        sum(quantity) AS units,
        sum(quantity * unit_price_cents) AS item_subtotal_cents
    FROM raw_order_items
    GROUP BY order_id
)
SELECT
    orders.order_id,
    orders.customer_id,
    customers.email_hash AS customer_email_hash,
    orders.store_id,
    stores.store_name,
    stores.region,
    orders.ordered_at,
    orders.order_date,
    orders.status,
    orders.subtotal_cents,
    orders.tax_cents,
    orders.order_total_cents,
    CASE
        WHEN orders.status = 'refunded' THEN orders.order_total_cents
        ELSE 0
    END AS refunded_cents,
    orders.order_total_cents - CASE
        WHEN orders.status = 'refunded' THEN orders.order_total_cents
        ELSE 0
    END AS net_revenue_cents,
    item_rollup.item_count,
    item_rollup.units,
    item_rollup.item_subtotal_cents,
    orders.updated_at
FROM stg_orders AS orders
JOIN item_rollup
    ON item_rollup.order_id = orders.order_id
JOIN raw_stores AS stores
    ON stores.store_id = orders.store_id
JOIN stg_customers AS customers
    ON customers.customer_id = orders.customer_id;
