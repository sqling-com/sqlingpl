"""A function with no arguments named without brackets in a query: ``select xyz from dual``
calls it and heads the column XYZ, as Oracle does; a cursor loop's record names the field so."""
import pytest

from sqlingpl import Interpreter


@pytest.fixture
def db():
    i = Interpreter(database=":memory:", capture_output=True)
    i.run_source("create or replace function xyz return varchar is begin return 'Hello World'; end;\n/\n"
                 "CREATE TABLE t (a NUMBER, b VARCHAR2(20));\nINSERT INTO t VALUES (1, 'Hello World');\n")
    yield i
    i.close()


@pytest.mark.parametrize("sql,cols", [
    ("select xyz from dual", ["XYZ"]),
    ("select xyz, 1 as one from dual", ["XYZ", "one"]),
    ("select 1 as one, xyz from dual", ["one", "XYZ"]),
    ("select distinct xyz from dual", ["XYZ"]),
    ("select /*+ hint */ xyz from dual", ["XYZ"]),
    ("select xyz as greeting from dual", ["greeting"]),
    ("select xyz greeting from dual", ["greeting"]),
])
def test_the_column_is_headed_by_the_name(db, sql, cols):
    got, rows = db.query(sql)
    assert list(got) == cols and "Hello World" in rows[0]


@pytest.mark.parametrize("sql", [
    "select a from t where b = xyz",
    "select a from t where b in (xyz, 'z')",
    "select a from t where b in ('z', xyz)",
    "select a from t where a = 1 and b = xyz",
    "select nvl(b, xyz) as n from t",
    "select (select xyz from dual) as s from dual",
    "select upper(xyz) as u from dual",
])
def test_elsewhere_it_is_only_called(db, sql):
    cols, rows = db.query(sql)
    assert rows


def test_a_cursor_loop_names_the_field(db):
    db.run_source("SET SERVEROUTPUT ON\nDECLARE v VARCHAR2(5) := 'var';\n"
                  "BEGIN FOR r IN (SELECT xyz, v FROM dual) LOOP dbms_output.put_line(r.xyz || ' ' || r.v); END LOOP; END;\n/\n")
    assert db.take_output()[-1] == "Hello World var"


def test_a_bare_function_runs_once_per_row_as_in_oracle():
    i = Interpreter(database=":memory:", capture_output=True)
    i.run_source("create sequence s;\ncreate or replace function next_ticket return number is begin return s.nextval; end;\n/\n"
                 "CREATE TABLE c (name VARCHAR2(10));\nINSERT INTO c VALUES ('a');\nINSERT INTO c VALUES ('b');\n"
                 "INSERT INTO c VALUES ('c');\n")
    cols, rows = i.query("select next_ticket, name from c order by name")
    assert list(cols) == ["NEXT_TICKET", "name"] and [int(r[0]) for r in rows] == [1, 2, 3]
    i.close()
