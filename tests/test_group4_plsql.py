"""DBMS_SQL.RETURN_RESULT, UTL_CALL_STACK, ACCESSIBLE BY, static expressions in
type sizes and the JSON object types: what the Oracle-recorded probes
(tests/oracle_diff/modern_plsql.sql, 12c_* and 122_*) cannot show."""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


@pytest.fixture
def interp():
    i = Interpreter(capture_output=True)
    yield i
    i.close()


def test_return_result_shows_its_rows_as_sqlplus_does(interp):
    interp.run_source("DECLARE r SYS_REFCURSOR; BEGIN OPEN r FOR SELECT 1 AS a, 'x' AS b FROM dual;"
                      " DBMS_SQL.RETURN_RESULT(r); END;\n/\n")
    out = interp.take_output()
    assert out[0] == "ResultSet #1" and "| A | B |" in out


def test_return_result_takes_a_dbms_sql_cursor_number(interp):
    got = []
    interp.implicit_result_handler = lambda columns, rows: got.append(rows)
    interp.run_source("DECLARE c INTEGER := DBMS_SQL.OPEN_CURSOR; d INTEGER; BEGIN"
                      " DBMS_SQL.PARSE(c, 'SELECT 7 FROM dual', DBMS_SQL.NATIVE); d := DBMS_SQL.EXECUTE(c);"
                      " DBMS_SQL.RETURN_RESULT(c); END;\n/\n")
    assert [list(r) for r in got[0]] == [[7]]


def test_a_depth_the_stack_does_not_have(interp):
    with pytest.raises(PlsqlError, match="ORA-64610"):
        interp.run_source("BEGIN DBMS_OUTPUT.PUT_LINE(UTL_CALL_STACK.UNIT_LINE(5)); END;\n/\n")


def test_a_standalone_function_accessible_by_one_caller(interp):
    interp.run_source("CREATE OR REPLACE FUNCTION secret RETURN NUMBER ACCESSIBLE BY (PROCEDURE shown)"
                      " IS BEGIN RETURN 42; END;\n/\nCREATE OR REPLACE PROCEDURE shown IS"
                      " BEGIN DBMS_OUTPUT.PUT_LINE(secret); END;\n/\nexec shown\n")
    assert interp.take_output()[-1] == "42"
    with pytest.raises(PlsqlError, match="PLS-00904: insufficient privilege to access object SECRET"):
        interp.run_source("BEGIN DBMS_OUTPUT.PUT_LINE(secret); END;\n/\n")


def test_a_json_document_reaches_sql_as_its_text(interp):
    interp.run_source("CREATE TABLE docs (body VARCHAR2(200));\nDECLARE o JSON_OBJECT_T := JSON_OBJECT_T();"
                      " s VARCHAR2(200); j JSON := JSON('{ \"k\" : [1, 2] }');"
                      " BEGIN o.put('a', 1); o.put('ok', TRUE); s := o.to_string;"
                      " INSERT INTO docs VALUES (s); INSERT INTO docs VALUES (j); END;\n/\n")
    assert interp.query("SELECT body FROM docs")[1] == [('{"a":1,"ok":true}',), ('{"k":[1,2]}',)]
