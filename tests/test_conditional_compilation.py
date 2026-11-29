"""Conditional compilation -- $IF/$ELSIF/$ELSE/$END, $ERROR, $$ inquiries,
PLSQL_CCFLAGS, DBMS_DB_VERSION and packages' static constants -- as Oracle 26ai
does it (tests/oracle_diff/modern_plsql.sql, old_conditional_*)."""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError, PlsqlSyntaxError


@pytest.fixture
def interp():
    i = Interpreter(capture_output=True)
    yield i
    i.close()


def say(interp, source):
    interp.run_source(source)
    return interp.take_output()


def test_flags_set_earlier_in_the_script_choose_the_branch_and_the_source_keeps_its_directives(interp):
    got = say(interp, "ALTER SESSION SET PLSQL_CCFLAGS = 'debug:TRUE, lvl:2';\n"
                      "CREATE OR REPLACE PROCEDURE p IS BEGIN\n"
                      "  $IF $$debug AND $$lvl > 1 $THEN dbms_output.put_line('dbg ' || $$lvl);\n"
                      "  $ELSIF $$lvl IS NULL $THEN dbms_output.put_line('none'); $END\n"
                      "  dbms_output.put_line('x');\nEND;\n/\nexec p\n")
    assert got[-2:] == ["dbg 2", "x"]
    assert interp.query("SELECT COUNT(*) FROM user_source WHERE name = 'P' AND text LIKE '%$IF%'")[1] == [(1,)]
    # compiled once: the flags cleared later leave it as it was, until it is compiled again
    say(interp, "ALTER SESSION SET PLSQL_CCFLAGS = '';\n")
    assert say(interp, "exec p\n") == ["dbg 2", "x"]


def test_a_flag_is_boolean_integer_or_null(interp):
    with pytest.raises(PlsqlError, match="ORA-39962"):
        interp.run_source("ALTER SESSION SET PLSQL_CCFLAGS = 'nm:''x''';\n")


def test_inquiries_in_sql_inside_plsql_and_lines_counted_from_the_unit(interp):
    got = say(interp, "SELECT 1 FROM dual;\nBEGIN\n"
                      "  FOR r IN (SELECT $$PLSQL_LINE AS l, $$PLSQL_UNIT_TYPE AS t FROM dual) LOOP\n"
                      "    dbms_output.put_line(r.l || ' ' || r.t || ' [' || $$PLSQL_UNIT || ']');\n"
                      "  END LOOP;\nEND;\n/\n")
    assert got[-1] == "2 ANONYMOUS BLOCK []"


def test_a_dropped_branch_keeps_the_line_numbers_of_what_follows(interp):
    with pytest.raises(PlsqlError) as raised:
        interp.run_source("DECLARE n NUMBER;\nBEGIN\n  $IF FALSE $THEN\n    n := 1;\n    n := 2;\n  $END\n"
                          "  n := 1 / 0;\nEND;\n/\n")
    assert raised.value.line == 7


def test_nested_selections_and_a_package_s_static_constants(interp):
    got = say(interp, "CREATE OR REPLACE PACKAGE cfg IS debug CONSTANT BOOLEAN := TRUE;"
                      " lvl CONSTANT PLS_INTEGER := 3; END cfg;\n/\n"
                      "BEGIN\n  $IF cfg.debug $THEN\n    $IF cfg.lvl = 2 $THEN dbms_output.put_line('two');"
                      " $ELSIF cfg.lvl = 3 $THEN dbms_output.put_line('three'); $ELSE $ERROR 'no' $END $END\n"
                      "  $ELSE\n    $ERROR 'not here' $END\n  $END\nEND;\n/\n")
    assert got[-1] == "three"


def test_compile_errors(interp):
    for source, code, text in [
            ("BEGIN $IF $$lvl = 3 $THEN NULL; $ELSE $ERROR 'bad level ' || $$PLSQL_LINE $END $END END;",
             "PLS-00179", "$ERROR: bad level 1"),
            ("BEGIN $IF 1 $THEN NULL; $END END;", "PLS-00174", "static boolean"),
            ("BEGIN $IF TRUE $THEN NULL; END;", "PLS-00103", "$END"),
            ("BEGIN NULL; $END END;", "PLS-00103", "$END"),
            ("BEGIN $IF nopkg.x $THEN NULL; $END END;", "PLS-00201", "NOPKG.X")]:
        with pytest.raises(PlsqlSyntaxError) as raised:
            interp.run_source(source + "\n/\n")
        assert raised.value.code == code and text in raised.value.message, source


def test_dollars_in_strings_comments_and_names_are_left_alone(interp):
    got = say(interp, "DECLARE v_sys$x NUMBER := 1; BEGIN dbms_output.put_line(q'[$IF]' || ' $$x ' || v_sys$x);"
                      " /* $IF */ -- $END\nEND;\n/\n")
    assert got == ["$IF $$x 1"]


def test_db_version_at_run_time_and_each_session_its_own_flags(interp):
    assert say(interp, "BEGIN dbms_output.put_line(DBMS_DB_VERSION.VERSION || ' '"
                       " || CASE WHEN DBMS_DB_VERSION.VER_LE_23 THEN 'le23' END); END;\n/\n") == ["23 le23"]
    other = Interpreter(capture_output=True)
    say(interp, "ALTER SESSION SET PLSQL_CCFLAGS = 'mine:1';\n")
    block = "BEGIN dbms_output.put_line(COALESCE(TO_CHAR($$mine), 'unset')); END;\n/\n"
    assert say(other, block) == ["unset"] and say(interp, block) == ["1"]
    other.close()
