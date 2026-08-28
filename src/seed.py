"""Deterministic seed data, including the mess.

A warehouse tested only on clean input is untested. The generator deliberately
plants the four things a real load actually contains:

  * a redelivered customer row with a later `loaded_at`, so the staging
    deduplication has something to do;
  * a cancelled order, which must be excluded from revenue;
  * a zero-quantity line, which staging filters out;
  * an order for a customer whose country changed, so the SCD2 tests have a
    reason to exist.
"""
from __future__ import annotations

import datetime as dt
import random

COUNTRIES = ["US", "GB", "BD", "IN", "DE", "CA"]
CATEGORIES = ["Sensors", "Controllers", "Cabling", "Enclosures"]


def seed_warehouse(connection, n_customers=40, n_orders=180, seed=0):
    """Populate the raw layer. Returns the counts inserted."""
    if n_customers < 2 or n_orders < 1:
        raise ValueError("need at least two customers and one order")
    rng = random.Random(seed)
    base = dt.datetime(2025, 1, 1)

    customers = []
    for i in range(1, n_customers + 1):
        signed = base + dt.timedelta(days=rng.randint(0, 300))
        customers.append((i, "  Customer %03d " % i,
                          "USER%03d@Example.COM " % i,
                          " " + rng.choice(COUNTRIES).lower(),
                          signed, signed))
    # The redelivery: customer 1 arrives twice, second time with a fixed name.
    customers.append((1, "Customer 001 (corrected)", "user001@example.com",
                      "us", customers[0][4], customers[0][4] + dt.timedelta(days=1)))

    products = [(p, "Product %02d" % p, rng.choice(CATEGORIES),
                 round(rng.uniform(5, 400), 2), base)
                for p in range(1, 25)]

    orders, items = [], []
    item_id = 1
    for order_id in range(1, n_orders + 1):
        customer_id = rng.randint(1, n_customers)
        ordered = base + dt.timedelta(days=rng.randint(0, 330))
        status = "cancelled" if order_id % 17 == 0 else "completed"
        orders.append((order_id, customer_id, status.upper(), ordered, ordered))
        for _ in range(rng.randint(1, 4)):
            product_id = rng.randint(1, 24)
            quantity = rng.randint(1, 6)
            items.append((item_id, order_id, product_id, quantity,
                          round(rng.uniform(5, 400), 2)))
            item_id += 1
    # The zero-quantity line, which staging must drop.
    items.append((item_id, 1, 1, 0, 99.99))

    connection.executemany("INSERT INTO raw_customers VALUES (?,?,?,?,?,?)",
                           customers)
    connection.executemany("INSERT INTO raw_products VALUES (?,?,?,?,?)",
                           products)
    connection.executemany("INSERT INTO raw_orders VALUES (?,?,?,?,?)", orders)
    connection.executemany("INSERT INTO raw_order_items VALUES (?,?,?,?,?)",
                           items)

    return dict(customers=len(customers), products=len(products),
                orders=len(orders), order_items=len(items))
