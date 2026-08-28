# Lakehouse dbt Models

[![tests](https://github.com/AbdurRahim1229/lakehouse-dbt-models/actions/workflows/tests.yml/badge.svg)](https://github.com/AbdurRahim1229/lakehouse-dbt-models/actions/workflows/tests.yml)
[![python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue)](https://www.python.org/)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

> Dimensional modelling done properly: staging, conformed dimensions, slowly changing dimensions and tested marts

---

A dimensional model that **actually runs**. Most dbt portfolio repositories are
SQL files nobody can execute, because running them needs warehouse credentials.
This one targets DuckDB, so `pytest` builds the entire warehouse in memory in
under a second and every model is tested rather than displayed.

The SQL is written in the dbt idiom and ports to Snowflake or BigQuery with
changes only to type names.

## Layer discipline

```
raw_*        landed exactly as received, never edited
stg_*        renamed, typed, deduplicated - one staging model per source table
dim_*/fct_*  conformed dimensions and facts; business logic lives here
mart_*       the shapes analysts query; cheap to rebuild, safe to change
```

A transformation in the wrong layer is the most expensive technical debt in a
warehouse, because every downstream model inherits it. Deduplication belongs in
staging and nowhere else: a source that redelivers a row is normal, and letting
that duplicate reach a fact table doubles revenue.

## The tests are the point

The seed data deliberately contains the mess a real load contains - a
redelivered customer row, a cancelled order, a zero-quantity line - and the
suite asserts the warehouse handles each:

- **Referential integrity.** No fact row points at a dimension key that does not
  exist. This is the test warehouses most often lack.
- **Grain.** One row per order line, asserted, because a fact table whose grain
  is unclear will be double-counted within a month.
- **Reconciliation.** The number on the dashboard equals the number in the fact
  table. Cancelled orders are excluded from revenue, and a test proves the
  exclusion actually changes the total.
- **LEFT JOIN integrity.** Customers with no orders survive into the customer
  mart. A LEFT JOIN that silently became an INNER JOIN is a classic mart bug.
- **Idempotency.** Building twice produces identical numbers.
- **Layer order.** Building `facts` without `staging` fails, proving the
  ordering is real rather than decorative.

## Slowly changing dimensions, type 2

When a customer moves country, a report over last year must still show the
country they were in *then*. `src/scd.py` enforces the three invariants that
are each a real production bug when they break: exactly one current row per
key, no overlapping validity intervals, and no gaps.

It also handles the cases people skip - two changes on the same day must not
create a zero-length interval, and an out-of-order load is **refused** rather
than silently accepted into overlapping intervals. The equivalent warehouse
`MERGE` is included as `SCD2Dimension.MERGE_SQL`.

## Layout

```
src/warehouse.py  raw DDL and every staging, dimension, fact and mart model
src/scd.py        type 2 dimension with enforced invariants, and the MERGE
src/seed.py       deterministic seed data, including the mess
```

## Install and run

```bash
git clone https://github.com/AbdurRahim1229/lakehouse-dbt-models.git
cd lakehouse-dbt-models
pip install -e ".[dev]"
pytest -q
```


## Scope

Working code, tested, with the reasoning in the docstrings. No dataset is
vendored and no benchmark number is quoted unless a script in this repository
measured it.

## License

MIT - see [LICENSE](LICENSE).
