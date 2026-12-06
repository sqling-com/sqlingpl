"""MONTHS_BETWEEN in SQL, as Oracle answers it.

The SQL version (installed into each engine; PL/SQL has its own) took the day
difference over 31 always: 28-FEB-07 and 30-NOV-06 -- both the last day of
their month -- came out 2.935..., where Oracle's rule makes it 3. And on
MariaDB a date written '28-feb-07' read as NULL in every date function.
"""
import os
from decimal import Decimal

import pytest

from sqlingpl import Interpreter

CASES = [
    ("MONTHS_BETWEEN('28-feb-07', '30-nov-06')", Decimal("3")),
    ("MONTHS_BETWEEN(DATE '2007-02-28', DATE '2006-11-30')", Decimal("3")),
    ("MONTHS_BETWEEN(DATE '2007-03-31', DATE '2007-02-28')", Decimal("1")),
    ("MONTHS_BETWEEN(DATE '2007-03-15', DATE '2007-01-15')", Decimal("2")),
    ("MONTHS_BETWEEN(DATE '2006-11-30', DATE '2007-02-28')", Decimal("-3")),
    ("MONTHS_BETWEEN(DATE '2007-02-15', DATE '2006-11-30')", Decimal("2.51612903225806")),
    ("MONTHS_BETWEEN(TIMESTAMP '2007-02-15 12:00:00', TIMESTAMP '2007-01-14 00:00:00')",
     Decimal("1.04838709677419")),
]


def _value(s, expr):
    value = s.query("SELECT %s FROM dual" % expr)[1][0][0]
    return Decimal(str(value)).quantize(Decimal("1E-14"))


def _check(s):
    for expr, want in CASES:
        assert _value(s, expr) == want.quantize(Decimal("1E-14")), expr


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_months_between(engine):
    if engine == "duckdb":
        pytest.importorskip("duckdb")
    s = Interpreter(database=":memory:", db_engine=engine, capture_output=True)
    try:
        _check(s)
    finally:
        s.close()


def _postgres():
    env = os.environ.get("SQLINGPL_PG_URL")
    for dsn in filter(None, (env, "dbname=sqlingpl_test")):
        try:
            import psycopg
            psycopg.connect(dsn, connect_timeout=2).close()
            return dsn
        except Exception:
            continue
    return None


PG = _postgres()


@pytest.mark.skipif(PG is None, reason="No PostgreSQL reachable")
def test_months_between_on_postgres():
    s = Interpreter(database=PG, db_engine="postgres", capture_output=True)
    try:
        _check(s)
    finally:
        s.close()
