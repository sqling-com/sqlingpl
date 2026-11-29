"""INSERT ALL / INSERT FIRST (sqlingpl.multitable), beyond the Oracle-recorded
probes (tests/oracle_diff/modern_plsql.sql, old_insert_all_*)."""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


@pytest.fixture
def interp():
    i = Interpreter(capture_output=True)
    yield i
    i.close()


def rows(interp, sql):
    return interp.query(sql)[1]


def test_nextval_is_one_value_per_source_row_in_every_into(interp):
    # Oracle 26ai: a1:1 a2:2 b1:1 b2:2
    interp.run_source("CREATE SEQUENCE sqx;\nCREATE TABLE sa (id NUMBER, n NUMBER);\n"
                      "CREATE TABLE sb (id NUMBER, n NUMBER);\n"
                      "INSERT ALL INTO sa VALUES (sqx.NEXTVAL, n) INTO sb VALUES (sqx.NEXTVAL, n)\n"
                      "  SELECT level AS n FROM dual CONNECT BY level <= 2;\n")
    assert rows(interp, "SELECT id, n FROM sa ORDER BY n") == rows(interp, "SELECT id, n FROM sb ORDER BY n") \
        == [(1, 1), (2, 2)]


def test_the_subquery_is_read_once_before_anything_is_written(interp):
    interp.run_source("CREATE TABLE t (n NUMBER);\nINSERT INTO t VALUES (1);\nINSERT INTO t VALUES (2);\n"
                      "INSERT ALL INTO t VALUES (n + 10) INTO t VALUES (n + 20) SELECT n FROM t;\n")
    assert [r[0] for r in rows(interp, "SELECT n FROM t ORDER BY n")] == [1, 2, 11, 12, 21, 22]


def test_first_takes_one_when_and_else_takes_the_rest(interp):
    interp.run_source("CREATE TABLE src (n NUMBER);\nINSERT INTO src VALUES (1);\nINSERT INTO src VALUES (5);\n"
                      "INSERT INTO src VALUES (NULL);\nCREATE TABLE hi (n NUMBER);\nCREATE TABLE lo (n NUMBER);\n"
                      "CREATE TABLE other (n NUMBER);\n"
                      "INSERT FIRST WHEN n > 3 THEN INTO hi WHEN n > 0 THEN INTO lo ELSE INTO other SELECT n FROM src;\n")
    assert rows(interp, "SELECT n FROM hi") == [(5,)]
    assert rows(interp, "SELECT n FROM lo") == [(1,)]
    assert rows(interp, "SELECT n FROM other") == [(None,)]


def test_many_rows_go_in_and_dynamic_sql_takes_it_too(interp):
    interp.run_source("CREATE TABLE a (n NUMBER);\nCREATE TABLE b (n NUMBER);\n"
                      "BEGIN EXECUTE IMMEDIATE 'INSERT ALL INTO a INTO b VALUES (n * 2) "
                      "SELECT level AS n FROM dual CONNECT BY level <= 600';\n"
                      "DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT); END;\n/\n")
    assert interp.take_output()[-1] == "1200"
    assert rows(interp, "SELECT COUNT(*), SUM(n) FROM b") == [(600, 360600)]


def test_first_needs_when_and_a_subquery_is_required(interp):
    interp.run_source("CREATE TABLE a (n NUMBER);\n")
    with pytest.raises(PlsqlError):
        interp.run_source("INSERT FIRST INTO a VALUES (1) SELECT 1 FROM dual;\n")
