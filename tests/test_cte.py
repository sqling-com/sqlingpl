"""Common Table Expressions, recursive and otherwise.

The suite covers the WITH shapes a real Oracle app writes: non-recursive
staging, chained CTEs, factorial / Fibonacci / hierarchical recursion,
graph transitive closure, WITH inside INSERT / UPDATE / DELETE, mutual
reference between CTEs.  Each test asserts the SAME rows come back on
SQLite and DuckDB; the Postgres leg lives next to it in
``test_examples_postgres`` because it needs a live connection.
"""

from __future__ import annotations

import io
import os
import pytest

from sqlingpl.interpreter import Interpreter


# ---------------------------------------------------------------------------
# Multi-engine fixtures
# ---------------------------------------------------------------------------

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
        # Make sure we start on a clean slate.
        import psycopg
        with psycopg.connect(
                _DSN if "=" in _DSN or "://" in _DSN else "dbname=%s" % _DSN,
                autocommit=True) as c:
            for t in ("tree_rows", "edges_rows", "node_rows", "n_rows",
                      "emp_rows", "sales_rows", "amounts_rows"):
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
    """Run a SELECT and return the rows as a list of tuples (coerced to
    comparable Python ints / strings so SQLite / DuckDB / Postgres line
    up regardless of their native number type)."""
    result = db.engine.execute(sql, fetch=True)
    out = []
    for row in result.rows:
        out.append(tuple(_normal(v) for v in row))
    return out


def _normal(v):
    from decimal import Decimal
    if isinstance(v, Decimal):
        # Collapse ``Decimal('6')`` and ``Decimal('6.000')`` to one shape
        # so a cross-engine assertion doesn't drift on trailing zeros.
        if v == v.to_integral_value():
            return int(v)
        return float(v)
    if isinstance(v, bool):  # bool is int subclass; keep ahead of int.
        return v
    if isinstance(v, (int, float, str)) or v is None:
        return v
    return str(v)


# ---------------------------------------------------------------------------
# Non-recursive WITH
# ---------------------------------------------------------------------------

def test_single_cte_names_a_subquery(interp):
    """``WITH staging AS (...)`` -- the plainest shape."""
    db, _stream, _engine = interp
    db.run_source("CREATE TABLE n_rows (n NUMBER); "
                  "INSERT INTO n_rows VALUES (1); "
                  "INSERT INTO n_rows VALUES (2); "
                  "INSERT INTO n_rows VALUES (3);")
    rows = _rows(db, """
        WITH doubled AS (SELECT n, n * 2 AS twice FROM n_rows)
        SELECT n, twice FROM doubled ORDER BY n
    """)
    assert rows == [(1, 2), (2, 4), (3, 6)]


def test_chained_ctes_see_their_predecessors(interp):
    """``WITH a AS (...), b AS (SELECT FROM a), c AS (SELECT FROM b)``
    -- a chain where each level reads the one above."""
    db, _stream, _engine = interp
    db.run_source("CREATE TABLE n_rows (n NUMBER); "
                  "INSERT INTO n_rows VALUES (1); "
                  "INSERT INTO n_rows VALUES (2); "
                  "INSERT INTO n_rows VALUES (3); "
                  "INSERT INTO n_rows VALUES (4); "
                  "INSERT INTO n_rows VALUES (5);")
    rows = _rows(db, """
        WITH filtered AS (SELECT n FROM n_rows WHERE n > 1),
             squared  AS (SELECT n, n * n AS s FROM filtered),
             heavy    AS (SELECT n, s FROM squared WHERE s > 5)
        SELECT n, s FROM heavy ORDER BY n
    """)
    assert rows == [(3, 9), (4, 16), (5, 25)]


def test_cte_used_twice_in_same_query(interp):
    """A CTE can appear more than once in the outer SELECT.  Oracle
    materialises once and reads twice; SQLite / DuckDB may inline both.
    The result shape is the same either way."""
    db, _stream, _engine = interp
    db.run_source("CREATE TABLE amounts_rows (amount NUMBER); "
                  "INSERT INTO amounts_rows VALUES (10); "
                  "INSERT INTO amounts_rows VALUES (20); "
                  "INSERT INTO amounts_rows VALUES (30);")
    rows = _rows(db, """
        WITH stats AS (SELECT SUM(amount) AS total, COUNT(*) AS n FROM amounts_rows)
        SELECT a.amount, s1.total, s2.n
          FROM amounts_rows a, stats s1, stats s2
         ORDER BY a.amount
    """)
    assert rows == [(10, 60, 3), (20, 60, 3), (30, 60, 3)]


# ---------------------------------------------------------------------------
# Recursive WITH
# ---------------------------------------------------------------------------

def test_recursive_cte_counts_up_to_five(interp):
    """The canonical ``generate_series`` recursion -- unary anchor, UNION
    ALL recursive step, termination condition in the WHERE."""
    db, _stream, _engine = interp
    rows = _rows(db, """
        WITH n (n) AS (
          SELECT 1 FROM dual
          UNION ALL
          SELECT n + 1 FROM n WHERE n < 5
        )
        SELECT n FROM n ORDER BY n
    """)
    assert rows == [(1,), (2,), (3,), (4,), (5,)]


def test_recursive_cte_factorial(interp):
    """Factorial via accumulating recursion -- a classic Oracle-docs
    example, and a stress-test for integer growth."""
    db, _stream, _engine = interp
    rows = _rows(db, """
        WITH fact (n, f) AS (
          SELECT 1, 1 FROM dual
          UNION ALL
          SELECT n + 1, f * (n + 1) FROM fact WHERE n < 6
        )
        SELECT n, f FROM fact ORDER BY n
    """)
    assert rows == [(1, 1), (2, 2), (3, 6), (4, 24), (5, 120), (6, 720)]


def test_recursive_cte_fibonacci(interp):
    """Fibonacci with two carry-forward columns.  The recursive step
    reads the previous row's TWO values."""
    db, _stream, _engine = interp
    rows = _rows(db, """
        WITH fib (n, a, b) AS (
          SELECT 1, 0, 1 FROM dual
          UNION ALL
          SELECT n + 1, b, a + b FROM fib WHERE n < 8
        )
        SELECT n, a FROM fib ORDER BY n
    """)
    assert rows == [(1, 0), (2, 1), (3, 1), (4, 2),
                    (5, 3), (6, 5), (7, 8), (8, 13)]


def test_recursive_cte_hierarchical_tree(interp):
    """A real-shape employee hierarchy: PRESIDENT at the top, then one
    walk down the tree printing each person's level."""
    db, _stream, _engine = interp
    db.run_source("""
        CREATE TABLE emp_rows (empno NUMBER, name VARCHAR2(20), mgr NUMBER);
        INSERT INTO emp_rows VALUES (1, 'King',    NULL);
        INSERT INTO emp_rows VALUES (2, 'Clark',   1);
        INSERT INTO emp_rows VALUES (3, 'Blake',   1);
        INSERT INTO emp_rows VALUES (4, 'Jones',   1);
        INSERT INTO emp_rows VALUES (5, 'Scott',   4);
        INSERT INTO emp_rows VALUES (6, 'Smith',   5);
        INSERT INTO emp_rows VALUES (7, 'Allen',   3);
    """)
    rows = _rows(db, """
        WITH walk (empno, name, mgr, lvl) AS (
          SELECT empno, name, mgr, 1 FROM emp_rows WHERE mgr IS NULL
          UNION ALL
          SELECT e.empno, e.name, e.mgr, w.lvl + 1
            FROM emp_rows e JOIN walk w ON e.mgr = w.empno
        )
        SELECT lvl, name FROM walk ORDER BY lvl, name
    """)
    assert rows == [(1, 'King'),
                    (2, 'Blake'), (2, 'Clark'), (2, 'Jones'),
                    (3, 'Allen'), (3, 'Scott'),
                    (4, 'Smith')]


def test_recursive_cte_graph_transitive_closure(interp):
    """A directed graph.  The recursive CTE collects every node
    reachable from node 1 -- the classic transitive-closure shape."""
    db, _stream, _engine = interp
    db.run_source("""
        CREATE TABLE edges_rows (src NUMBER, dst NUMBER);
        INSERT INTO edges_rows VALUES (1, 2);
        INSERT INTO edges_rows VALUES (1, 3);
        INSERT INTO edges_rows VALUES (2, 4);
        INSERT INTO edges_rows VALUES (3, 4);
        INSERT INTO edges_rows VALUES (4, 5);
        INSERT INTO edges_rows VALUES (6, 7);
    """)
    # Cast the anchor to the recursive term's type -- Postgres is
    # strict about ``integer != numeric`` between the two halves of
    # a recursive UNION.
    rows = _rows(db, """
        WITH reach (node) AS (
          SELECT CAST(1 AS NUMBER) FROM dual
          UNION
          SELECT e.dst FROM edges_rows e JOIN reach r ON e.src = r.node
        )
        SELECT node FROM reach ORDER BY node
    """)
    assert rows == [(1,), (2,), (3,), (4,), (5,)]


def test_recursive_cte_running_total_window_frame_alt(interp):
    """A running total via a recursive CTE (an alternate to the SUM()
    OVER (ORDER BY ...) window form in test_analytics)."""
    db, _stream, _engine = interp
    db.run_source("""
        CREATE TABLE sales_rows (day NUMBER, amt NUMBER);
        INSERT INTO sales_rows VALUES (1, 100);
        INSERT INTO sales_rows VALUES (2, 200);
        INSERT INTO sales_rows VALUES (3, 150);
        INSERT INTO sales_rows VALUES (4, 300);
    """)
    rows = _rows(db, """
        WITH running (day, amt, total) AS (
          SELECT day, amt, amt FROM sales_rows WHERE day = 1
          UNION ALL
          SELECT s.day, s.amt, r.total + s.amt
            FROM sales_rows s JOIN running r ON s.day = r.day + 1
        )
        SELECT day, total FROM running ORDER BY day
    """)
    assert rows == [(1, 100), (2, 300), (3, 450), (4, 750)]


# ---------------------------------------------------------------------------
# WITH inside DML
# ---------------------------------------------------------------------------

def test_cte_inside_insert_select(interp):
    """``INSERT INTO t (col) SELECT col FROM (WITH ...)`` -- a CTE
    scoped to the SELECT that drives the INSERT."""
    db, _stream, _engine = interp
    db.run_source("""
        CREATE TABLE n_rows (n NUMBER);
        CREATE TABLE node_rows (val NUMBER);
        INSERT INTO n_rows VALUES (1);
        INSERT INTO n_rows VALUES (2);
        INSERT INTO n_rows VALUES (3);
        INSERT INTO node_rows
          WITH filtered AS (SELECT n FROM n_rows WHERE n > 1)
          SELECT n * 10 FROM filtered;
    """)
    rows = _rows(db, "SELECT val FROM node_rows ORDER BY val")
    assert rows == [(20,), (30,)]
