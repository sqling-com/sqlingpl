"""Substitution variables and SPOOL."""

import os

import pytest

from sqlingpl.errors import PlsqlError

SCHEMA = """
CREATE TABLE emp (deptno INTEGER, ename VARCHAR2(20), sal NUMBER);
INSERT INTO emp VALUES (10,'CLARK',2450);
INSERT INTO emp VALUES (10,'KING',5000);
INSERT INTO emp VALUES (20,'SMITH',800);
"""


# Substitution is the feature these tests exercise, so each one opts in to
# ``SET DEFINE ON``.  The engine's default is OFF (SQL*Plus-style ``&``
# expansion is useful at a terminal; it stops a scripted seed dead on the
# first ``AT&T`` in a VARCHAR2 literal), so a test that measures what
# ``&name`` does has to turn it on.  Done via a fixture rather than a
# per-test prelude so a future shape change (session.sql_prelude, say)
# touches one line.
@pytest.fixture(autouse=True)
def _define_on(session):
    session.run("SET DEFINE ON\n")


@pytest.fixture
def emp(session):
    session.run("SET FEEDBACK OFF\nSET DEFINE ON\n" + SCHEMA)
    return session


def answers(session, *values):
    """Feed the prompt from a script instead of a terminal."""
    queue = list(values)
    session.interp.substitutor.prompt_fn = lambda prompt, hide: queue.pop(0)
    return session


# ---------------------------------------------------------------------------
# DEFINE and expansion
# ---------------------------------------------------------------------------

def test_define_is_off_by_default(request):
    """Fresh engine: ``&`` in a VARCHAR2 literal is text, not a prompt.

    SQL*Plus defaults DEFINE ON (& is a substitution variable prefix),
    which is right at a terminal where the operator can answer a
    prompt.  Scripts loaded as seeds -- an exp dump embeds ``AT&T``,
    ``R&D`` and friends in notes columns -- stop dead on the first
    ampersand with ORA-02000.  So we flip the default: DEFINE OFF out
    of the box, SET DEFINE ON opts in.  This test runs on a fresh
    session, bypassing the autouse fixture that turns substitution on
    for everything else in this file."""
    # Autouse fixtures still run for this test; build a fresh session
    # directly so DEFINE is at the engine default.
    from conftest import Session
    sess = Session()
    out = sess.run("CREATE TABLE t (v VARCHAR2(50));\n"
                   "INSERT INTO t VALUES ('AT&T is a company');\n"
                   "SELECT v FROM t;\n")
    assert any("AT&T is a company" in line for line in out)


def test_define_then_substitute(emp):
    out = emp.run("DEFINE dept = 20\n"
                  "SELECT ename FROM emp WHERE deptno = &dept;\n")
    assert any("SMITH" in line for line in out)


def test_substitution_inside_a_string_literal(session):
    out = session.run("DEFINE who = world\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('hello &who'); END;\n/\n")
    assert out == ["hello world"]


def test_a_definition_can_supply_any_fragment(emp):
    # Substitution is textual, so a variable can carry a whole predicate.
    out = emp.run("DEFINE filter = \"deptno = 10 AND sal > 3000\"\n"
                  "SELECT ename FROM emp WHERE &filter;\n")
    assert any("KING" in line for line in out)
    assert not any("CLARK" in line for line in out)


def test_quotes_are_stripped_from_a_definition(session):
    out = session.run("DEFINE label = 'Sales Report'\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('&label'); END;\n/\n")
    assert out == ["Sales Report"]


def test_a_trailing_dot_terminates_the_name(session):
    out = session.run("DEFINE base = report\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('&base..txt'); END;\n/\n")
    assert out == ["report.txt"]


def test_undefine(session):
    session.run("DEFINE x = 1\nUNDEFINE x\n")
    assert session.interp.substitutor.get("x") is None


def test_define_lists_the_variables(session):
    out = session.run("DEFINE a = 1\nDEFINE b = two\nDEFINE\n")
    assert 'DEFINE A = "1"' in out
    assert 'DEFINE B = "two"' in out


def test_define_one_shows_just_that_one(session):
    assert session.run("DEFINE a = 1\nDEFINE a\n") == ['DEFINE A = "1"']


def test_showing_an_undefined_symbol_is_an_error(session):
    with pytest.raises(PlsqlError) as info:
        session.run("DEFINE nope\n")
    assert "undefined" in str(info.value)


# ---------------------------------------------------------------------------
# Prompting
# ---------------------------------------------------------------------------

def test_an_undefined_reference_prompts(session):
    answers(session, "world")
    out = session.run("BEGIN DBMS_OUTPUT.PUT_LINE('hello &who'); END;\n/\n")
    assert out == ["hello world"]


def test_single_ampersand_does_not_remember(session):
    answers(session, "first", "second")
    out = session.run("BEGIN DBMS_OUTPUT.PUT_LINE('&a'); END;\n/\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('&a'); END;\n/\n")
    assert out == ["first", "second"]


def test_double_ampersand_remembers(session):
    answers(session, "once")
    out = session.run("BEGIN DBMS_OUTPUT.PUT_LINE('&&a'); END;\n/\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('&a'); END;\n/\n")
    assert out == ["once", "once"]
    assert session.interp.substitutor.get("a") == "once"


def test_accept_with_a_prompt(session):
    answers(session, "42")
    out = session.run("ACCEPT n PROMPT 'How many? '\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('got &n'); END;\n/\n")
    assert out == ["got 42"]


def test_accept_falls_back_to_its_default(session):
    answers(session, "")
    out = session.run("ACCEPT n DEFAULT 7 PROMPT 'How many? '\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('&n'); END;\n/\n")
    assert out == ["7"]


def test_prompting_without_a_terminal_is_an_error(session):
    # Better than hanging on input that will never come.
    with pytest.raises(PlsqlError) as info:
        session.run("BEGIN DBMS_OUTPUT.PUT_LINE('&nope'); END;\n/\n")
    assert "cannot prompt" in str(info.value)


# ---------------------------------------------------------------------------
# Positional parameters
# ---------------------------------------------------------------------------

def test_positional_parameters(emp):
    emp.interp.substitutor.set_positional(["10"])
    out = emp.run("SELECT ename FROM emp WHERE deptno = &1;\n")
    assert any("CLARK" in line for line in out)


def test_a_positional_prompts_like_any_other_reference(session):
    answers(session, "20")
    out = session.run("BEGIN DBMS_OUTPUT.PUT_LINE('dept &1'); END;\n/\n")
    assert out == ["dept 20"]


def test_a_missing_positional_names_itself_when_it_cannot_prompt(session):
    with pytest.raises(PlsqlError) as info:
        session.run("BEGIN DBMS_OUTPUT.PUT_LINE('&1'); END;\n/\n")
    assert "&1" in str(info.value)


def test_define_expands_its_right_hand_side(session):
    # "DEFINE dept = &1" is how a positional parameter becomes a named one.
    session.interp.substitutor.set_positional(["10"])
    out = session.run("DEFINE dept = &1\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('&dept'); END;\n/\n")
    assert out == ["10"]
    assert session.interp.substitutor.get("dept") == "10"


# ---------------------------------------------------------------------------
# SET DEFINE / ESCAPE / VERIFY
# ---------------------------------------------------------------------------

def test_set_define_off(session):
    # These settings govern the substitution pass itself, so they must take
    # effect there rather than when the statement later runs.
    out = session.run("SET DEFINE OFF\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('AT&T and &Jerry'); END;\n/\n")
    assert out == ["AT&T and &Jerry"]


def test_set_define_off_with_trailing_semicolon(session):
    # Real Oracle scripts often end ``SET DEFINE OFF;`` with a semicolon,
    # even though SQL*Plus itself does not require one.  The
    # substitution pre-processor used to hand the ``;`` on as part of
    # the argument, which failed the "ON, OFF or a single character"
    # check.  Regression: SET DEFINE / VERIFY / ESCAPE tolerate the semi.
    out = session.run("SET DEFINE OFF;\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('AT&T'); END;\n/\n")
    assert out == ["AT&T"]


def test_set_verify_and_escape_tolerate_trailing_semicolon(session):
    # Same argument as SET DEFINE OFF ; -- these three settings all run
    # through the substitution pre-processor and must all strip a trailing
    # ``;`` before parsing their value.
    session.run("SET VERIFY OFF;\nSET ESCAPE ON;\n")
    out = session.run("BEGIN DBMS_OUTPUT.PUT_LINE('literal \\&dept'); END;\n/\n")
    assert out == ["literal &dept"]


def test_set_scan_off_is_an_alias_for_set_define_off(session):
    # SCAN is SQL*Plus's older name for DEFINE; both toggle substitution.
    # Ported scripts still say SET SCAN OFF and expect the same behaviour.
    out = session.run("SET SCAN OFF\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('AT&T and &Jerry'); END;\n/\n")
    assert out == ["AT&T and &Jerry"]


def test_set_scan_on_re_enables_substitution(session):
    session.run("SET SCAN OFF\nSET SCAN ON\nDEFINE who = world\n")
    out = session.run("BEGIN DBMS_OUTPUT.PUT_LINE('&who'); END;\n/\n")
    assert out == ["world"]


def test_set_define_to_another_character(session):
    out = session.run("SET DEFINE #\nDEFINE who = you\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('&literal #who'); END;\n/\n")
    assert out == ["&literal you"]


def test_set_escape(session):
    out = session.run("SET ESCAPE ON\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('literal \\&dept'); END;\n/\n")
    assert out == ["literal &dept"]


def test_set_verify_shows_the_rewrite(session):
    out = session.run("SET VERIFY ON\nDEFINE n = 1\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE(&n); END;\n/\n")
    assert any(line.startswith("old:") for line in out)
    assert any(line.startswith("new:") for line in out)


def test_a_bare_ampersand_is_left_alone(session):
    out = session.run("BEGIN DBMS_OUTPUT.PUT_LINE('a & b'); END;\n/\n")
    assert out == ["a & b"]


def test_show_define_reports_the_setting(session):
    assert session.run("SHOW DEFINE\n") == ['define "&"']


def test_line_numbers_survive_a_consumed_directive(session):
    # DEFINE lines are blanked, not removed, so an error still points at the
    # line the user actually wrote.
    from sqlingpl.errors import PlsqlSyntaxError
    with pytest.raises(PlsqlSyntaxError) as info:
        session.run("DEFINE a = 1\nDEFINE b = 2\nBEGIN x := ; END;\n/\n")
    assert info.value.line == 3


# ---------------------------------------------------------------------------
# SPOOL
# ---------------------------------------------------------------------------

def test_spool_writes_to_the_file_and_the_screen(emp, tmp_path):
    path = str(tmp_path / "report.lst")
    out = emp.run("SPOOL %s\nSELECT ename FROM emp WHERE deptno = 20;\n"
                  "SPOOL OFF\n" % path)
    assert any("SMITH" in line for line in out), "should still reach the screen"
    with open(path) as handle:
        assert "SMITH" in handle.read()


def test_spool_off_stops_capturing(emp, tmp_path):
    path = str(tmp_path / "report.lst")
    emp.run("SPOOL %s\n"
            "BEGIN DBMS_OUTPUT.PUT_LINE('inside'); END;\n/\n"
            "SPOOL OFF\n"
            "BEGIN DBMS_OUTPUT.PUT_LINE('outside'); END;\n/\n" % path)
    with open(path) as handle:
        text = handle.read()
    assert "inside" in text
    assert "outside" not in text


def test_spool_captures_dbms_output_too(session, tmp_path):
    path = str(tmp_path / "out.lst")
    session.run("SPOOL %s\n"
                "BEGIN DBMS_OUTPUT.PUT_LINE('from plsql'); END;\n/\n"
                "SPOOL OFF\n" % path)
    with open(path) as handle:
        assert "from plsql" in handle.read()


def test_spool_defaults_the_extension(session, tmp_path):
    path = str(tmp_path / "noext")
    session.run("SPOOL %s\nSPOOL OFF\n" % path)
    assert os.path.exists(path + ".lst")


def test_spool_append(session, tmp_path):
    path = str(tmp_path / "a.lst")
    session.run("SPOOL %s\nBEGIN DBMS_OUTPUT.PUT_LINE('one'); END;\n/\n"
                "SPOOL OFF\n" % path)
    session.run("SPOOL %s APPEND\nBEGIN DBMS_OUTPUT.PUT_LINE('two'); END;\n/\n"
                "SPOOL OFF\n" % path)
    with open(path) as handle:
        text = handle.read()
    assert "one" in text and "two" in text


def test_spool_replace_truncates(session, tmp_path):
    path = str(tmp_path / "r.lst")
    session.run("SPOOL %s\nBEGIN DBMS_OUTPUT.PUT_LINE('one'); END;\n/\n"
                "SPOOL OFF\n" % path)
    session.run("SPOOL %s\nBEGIN DBMS_OUTPUT.PUT_LINE('two'); END;\n/\n"
                "SPOOL OFF\n" % path)
    with open(path) as handle:
        text = handle.read()
    assert "one" not in text and "two" in text


def test_show_spool(session, tmp_path):
    assert session.run("SHOW SPOOL\n") == ["not spooling"]
    path = str(tmp_path / "s.lst")
    out = session.run("SPOOL %s\nSHOW SPOOL\n" % path)
    assert any("spooling to" in line for line in out)
    session.run("SPOOL OFF\n")


def test_an_unwritable_spool_path_is_reported(session):
    with pytest.raises(PlsqlError) as info:
        session.run("SPOOL /nonexistent-dir/x.lst\n")
    assert "cannot spool" in str(info.value)


def test_closing_the_session_closes_the_spool(session, tmp_path):
    path = str(tmp_path / "c.lst")
    session.run("SPOOL %s\nBEGIN DBMS_OUTPUT.PUT_LINE('x'); END;\n/\n" % path)
    session.interp.close()
    with open(path) as handle:
        assert "x" in handle.read()


def test_prompt_keeps_text_after_a_double_dash(session):
    # The lexer reads "--" as a comment; PROMPT must take its line from the
    # source instead, or the message is silently truncated.
    assert session.run("PROMPT total -- including tax\n") == \
        ["total -- including tax"]


def test_prompt_expands_variables(session):
    assert session.run("DEFINE d = 10\nPROMPT dept &d report\n") == \
        ["dept 10 report"]


def test_substitution_applies_inside_comments(session):
    # Faithful to SQL*Plus, and a known trap: a reference in a comment is
    # still a reference.
    answers(session, "x")
    session.run("-- a comment mentioning &undefined_thing\nBEGIN NULL; END;\n/\n")


# ---------------------------------------------------------------------------
# REM / REMARK
# ---------------------------------------------------------------------------

def test_rem_comments_out_the_line(session):
    assert session.run("REM this is a note\n") == []


def test_every_documented_abbreviation_works(session):
    for word in ("REM", "REMA", "REMAR", "REMARK"):
        assert session.run("%s a note\n" % word) == []
        assert session.run("%s a note\n" % word.lower()) == []


def test_rem_takes_the_whole_line_whatever_is_in_it(session):
    """Punctuation that would otherwise end a statement or start a comment."""
    session.run("REM a heading; with -- and ' and ) in it\n")
    assert session.run("SET FEEDBACK OFF\nBEGIN NULL; END;\n/\n") == []


def test_rem_is_not_scanned_for_substitution_variables(session):
    """An "&" in prose is an "&", not a prompt -- REM is dropped first."""
    assert session.run("REM Ben & Jerry's\n") == []


def test_rem_keeps_the_line_numbering(session):
    """Blanked lines are kept, so an error still names the right line."""
    with pytest.raises(PlsqlError) as caught:
        session.run("REM one\nREM two\nREM three\n"
                    "BEGIN\n  no_such_proc();\nEND;\n/\n")
    assert caught.value.line == 5


def test_a_word_beginning_with_rem_is_not_a_comment(session):
    """A column called "remarks" at the start of a line is still SQL."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id INTEGER, remarks VARCHAR2(20));\n"
                "INSERT INTO t VALUES (1,'note');\n")
    out = session.run("SELECT id,\n  remarks\nFROM t;\n")
    assert any("note" in line for line in out)


def test_rem_must_be_separated_from_what_follows(session):
    """"REMfoo" is an identifier, not a comment -- the whole word must match."""
    substitutor = session.interp.substitutor
    for kept in ("REMfoo", "REMARKS = 1", "REM;", "REM-- x", "rem(1) := 5;"):
        assert substitutor.preprocess(kept).strip() == kept
    for dropped in ("REM foo", "REM\tfoo", "   REM foo", "REM"):
        assert substitutor.preprocess(dropped).strip() == ""


def test_an_assignment_to_a_variable_called_rem_is_not_a_comment(session):
    """Dropping it would change the result and say nothing about it."""
    out = session.run("SET FEEDBACK OFF\n"
                      "DECLARE rem NUMBER := 0;\n"
                      "BEGIN\n  rem := 42;\n"
                      "  DBMS_OUTPUT.PUT_LINE('rem is ' || rem);\nEND;\n/\n")
    assert out == ["rem is 42"]


def test_a_rem_divider_line_still_comments(session):
    """"=" is not treated as code: REM ===== is how scripts draw a rule."""
    assert session.run("REM ==========================\n") == []
    assert session.run("REM = starts with an equals\n") == []


# ---------------------------------------------------------------------------
# Line commands versus multi-line string literals
# ---------------------------------------------------------------------------

def test_a_literal_may_continue_onto_a_line_that_looks_like_a_command(session):
    """Oracle's own HR comments do this:

        COMMENT ON COLUMN emp.department_id IS '... foreign key to
        column of the departments table'

    The second line begins with COLUMN.  Read line by line, that is a report
    command, and requoting its "arguments" breaks the literal it belongs to.
    """
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (x VARCHAR2(200));\n"
                "INSERT INTO t VALUES ('foreign key to department_id\n"
                "column of the departments table');\n")
    out = "\n".join(session.run("SELECT x FROM t;\n"))
    assert "column of the departments table" in out


@pytest.mark.parametrize("word", ["rem", "column", "break", "compute",
                                  "set feedback on", "define x = 1", "--"])
def test_no_line_command_is_recognised_inside_a_literal(session, word):
    session.run("SET FEEDBACK OFF\nCREATE TABLE t (x VARCHAR2(200));\n")
    session.run("INSERT INTO t VALUES ('first\n%s\nlast');\n" % word)
    out = "\n".join(session.run("SELECT x FROM t;\n"))
    assert "first" in out and "last" in out


def test_an_escaped_quote_does_not_end_the_literal(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE t (x VARCHAR2(100));\n"
                "INSERT INTO t VALUES ('it''s fine\ncolumn two');\n")
    out = "\n".join(session.run("SELECT x FROM t;\n"))
    assert "it's fine" in out and "column two" in out


def test_a_command_after_the_literal_closes_is_still_a_command(session):
    """The tracking has to end where the literal does."""
    session.run("SET FEEDBACK OFF\nCREATE TABLE t (x VARCHAR2(100));\n"
                "INSERT INTO t VALUES ('one\ntwo');\n")
    out = session.run("COLUMN x FORMAT A8\nSELECT x FROM t;\n")
    assert not any(line.startswith("+") for line in out)   # report layout
