"""EXTRACT(field FROM value) in SQL, on every engine.

SQLite has no EXTRACT: ``SELECT EXTRACT(YEAR FROM SYSDATE) FROM dual`` was a
syntax error at FROM there (PL/SQL, which evaluates it itself, was fine).
DuckDB's SECOND was a whole number, where Oracle keeps the fraction.
"""
import os
from decimal import Decimal

import pytest

from sqlingpl import Interpreter

SETUP = ("CREATE TABLE h (d DATE, ts TIMESTAMP, label VARCHAR2(40));\n"
         "INSERT INTO h VALUES (DATE '2024-03-15', TIMESTAMP '2024-03-15 13:45:30.250', "
         "'extract(year from x)');\n")


def _row(s, sql):
    return [Decimal(str(v)) if not isinstance(v, str) else v for v in s.query(sql)[1][0]]


@pytest.fixture(params=["sqlite", "duckdb"])
def s(request):
    if request.param == "duckdb":
        pytest.importorskip("duckdb")
    session = Interpreter(database=":memory:", db_engine=request.param, capture_output=True)
    session.run_source(SETUP)
    yield session
    session.close()


def test_date_fields(s):
    assert _row(s, "SELECT EXTRACT(YEAR FROM d), EXTRACT(MONTH FROM d), EXTRACT(DAY FROM d) FROM h") \
        == [2024, 3, 15]


def test_time_fields_and_seconds_keep_the_fraction(s):
    assert _row(s, "SELECT EXTRACT(HOUR FROM ts), EXTRACT(MINUTE FROM ts), EXTRACT(SECOND FROM ts) FROM h") \
        == [13, 45, Decimal("30.25")]


def test_sysdate_where_arithmetic_and_nesting(s):
    import datetime
    assert _row(s, "SELECT extract(year from sysdate) FROM dual") == [datetime.date.today().year]
    assert _row(s, "SELECT label FROM h WHERE EXTRACT(YEAR FROM d) = 2024 "
                   "AND EXTRACT(MONTH FROM ADD_MONTHS(d, 1)) = 4") == ["extract(year from x)"]
    assert _row(s, "SELECT EXTRACT(YEAR FROM d) + 1, EXTRACT(YEAR FROM d) / 4 FROM h") == [2025, 506]


def test_in_a_cursor_loop(s):
    s.take_output()                                  # the setup's feedback
    s.run_source("SET SERVEROUTPUT ON\nBEGIN FOR r IN (SELECT EXTRACT(DAY FROM d) AS dd FROM h) LOOP "
                 "DBMS_OUTPUT.PUT_LINE('day ' || r.dd); END LOOP; END;\n/\n")
    assert s.take_output() == ["day 15"]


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
def test_postgres_agrees():
    s = Interpreter(database=PG, db_engine="postgres", capture_output=True)
    try:
        assert _row(s, "SELECT EXTRACT(YEAR FROM DATE '2024-03-15'), "
                       "EXTRACT(SECOND FROM TIMESTAMP '2024-03-15 13:45:30.250') FROM dual") \
            == [2024, Decimal("30.25")]
    finally:
        s.close()
