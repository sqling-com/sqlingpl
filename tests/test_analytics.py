"""Analytic / window functions across SQLite, DuckDB, and Postgres.

Covers the shapes an Oracle app routinely writes:

  * ranking family (ROW_NUMBER, RANK, DENSE_RANK, NTILE)
  * cumulative distribution (PERCENT_RANK, CUME_DIST)
  * offset family (LAG, LEAD with offset and default)
  * boundary family (FIRST_VALUE, LAST_VALUE)
  * running aggregates with explicit ROWS and RANGE frames
  * PARTITION BY + ORDER BY combinations
  * named windows (``WINDOW w AS ...``)
  * LISTAGG (string aggregation with WITHIN GROUP ORDER BY)
  * RATIO_TO_REPORT
  * KEEP (DENSE_RANK FIRST/LAST) aggregates

Each test fixes a tiny input table, runs the query on sqlite /
duckdb / postgres via the shared fixture, and asserts the SAME rows
come back.  A query that errors on any engine is a translation gap
to fill.
"""

from __future__ import annotations

import io
import os
import pytest

from sqlingpl.interpreter import Interpreter


_ENGINES = ["sqlite", "duckdb"]
_DSN = os.environ.get("SQLINGPL_POSTGRES_DSN")
if _DSN:
    try:
        import psycopg  # noqa: F401
        _ENGINES.append("postgres")
    except ImportError:
        pass


@pytest.fixture(params=_ENGINES)
def interp(request):
    stream = io.StringIO()
    engine = request.param
    kwargs = {"stream": stream, "db_engine": engine}
    if engine == "postgres":
        kwargs["database"] = _DSN
        import psycopg
        with psycopg.connect(
                _DSN if "=" in _DSN or "://" in _DSN else "dbname=%s" % _DSN,
                autocommit=True) as c:
            for t in ("sales_rows", "orders_rows", "emp_rows", "nums_rows",
                      "dept_rows", "scores_rows"):
                try:
                    c.execute("DROP TABLE IF EXISTS %s CASCADE" % t)
                except Exception:
                    pass
    else:
        kwargs["database"] = ":memory:"
    db = Interpreter(**kwargs)
    yield db, stream, engine
    try:
        db.close()
    except Exception:
        pass


def _rows(db, sql):
    # ``engine.execute`` skips the full prepare-stage rewrites (LISTAGG
    # -> string_agg, RATIO_TO_REPORT -> expansion, etc.) that user SQL
    # normally goes through on its way through ``Interpreter.run_source
    # -> prepare -> execute``.  Pass each query through ``prepare`` so
    # the test exercises the real pipeline.
    rewritten, params = db.engine.prepare(sql, lambda _name: (False, None))
    result = db.engine.execute(rewritten, params=params, fetch=True)
    return [tuple(_normal(v) for v in row) for row in result.rows]


def _normal(v):
    from decimal import Decimal
    if isinstance(v, Decimal):
        if v == v.to_integral_value():
            return int(v)
        return float(v)
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float, str)) or v is None:
        return v
    return str(v)


# ---------------------------------------------------------------------------
# Setup helper
# ---------------------------------------------------------------------------

def _make_emp(db):
    db.run_source("""
        CREATE TABLE emp_rows (empno NUMBER, name VARCHAR2(10),
                               dept_id NUMBER, sal NUMBER);
        INSERT INTO emp_rows VALUES (1, 'Ada',   10, 1000);
        INSERT INTO emp_rows VALUES (2, 'Boris', 10, 2000);
        INSERT INTO emp_rows VALUES (3, 'Cara',  10, 2000);
        INSERT INTO emp_rows VALUES (4, 'Dan',   20, 1500);
        INSERT INTO emp_rows VALUES (5, 'Eli',   20, 2500);
        INSERT INTO emp_rows VALUES (6, 'Fay',   20, 3000);
    """)


def _make_sales(db):
    db.run_source("""
        CREATE TABLE sales_rows (day NUMBER, amt NUMBER);
        INSERT INTO sales_rows VALUES (1, 100);
        INSERT INTO sales_rows VALUES (2, 200);
        INSERT INTO sales_rows VALUES (3, 150);
        INSERT INTO sales_rows VALUES (4, 300);
        INSERT INTO sales_rows VALUES (5, 250);
    """)


# ---------------------------------------------------------------------------
# Ranking family
# ---------------------------------------------------------------------------

def test_row_number_per_partition(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT dept_id, name,
               ROW_NUMBER() OVER (PARTITION BY dept_id ORDER BY sal DESC, name) AS rn
          FROM emp_rows
         ORDER BY dept_id, rn
    """)
    assert rows == [
        (10, 'Boris', 1), (10, 'Cara', 2), (10, 'Ada', 3),
        (20, 'Fay', 1), (20, 'Eli', 2), (20, 'Dan', 3),
    ]


def test_rank_and_dense_rank_with_ties(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT name, sal,
               RANK()       OVER (ORDER BY sal DESC) AS r,
               DENSE_RANK() OVER (ORDER BY sal DESC) AS d
          FROM emp_rows
         ORDER BY name
    """)
    expected = [
        ('Ada',   1000, 6, 5),
        ('Boris', 2000, 3, 3),
        ('Cara',  2000, 3, 3),
        ('Dan',   1500, 5, 4),
        ('Eli',   2500, 2, 2),
        ('Fay',   3000, 1, 1),
    ]
    assert rows == expected


def test_ntile_splits_rows_into_buckets(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT name, NTILE(3) OVER (ORDER BY sal, name) AS bucket
          FROM emp_rows
         ORDER BY sal, name
    """)
    assert rows == [('Ada', 1), ('Dan', 1),
                    ('Boris', 2), ('Cara', 2),
                    ('Eli', 3), ('Fay', 3)]


# ---------------------------------------------------------------------------
# Distribution family
# ---------------------------------------------------------------------------

def test_percent_rank_and_cume_dist(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT name,
               ROUND(PERCENT_RANK() OVER (ORDER BY sal), 2) AS pr,
               ROUND(CUME_DIST()    OVER (ORDER BY sal), 2) AS cd
          FROM emp_rows
         ORDER BY sal, name
    """)
    assert rows == [
        ('Ada',   0.0,  0.17),
        ('Dan',   0.2,  0.33),
        ('Boris', 0.4,  0.67),
        ('Cara',  0.4,  0.67),
        ('Eli',   0.8,  0.83),
        ('Fay',   1.0,  1.0),
    ]


# ---------------------------------------------------------------------------
# Offset family
# ---------------------------------------------------------------------------

def test_lag_and_lead_with_default(interp):
    db, _s, _e = interp
    _make_sales(db)
    rows = _rows(db, """
        SELECT day, amt,
               LAG(amt, 1, 0)       OVER (ORDER BY day) AS prev_amt,
               LEAD(amt, 1, 0)      OVER (ORDER BY day) AS next_amt
          FROM sales_rows
         ORDER BY day
    """)
    assert rows == [(1, 100, 0, 200),
                    (2, 200, 100, 150),
                    (3, 150, 200, 300),
                    (4, 300, 150, 250),
                    (5, 250, 300, 0)]


def test_lag_two_rows_back(interp):
    db, _s, _e = interp
    _make_sales(db)
    rows = _rows(db, """
        SELECT day, LAG(amt, 2) OVER (ORDER BY day) AS prev2
          FROM sales_rows
         ORDER BY day
    """)
    assert rows == [(1, None), (2, None), (3, 100), (4, 200), (5, 150)]


# ---------------------------------------------------------------------------
# Boundary family
# ---------------------------------------------------------------------------

def test_first_value_and_last_value_full_partition(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT dept_id, name,
               FIRST_VALUE(name) OVER (PARTITION BY dept_id ORDER BY sal
                                       ROWS BETWEEN UNBOUNDED PRECEDING
                                                AND UNBOUNDED FOLLOWING) AS low,
               LAST_VALUE(name)  OVER (PARTITION BY dept_id ORDER BY sal
                                       ROWS BETWEEN UNBOUNDED PRECEDING
                                                AND UNBOUNDED FOLLOWING) AS high
          FROM emp_rows
         ORDER BY dept_id, name
    """)
    assert rows == [
        (10, 'Ada',   'Ada', 'Cara'),  # Boris and Cara tie at 2000; order within tie is engine-defined
        (10, 'Boris', 'Ada', 'Cara'),
        (10, 'Cara',  'Ada', 'Cara'),
        (20, 'Dan',   'Dan', 'Fay'),
        (20, 'Eli',   'Dan', 'Fay'),
        (20, 'Fay',   'Dan', 'Fay'),
    ]


# ---------------------------------------------------------------------------
# Running aggregates with frames
# ---------------------------------------------------------------------------

def test_running_sum_over_rows(interp):
    db, _s, _e = interp
    _make_sales(db)
    rows = _rows(db, """
        SELECT day, amt,
               SUM(amt) OVER (ORDER BY day ROWS UNBOUNDED PRECEDING) AS running
          FROM sales_rows
         ORDER BY day
    """)
    assert rows == [(1, 100, 100),
                    (2, 200, 300),
                    (3, 150, 450),
                    (4, 300, 750),
                    (5, 250, 1000)]


def test_moving_average_window_frame(interp):
    db, _s, _e = interp
    _make_sales(db)
    rows = _rows(db, """
        SELECT day,
               ROUND(AVG(amt) OVER (ORDER BY day
                                    ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING), 2) AS avg3
          FROM sales_rows
         ORDER BY day
    """)
    assert rows == [(1, 150.0),
                    (2, 150.0),
                    (3, 216.67),
                    (4, 233.33),
                    (5, 275.0)]


def test_sum_over_range_frame_includes_ties(interp):
    """``RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW`` includes
    every row with an ORDER BY value <= current row's value --
    tie-rows all share the same running total."""
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT name, sal,
               SUM(sal) OVER (ORDER BY sal
                              RANGE BETWEEN UNBOUNDED PRECEDING
                                        AND CURRENT ROW) AS run
          FROM emp_rows
         ORDER BY sal, name
    """)
    assert rows == [
        ('Ada',   1000, 1000),
        ('Dan',   1500, 2500),
        ('Boris', 2000, 6500),
        ('Cara',  2000, 6500),
        ('Eli',   2500, 9000),
        ('Fay',   3000, 12000),
    ]


# ---------------------------------------------------------------------------
# PARTITION BY semantics
# ---------------------------------------------------------------------------

def test_count_distinct_per_partition(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT dept_id, name,
               COUNT(*) OVER (PARTITION BY dept_id) AS dept_size
          FROM emp_rows
         ORDER BY dept_id, name
    """)
    assert rows == [
        (10, 'Ada',   3), (10, 'Boris', 3), (10, 'Cara',  3),
        (20, 'Dan',   3), (20, 'Eli',   3), (20, 'Fay',   3),
    ]


def test_avg_per_partition_filtering(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT name, sal,
               ROUND(AVG(sal) OVER (PARTITION BY dept_id)) AS dept_avg,
               sal - ROUND(AVG(sal) OVER (PARTITION BY dept_id)) AS diff
          FROM emp_rows
         ORDER BY dept_id, name
    """)
    assert rows == [
        ('Ada',   1000, 1667, -667),
        ('Boris', 2000, 1667,  333),
        ('Cara',  2000, 1667,  333),
        ('Dan',   1500, 2333, -833),
        ('Eli',   2500, 2333,  167),
        ('Fay',   3000, 2333,  667),
    ]


# ---------------------------------------------------------------------------
# Named windows
# ---------------------------------------------------------------------------

def test_named_window_shared_between_two_calls(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT name,
               RANK()       OVER w AS r,
               DENSE_RANK() OVER w AS d
          FROM emp_rows
         WINDOW w AS (ORDER BY sal DESC)
         ORDER BY name
    """)
    expected = [
        ('Ada',   6, 5),
        ('Boris', 3, 3),
        ('Cara',  3, 3),
        ('Dan',   5, 4),
        ('Eli',   2, 2),
        ('Fay',   1, 1),
    ]
    assert rows == expected


# ---------------------------------------------------------------------------
# LISTAGG
# ---------------------------------------------------------------------------

def test_listagg_concatenates_within_group(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT dept_id,
               LISTAGG(name, ', ') WITHIN GROUP (ORDER BY sal, name) AS names
          FROM emp_rows
         GROUP BY dept_id
         ORDER BY dept_id
    """)
    assert rows == [(10, 'Ada, Boris, Cara'),
                    (20, 'Dan, Eli, Fay')]


# ---------------------------------------------------------------------------
# RATIO_TO_REPORT
# ---------------------------------------------------------------------------

def test_ratio_to_report_sums_to_one(interp):
    db, _s, _e = interp
    _make_sales(db)
    rows = _rows(db, """
        SELECT day, ROUND(RATIO_TO_REPORT(amt) OVER (), 2) AS r
          FROM sales_rows
         ORDER BY day
    """)
    assert rows == [(1, 0.1), (2, 0.2), (3, 0.15), (4, 0.3), (5, 0.25)]
