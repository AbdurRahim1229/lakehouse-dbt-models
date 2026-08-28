import datetime as dt

import pytest

from src.scd import FAR_FUTURE, SCD2Dimension
from src.seed import seed_warehouse
from src.warehouse import BUILD_ORDER, LAYERS, build, connect


@pytest.fixture()
def warehouse():
    connection = connect()
    seed_warehouse(connection, seed=0)
    build(connection)
    yield connection
    connection.close()


def scalar(connection, sql):
    return connection.execute(sql).fetchone()[0]


# ------------------------------------------------------------ build order ---

def test_build_reports_every_layer():
    connection = connect()
    seed_warehouse(connection, seed=0)
    report = build(connection)
    assert set(report.layer_counts) == set(BUILD_ORDER)
    assert len(report.built) == sum(len(v) for v in LAYERS.values())
    assert "built" in str(report)
    connection.close()


def test_unknown_layer_rejected():
    connection = connect()
    with pytest.raises(ValueError, match="unknown layers"):
        build(connection, layers=["gold"])
    connection.close()


def test_facts_cannot_build_before_staging():
    """Proves the layer order is real rather than decorative."""
    connection = connect()
    seed_warehouse(connection, seed=0)
    with pytest.raises(Exception):
        build(connection, layers=["facts"])
    connection.close()


# --------------------------------------------------------------- staging ---

def test_staging_deduplicates_a_redelivered_row(warehouse):
    """The seed delivers customer 1 twice; staging must keep the later one."""
    assert scalar(warehouse, "SELECT COUNT(*) FROM raw_customers "
                             "WHERE customer_id = 1") == 2
    assert scalar(warehouse, "SELECT COUNT(*) FROM stg_customers "
                             "WHERE customer_id = 1") == 1
    name = scalar(warehouse, "SELECT customer_name FROM stg_customers "
                             "WHERE customer_id = 1")
    assert "corrected" in name


def test_staging_trims_and_normalises_case(warehouse):
    rows = warehouse.execute(
        "SELECT customer_name, email, country_code FROM stg_customers"
    ).fetchall()
    for name, email, country in rows:
        assert name == name.strip()
        assert email == email.lower().strip()
        assert country == country.upper().strip()
        assert len(country) == 2


def test_staging_drops_zero_quantity_lines(warehouse):
    assert scalar(warehouse, "SELECT COUNT(*) FROM raw_order_items "
                             "WHERE quantity = 0") == 1
    assert scalar(warehouse, "SELECT COUNT(*) FROM stg_order_items "
                             "WHERE quantity <= 0") == 0


def test_line_amount_is_quantity_times_price(warehouse):
    mismatched = scalar(warehouse, """
        SELECT COUNT(*) FROM stg_order_items
        WHERE ABS(line_amount - quantity * unit_price) > 0.005
    """)
    assert mismatched == 0


# ------------------------------------------------------------ dimensions ---

def test_dimension_keys_are_unique(warehouse):
    for table, key in (("dim_customers", "customer_key"),
                       ("dim_products", "product_key"),
                       ("dim_date", "date_key")):
        total = scalar(warehouse, "SELECT COUNT(*) FROM %s" % table)
        distinct = scalar(warehouse, "SELECT COUNT(DISTINCT %s) FROM %s"
                          % (key, table))
        assert total == distinct, table


def test_dimensions_have_no_null_keys(warehouse):
    for table, key in (("dim_customers", "customer_key"),
                       ("dim_products", "product_key")):
        assert scalar(warehouse, "SELECT COUNT(*) FROM %s WHERE %s IS NULL"
                      % (table, key)) == 0


def test_date_dimension_is_contiguous(warehouse):
    span = scalar(warehouse, """
        SELECT DATE_DIFF('day', MIN(calendar_date), MAX(calendar_date)) + 1
        FROM dim_date
    """)
    assert scalar(warehouse, "SELECT COUNT(*) FROM dim_date") == span


# ----------------------------------------------------------------- facts ---

def test_fact_has_no_orphan_foreign_keys(warehouse):
    """Referential integrity, the test a warehouse most often lacks."""
    for fact_key, dim_table, dim_key in (
        ("customer_key", "dim_customers", "customer_key"),
        ("product_key", "dim_products", "product_key"),
        ("date_key", "dim_date", "date_key"),
    ):
        orphans = scalar(warehouse, """
            SELECT COUNT(*) FROM fct_order_items f
            LEFT JOIN %s d ON d.%s = f.%s
            WHERE d.%s IS NULL
        """ % (dim_table, dim_key, fact_key, dim_key))
        assert orphans == 0, fact_key


def test_fact_grain_is_one_row_per_order_line(warehouse):
    total = scalar(warehouse, "SELECT COUNT(*) FROM fct_order_items")
    distinct = scalar(warehouse,
                      "SELECT COUNT(DISTINCT order_item_id) FROM fct_order_items")
    assert total == distinct


def test_fact_row_count_matches_staging(warehouse):
    assert (scalar(warehouse, "SELECT COUNT(*) FROM fct_order_items")
            == scalar(warehouse, "SELECT COUNT(*) FROM stg_order_items"))


def test_no_negative_revenue(warehouse):
    assert scalar(warehouse,
                  "SELECT COUNT(*) FROM fct_order_items "
                  "WHERE line_amount < 0") == 0


# ----------------------------------------------------------------- marts ---

def test_cancelled_orders_are_excluded_from_revenue(warehouse):
    assert scalar(warehouse, "SELECT COUNT(*) FROM fct_order_items "
                             "WHERE order_status = 'cancelled'") > 0
    everything = scalar(warehouse,
                        "SELECT SUM(line_amount) FROM fct_order_items")
    mart = scalar(warehouse,
                  "SELECT SUM(revenue) FROM mart_revenue_by_category")
    assert float(mart) < float(everything)


def test_mart_revenue_reconciles_with_the_fact_table(warehouse):
    """The number on the dashboard must equal the number in the warehouse."""
    mart = scalar(warehouse,
                  "SELECT SUM(revenue) FROM mart_revenue_by_category")
    direct = scalar(warehouse, """
        SELECT SUM(line_amount) FROM fct_order_items
        WHERE order_status <> 'cancelled'
    """)
    assert float(mart) == pytest.approx(float(direct), abs=0.01)


def test_customer_summary_keeps_customers_with_no_orders(warehouse):
    """A LEFT JOIN that silently became an INNER JOIN is a classic mart bug."""
    assert (scalar(warehouse, "SELECT COUNT(*) FROM mart_customer_summary")
            == scalar(warehouse, "SELECT COUNT(*) FROM dim_customers"))
    zero = scalar(warehouse, "SELECT COUNT(*) FROM mart_customer_summary "
                             "WHERE orders = 0")
    assert zero >= 0
    assert scalar(warehouse, "SELECT COUNT(*) FROM mart_customer_summary "
                             "WHERE lifetime_revenue IS NULL") == 0


def test_build_is_idempotent(warehouse):
    before = scalar(warehouse, "SELECT SUM(revenue) FROM mart_revenue_by_category")
    build(warehouse)
    after = scalar(warehouse, "SELECT SUM(revenue) FROM mart_revenue_by_category")
    assert float(before) == pytest.approx(float(after))


# ------------------------------------------------------------------ SCD2 ---

def test_first_load_inserts():
    dim = SCD2Dimension(["country"])
    assert dim.upsert(1, {"country": "BD"}, dt.date(2025, 1, 1)) == "insert"
    assert dim.current(1).version == 1
    assert dim.current(1).valid_to == FAR_FUTURE
    assert dim.validate()


def test_unchanged_tracked_attributes_do_not_version():
    dim = SCD2Dimension(["country"])
    dim.upsert(1, {"country": "BD"}, dt.date(2025, 1, 1))
    assert dim.upsert(1, {"country": "BD"}, dt.date(2025, 6, 1)) == "unchanged"
    assert len(dim.to_rows()) == 1


def test_untracked_attributes_update_in_place():
    dim = SCD2Dimension(["country"])
    dim.upsert(1, {"country": "BD", "email": "a@x.com"}, dt.date(2025, 1, 1))
    dim.upsert(1, {"country": "BD", "email": "b@x.com"}, dt.date(2025, 6, 1))
    assert len(dim.to_rows()) == 1
    assert dim.current(1).attributes["email"] == "b@x.com"


def test_changed_attribute_creates_a_new_version():
    dim = SCD2Dimension(["country"])
    dim.upsert(1, {"country": "BD"}, dt.date(2025, 1, 1))
    assert dim.upsert(1, {"country": "IT"}, dt.date(2025, 6, 1)) == "version"

    rows = dim.to_rows()
    assert len(rows) == 2
    assert rows[0].valid_to == dt.date(2025, 6, 1)
    assert rows[0].is_current is False
    assert rows[1].is_current is True
    assert dim.validate()


def test_history_answers_the_as_of_question():
    """The reason type 2 exists at all."""
    dim = SCD2Dimension(["country"])
    dim.upsert(1, {"country": "BD"}, dt.date(2025, 1, 1))
    dim.upsert(1, {"country": "IT"}, dt.date(2025, 6, 1))

    assert dim.as_of(1, dt.date(2025, 3, 1)).attributes["country"] == "BD"
    assert dim.as_of(1, dt.date(2025, 9, 1)).attributes["country"] == "IT"
    # The boundary belongs to the new version, not the old one.
    assert dim.as_of(1, dt.date(2025, 6, 1)).attributes["country"] == "IT"
    assert dim.as_of(1, dt.date(2024, 1, 1)) is None


def test_three_changes_build_a_full_chain():
    dim = SCD2Dimension(["country"])
    for day, country in ((1, "BD"), (100, "IN"), (200, "IT"), (300, "US")):
        dim.upsert(1, {"country": country},
                   dt.date(2025, 1, 1) + dt.timedelta(days=day))
    rows = dim.to_rows()
    assert len(rows) == 4
    assert [r.version for r in rows] == [1, 2, 3, 4]
    assert dim.validate()


def test_two_changes_on_one_day_do_not_create_a_zero_length_interval():
    dim = SCD2Dimension(["country"])
    dim.upsert(1, {"country": "BD"}, dt.date(2025, 1, 1))
    dim.upsert(1, {"country": "IT"}, dt.date(2025, 1, 1))
    assert len(dim.to_rows()) == 1
    assert dim.current(1).attributes["country"] == "IT"
    assert dim.validate()


def test_out_of_order_load_is_refused():
    """Silently accepting it would produce overlapping validity intervals."""
    dim = SCD2Dimension(["country"])
    dim.upsert(1, {"country": "BD"}, dt.date(2025, 6, 1))
    with pytest.raises(ValueError, match="before the current version"):
        dim.upsert(1, {"country": "IT"}, dt.date(2025, 1, 1))


def test_missing_tracked_attribute_is_refused():
    dim = SCD2Dimension(["country"])
    dim.upsert(1, {"country": "BD"}, dt.date(2025, 1, 1))
    with pytest.raises(ValueError, match="missing tracked attributes"):
        dim.upsert(1, {"city": "Dhaka"}, dt.date(2025, 2, 1))


def test_scd_requires_a_tracked_attribute():
    with pytest.raises(ValueError, match="at least one"):
        SCD2Dimension([])


def test_effective_date_type_enforced():
    dim = SCD2Dimension(["country"])
    with pytest.raises(TypeError):
        dim.upsert(1, {"country": "BD"}, "2025-01-01")


def test_validate_detects_a_corrupted_table():
    dim = SCD2Dimension(["country"])
    dim.upsert(1, {"country": "BD"}, dt.date(2025, 1, 1))
    dim.upsert(1, {"country": "IT"}, dt.date(2025, 6, 1))
    # Force the classic bug: two rows both flagged current.
    dim.to_rows()[0].is_current = True
    with pytest.raises(ValueError, match="current rows"):
        dim.validate()


def test_many_keys_stay_independent():
    dim = SCD2Dimension(["country"])
    for key in range(20):
        dim.upsert(key, {"country": "BD"}, dt.date(2025, 1, 1))
        if key % 2 == 0:
            dim.upsert(key, {"country": "IT"}, dt.date(2025, 6, 1))
    assert dim.validate()
    assert len(dim.to_rows()) == 30
