"""Running 2000s application code: PL/SQL functions called from SQL and the
odd built-in it leans on.  Each was a failure on running the code, checked
against Oracle 26ai:

* a function that fails inside SQL said "user-defined function raised
  exception" -- the error it raised is what the statement fails with; an
  unhandled NO_DATA_FOUND there gives NULL, as Oracle's SQL engine takes it;
* a view calling a stored function lost it when the database was reopened
  ("no such function"), in a query and in a cursor;
* DECODE of a bound variable wrote the bind once per WHEN and the statement
  had too few values;
* NEW_TIME, DBMS_SQL.DESCRIBE_COLUMNS / DESC_TAB, and pkg.coll_t() for a
  collection type a package declares.
"""
import pytest

from conftest import Session
from sqlingpl import PlsqlError


def test_an_error_inside_a_function_called_from_sql(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE ndf (a NUMBER);\n"
                "CREATE OR REPLACE FUNCTION bad_f RETURN NUMBER IS v NUMBER;\n"
                "BEGIN SELECT nosuch INTO v FROM ndf; RETURN v; END;\n/\n"
                "CREATE OR REPLACE FUNCTION ndf_f RETURN NUMBER IS v NUMBER;\n"
                "BEGIN SELECT a INTO v FROM ndf; RETURN v; END;\n/\n")
    with pytest.raises(PlsqlError) as caught:
        session.run("SELECT bad_f FROM dual;\n")
    assert caught.value.code == -904
    assert session.value("(SELECT COALESCE(TO_CHAR(ndf_f), 'NULL') FROM dual)") == "NULL"


@pytest.mark.parametrize("cursor", [False, True])
def test_a_view_calling_a_function_after_a_reopen(db_file, cursor):
    first = Session(database=db_file)
    first.run("SET FEEDBACK OFF\nCREATE TABLE ct (id VARCHAR2(5));\nINSERT INTO ct VALUES ('a');\nCOMMIT;\n"
              "CREATE OR REPLACE FUNCTION vf(x VARCHAR2) RETURN VARCHAR2 IS BEGIN RETURN UPPER(x); END;\n/\n"
              "CREATE OR REPLACE VIEW cv AS SELECT id, vf(id) AS up FROM ct;\n")
    first.close()
    second = Session(database=db_file)
    try:
        if cursor:
            assert second.block("FOR r IN (SELECT up FROM cv) LOOP DBMS_OUTPUT.PUT_LINE(r.up); END LOOP;") == ["A"]
        else:
            assert second.value("(SELECT up FROM cv)") == "A"
    finally:
        second.close()


def test_decode_of_a_bound_variable(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE dd (k NUMBER, s VARCHAR2(10));\n"
                "INSERT INTO dd VALUES (1, 'x');\nINSERT INTO dd VALUES (NULL, 'y');\n")
    out = session.block(
        "SELECT DECODE(v, 0, 'SETTLE', 1, 'NEW', 2, 'FILLED') INTO r FROM dual; DBMS_OUTPUT.PUT_LINE(r);\n"
        "v := NULL;\n"
        "SELECT DECODE(v, NULL, 'was null', 1, 'one', 'other') INTO r FROM dual; DBMS_OUTPUT.PUT_LINE(r);\n"
        "SELECT COUNT(*) INTO n FROM dd WHERE DECODE(v, NULL, 'y', 'x') = s; DBMS_OUTPUT.PUT_LINE(n);\n"
        "v := 1;\n"
        "SELECT MAX(DECODE(k + v, 2, 'two', 3, 'three', 'none')) INTO r FROM dd; DBMS_OUTPUT.PUT_LINE(r);",
        "v NUMBER := 1; n NUMBER; r VARCHAR2(20);")
    assert out == ["NEW", "was null", "1", "two"]


def test_new_time(session):
    assert session.value("TO_CHAR(NEW_TIME(TO_DATE('2026-10-21 10:00', 'YYYY-MM-DD HH24:MI'), 'EST', 'PST'),"
                         " 'YYYY-MM-DD HH24:MI')") == "2026-10-21 07:00"
    assert session.value("(SELECT TO_CHAR(NEW_TIME(TO_DATE('2026-10-21 01:00', 'YYYY-MM-DD HH24:MI'),"
                         " 'GMT', 'NST'), 'YYYY-MM-DD HH24:MI') FROM dual)") == "2026-10-20 21:30"
    with pytest.raises(PlsqlError) as caught:
        session.run("SELECT NEW_TIME(SYSDATE, 'XXX', 'GMT') FROM dual;\n")
    assert caught.value.code == -1857


def test_describe_columns(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE dsc (id NUMBER, nm VARCHAR2(10), d DATE);\n")
    out = session.block(
        "DBMS_SQL.PARSE(c, 'SELECT id, nm, d FROM dsc', DBMS_SQL.NATIVE);\n"
        "DBMS_SQL.DESCRIBE_COLUMNS(c, n, t);\n"
        "FOR k IN 1 .. n LOOP\n"
        "  DBMS_OUTPUT.PUT_LINE(k || ' ' || t(k).col_name || ' ' || t(k).col_type || ' ' || t(k).col_max_len"
        " || ' ' || t(k).col_name_len || ' ' || t(k).col_precision || ' ' || t(k).col_scale"
        " || ' ' || CASE WHEN t(k).col_null_ok THEN 'Y' END);\n"
        "END LOOP;\n"
        "DBMS_SQL.CLOSE_CURSOR(c);",
        "c INTEGER := DBMS_SQL.OPEN_CURSOR; n INTEGER; t DBMS_SQL.DESC_TAB;")
    assert out == ["1 ID 2 22 2 0 -127 Y", "2 NM 1 10 2 0 0 Y", "3 D 12 7 1 0 0 Y"]   # Oracle 26ai's


def test_a_package_collection_type_constructor(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE OR REPLACE PACKAGE mu AS TYPE rv IS TABLE OF VARCHAR2(4000); FUNCTION f RETURN rv; END;\n/\n"
                "CREATE OR REPLACE PACKAGE BODY mu AS FUNCTION f RETURN rv IS r rv := rv();\n"
                "BEGIN r.EXTEND; r(1) := 'x'; RETURN r; END; END;\n/\n")
    assert session.block("g := mu.f; DBMS_OUTPUT.PUT_LINE(g.COUNT || ' ' || g(1) || ' ' || h.COUNT);",
                         "g mu.rv := mu.rv(); h mu.rv := mu.rv('a', 'b');") == ["1 x 2"]


def test_an_ambiguous_column_is_ora_00918(session):
    session.run("CREATE TABLE amb1 (k NUMBER);\nCREATE TABLE amb2 (k NUMBER);\n")
    with pytest.raises(PlsqlError) as caught:
        session.run("SELECT k FROM amb1, amb2;\n")
    assert caught.value.code == -918
