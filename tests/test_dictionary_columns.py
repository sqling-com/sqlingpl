"""Columns added to Oracle-compatible dictionary views.

Every column here is one a report or a form asks for. Absent, the view still
answers -- USER_TABLES exists -- but the query fails at bind time on the
missing name. Adding the column costs nothing at the engine and stops the
whole query from failing.

USER_SYNONYMS and USER_CONS_COLUMNS are also here: neither existed before,
and both are read constantly by dictionary-report code.
"""
import pytest

from sqlingpl import Interpreter


@pytest.fixture
def db():
    interp = Interpreter(database=":memory:", capture_output=True)
    interp.run_source(
        "CREATE TABLE dept (id NUMBER(8) PRIMARY KEY, name VARCHAR2(30));\n"
        "CREATE TABLE emp (id NUMBER(8) PRIMARY KEY, sal NUMBER(10,2),"
        " deptid NUMBER(8) REFERENCES dept(id));\n"
        "CREATE INDEX emp_deptid ON emp(deptid);\n")
    interp.take_output()
    yield interp
    interp.close()


# --------------------------------------- USER_TAB_COLUMNS.data_precision

def test_data_precision_is_present_on_user_tab_columns(db):
    """A report joining USER_TAB_COLUMNS to describe a NUMBER's precision
    needs the column to be selectable AND populated.  Each engine arrives
    there differently: DuckDB records precision natively; SQLite stores
    the type as text (``NUMBER(10,2)``) and the dictionary view parses
    it into Oracle's data_type / data_precision / data_scale columns at
    read time.  Postgres rewrites to DECIMAL and reads precision from
    information_schema."""
    result = db.engine.execute(
        "SELECT column_name, data_precision, data_scale FROM user_tab_columns"
        " WHERE table_name = 'EMP' AND column_name = 'SAL'", fetch=True)
    rows = list(result.rows)
    assert rows, "SAL column not seen"
    _, precision, scale = rows[0]
    assert int(precision) == 10
    assert int(scale) == 2


def test_data_precision_is_also_on_all_tab_columns(db):
    """ALL_TAB_COLUMNS mirrors USER_ + an owner column; both have to carry it."""
    result = db.engine.execute(
        "SELECT data_precision FROM all_tab_columns"
        " WHERE table_name = 'EMP' AND column_name = 'SAL'", fetch=True)
    assert list(result.rows), "SAL not in ALL_TAB_COLUMNS"


# ----------------------------------------- USER_INDEXES.tablespace_name

def test_tablespace_name_is_present_on_user_indexes(db):
    """Reports code asks for a.table_name, ..., a.tablespace_name from the
    view. There are no tablespaces here, so NULL is the honest answer."""
    result = db.engine.execute(
        "SELECT index_name, tablespace_name, status, index_type FROM user_indexes"
        " WHERE UPPER(index_name) = 'EMP_DEPTID'", fetch=True)
    rows = list(result.rows)
    assert rows
    name, tablespace, status, kind = rows[0]
    assert tablespace is None
    assert status == "VALID"
    assert kind == "NORMAL"


# ----------------------------------------- USER_SYNONYMS as a first class view

def test_user_synonyms_is_selectable(db):
    """Neither engine has synonyms; the view has to exist so a report or a
    form that lists them shows 'none' instead of failing on a missing table."""
    result = db.engine.execute(
        "SELECT synonym_name, table_owner, table_name, db_link FROM user_synonyms",
        fetch=True)
    assert list(result.rows) == []


# --------------------------------------- USER_CONS_COLUMNS lists constraint columns

def test_user_cons_columns_lists_the_primary_key(db):
    """Primary keys appear as one row per column with a position."""
    result = db.engine.execute(
        "SELECT column_name, position FROM user_cons_columns"
        " WHERE table_name = 'DEPT' AND constraint_name = 'DEPT_PK'",
        fetch=True)
    rows = list(result.rows)
    assert rows == [("ID", 1)]


def test_user_cons_columns_lists_the_foreign_key(db):
    """FKs are per-column too. The name follows the same pattern USER_CONSTRAINTS
    uses so a join by constraint_name is meaningful."""
    result = db.engine.execute(
        "SELECT constraint_name, column_name FROM user_cons_columns"
        " WHERE table_name = 'EMP' AND constraint_name LIKE '%FK%'",
        fetch=True)
    rows = list(result.rows)
    assert rows, "expected at least one FK column for EMP"
    _, column = rows[0]
    assert column == "DEPTID"
