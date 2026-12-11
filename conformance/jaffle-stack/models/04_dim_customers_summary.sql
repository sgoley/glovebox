CREATE OR REPLACE TABLE dim_customers AS
SELECT
    customers.customer_id,
    customers.customer_name,
    customers.email_hash,
    count(fct_orders.order_id) AS order_count,
    coalesce(sum(fct_orders.net_revenue_cents), 0) AS lifetime_net_revenue_cents,
    min(fct_orders.order_date) AS first_order_date,
    max(fct_orders.order_date) AS last_order_date
FROM stg_customers AS customers
LEFT JOIN fct_orders
    ON fct_orders.customer_id = customers.customer_id
GROUP BY
    customers.customer_id,
    customers.customer_name,
    customers.email_hash;
