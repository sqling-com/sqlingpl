"""Where the error happened.

A runtime error carried an ORA number and a message and nothing else. In a
script of a few thousand lines pasted into the playground that leaves the
reader to find the failing statement by eye -- "table or view does not exist"
says which table, but not which of the ninety statements that mention it.

Syntax errors always said, because the parser knows the position it stopped
at. These are the runtime ones: the line is filled in as the error passes
back out through the statement that raised it, so the innermost statement
wins rather than the BEGIN twenty lines above it.
"""
import pytest

from sqlingpl import Interpreter, PlsqlError


def line_of(source):
    with Interpreter(capture_output=True) as db:
        try:
            db.run_source(source)
        except PlsqlError as exc:
            return exc.line
    return None


def test_a_bare_sql_statement_says_its_line():
    assert line_of("CREATE TABLE a (id NUMBER);\n"
                   "\n"
                   "SELECT * FROM nope;\n") == 3


def test_a_statement_inside_a_block_says_its_own_line():
    """Not the line the block opens on, which is what a caller-level guess
    would give and is useless in a long one."""
    assert line_of("BEGIN\n"
                   "  NULL;\n"
                   "\n"
                   "  INSERT INTO nope VALUES (1);\n"
                   "END;\n/\n") == 4


def test_a_raise_says_its_line():
    assert line_of("BEGIN\n"
                   "  NULL;\n"
                   "  RAISE_APPLICATION_ERROR(-20001, 'boom');\n"
                   "END;\n/\n") == 3


def test_a_statement_nested_in_a_loop_says_its_line():
    assert line_of("BEGIN\n"
                   "  FOR i IN 1..3 LOOP\n"
                   "    NULL;\n"
                   "\n"
                   "    INSERT INTO nope VALUES (1);\n"
                   "  END LOOP;\n"
                   "END;\n/\n") == 5


def test_a_statement_inside_a_procedure_says_its_line():
    assert line_of("CREATE PROCEDURE p IS\n"
                   "BEGIN\n"
                   "  NULL;\n"
                   "  INSERT INTO nope VALUES (1);\n"
                   "END;\n/\n"
                   "BEGIN p; END;\n/\n") == 4


def test_an_error_raised_with_a_line_keeps_it():
    """Filled in only where nothing has said yet. A condition that already
    knows better must not be overwritten on the way out."""
    with Interpreter(capture_output=True) as db:
        try:
            db.run_source("BEGIN\n  RAISE_APPLICATION_ERROR(-20001, 'x');\nEND;\n/\n")
        except PlsqlError as exc:
            first = exc.line
    assert first == 2


def test_the_message_is_unchanged():
    """The line travels beside the message, not inside it: everything that
    matches on ORA numbers and wording keeps working."""
    with Interpreter(capture_output=True) as db:
        try:
            db.run_source("SELECT * FROM nope;\n")
        except PlsqlError as exc:
            assert str(exc).startswith("ORA-00942:")
            assert "line" not in str(exc)
