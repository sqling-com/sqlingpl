"""Oracle's two-argument REPLACE.

REPLACE(x, y) strips y out of x. Neither target engine has it -- SQLite is
strict-three-arg and DuckDB refuses to overload a built-in with a user macro
of the same name -- so a text rewrite before execute is the honest home.
Report code carries it constantly, notably ``REPLACE(text, chr(10))`` to
strip newlines out of PL/SQL source.
"""
import pytest

from sqlingpl import Interpreter, PlsqlError
from sqlingpl.sql_engine import rewrite_replace_two_arg


# ------------------------------------------------------------ the rewrite

@pytest.mark.parametrize("before,after", [
    ("SELECT REPLACE(nm, ',') FROM t",
     "SELECT REPLACE(nm,  ',', '') FROM t"),
    ("SELECT REPLACE(a, b, c) FROM t",
     # Three arguments already, but either of the last two could be NULL.
     "SELECT REPLACE(a, COALESCE(b, ''), COALESCE(c, '')) FROM t"),
    ("SELECT REPLACE(REPLACE(nm, ','), ';') FROM t",
     "SELECT REPLACE(REPLACE(nm,  ',', ''),  ';', '') FROM t"),
    ("SELECT 'x' || REPLACE(nm, ',') || 'y' FROM t",
     "SELECT 'x' || REPLACE(nm,  ',', '') || 'y' FROM t"),
    ("SELECT REPLACE(nm, CASE WHEN x=1 THEN ',' ELSE ';' END) FROM t",
     # A search that could be NULL reads as '' (Oracle), not as NULL.
     "SELECT REPLACE(nm, COALESCE(CASE WHEN x=1 THEN ',' ELSE ';' END, ''), '') FROM t"),
])
def test_the_rewrite_shape(before, after):
    assert rewrite_replace_two_arg(before) == after


def test_a_call_inside_a_string_literal_is_left_alone():
    """A query whose *data* contains the text ``REPLACE(x, y)`` must not have
    that text mangled -- the rewrite is about calls, not literals."""
    before = "SELECT nm FROM t WHERE nm = 'REPLACE(x, y)'"
    assert rewrite_replace_two_arg(before) == before


def test_an_escaped_quote_in_a_literal_does_not_confuse_the_scanner():
    """``'it''s'`` is one string with an embedded apostrophe, not two adjacent
    strings. Getting this wrong flips ``in_string`` and every REPLACE after it
    is either wrongly rewritten or wrongly skipped."""
    before = "SELECT REPLACE('it''s', ',') FROM t"
    assert rewrite_replace_two_arg(before) == "SELECT REPLACE('it''s',  ',', '') FROM t"


def test_a_call_after_a_literal_containing_replace_is_rewritten():
    """The scanner has to leave the literal behind, not stop at it."""
    before = "SELECT REPLACE(a, ',') FROM (SELECT nm||'REPLACE(z)' AS a FROM t)"
    after = rewrite_replace_two_arg(before)
    assert "REPLACE(a,  ',', '')" in after


def test_a_word_ending_in_replace_is_not_mistaken_for_a_call():
    """Guarded by the (?<![\\w.]) lookbehind. ``xreplace(a, b)`` is a
    different function that happens to end in the letters."""
    before = "SELECT xreplace(a, b) FROM t"
    assert rewrite_replace_two_arg(before) == before


def test_unbalanced_parentheses_pass_through_unchanged():
    """A truncated query is the caller's problem, not the rewriter's."""
    before = "SELECT REPLACE(nm, "
    assert rewrite_replace_two_arg(before) == before


# --------------------------------------------- through the interpreter

@pytest.fixture
def db():
    interp = Interpreter(database=":memory:", capture_output=True)
    interp.run_source("CREATE TABLE t (nm VARCHAR2(30));\n"
                      "INSERT INTO t VALUES ('a,b;c');\n")
    interp.take_output()
    yield interp
    interp.close()


def _value(db, expression):
    db.run_source("SET SERVEROUTPUT ON\nBEGIN DBMS_OUTPUT.PUT_LINE(%s); END;\n/\n"
                  % expression)
    return db.take_output()[-1].strip()


def test_two_arg_strips_the_needle(db):
    assert _value(db, "REPLACE('hi'||chr(10)||'there', chr(10))") == "hithere"


def test_three_arg_still_works(db):
    """The whole reason to rewrite in text: DuckDB would refuse to shadow the
    native three-argument REPLACE with a user macro. The rewrite leaves any
    three-argument call as it was."""
    assert _value(db, "REPLACE('hello', 'l', 'X')") == "heXXo"


def test_a_chain_of_two_arg_replaces_removes_each(db):
    db.run_source("SELECT REPLACE(REPLACE(nm, ','), ';') FROM t;\n")
    lines = [l for l in db.take_output() if 'abc' in l]
    assert lines, "expected 'abc' in output"


def test_a_null_search_or_replacement_reads_as_empty():
    # Oracle: REPLACE('a[X]c', '[X]', NULL) is 'ac' and REPLACE(t, NULL, 'z') is t.
    # SQLite and Postgres return NULL for both -- a template filled field by
    # field came back empty as soon as one field was.
    from sqlingpl.interpreter import Interpreter
    interp = Interpreter(":memory:", capture_output=True)
    assert interp.query("SELECT REPLACE('a[X]c', '[X]', NULL), REPLACE('a[X]c', NULL, 'z'), "
                        "REPLACE(NULL, 'x', 'y') FROM dual")[1] == [("ac", "a[X]c", None)]
