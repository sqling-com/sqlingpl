"""CREATE TABLE ... AS SELECT keeps Oracle's column types on SQLite.

SQLite builds a CTAS table from each value's storage class: VARCHAR2(40)
came back TEXT -- which the dictionary reports as CLOB -- and DATE and
NUMBER(6) both came back NUM. A dated backup copy in a customer bundle
(TITLE_ORGANIZATION_CODES_03032026) read as thirteen CLOBs. A column that
is a column now keeps its declared type; a computed one takes NUMBER, DATE
or VARCHAR2(4000) from what it holds.
"""
import sqlite3

import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


def columns(interp, table, owner=None):
    where = "table_name = '%s'" % table + (" AND owner = '%s'" % owner if owner else "")
    view = "all_tab_columns" if owner else "user_tab_columns"
    return [(c, t, int(n) if n is not None else None) for c, t, n in interp.query(
        "SELECT column_name, data_type, data_length FROM %s WHERE %s ORDER BY column_id"
        % (view, where))[1]]


@pytest.fixture
def interp():
    i = Interpreter(capture_output=True)
    i.run_source("CREATE TABLE src (id NUMBER(6), name VARCHAR2(40), born DATE, notes CLOB);\n"
                 "INSERT INTO src VALUES (1, 'Ann', DATE '2000-01-02', 'long');\n"
                 "INSERT INTO src VALUES (2, 'Bob', DATE '1999-05-06', NULL);\n")
    yield i
    i.close()


def test_a_copy_keeps_every_columns_type_and_every_row(interp):
    interp.run_source("CREATE TABLE copy1 AS SELECT * FROM src;\n")
    assert columns(interp, "COPY1") == [
        ("ID", "NUMBER", None), ("NAME", "VARCHAR2", 40), ("BORN", "DATE", None),
        ("NOTES", "CLOB", None)]
    assert interp.query("SELECT COUNT(*), MAX(born) + 1 FROM copy1")[1][0][0] == 2


def test_computed_columns_take_the_type_of_what_they_hold(interp):
    interp.run_source("CREATE TABLE copy2 AS SELECT UPPER(name) uname, id * 2 dbl,"
                      " ADD_MONTHS(born, 1) nxt, COUNT(*) OVER () n FROM src;\n")
    assert columns(interp, "COPY2") == [
        ("UNAME", "VARCHAR2", 4000), ("DBL", "NUMBER", None), ("NXT", "DATE", None),
        ("N", "NUMBER", None)]


def test_a_column_list_names_the_columns(interp):
    interp.run_source("CREATE TABLE copy3 (a, b) AS SELECT id, name FROM src WHERE 1 = 0;\n")
    assert columns(interp, "COPY3") == [("A", "NUMBER", None), ("B", "VARCHAR2", 40)]
    with pytest.raises(PlsqlError) as raised:
        interp.run_source("CREATE TABLE copy4 (a) AS SELECT id, name FROM src;\n")
    assert "ORA-01730" in str(raised.value)


def test_a_with_clause_and_a_copy_of_a_copy(interp):
    interp.run_source("CREATE TABLE c1 AS WITH x AS (SELECT * FROM src WHERE id = 1)"
                      " SELECT name, born FROM x;\n"
                      "CREATE TABLE c2 AS SELECT * FROM c1;\n")
    assert columns(interp, "C2") == [("NAME", "VARCHAR2", 40), ("BORN", "DATE", None)]


def test_into_another_schema_and_the_current_one(tmp_path):
    for n in ("ledger", "purch"):
        sqlite3.connect(str(tmp_path / ("%s.db" % n))).close()
    i = Interpreter(database=str(tmp_path / "main.db"), capture_output=True,
                    attach={"ledger": str(tmp_path / "ledger.db"), "purch": str(tmp_path / "purch.db")})
    try:
        i.run_source("CREATE TABLE ledger.codes (pk NUMBER(10), title VARCHAR2(60), add_date DATE);\n"
                     "INSERT INTO ledger.codes VALUES (1, 'One', DATE '2026-03-03');\n"
                     "CREATE TABLE purch.copied AS SELECT * FROM ledger.codes;\n"
                     "ALTER SESSION SET CURRENT_SCHEMA = ledger;\n"
                     "CREATE TABLE codes_03032026 AS SELECT * FROM codes;\n")
        want = [("PK", "NUMBER", None), ("TITLE", "VARCHAR2", 60), ("ADD_DATE", "DATE", None)]
        assert columns(i, "COPIED", "PURCH") == want
        assert columns(i, "CODES_03032026", "LEDGER") == want
        assert i.query("SELECT COUNT(*) FROM ledger.codes_03032026")[1] == [(1,)]
    finally:
        i.close()


def test_an_ordinary_create_table_is_not_slowed_by_the_ctas_pattern():
    """The first pattern for the column list nested its quantifiers, and a
    plain CREATE TABLE with many column definitions backtracked for minutes
    before failing to match."""
    import time
    from sqlingpl.sql_engine import _CTAS
    ddl = "CREATE TABLE t (" + ", ".join("c%d VARCHAR2(%d)" % (n, n + 1) for n in range(40)) + ")"
    started = time.time()
    assert _CTAS.match(ddl) is None
    assert time.time() - started < 0.5
