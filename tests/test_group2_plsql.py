"""Pipelined functions, TABLE() of PL/SQL collections, object type methods and
user constructors, MULTISET, named notation in SQL, DBMS_SQL.TO_REFCURSOR /
TO_CURSOR_NUMBER -- the edges the Oracle-recorded probes (tests/oracle_diff/
modern_plsql.sql, old_*) do not reach."""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


@pytest.fixture
def interp():
    i = Interpreter(capture_output=True)
    yield i
    i.close()


def say(interp, source):
    interp.run_source(source)
    return interp.take_output()


def test_table_of_an_empty_collection_and_two_in_one_query(interp):
    got = say(interp, "CREATE OR REPLACE TYPE num_tab AS TABLE OF NUMBER;\n/\n"
                      "DECLARE e num_tab := num_tab(); a num_tab := num_tab(1, 2); b num_tab := num_tab(2, 3);"
                      " n NUMBER; m NUMBER;\nBEGIN SELECT COUNT(*) INTO n FROM TABLE(e);"
                      " SELECT COUNT(*) INTO m FROM TABLE(a), TABLE(b) WHERE 1 = 1;"
                      " DBMS_OUTPUT.PUT_LINE(n || ' ' || m); END;\n/\n")
    assert got[-1] == "0 4"


def test_pipe_row_outside_a_pipelined_function(interp):
    with pytest.raises(PlsqlError, match="PLS-00629"):
        interp.run_source("CREATE OR REPLACE TYPE num_tab AS TABLE OF NUMBER;\n/\n"
                          "CREATE OR REPLACE FUNCTION f RETURN num_tab IS BEGIN PIPE ROW (1); RETURN NULL; END;\n/\n"
                          "DECLARE v num_tab; BEGIN v := f; END;\n/\n")


def test_a_pipelined_function_sees_its_arguments_and_stops_at_return(interp):
    got = say(interp, "CREATE OR REPLACE TYPE num_tab AS TABLE OF NUMBER;\n/\n"
                      "CREATE OR REPLACE FUNCTION upto(n NUMBER) RETURN num_tab PIPELINED IS\n"
                      "BEGIN FOR i IN 1 .. 10 LOOP IF i > n THEN RETURN; END IF; PIPE ROW (i); END LOOP; END;\n/\n"
                      "SELECT SUM(column_value) AS s FROM TABLE(upto(4));\n")
    assert "| 10 |" in got


def test_objects_are_values_and_a_user_constructor_wins_its_arity(interp):
    got = say(interp, "CREATE OR REPLACE TYPE pt AS OBJECT (x NUMBER, y NUMBER,"
                      " CONSTRUCTOR FUNCTION pt(x NUMBER, y NUMBER) RETURN SELF AS RESULT,"
                      " MEMBER PROCEDURE shift(d NUMBER));\n/\n"
                      "CREATE OR REPLACE TYPE BODY pt AS\n"
                      " CONSTRUCTOR FUNCTION pt(x NUMBER, y NUMBER) RETURN SELF AS RESULT IS"
                      " BEGIN SELF.x := x * 10; SELF.y := y * 10; RETURN; END;\n"
                      " MEMBER PROCEDURE shift(d NUMBER) IS BEGIN x := x + d; END;\nEND;\n/\n"
                      "DECLARE p pt := pt(1, 2); q pt; BEGIN q := p; q.shift(5);"
                      " DBMS_OUTPUT.PUT_LINE(p.x || ',' || p.y || ' ' || q.x); END;\n/\n")
    assert got[-1] == "10,20 15"


def test_an_attribute_the_type_does_not_have(interp):
    interp.run_source("CREATE OR REPLACE TYPE pt AS OBJECT (x NUMBER);\n/\n")
    with pytest.raises(PlsqlError, match="not an attribute"):
        interp.run_source("DECLARE p pt := pt(1); BEGIN p.z := 2; END;\n/\n")
    with pytest.raises(PlsqlError, match="PLS-00306"):
        interp.run_source("DECLARE p pt := pt(1, 2); BEGIN NULL; END;\n/\n")


def test_to_refcursor_takes_the_handle(interp):
    with pytest.raises(PlsqlError, match="ORA-29471"):
        interp.run_source("DECLARE c INTEGER := DBMS_SQL.OPEN_CURSOR; r SYS_REFCURSOR; d INTEGER; BEGIN"
                          " DBMS_SQL.PARSE(c, 'SELECT 1 FROM dual', DBMS_SQL.NATIVE); d := DBMS_SQL.EXECUTE(c);"
                          " r := DBMS_SQL.TO_REFCURSOR(c); d := DBMS_SQL.FETCH_ROWS(c); END;\n/\n")


def test_named_notation_leaves_strings_alone(interp):
    got = say(interp, "CREATE OR REPLACE FUNCTION f(a VARCHAR2, b VARCHAR2 DEFAULT 'd') RETURN VARCHAR2 IS"
                      " BEGIN RETURN a || b; END;\n/\nSELECT f('x => y') AS r1, f(b => 'a => b', a => '(') AS r2 FROM dual;\n")
    assert any("x => yd" in line and "(a => b" in line for line in got)
