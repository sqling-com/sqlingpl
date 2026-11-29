"""Oracle date arithmetic in SQL, read operand by operand (2026-10-19).

The rewrite used to take only ``date +/- number literal``. Everything else -- a
number column, a DATE literal (the number 2019 on SQLite), date - date -- went to
the engine as written, and SQLite answered with a year or a zero. Checked against
Oracle 26ai in tests/oracle_diff/date_arith.sql; these keep it without Oracle.
"""
import pytest

from sqlingpl import Interpreter


@pytest.fixture(scope="module")
def interp():
    i = Interpreter(capture_output=True)
    i.run_source("CREATE TABLE d (id NUMBER, x DATE, n NUMBER(5,2), s VARCHAR2(9));\n"
                 "INSERT INTO d VALUES (2, DATE '2019-06-01', 0.5, 'ab');\n")
    yield i
    i.close()


@pytest.mark.parametrize("expression, want", [
    ("x + 1", "2019-06-02 00:00"), ("x + id", "2019-06-03 00:00"), ("id + x", "2019-06-03 00:00"),
    ("x + n", "2019-06-01 12:00"), ("x - id", "2019-05-30 00:00"), ("x - 1/24", "2019-05-31 23:00"),
    ("x + 1 * 2", "2019-06-03 00:00"), ("x + (id + 1)", "2019-06-04 00:00"), ("2 * id + x", "2019-06-05 00:00"),
    ("d.x + d.id", "2019-06-03 00:00"), ("DATE '2019-06-01' + 1", "2019-06-02 00:00"),
    ("TRUNC(x) + 1", "2019-06-02 00:00"), ("TO_DATE('2019-06-01', 'YYYY-MM-DD') + id", "2019-06-03 00:00"),
])
def test_a_date_plus_or_minus_days(interp, expression, want):
    assert interp.query("SELECT TO_CHAR(%s, 'YYYY-MM-DD HH24:MI') FROM d" % expression)[1] == [(want,)]


@pytest.mark.parametrize("expression, want", [
    ("x - DATE '2019-01-01'", 151), ("DATE '2019-06-02' - x", 1), ("ADD_MONTHS(x, 1) - x", 30),
    ("x - (x - id)", 2), ("SYSDATE + 1 - SYSDATE", 1), ("DATE '2019-06-02' - DATE '2019-06-01'", 1),
])
def test_a_date_minus_a_date_is_days(interp, expression, want):
    assert float(interp.query("SELECT %s FROM d" % expression)[1][0][0]) == want


@pytest.mark.parametrize("expression, want", [("id + 1 - id", 1), ("n - 1", -0.5), ("-id + 5", 3)])
def test_numbers_are_left_alone(interp, expression, want):
    assert float(interp.query("SELECT %s FROM d" % expression)[1][0][0]) == want


def test_a_date_literal_compared_is_still_a_date(interp):
    assert interp.query("SELECT COUNT(*) FROM d WHERE x = DATE '2019-06-01'")[1][0][0] == 1


def test_update_set_date_arithmetic(interp):
    interp.run_source("UPDATE d SET x = DATE '2019-06-01' + id;\nUPDATE d SET x = x - 1/24;\n")
    assert interp.query("SELECT TO_CHAR(x, 'YYYY-MM-DD HH24:MI') FROM d")[1] == [("2019-06-02 23:00",)]
    interp.run_source("UPDATE d SET x = DATE '2019-06-01';\n")


def test_division_in_a_cursor_is_oracles(interp):
    """A FOR loop's SELECT took a path without the real-division rewrite: 7/2 was 3."""
    interp.run_source("BEGIN FOR r IN (SELECT 7/2 y, 10/4 z FROM dual) LOOP"
                      " DBMS_OUTPUT.PUT_LINE(r.y || ' ' || r.z); END LOOP; END;\n/\n")
    assert interp.take_output()[-1] == "3.5 2.5"
