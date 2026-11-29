"""One spelling for one DATE on SQLite (2026-10-22).

SQLite keeps dates as text, so DATE '2025-01-01' (stored date-only) and
TO_DATE('2025-01-01', 'YYYY-MM-DD') (stored with 00:00:00) did not compare
equal, and d >= TO_DATE(...) missed the dates on that day -- a report over a
date range lost its first day and took the day after its last. Midnight is
now the date alone everywhere a date is written, and text order is date order.
"""
import sqlite3

import pytest

from sqlingpl import Interpreter


@pytest.fixture
def interp():
    i = Interpreter(connection=sqlite3.connect(":memory:"), db_engine="sqlite")
    i.run_source(
        "CREATE TABLE t (n NUMBER, d DATE);\n"
        "INSERT INTO t VALUES (1, DATE '2025-01-01');\n"
        "INSERT INTO t VALUES (2, TO_DATE('2025-01-01', 'YYYY-MM-DD'));\n"
        "INSERT INTO t VALUES (3, TO_DATE('2025-01-01 10:30', 'YYYY-MM-DD HH24:MI'));\n"
        "INSERT INTO t VALUES (4, DATE '2024-12-31' + 1);\n"
        "INSERT INTO t VALUES (5, TRUNC(TO_DATE('2025-01-02 08:00', 'YYYY-MM-DD HH24:MI')));\n")
    yield i


def rows(interp, where):
    return [r[0] for r in interp.query("SELECT n FROM t WHERE %s ORDER BY n" % where)[1]]


def test_midnight_is_stored_as_the_date_alone(interp):
    stored = interp.engine.connection.execute("SELECT n, d FROM t ORDER BY n").fetchall()
    assert [d for _, d in stored] == ["2025-01-01", "2025-01-01", "2025-01-01 10:30:00",
                                      "2025-01-01", "2025-01-02"]


def test_a_literal_and_to_date_are_the_same_date(interp):
    assert rows(interp, "d = DATE '2025-01-01'") == [1, 2, 4]
    assert rows(interp, "d = TO_DATE('2025-01-01', 'YYYY-MM-DD')") == [1, 2, 4]


def test_a_date_range_keeps_its_first_day_and_stops_at_its_last(interp):
    assert rows(interp, "d >= TO_DATE('2025-01-01', 'YYYY-MM-DD')") == [1, 2, 3, 4, 5]
    assert rows(interp, "d < TO_DATE('2025-01-01', 'YYYY-MM-DD') + 1") == [1, 2, 3, 4]


def test_date_arithmetic_on_a_computed_date(interp):
    assert float(interp.query("SELECT (DATE '2025-01-01' + 1) - DATE '2025-01-01' FROM dual")[1][0][0]) == 1
    assert float(interp.query("SELECT SYSDATE + 1 - SYSDATE FROM dual")[1][0][0]) == pytest.approx(1)
