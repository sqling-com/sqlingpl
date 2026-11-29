"""SQL*Plus SET options and their effect on output."""

import pytest

from sqlingpl.errors import PlsqlError
from sqlingpl.settings import Settings

SCHEMA = """
CREATE TABLE emp (id INTEGER, name VARCHAR2(20), sal NUMBER);
INSERT INTO emp VALUES (1,'Alice',5000);
INSERT INTO emp VALUES (2,'Bob',NULL);
INSERT INTO emp VALUES (3,'Carol',6000);
"""


@pytest.fixture
def emp(session):
    session.run(SCHEMA)
    return session


def body(lines):
    """Drop the box rules, leaving headings and data."""
    return [l for l in lines if not l.startswith("+") and l.strip()]


# ---------------------------------------------------------------------------
# FEEDBACK
# ---------------------------------------------------------------------------

def test_feedback_is_on_by_default(emp):
    out = emp.run("SELECT * FROM emp;\n")
    assert "3 rows selected." in out


def test_feedback_off_suppresses_the_row_count(emp):
    out = emp.run("SET FEEDBACK OFF\nSELECT * FROM emp;\n")
    assert not any("selected" in line for line in out)
    # The rows themselves are still there.
    assert any("Alice" in line for line in out)


def test_feedback_threshold_reports_only_large_results(emp):
    out = emp.run("SET FEEDBACK 5\nSELECT * FROM emp;\n")
    assert not any("selected" in line for line in out)

    out = emp.run("SET FEEDBACK 3\nSELECT * FROM emp;\n")
    assert "3 rows selected." in out


def test_feedback_on_restores_reporting(emp):
    emp.run("SET FEEDBACK OFF\n")
    out = emp.run("SET FEEDBACK ON\nSELECT * FROM emp;\n")
    assert "3 rows selected." in out


def test_singular_and_plural_row_counts(emp):
    assert "1 row selected." in emp.run("SELECT * FROM emp WHERE id = 1;\n")
    assert "3 rows selected." in emp.run("SELECT * FROM emp;\n")


def test_an_empty_result_says_no_rows_selected(emp):
    # Oracle's wording, and it reports regardless of the FEEDBACK threshold.
    assert "no rows selected" in emp.run("SELECT * FROM emp WHERE id = 99;\n")
    assert "no rows selected" in emp.run(
        "SET FEEDBACK 50\nSELECT * FROM emp WHERE id = 99;\n")


def test_feedback_off_also_silences_the_empty_case(emp):
    out = emp.run("SET FEEDBACK OFF\nSELECT * FROM emp WHERE id = 99;\n")
    assert not any("no rows" in line for line in out)


# ---------------------------------------------------------------------------
# HEADING, PAGESIZE
# ---------------------------------------------------------------------------

def test_heading_off_removes_the_header_row(emp):
    out = body(emp.run("SET FEEDBACK OFF\nSET HEADING OFF\nSELECT id FROM emp;\n"))
    assert not any("id" in line for line in out)
    assert len(out) == 3


def test_pagesize_zero_also_suppresses_headings(emp):
    out = body(emp.run("SET FEEDBACK OFF\nSET PAGESIZE 0\nSELECT id FROM emp;\n"))
    assert len(out) == 3


def test_pagesize_repeats_headings(emp):
    out = emp.run("SET FEEDBACK OFF\nSET PAGESIZE 2\n"
                  "SELECT id FROM emp ORDER BY id;\n")
    assert sum(1 for line in out if "| id" in line) == 2


# ---------------------------------------------------------------------------
# NULL, COLSEP, LINESIZE
# ---------------------------------------------------------------------------

def test_null_text(emp):
    out = emp.run("SET FEEDBACK OFF\nSET NULL '(none)'\n"
                  "SELECT sal FROM emp WHERE id = 2;\n")
    assert any("(none)" in line for line in out)


def test_null_defaults_to_blank(emp):
    out = body(emp.run("SET FEEDBACK OFF\nSELECT sal FROM emp WHERE id = 2;\n"))
    assert out[-1].strip("| ") == ""


def test_colsep(emp):
    out = emp.run("SET FEEDBACK OFF\nSET COLSEP ':'\n"
                  "SELECT id, name FROM emp WHERE id = 1;\n")
    assert any(line.startswith(":") for line in out)


def test_linesize_trims_the_widest_column(emp):
    wide = emp.run("SET FEEDBACK OFF\nSET LINESIZE 30\n"
                   "SELECT 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' AS w FROM dual;\n")
    assert all(len(line) <= 30 for line in wide)


# ---------------------------------------------------------------------------
# SERVEROUTPUT, TERMOUT, TIMING
# ---------------------------------------------------------------------------

def test_serveroutput_off(session):
    out = session.run("SET SERVEROUTPUT OFF\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('hidden'); END;\n/\n")
    assert out == []


def test_serveroutput_back_on(session):
    session.run("SET SERVEROUTPUT OFF\n")
    out = session.run("SET SERVEROUTPUT ON\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('shown'); END;\n/\n")
    assert out == ["shown"]


def test_termout_off_suppresses_query_output(emp):
    out = emp.run("SET TERMOUT OFF\nSELECT * FROM emp;\n")
    assert out == []


def test_termout_off_still_runs_the_statement(emp):
    out = emp.run("SET TERMOUT OFF\n"
                  "SELECT * FROM emp;\n"
                  "SET TERMOUT ON\n"
                  "BEGIN DBMS_OUTPUT.PUT_LINE('rows: ' || SQL%ROWCOUNT); END;\n/\n")
    assert out == ["rows: 3"]


def test_timing_reports_elapsed(session):
    out = session.run("SET TIMING ON\nBEGIN NULL; END;\n/\n")
    assert any(line.startswith("Elapsed: ") for line in out)


def test_timing_off_by_default(session):
    out = session.run("BEGIN NULL; END;\n/\n")
    assert not any("Elapsed" in line for line in out)


# ---------------------------------------------------------------------------
# SHOW
# ---------------------------------------------------------------------------

def test_show_one_setting(session):
    assert session.run("SET FEEDBACK OFF\nSHOW FEEDBACK\n") == ["feedback OFF"]


def test_show_all_lists_every_option(session):
    out = session.run("SHOW ALL\n")
    names = {line.split()[0] for line in out}
    assert {"feedback", "heading", "linesize", "serveroutput"} <= names


def test_show_an_unknown_option_is_an_error(session):
    with pytest.raises(PlsqlError) as info:
        session.run("SHOW NONSENSE\n")
    assert "SHOW ALL" in str(info.value)


# ---------------------------------------------------------------------------
# Parsing, abbreviation and errors
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("typed,canonical", [
    ("FEED", "FEEDBACK"), ("FEEDBACK", "FEEDBACK"), ("feedb", "FEEDBACK"),
    ("PAGES", "PAGESIZE"), ("LIN", "LINESIZE"), ("TIMI", "TIMING"),
    ("AUTOPRINT", "AUTOPRINT"),
    ("AUTOP", "AUTOPRINT"),
])
def test_abbreviations_and_aliases(typed, canonical):
    assert Settings.canonical(typed) == canonical


def test_an_unknown_set_option_is_reported(session):
    # The point of keeping the ignored list explicit: a typo must not look
    # like it worked.
    with pytest.raises(PlsqlError) as info:
        session.run("SET FEEDBCK OFF\n")
    assert "unknown SET option" in str(info.value)


def test_a_bad_value_is_reported(session):
    with pytest.raises(PlsqlError) as info:
        session.run("SET FEEDBACK MAYBE\n")
    assert "expects ON, OFF or a number" in str(info.value)


def test_a_bad_boolean_is_reported(session):
    with pytest.raises(PlsqlError) as info:
        session.run("SET HEADING SOMETIMES\n")
    assert "expects ON or OFF" in str(info.value)


def test_a_value_below_the_minimum_is_reported(session):
    with pytest.raises(PlsqlError) as info:
        session.run("SET LINESIZE 2\n")
    assert "at least" in str(info.value)


def test_set_with_no_option_is_reported(session):
    with pytest.raises(PlsqlError):
        session.run("SET\n")


def test_real_but_unimplemented_options_are_accepted(session):
    # Existing scripts should run rather than stop on an option that simply
    # has nothing to apply to here.
    out = session.run("SET ECHO ON\nSET VERIFY OFF\nSET TRIMSPOOL ON\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('ran'); END;\n/\n")
    assert out == ["ran"]


def test_settings_are_session_scoped(session):
    session.run("SET FEEDBACK OFF\n")
    # A later, separate run in the same session still sees it.
    assert session.run("SHOW FEEDBACK\n") == ["feedback OFF"]


def test_on_off_synonyms(session):
    for value in ("ON", "TRUE", "YES", "1"):
        session.run("SET HEADING %s\n" % value)
        assert session.run("SHOW HEADING\n") == ["heading ON"]
    for value in ("OFF", "FALSE", "NO", "0"):
        session.run("SET HEADING %s\n" % value)
        assert session.run("SHOW HEADING\n") == ["heading OFF"]


# ---------------------------------------------------------------------------
# A bare SELECT inside a block
#
# Oracle rejects a SELECT with no INTO inside PL/SQL (PLS-00428).  Here it
# prints its result set, which is useful in a script -- but only if the output
# lands in the right order relative to DBMS_OUTPUT, which is buffered.
# ---------------------------------------------------------------------------

def test_a_bare_select_in_a_block_prints_its_rows(emp):
    out = emp.run("SET FEEDBACK OFF\n"
                  "BEGIN SELECT name FROM emp ORDER BY id; END;\n/\n")
    assert any("Alice" in line for line in out)


def test_a_bare_select_interleaves_with_dbms_output_in_order(emp):
    out = emp.run("""
        SET FEEDBACK OFF
        SET HEADING OFF
        BEGIN
          DBMS_OUTPUT.PUT_LINE('before');
          SELECT name FROM emp WHERE id = 1;
          DBMS_OUTPUT.PUT_LINE('after');
        END;
        /
    """)
    assert out[0] == "before"
    assert out[-1] == "after"
    assert any("Alice" in line for line in out[1:-1])


def test_a_bare_select_in_a_loop_stays_in_order(emp):
    out = emp.run("""
        SET FEEDBACK OFF
        SET HEADING OFF
        BEGIN
          FOR r IN (SELECT id FROM emp ORDER BY id) LOOP
            DBMS_OUTPUT.PUT_LINE('row ' || r.id);
            SELECT name FROM emp WHERE id = r.id;
          END LOOP;
        END;
        /
    """)
    markers = [i for i, line in enumerate(out) if line.startswith("row ")]
    assert markers == sorted(markers) and len(markers) == 3
    # Each marker is followed by that row's grid, not by the next marker.
    assert "Alice" in "".join(out[markers[0]:markers[1]])


def test_a_bare_select_sets_the_implicit_cursor(emp):
    out = emp.run("SET FEEDBACK OFF\nSET TERMOUT OFF\n"
                  "BEGIN SELECT name FROM emp;"
                  " DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT); END;\n/\n")
    assert out == ["3"]


def test_a_bare_select_honours_termout(emp):
    out = emp.run("SET TERMOUT OFF\n"
                  "BEGIN DBMS_OUTPUT.PUT_LINE('kept');"
                  " SELECT * FROM emp; END;\n/\n")
    assert out == ["kept"]


def test_a_bare_select_works_inside_a_stored_procedure(emp):
    emp.run("""
        CREATE OR REPLACE PROCEDURE show_one(p NUMBER) IS
        BEGIN
          DBMS_OUTPUT.PUT_LINE('showing ' || p);
          SELECT name FROM emp WHERE id = p;
        END;
        /
    """)
    out = emp.run("SET FEEDBACK OFF\nSET HEADING OFF\n"
                  "BEGIN show_one(2); END;\n/\n")
    assert out[0] == "showing 2"
    assert any("Bob" in line for line in out[1:])


def test_a_select_with_into_does_not_print(emp):
    # The INTO form is ordinary PL/SQL and must stay silent.
    out = emp.run("DECLARE v VARCHAR2(30);\n"
                  "BEGIN SELECT name INTO v FROM emp WHERE id = 1;"
                  " DBMS_OUTPUT.PUT_LINE(v); END;\n/\n")
    assert out == ["Alice"]


# ---------------------------------------------------------------------------
# DML feedback
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("statement,expected", [
    ("UPDATE emp SET sal = 1 WHERE id = 1;", "1 row updated."),
    ("UPDATE emp SET sal = 1;", "3 rows updated."),
    ("UPDATE emp SET sal = 1 WHERE id = 99;", "0 rows updated."),
    ("DELETE FROM emp WHERE id = 1;", "1 row deleted."),
    ("INSERT INTO emp VALUES (9,'Zoe',1);", "1 row created."),
])
def test_top_level_dml_reports_what_it_did(emp, statement, expected):
    assert expected in emp.run(statement + "\n")


def test_dml_feedback_respects_feedback_off(emp):
    out = emp.run("SET FEEDBACK OFF\nUPDATE emp SET sal = 1;\n")
    assert out == []


def test_dml_feedback_ignores_the_feedback_threshold(emp):
    # The threshold hides small *result sets*; a DML statement still reports.
    assert "1 row updated." in emp.run(
        "SET FEEDBACK 50\nUPDATE emp SET sal = 1 WHERE id = 1;\n")


def test_dml_inside_a_block_does_not_report(emp):
    # Per-statement feedback inside a loop would bury the block's own output.
    out = emp.run("""
        BEGIN
          FOR r IN (SELECT id FROM emp) LOOP
            UPDATE emp SET sal = sal + 1 WHERE id = r.id;
          END LOOP;
          DBMS_OUTPUT.PUT_LINE('done');
        END;
        /
    """)
    assert out == ["done"]


def test_ddl_gets_its_own_feedback(session):
    """DDL now surfaces the SQL*Plus one-liner (``Table created.``,
    ``Index dropped.``, …) alongside the DML ``N rows created.`` form.
    FEEDBACK OFF suppresses both; ON is the default."""
    assert session.run("CREATE TABLE feedback_demo (a INTEGER);\n") == [
        "Table created."]
    assert session.run("CREATE INDEX fd_ix ON feedback_demo (a);\n") == [
        "Index created."]
    assert session.run("ALTER TABLE feedback_demo ADD (b INTEGER);\n") == [
        "Table altered."]
    assert session.run("DROP INDEX fd_ix;\n") == ["Index dropped."]
    assert session.run("DROP TABLE feedback_demo;\n") == ["Table dropped."]
    assert session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE feedback_silent (a INTEGER);\n") == []


# ---------------------------------------------------------------------------
# Reading the implicit cursor outside a block
# ---------------------------------------------------------------------------

def test_the_implicit_cursor_survives_across_top_level_statements(emp):
    out = emp.run("SET FEEDBACK OFF\n"
                  "UPDATE emp SET sal = sal + 1 WHERE sal >= 5000;\n"
                  "EXEC DBMS_OUTPUT.PUT_LINE('rows: ' || SQL%ROWCOUNT)\n")
    assert out == ["rows: 2"]


def test_sql_found_and_notfound_outside_a_block(emp):
    out = emp.run("SET FEEDBACK OFF\n"
                  "DELETE FROM emp WHERE id = 99;\n"
                  "EXEC DBMS_OUTPUT.PUT_LINE(CASE WHEN SQL%NOTFOUND "
                  "THEN 'none' ELSE 'some' END)\n")
    assert out == ["none"]


def test_print_of_an_implicit_cursor_attribute(emp):
    out = emp.run("SET FEEDBACK OFF\n"
                  "UPDATE emp SET sal = sal + 1;\n"
                  "PRINT SQL%ROWCOUNT\n")
    assert any("SQL%ROWCOUNT" in line for line in out)
    assert any("3" in line for line in out)


def test_print_sql_found(emp):
    out = emp.run("SET FEEDBACK OFF\n"
                  "UPDATE emp SET sal = sal + 1 WHERE id = 99;\n"
                  "PRINT SQL%FOUND\n")
    assert any("FALSE" in line for line in out)


# ---------------------------------------------------------------------------
# Host operating-system commands
# ---------------------------------------------------------------------------

def test_host_is_refused_rather_than_ignored(session):
    """Silently succeeding would tell a script work happened that did not."""
    with pytest.raises(PlsqlError) as caught:
        session.run("HOST rm -rf /tmp/stage\n")
    assert "does not run host operating-system commands" in str(caught.value)


def test_edit_is_refused_too(session):
    with pytest.raises(PlsqlError) as caught:
        session.run("EDIT\n")
    assert "does not run host" in str(caught.value)


# ---------------------------------------------------------------------------
# AUTOPRINT
# ---------------------------------------------------------------------------

def test_autoprint_is_off_by_default(session):
    out = session.run("VARIABLE n NUMBER\nBEGIN :n := 5; END;\n/\n")
    assert not any("5" in line for line in out)


def test_autoprint_shows_binds_after_a_block(session):
    out = session.run("SET AUTOPRINT ON\nVARIABLE n NUMBER\n"
                      "BEGIN :n := 5; END;\n/\n")
    text = "\n".join(out)
    assert "N" in text and "5" in text


def test_autoprint_shows_binds_after_exec(session):
    out = session.run("SET AUTOPRINT ON\nVARIABLE n NUMBER\nEXEC :n := 99\n")
    assert "99" in "\n".join(out)


def test_autoprint_stays_quiet_after_a_query(session):
    """A query has not touched the binds, so SQL*Plus does not reprint them."""
    out = session.run("SET AUTOPRINT ON\nVARIABLE n NUMBER\n"
                      "BEGIN :n := 5; END;\n/\n"
                      "SELECT 1 AS one FROM dual;\n")
    assert "\n".join(out).count("5") == 1


def test_autoprint_off_does_not_suppress_query_output(session):
    """It once aliased TERMOUT, which silenced every result in the session."""
    out = session.run("SET AUTOPRINT OFF\nSELECT 1 AS one FROM dual;\n")
    assert any("1" in line for line in out)


def test_auto_still_abbreviates_autocommit(session):
    """Adding AUTOPRINT must not make "SET AUTO" ambiguous."""
    session.run("SET AUTO ON\n")
    assert session.run("SHOW AUTOCOMMIT") == ["autocommit 1"]


# ---------------------------------------------------------------------------
# NUMFORMAT
# ---------------------------------------------------------------------------

def test_numformat_applies_to_every_number(session):
    out = session.run("SET FEEDBACK OFF\nSET NUMFORMAT 999,990.00\n"
                      "SELECT 1234.5 AS n, 7 AS small FROM dual;\n")
    text = "\n".join(out)
    assert "1,234.50" in text and "7.00" in text


def test_numformat_leaves_text_alone(session):
    out = session.run("SET FEEDBACK OFF\nSET NUMFORMAT 999,990.00\n"
                      "SELECT 'hello' AS t FROM dual;\n")
    assert "hello" in "\n".join(out)


def test_a_column_format_overrides_numformat(session):
    """The specific instruction wins over the house style."""
    out = session.run("SET FEEDBACK OFF\nSET NUMFORMAT $99,990.00\n"
                      "COLUMN n FORMAT 9999\n"
                      "SELECT 1234.5 AS n, 1234.5 AS other FROM dual;\n")
    text = "\n".join(out)
    assert "1235" in text            # the column's own format
    assert "$1,234.50" in text       # the default, for the other column


def test_numformat_is_off_by_default(session):
    out = session.run("SET FEEDBACK OFF\nSELECT 1234.5 AS n FROM dual;\n")
    assert "1234.5" in "\n".join(out)


# ---------------------------------------------------------------------------
# ECHO
# ---------------------------------------------------------------------------

def echo_script(tmp_path, body, echo=True):
    """Run a script file and return everything it printed."""
    from conftest import Session
    script = tmp_path / "run.sql"
    script.write_text(body)
    session = Session(str(tmp_path / "app.db"))
    try:
        session.interp.script_dir = str(tmp_path)
        if echo:
            session.run("SET ECHO ON\n")
        return session.run("@%s\n" % script)
    finally:
        session.close()


def test_echo_is_off_by_default(tmp_path):
    out = echo_script(tmp_path, "SET FEEDBACK OFF\n"
                                "SELECT 1 AS n FROM dual;\n", echo=False)
    assert not any("SELECT 1" in line for line in out)


def test_echo_shows_each_statement_of_a_script(tmp_path):
    out = echo_script(tmp_path, "SET FEEDBACK OFF\n"
                                "SELECT 1 AS n FROM dual;\n")
    assert any(line.strip() == "SELECT 1 AS n FROM dual;" for line in out)


def test_echo_keeps_comments_and_layout(tmp_path):
    """Taken from the source, so what appears is what was written."""
    out = echo_script(tmp_path, "SET FEEDBACK OFF\n"
                                "-- a comment stays\n"
                                "SELECT 1 AS n FROM dual;\n")
    assert any(line.strip() == "-- a comment stays" for line in out)


def test_echo_shows_a_block_with_its_terminator(tmp_path):
    out = echo_script(tmp_path, "SET FEEDBACK OFF\n"
                                "BEGIN\n  DBMS_OUTPUT.PUT_LINE('x');\nEND;\n/\n")
    text = "\n".join(out)
    assert "BEGIN" in text and "END;" in text and "x" in text


def test_echo_does_not_repeat_the_prompt(session):
    """At the prompt the statement is already on screen, so only scripts
    are echoed -- which is what SQL*Plus does too."""
    session.run("SET ECHO ON\nSET FEEDBACK OFF\n")
    out = session.run("SELECT 1 AS n FROM dual;\n")
    assert not any("SELECT 1" in line for line in out)


# ---------------------------------------------------------------------------
# SQLcl-friendly niceties: SHOW USER prints the current session user by
# name (not the connection banner), DDL hands back the CREATE text that
# built an object.
# ---------------------------------------------------------------------------

def test_show_user_names_the_current_session_user(session):
    """SQL*Plus prints ``USER is "<name>"``; the quoted form is what
    every tutorial writes and what a script that greps for ``USER is``
    already expects.  Not the engine/database banner that
    SHOW CONNECTION hands back."""
    out = session.run("SHOW USER\n")
    assert out == [line for line in out if line.startswith('USER is "')]
    assert out, "SHOW USER produced no output"


def test_ddl_regenerates_a_tables_create_statement(session):
    session.run('CREATE TABLE emp (id NUMBER(7), name VARCHAR2(50));\n')
    out = "\n".join(session.run("DDL emp\n"))
    assert "CREATE TABLE emp" in out
    assert "NUMBER(7)" in out and "VARCHAR2(50)" in out


def test_ddl_hands_back_a_stored_procedures_source(session):
    session.run(
        "CREATE OR REPLACE PROCEDURE say_hi IS\n"
        "BEGIN DBMS_OUTPUT.PUT_LINE('hi'); END say_hi;\n/\n")
    out = "\n".join(session.run("DDL say_hi\n"))
    assert "PROCEDURE say_hi" in out
    assert "DBMS_OUTPUT.PUT_LINE" in out


def test_ddl_on_a_missing_object_errors(session):
    import pytest
    from sqlingpl.errors import PlsqlError
    with pytest.raises(PlsqlError) as info:
        session.run("DDL nosuch\n")
    assert info.value.code == -4043


def test_show_release_is_answered(session):
    """SHOW RELEASE / SHOW VERSION / SHOW SQLCODE etc. report an honest
    value rather than ``unknown SHOW option``, so a SQLcl user coming
    over doesn't trip on the welcome checks."""
    for what, prefix in (("RELEASE", "release"),
                         ("SQLCODE", "sqlcode"),
                         ("VERSION", "sqlingpl"),
                         ("RECYCLEBIN", "recyclebin")):
        out = session.run("SHOW %s\n" % what)
        assert out, "SHOW %s produced nothing" % what
        assert prefix in out[0].lower(), (what, out)
