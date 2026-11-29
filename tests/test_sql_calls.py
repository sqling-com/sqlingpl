"""Calling the session's own PL/SQL functions from a SQL statement.

Oracle lets a query call a stored function as if it were built in. Neither
engine underneath knows the package, and SQLite cannot even parse the call:
it reads ``a.b(...)`` as a qualified name followed by a bracket and stops at
the bracket, so the statement fails with a syntax error rather than "no such
function". A bare call parses and resolves to nothing.

The risk in fixing it is not that a call fails -- it is that a name SQL
already owns gets taken over, so a query that has always meant the built-in
quietly starts meaning something else. Most of what is pinned here is that
*not* happening.
"""

import pytest

from conftest import ENGINE
from sqlingpl.errors import PlsqlError

# SQLite only, and by design rather than by omission. Registering a function
# on a SQLite connection needs nothing but a name and a callable; DuckDB wants
# the parameter and return types up front and has no variadic form, so there
# is no signature to register a PL/SQL function under from here -- one with a
# default is legitimately called with two arguments in one query and three in
# the next. On DuckDB these statements fail as they always have, which is the
# honest outcome, so the tests that would claim otherwise do not run.
pytestmark = pytest.mark.skipif(
    ENGINE == "duckdb", reason="calling PL/SQL from SQL is SQLite-only")

SCHEMA = """SET FEEDBACK OFF
CREATE TABLE t (pk NUMBER, name VARCHAR2(20));
INSERT INTO t VALUES (1, 'one');
INSERT INTO t VALUES (2, 'two');
COMMIT;
CREATE OR REPLACE FUNCTION double_it(p NUMBER) RETURN NUMBER IS
BEGIN RETURN p * 2; END;
/
CREATE OR REPLACE FUNCTION with_default(p NUMBER, q NUMBER DEFAULT 10)
RETURN NUMBER IS
BEGIN RETURN p + q; END;
/
CREATE OR REPLACE PROCEDURE not_a_function(p NUMBER) IS
BEGIN NULL; END;
/
CREATE OR REPLACE PACKAGE pkg_a AS
  FUNCTION get_name(p NUMBER) RETURN VARCHAR2;
END;
/
CREATE OR REPLACE PACKAGE BODY pkg_a AS
  FUNCTION get_name(p NUMBER) RETURN VARCHAR2 IS
  BEGIN RETURN 'A' || p; END;
END;
/
CREATE OR REPLACE PACKAGE pkg_b AS
  FUNCTION get_name(p NUMBER) RETURN VARCHAR2;
END;
/
CREATE OR REPLACE PACKAGE BODY pkg_b AS
  FUNCTION get_name(p NUMBER) RETURN VARCHAR2 IS
  BEGIN RETURN 'B' || p; END;
END;
/
"""


@pytest.fixture
def calls(session):
    session.run(SCHEMA)
    return session


def values(session, sql):
    """The one column of a query, row by row."""
    out = [line for line in session.run(sql + "\n") if line.startswith("|")][1:]
    return [line.split("|")[1].strip() for line in out]


# ------------------------------------------------------------ the call itself

def test_a_bare_function_is_callable(calls):
    assert values(calls, "SELECT double_it(pk) FROM t ORDER BY pk;") == ["2", "4"]


def test_a_packaged_function_is_callable(calls):
    """`pkg.fn(x)` -- the form SQLite cannot even lex."""
    assert values(calls, "SELECT pkg_a.get_name(pk) FROM t ORDER BY pk;") == [
        "A1", "A2"]


def test_a_schema_qualified_packaged_function_is_callable(calls):
    """A module written against one schema, run against this one. The
    interpreter's packages are not schema-scoped, so the prefix is ignored
    rather than being a reason to fail."""
    assert values(calls, "SELECT purch.pkg_a.get_name(pk) FROM t ORDER BY pk;") == [
        "A1", "A2"]


def test_two_packages_with_the_same_function_name_stay_apart(calls):
    """The registered name carries both parts. Flattened to `get_name`, one
    package would answer for the other and the rows would look fine."""
    assert values(calls, "SELECT pkg_a.get_name(pk) FROM t ORDER BY pk;") == [
        "A1", "A2"]
    assert values(calls, "SELECT pkg_b.get_name(pk) FROM t ORDER BY pk;") == [
        "B1", "B2"]


def test_a_call_in_a_where_clause(calls):
    assert values(calls, "SELECT pk FROM t WHERE double_it(pk) = 4;") == ["2"]


def test_a_call_in_an_order_by(calls):
    assert values(calls, "SELECT pk FROM t ORDER BY double_it(pk) DESC;") == [
        "2", "1"]


def test_a_call_nested_in_another_expression(calls):
    assert values(calls, "SELECT double_it(pk) + 1 FROM t ORDER BY pk;") == [
        "3", "5"]


def test_a_call_whose_argument_is_a_call(calls):
    assert values(calls, "SELECT double_it(double_it(pk)) FROM t ORDER BY pk;") == [
        "4", "8"]


def test_a_function_with_a_default_can_be_called_either_way(calls):
    """SQLite is told the function takes any number of arguments, because
    the same name is legitimately called with one here and two there."""
    assert values(calls, "SELECT with_default(pk) FROM t ORDER BY pk;") == [
        "11", "12"]
    assert values(calls, "SELECT with_default(pk, 100) FROM t ORDER BY pk;") == [
        "101", "102"]


def test_a_text_return_comes_back_as_text(calls):
    assert values(calls, "SELECT pkg_a.get_name(1) FROM t WHERE pk = 1;") == ["A1"]


def test_an_update_may_call_one_too(calls):
    calls.run("UPDATE t SET name = pkg_a.get_name(pk) WHERE pk = 1;\n")
    assert values(calls, "SELECT name FROM t WHERE pk = 1;") == ["A1"]


# --------------------------------------------------- what is left alone

def test_a_builtin_is_not_taken_over(calls):
    """A PL/SQL function named LENGTH must not shadow the engine's: a query
    that has always meant the built-in has to go on meaning it."""
    calls.run("CREATE OR REPLACE FUNCTION length(p VARCHAR2) RETURN NUMBER IS\n"
              "BEGIN RETURN 999; END;\n/\n")
    assert values(calls, "SELECT length(name) FROM t ORDER BY pk;") == ["3", "3"]


def test_an_oracle_function_sqlingpl_supplies_is_not_taken_over(calls):
    calls.run("CREATE OR REPLACE FUNCTION nvl(a VARCHAR2, b VARCHAR2)"
              " RETURN VARCHAR2 IS\nBEGIN RETURN 'HIJACKED'; END;\n/\n")
    assert values(calls, "SELECT NVL(name, 'x') FROM t WHERE pk = 1;") == ["one"]


def test_a_procedure_is_not_callable_from_sql(calls):
    """It returns nothing, so it cannot appear in an expression. The
    statement fails as it always did rather than being rewritten into
    something that runs."""
    with pytest.raises(PlsqlError):
        calls.run("SELECT not_a_function(pk) FROM t;\n")


def test_a_name_that_is_not_a_function_is_left_alone(calls):
    """`t.pk` is a column; a bracket after a name does not make it a call,
    and nothing in the module answers to it anyway."""
    assert values(calls, "SELECT pk FROM t WHERE pk IN (1) ORDER BY pk;") == ["1"]


def test_a_call_in_a_literal_is_text(calls):
    assert values(calls, "SELECT 'pkg_a.get_name(1)' FROM t WHERE pk = 1;") == [
        "pkg_a.get_name(1)"]


def test_a_call_in_a_comment_is_prose(calls):
    assert values(calls, "SELECT pk FROM t WHERE pk = 1"
                         " -- pkg_a.get_name(9)\n;") == ["1"]


def test_a_statement_naming_nothing_is_untouched(calls):
    assert values(calls, "SELECT pk FROM t ORDER BY pk;") == ["1", "2"]


def test_an_unresolved_dotted_call_stubs_to_null(calls):
    """Dotted package.function calls that cannot be resolved (the
    package isn't loaded -- a DDL-only import from Oracle where the
    packages ship separately) get a NULL-returning stub so a CREATE
    VIEW that references the function can still be created.  Better
    than refusing the whole statement.  Bare unresolved names still
    reach the engine as-is -- they're more likely column references
    than misspelled functions.
    """
    out = calls.run("SELECT no_such_pkg.f(pk) FROM t ORDER BY pk;\n")
    # SCHEMA fixture sets FEEDBACK OFF, so no row-count line.  The
    # returned grid has two data rows -- both empty cells because the
    # stub answers NULL.  What matters is that the statement ran and
    # produced rows.
    data_rows = [line for line in out
                 if line.startswith("|") and "__plsql" not in line]
    assert len(data_rows) == 2


# ------------------------------------------------ alongside the other rewrites

def test_a_call_survives_the_outer_join_rewrite(calls):
    """Both rewrites touch the same statement: the call is made callable,
    then a predicate moves into an ON. The call has to come through as
    written wherever it lands."""
    calls.run("CREATE TABLE u (pk NUMBER, note VARCHAR2(20));\n"
              "INSERT INTO u VALUES (1, 'has one');\nCOMMIT;\n")
    assert values(calls, "SELECT pkg_a.get_name(t.pk) FROM t, u"
                         " WHERE t.pk = u.pk (+) ORDER BY t.pk;") == ["A1", "A2"]


# ------------------------------------------- a function that queries as well

def test_a_function_may_run_sql_of_its_own(calls):
    """Looking something up is the commonest thing a stored function does,
    and it is the case that nearly did not work: the inner statement cannot
    share the cursor the outer query is still stepping through, which sqlite3
    refuses outright ("Recursive use of cursors not allowed")."""
    calls.run("CREATE TABLE lookup (pk NUMBER, label VARCHAR2(20));\n"
              "INSERT INTO lookup VALUES (1, 'ONE');\n"
              "INSERT INTO lookup VALUES (2, 'TWO');\nCOMMIT;\n"
              "CREATE OR REPLACE FUNCTION label_of(p NUMBER) RETURN VARCHAR2 IS\n"
              "  v VARCHAR2(20);\n"
              "BEGIN SELECT label INTO v FROM lookup WHERE pk = p; RETURN v; END;\n/\n")
    assert values(calls, "SELECT label_of(pk) FROM t ORDER BY pk;") == ["ONE", "TWO"]


def test_a_packaged_function_may_query_too(calls):
    calls.run("CREATE TABLE lookup (pk NUMBER, label VARCHAR2(20));\n"
              "INSERT INTO lookup VALUES (1, 'ONE');\n"
              "INSERT INTO lookup VALUES (2, 'TWO');\nCOMMIT;\n"
              "CREATE OR REPLACE PACKAGE pkg_look AS\n"
              "  FUNCTION label_of(p NUMBER) RETURN VARCHAR2;\nEND;\n/\n"
              "CREATE OR REPLACE PACKAGE BODY pkg_look AS\n"
              "  FUNCTION label_of(p NUMBER) RETURN VARCHAR2 IS v VARCHAR2(20);\n"
              "  BEGIN SELECT label INTO v FROM lookup WHERE pk = p; RETURN v; END;\n"
              "END;\n/\n")
    assert values(calls, "SELECT pkg_look.label_of(pk) FROM t ORDER BY pk;") == [
        "ONE", "TWO"]


def test_the_outer_query_is_unaffected_by_the_inner_one(calls):
    """The inner statement must not commit, roll back, or otherwise disturb
    the transaction the outer statement belongs to."""
    calls.run("CREATE TABLE lookup (pk NUMBER, label VARCHAR2(20));\n"
              "INSERT INTO lookup VALUES (1, 'ONE');\nCOMMIT;\n"
              "CREATE OR REPLACE FUNCTION label_of(p NUMBER) RETURN VARCHAR2 IS\n"
              "  v VARCHAR2(20);\n"
              "BEGIN SELECT label INTO v FROM lookup WHERE pk = p; RETURN v; END;\n/\n")
    calls.run("INSERT INTO t VALUES (3, 'three');\n")      # uncommitted
    assert values(calls, "SELECT label_of(1) FROM t WHERE pk = 3;") == ["ONE"]
    calls.run("ROLLBACK;\n")
    assert values(calls, "SELECT COUNT(*) FROM t;") == ["2"]
