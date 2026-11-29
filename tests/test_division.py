"""Division, which Oracle does in decimal and SQLite does in integers.

Oracle has no integer division -- 7/2 is 3.5 -- because every number is a
NUMBER.  SQLite divides two integers into an integer and says nothing, which
is the dangerous part: 3 is a plausible answer to a query that silently lost
its fraction.  DuckDB already agrees with Oracle, so it is only SQLite that
is rewritten, and these pin both sides of that.
"""

import pytest

SCHEMA = ("SET FEEDBACK OFF\n"
          "CREATE TABLE nums (a NUMBER, b NUMBER, c NUMBER, s VARCHAR2(20));\n"
          "INSERT INTO nums VALUES (7, 2, 4, 'a/b');\nCOMMIT;\n")


@pytest.fixture
def nums(session):
    session.run(SCHEMA)
    return session


def value(session, expression):
    """The one value of a one-row, one-column query."""
    rows = [line for line in session.run("SELECT %s FROM nums;\n" % expression)
            if line.startswith("|")][1:]
    return rows[0].strip("| ").strip()


@pytest.mark.parametrize("expression,expected", [
    ("7 / 2", "3.5"),                 # literals
    ("a / b", "3.5"),                 # columns
    ("a / 2", "3.5"),                 # one of each
    ("9 / 3", "3"),                   # exact division still reads as a whole number
    ("a + b / c", "7.5"),             # / binds tighter than +, and still does
    ("a / b / c", "0.875"),           # left-associative chain
    ("(a + b) / c", "2.25"),          # a parenthesised left operand
    ("a / b * c", "14"),              # same precedence level, left to right
    ("-a / b", "-3.5"),               # a negated left operand
    ("a / -b", "-3.5"),               # a negated right operand
])
def test_division_is_oracle_division(nums, expression, expected):
    assert value(nums, expression) == expected


def test_a_slash_in_a_string_is_not_division(nums):
    assert value(nums, "s") == "a/b"
    assert value(nums, "'x/y'") == "x/y"


def test_an_optimiser_hint_survives(nums):
    """A hint is a /* comment */. Rewriting its slash would be a syntax error."""
    rows = [line for line in nums.run("SELECT /*+ INDEX(nums) */ a / b FROM nums;\n")
            if line.startswith("|")][1:]
    assert rows[0].strip("| ").strip() == "3.5"


def test_a_comment_is_not_division(nums):
    """A line comment runs to the newline, so it goes after the FROM."""
    rows = [line for line in
            nums.run("SELECT a / b FROM nums; -- halve it, 1/2 of it\n")
            if line.startswith("|")][1:]
    assert rows[0].strip("| ").strip() == "3.5"


def test_division_reaches_a_where_clause(nums):
    rows = nums.run("SELECT a FROM nums WHERE a / b = 3.5;\n")
    assert any(line.startswith("|") and "7" in line for line in rows)


def test_division_reaches_a_virtual_column(nums):
    nums.run("CREATE TABLE vdiv (a NUMBER, b NUMBER,"
             " half NUMBER GENERATED ALWAYS AS (a / b) VIRTUAL);\n")
    nums.run("INSERT INTO vdiv (a, b) VALUES (7, 2);\n")
    rows = [line for line in nums.run("SELECT half FROM vdiv;\n")
            if line.startswith("|")][1:]
    assert rows[0].strip("| ").strip() == "3.5"


def test_an_update_divides_in_decimal(nums):
    nums.run("UPDATE nums SET c = a / b;\n")
    assert value(nums, "c") == "3.5"


def test_duckdb_is_left_alone():
    """DuckDB's / is already Oracle's, so the rewrite must not touch it."""
    from sqlingpl.sql_engine import SqlEngine
    duckdb = pytest.importorskip("duckdb")
    engine = SqlEngine(database=":memory:", engine="duckdb")
    statement = "SELECT a / b FROM t"
    assert engine.rewrite_integer_division(statement) == statement
