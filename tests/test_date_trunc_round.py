"""TRUNC / ROUND on dates, every format, by Oracle's rules (2026-12-07).

TRUNC(d, 'CC') gave 1950 for 1950-06-15: CC was not a unit it knew, so the
date came back as it was.  The century runs from xx01, so it is 1901-01-01;
ROUND takes it up from the 51st year (1951 rounds to 2001).  The rest of the
units were filled in at the same time and checked against Oracle 23ai over
boundary dates -- tests/oracle_diff/date_functions*.  These pin down the
answers that are easy to get wrong.
"""
import datetime as dt
import sqlite3

import pytest

from sqlingpl import Interpreter
from sqlingpl.builtins import round_date, truncate_date


def d(text):
    return dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S" if " " in text else "%Y-%m-%d")


@pytest.mark.parametrize("unit, when, want", [
    ("CC", "1950-06-15 11:59:59", "1901-01-01"),
    ("CC", "2000-12-31", "1901-01-01"),
    ("CC", "2001-01-01", "2001-01-01"),
    ("SCC", "1900-12-31 23:59:59", "1801-01-01"),
    ("IYYY", "2027-01-03", "2025-12-29"),       # still ISO year 2026
    ("Q", "2026-08-19 14:37:52", "2026-07-01"),
    ("WW", "2026-08-19", "2026-08-13"),         # weeks from 1 Jan, a Thursday
    ("W", "2026-08-19", "2026-08-15"),          # weeks from the 1st, a Saturday
    ("IW", "2026-08-16", "2026-08-10"),         # Monday
    ("DAY", "2026-08-19", "2026-08-16"),        # Sunday
    ("HH24", "2026-08-19 14:37:52", "2026-08-19 14:00:00"),
])
def test_trunc(unit, when, want):
    assert truncate_date(d(when), unit) == d(want)


@pytest.mark.parametrize("unit, when, want", [
    ("CC", "1950-06-15 11:59:59", "1901-01-01"),
    ("CC", "1951-01-01", "2001-01-01"),
    ("IYYY", "1950-12-31 12:00:00", "1951-12-31"),   # from 1 July: a year on, then truncated
    ("Q", "2026-08-15 12:00:00", "2026-07-01"),
    ("Q", "2026-08-16", "2026-10-01"),
    ("MM", "2026-08-16", "2026-09-01"),
    ("YYYY", "2026-07-01", "2027-01-01"),
    ("MI", "2026-08-19 14:37:52", "2026-08-19 14:38:00"),
])
def test_round(unit, when, want):
    assert round_date(d(when), unit) == d(want)


@pytest.mark.parametrize("unit, when, sql, plsql", [
    # SQL's ROUND measures from the date's own week and keeps IW in its year;
    # PL/SQL's shifts half a week and truncates, carrying into the next.
    ("WW", "1999-12-31 23:59:59", "1999-12-31", "2000-01-01"),
    ("IW", "2000-12-31", "2000-12-25", "2001-01-01"),
    ("W", "2024-02-29 06:30:00", "2024-02-29", "2024-03-01"),
])
def test_round_week_sql_and_plsql_differ(unit, when, sql, plsql):
    assert round_date(d(when), unit) == d(sql)
    assert round_date(d(when), unit, plsql=True) == d(plsql)


@pytest.fixture
def interp():
    i = Interpreter(connection=sqlite3.connect(":memory:"), db_engine="sqlite", capture_output=True)
    i.run_source("CREATE TABLE t (d DATE);\n"
                 "INSERT INTO t VALUES (TO_DATE('1950-06-15 11:59:59', 'YYYY-MM-DD HH24:MI:SS'));\n")
    yield i


def test_the_reported_case_in_sql_and_plsql(interp):
    got = interp.query("SELECT TO_CHAR(TRUNC(d, 'CC'), 'YYYY-MM-DD'),"
                       " TO_CHAR(ROUND(d, 'CC'), 'YYYY-MM-DD') FROM t")[1]
    assert [tuple(r) for r in got] == [("1901-01-01", "1901-01-01")]
    interp.run_source("BEGIN DBMS_OUTPUT.PUT_LINE(TO_CHAR(TRUNC(DATE '1950-06-15', 'CC'), 'YYYY-MM-DD')"
                      " || ' ' || TO_CHAR(ROUND(DATE '1951-01-01', 'CC'), 'YYYY-MM-DD')); END;\n/\n")
    assert interp.take_output()[-1] == "1901-01-01 2001-01-01"


def test_to_char_elements(interp):
    got = interp.query("SELECT TO_CHAR(d, 'CC|SCC|SYYYY|IYYY|RM|Year|DS|DL') FROM t")[1]
    assert got[0][0] == "20| 20| 1950|1950|VI  |Nineteen Fifty|6/15/1950|Thursday, June 15, 1950"


def test_cast_keeps_the_time_on_sqlite(interp):
    got = interp.query("SELECT EXTRACT(HOUR FROM CAST(d AS TIMESTAMP)), CAST(d AS DATE) FROM t")[1]
    assert [tuple(r) for r in got] == [(11, "1950-06-15 11:59:59")]


def test_to_date_julian_and_rrrr(interp):
    got = interp.query("SELECT TO_CHAR(TO_DATE('2461272', 'J'), 'YYYY-MM-DD'),"
                       " TO_CHAR(TO_DATE('15-01-49', 'DD-MM-RRRR'), 'YYYY-MM-DD') FROM dual")[1]
    assert [tuple(r) for r in got] == [("2026-08-19", "2049-01-15")]
