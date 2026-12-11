CREATE OR REPLACE TABLE stg_customers AS
SELECT
    customer_id,
    customer_name,
    CASE
        WHEN email IS NULL THEN NULL
        ELSE sha256('cleanroom-jaffle-conformance-v1' || lower(trim(CAST(email AS VARCHAR))))
    END AS email_hash,
    '[REDACTED]' AS phone,
    CAST(signup_date AS DATE) AS signup_date
FROM raw_customers;
