"""A dimensional model that actually runs.

Most dbt portfolio repositories are SQL files nobody can execute, because
running them needs Snowflake credentials. This one targets DuckDB, so `pytest`
builds the whole warehouse in memory in under a second and every model is
tested rather than merely displayed. The SQL is written in the dbt idiom -
staging, dimensions, facts, marts - and ports to Snowflake or BigQuery with
changes only to the type names.

The layer discipline is the point:

  raw_*      landed exactly as received, never edited
  stg_*      renamed, typed, deduplicated. One staging model per source table.
  dim_*/fct_* conformed dimensions and facts. Business logic lives here.
  mart_*     the shapes analysts query. Cheap to rebuild, safe to change.

A transformation in the wrong layer is the most expensive kind of technical
debt in a warehouse, because every downstream model inherits it.
"""
from __future__ import annotations

from dataclasses import dataclass

import duckdb

RAW_DDL = """
CREATE TABLE raw_customers (
    customer_id   INTEGER,
    full_name     VARCHAR,
    email         VARCHAR,
    country       VARCHAR,
    signed_up_at  TIMESTAMP,
    loaded_at     TIMESTAMP
);

CREATE TABLE raw_orders (
    order_id      INTEGER,
    customer_id   INTEGER,
    status        VARCHAR,
    ordered_at    TIMESTAMP,
    loaded_at     TIMESTAMP
);

CREATE TABLE raw_order_items (
    order_item_id INTEGER,
    order_id      INTEGER,
    product_id    INTEGER,
    quantity      INTEGER,
    unit_price    DECIMAL(10, 2)
);

CREATE TABLE raw_products (
    product_id    INTEGER,
    product_name  VARCHAR,
    category      VARCHAR,
    list_price    DECIMAL(10, 2),
    valid_from    TIMESTAMP
);
"""

# --------------------------------------------------------------- staging ---
# Deduplication belongs here and nowhere else. A source that redelivers a row
# is normal; letting that duplicate reach a fact table doubles revenue.
STAGING = {
    "stg_customers": """
CREATE OR REPLACE VIEW stg_customers AS
WITH ranked AS (
    SELECT *,
           ROW_NUMBER() OVER (PARTITION BY customer_id
                              ORDER BY loaded_at DESC) AS rn
    FROM raw_customers
    WHERE customer_id IS NOT NULL
)
SELECT customer_id,
       TRIM(full_name)              AS customer_name,
       LOWER(TRIM(email))           AS email,
       UPPER(TRIM(country))         AS country_code,
       CAST(signed_up_at AS DATE)   AS signed_up_date
FROM ranked
WHERE rn = 1
""",
    "stg_orders": """
CREATE OR REPLACE VIEW stg_orders AS
WITH ranked AS (
    SELECT *,
           ROW_NUMBER() OVER (PARTITION BY order_id
                              ORDER BY loaded_at DESC) AS rn
    FROM raw_orders
    WHERE order_id IS NOT NULL
)
SELECT order_id,
       customer_id,
       LOWER(TRIM(status))          AS order_status,
       CAST(ordered_at AS DATE)     AS order_date
FROM ranked
WHERE rn = 1
""",
    "stg_order_items": """
CREATE OR REPLACE VIEW stg_order_items AS
SELECT order_item_id,
       order_id,
       product_id,
       quantity,
       unit_price,
       CAST(quantity * unit_price AS DECIMAL(12, 2)) AS line_amount
FROM raw_order_items
WHERE quantity > 0
""",
    "stg_products": """
CREATE OR REPLACE VIEW stg_products AS
SELECT product_id,
       TRIM(product_name)  AS product_name,
       TRIM(category)      AS category,
       list_price,
       valid_from
FROM raw_products
""",
}

# ------------------------------------------------------------ dimensions ---
DIMENSIONS = {
    "dim_customers": """
CREATE OR REPLACE TABLE dim_customers AS
SELECT customer_id            AS customer_key,
       customer_name,
       email,
       country_code,
       signed_up_date
FROM stg_customers
""",
    "dim_products": """
CREATE OR REPLACE TABLE dim_products AS
SELECT product_id AS product_key,
       product_name,
       category,
       list_price
FROM stg_products
""",
    "dim_date": """
CREATE OR REPLACE TABLE dim_date AS
WITH bounds AS (
    SELECT MIN(order_date) AS lo, MAX(order_date) AS hi FROM stg_orders
),
days AS (
    SELECT UNNEST(GENERATE_SERIES(lo, hi, INTERVAL 1 DAY)) AS d FROM bounds
)
SELECT CAST(STRFTIME(d, '%Y%m%d') AS INTEGER) AS date_key,
       CAST(d AS DATE)                        AS calendar_date,
       YEAR(d)                                AS calendar_year,
       QUARTER(d)                             AS calendar_quarter,
       MONTH(d)                               AS calendar_month,
       DAYOFWEEK(d)                           AS day_of_week,
       DAYOFWEEK(d) IN (0, 6)                 AS is_weekend
FROM days
""",
}

# ----------------------------------------------------------------- facts ---
# Grain is stated in a comment on every fact table, because a fact table whose
# grain is unclear will be double-counted by somebody within a month.
FACTS = {
    "fct_order_items": """
-- grain: one row per order line
CREATE OR REPLACE TABLE fct_order_items AS
SELECT i.order_item_id,
       o.order_id,
       o.customer_id                                   AS customer_key,
       i.product_id                                    AS product_key,
       CAST(STRFTIME(o.order_date, '%Y%m%d') AS INTEGER) AS date_key,
       o.order_status,
       i.quantity,
       i.unit_price,
       i.line_amount
FROM stg_order_items i
JOIN stg_orders o ON o.order_id = i.order_id
""",
}

MARTS = {
    "mart_revenue_by_category": """
CREATE OR REPLACE VIEW mart_revenue_by_category AS
SELECT p.category,
       d.calendar_year,
       d.calendar_month,
       COUNT(DISTINCT f.order_id)      AS orders,
       SUM(f.quantity)                 AS units,
       SUM(f.line_amount)              AS revenue
FROM fct_order_items f
JOIN dim_products p ON p.product_key = f.product_key
JOIN dim_date d     ON d.date_key = f.date_key
WHERE f.order_status <> 'cancelled'
GROUP BY 1, 2, 3
""",
    "mart_customer_summary": """
CREATE OR REPLACE VIEW mart_customer_summary AS
SELECT c.customer_key,
       c.customer_name,
       c.country_code,
       COUNT(DISTINCT f.order_id) AS orders,
       COALESCE(SUM(f.line_amount), 0) AS lifetime_revenue,
       MIN(d.calendar_date)       AS first_order_date,
       MAX(d.calendar_date)       AS last_order_date
FROM dim_customers c
LEFT JOIN fct_order_items f ON f.customer_key = c.customer_key
                           AND f.order_status <> 'cancelled'
LEFT JOIN dim_date d        ON d.date_key = f.date_key
GROUP BY 1, 2, 3
""",
}

BUILD_ORDER = ["staging", "dimensions", "facts", "marts"]
LAYERS = {"staging": STAGING, "dimensions": DIMENSIONS,
          "facts": FACTS, "marts": MARTS}


@dataclass
class BuildReport:
    built: list
    layer_counts: dict

    def __str__(self):
        return "built %d models: %s" % (
            len(self.built),
            ", ".join("%s=%d" % (k, v) for k, v in self.layer_counts.items()))


def connect(path=":memory:"):
    connection = duckdb.connect(path)
    connection.execute(RAW_DDL)
    return connection


def build(connection, layers=None) -> BuildReport:
    """Materialise the warehouse in dependency order.

    Order is fixed rather than inferred. A real dbt project builds a DAG from
    `ref()` calls; here the layers are few enough that an explicit order is
    clearer than a resolver, and the test suite checks that no model reaches
    across the order.
    """
    layers = layers or BUILD_ORDER
    unknown = set(layers) - set(LAYERS)
    if unknown:
        raise ValueError("unknown layers: %s" % sorted(unknown))

    built, counts = [], {}
    for layer in BUILD_ORDER:
        if layer not in layers:
            continue
        for name, sql in LAYERS[layer].items():
            connection.execute(sql)
            built.append(name)
        counts[layer] = len(LAYERS[layer])
    return BuildReport(built=built, layer_counts=counts)
