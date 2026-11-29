"""Schemas loaded side by side, as an application's are (sqlingpl.application):
each may have its own package, function or sequence of a name another has,
and reach the other's through a synonym or SCHEMA.NAME."""
import pytest

from sqlingpl import Interpreter


@pytest.fixture
def interp():
    i = Interpreter(capture_output=True)
    yield i
    i.close()


def output(interp, source):
    interp.run_source(source)
    return [l for l in interp.take_output() if "compiled" not in l and "altered" not in l
            and "created" not in l]


TWO_SCHEMAS = """ALTER SESSION SET CURRENT_SCHEMA = S_APP;
CREATE SEQUENCE ids START WITH 100;
CREATE OR REPLACE PACKAGE orders AS FUNCTION who RETURN VARCHAR2; END;
/
CREATE OR REPLACE PACKAGE BODY orders AS FUNCTION who RETURN VARCHAR2 IS BEGIN RETURN 'app'; END; END;
/
CREATE OR REPLACE FUNCTION check_it RETURN VARCHAR2 IS BEGIN RETURN 'app check'; END;
/
CREATE OR REPLACE PROCEDURE app_says IS v NUMBER; BEGIN SELECT ids.NEXTVAL INTO v FROM dual;
  DBMS_OUTPUT.PUT_LINE(orders.who || ' ' || check_it || ' ' || v); END;
/
ALTER SESSION SET CURRENT_SCHEMA = S_WWW;
CREATE SEQUENCE ids START WITH 5;
CREATE OR REPLACE PACKAGE orders AS FUNCTION who RETURN VARCHAR2; END;
/
CREATE OR REPLACE PACKAGE BODY orders AS FUNCTION who RETURN VARCHAR2 IS BEGIN RETURN 'www'; END; END;
/
CREATE OR REPLACE FUNCTION check_it RETURN VARCHAR2 IS BEGIN RETURN 'www check'; END;
/
CREATE SYNONYM app_orders FOR s_app.orders;
CREATE SYNONYM app_says_too FOR s_app.app_says;
CREATE OR REPLACE PROCEDURE www_says IS v NUMBER; BEGIN SELECT ids.NEXTVAL INTO v FROM dual;
  DBMS_OUTPUT.PUT_LINE(orders.who || ' ' || check_it || ' ' || v || ' / ' || app_orders.who
                       || ' ' || s_app.orders.who || ' ' || s_app.check_it); END;
/
"""


def test_each_schema_finds_its_own_and_the_other_s_by_name(interp):
    interp.run_source(TWO_SCHEMAS)
    interp.take_output()
    got = output(interp, "BEGIN www_says; s_app.app_says; app_says_too; END;\n/\n")
    assert got == ["www www check 5 / app app app check", "app app check 100", "app app check 101"]
    rows = interp.query("SELECT check_it AS a, s_app.check_it AS b FROM dual")[1]
    assert rows == [("www check", "app check")]


def test_a_unit_s_name_is_still_unique_within_its_schema(interp):
    interp.run_source(TWO_SCHEMAS)
    from sqlingpl.errors import PlsqlError
    with pytest.raises(PlsqlError, match="ORA-00955"):
        interp.run_source("CREATE SEQUENCE ids;\n")
    with pytest.raises(PlsqlError, match="ORA-00955"):
        interp.run_source("CREATE FUNCTION check_it RETURN NUMBER IS BEGIN RETURN 1; END;\n/\n")


def test_a_synonym_naming_a_schema_must_find_its_unit_there(interp):
    out = output(interp, "CREATE OR REPLACE FUNCTION email RETURN VARCHAR2 IS BEGIN RETURN 'x'; END;\n/\n"
                         "CREATE SYNONYM other_email FOR other_dept.email;\n")
    assert any("OTHER_EMAIL waits" in line for line in out)


def test_a_sqlplus_command_word_inside_a_unit_is_code(interp):
    """COMP is COMPUTE to SQL*Plus -- but not inside a PL/SQL unit."""
    got = output(interp, "CREATE OR REPLACE PROCEDURE p IS\n  comp VARCHAR2(9) := 'Completed';\n"
                         "BEGIN\n  DBMS_OUTPUT.PUT_LINE(comp);\nEND;\n/\nexec p\n")
    assert got == ["Completed"]
