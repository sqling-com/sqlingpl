"""Procedures, functions, packages, and exception handling."""

import pytest

from sqlingpl.errors import PlsqlError


# ---------------------------------------------------------------------------
# Nested subprograms
# ---------------------------------------------------------------------------

def test_nested_function(session):
    out = session.block("DBMS_OUTPUT.PUT_LINE(double(21));", """
        FUNCTION double(n NUMBER) RETURN NUMBER IS
        BEGIN RETURN n * 2; END;
    """)
    assert out == ["42"]


def test_nested_procedure(session):
    out = session.block("say('hi'); say('again');", """
        PROCEDURE say(t VARCHAR2) IS
        BEGIN DBMS_OUTPUT.PUT_LINE(t); END;
    """)
    assert out == ["hi", "again"]


def test_recursion(session):
    out = session.block("DBMS_OUTPUT.PUT_LINE(fact(10));", """
        FUNCTION fact(n NUMBER) RETURN NUMBER IS
        BEGIN
          IF n <= 1 THEN RETURN 1; END IF;
          RETURN n * fact(n - 1);
        END;
    """)
    assert out == ["3628800"]


def test_mutual_recursion(session):
    # Subprograms are hoisted, so is_even can call is_odd declared after it.
    out = session.block("DBMS_OUTPUT.PUT_LINE(is_even(10));", """
        FUNCTION is_even(n NUMBER) RETURN VARCHAR2 IS
        BEGIN
          IF n = 0 THEN RETURN 'yes'; END IF;
          RETURN is_odd(n - 1);
        END;
        FUNCTION is_odd(n NUMBER) RETURN VARCHAR2 IS
        BEGIN
          IF n = 0 THEN RETURN 'no'; END IF;
          RETURN is_even(n - 1);
        END;
    """)
    assert out == ["yes"]


def test_runaway_recursion_is_reported_not_crashed(session):
    with pytest.raises(PlsqlError) as info:
        session.block("DBMS_OUTPUT.PUT_LINE(f(1));", """
            FUNCTION f(n NUMBER) RETURN NUMBER IS
            BEGIN RETURN f(n + 1); END;
        """)
    assert info.value.code == -6500


def test_function_that_returns_nothing_raises(session):
    with pytest.raises(PlsqlError) as info:
        session.block("DBMS_OUTPUT.PUT_LINE(f());", """
            FUNCTION f RETURN NUMBER IS BEGIN NULL; END;
        """)
    assert info.value.code == -6503


def test_lexical_scope_not_dynamic(session):
    # get() must see the outer v (1), not the caller's local v (2).
    out = session.block("""
        DECLARE v NUMBER := 2;
        BEGIN DBMS_OUTPUT.PUT_LINE(get()); END;
    """, """
        v NUMBER := 1;
        FUNCTION get RETURN NUMBER IS BEGIN RETURN v; END;
    """)
    assert out == ["1"]


# ---------------------------------------------------------------------------
# Parameters
# ---------------------------------------------------------------------------

def test_out_parameter(session):
    out = session.block("p(v); DBMS_OUTPUT.PUT_LINE(v);", """
        v NUMBER;
        PROCEDURE p(x OUT NUMBER) IS BEGIN x := 99; END;
    """)
    assert out == ["99"]


def test_in_out_parameter(session):
    out = session.block("p(v); DBMS_OUTPUT.PUT_LINE(v);", """
        v NUMBER := 5;
        PROCEDURE p(x IN OUT NUMBER) IS BEGIN x := x * 2; END;
    """)
    assert out == ["10"]


def test_in_parameter_is_not_written_back(session):
    out = session.block("p(v); DBMS_OUTPUT.PUT_LINE(v);", """
        v NUMBER := 5;
        PROCEDURE p(x IN NUMBER) IS BEGIN NULL; END;
    """)
    assert out == ["5"]


def test_default_parameter(session):
    out = session.block("DBMS_OUTPUT.PUT_LINE(f()); DBMS_OUTPUT.PUT_LINE(f(7));", """
        FUNCTION f(n NUMBER DEFAULT 3) RETURN NUMBER IS BEGIN RETURN n; END;
    """)
    assert out == ["3", "7"]


def test_named_notation(session):
    out = session.block("DBMS_OUTPUT.PUT_LINE(f(b => 1, a => 10));", """
        FUNCTION f(a NUMBER, b NUMBER) RETURN NUMBER IS BEGIN RETURN a - b; END;
    """)
    assert out == ["9"]


def test_too_many_arguments_is_an_error(session):
    with pytest.raises(PlsqlError) as info:
        session.block("DBMS_OUTPUT.PUT_LINE(f(1, 2));", """
            FUNCTION f(a NUMBER) RETURN NUMBER IS BEGIN RETURN a; END;
        """)
    assert "arguments" in str(info.value)


def test_missing_argument_is_an_error(session):
    with pytest.raises(PlsqlError):
        session.block("DBMS_OUTPUT.PUT_LINE(f());", """
            FUNCTION f(a NUMBER) RETURN NUMBER IS BEGIN RETURN a; END;
        """)


def test_overload_by_argument_count(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(f(1)); DBMS_OUTPUT.PUT_LINE(f(1, 2));", """
        FUNCTION f(a NUMBER) RETURN VARCHAR2 IS BEGIN RETURN 'one'; END;
        FUNCTION f(a NUMBER, b NUMBER) RETURN VARCHAR2 IS BEGIN RETURN 'two'; END;
    """)
    assert out == ["one", "two"]


def test_overload_by_argument_type(session):
    out = session.block(
        "v := 'abc'; n := 7;"
        " DBMS_OUTPUT.PUT_LINE(f('x') || f(5) || f(v) || f(n));", """
        v VARCHAR2(10);
        n NUMBER;
        FUNCTION f(a NUMBER) RETURN VARCHAR2 IS BEGIN RETURN 'N'; END;
        FUNCTION f(a VARCHAR2) RETURN VARCHAR2 IS BEGIN RETURN 'S'; END;
    """)
    assert out == ["SNSN"]


def test_calling_a_procedure_as_a_function_is_rejected(session):
    with pytest.raises(PlsqlError) as info:
        session.block("v := p();", """
            v NUMBER;
            PROCEDURE p IS BEGIN NULL; END;
        """)
    assert "procedure" in str(info.value).lower()


# ---------------------------------------------------------------------------
# Stored program units
# ---------------------------------------------------------------------------

def test_create_and_call_a_stored_function(session):
    session.run("""
        CREATE OR REPLACE FUNCTION addup(a NUMBER, b NUMBER) RETURN NUMBER IS
        BEGIN RETURN a + b; END;
        /
    """)
    assert session.value("addup(2, 3)") == "5"


def test_create_or_replace_replaces(session):
    session.run("CREATE OR REPLACE FUNCTION f RETURN NUMBER IS "
                "BEGIN RETURN 1; END;\n/\n")
    assert session.value("f()") == "1"
    session.run("CREATE OR REPLACE FUNCTION f RETURN NUMBER IS "
                "BEGIN RETURN 2; END;\n/\n")
    assert session.value("f()") == "2"


def test_drop_removes_the_unit(session):
    session.run("CREATE OR REPLACE FUNCTION f RETURN NUMBER IS "
                "BEGIN RETURN 1; END;\n/\n")
    session.run("DROP FUNCTION f;\n")
    with pytest.raises(PlsqlError):
        session.value("f()")


def test_stored_units_persist_across_sessions(db_file):
    from conftest import Session

    first = Session(db_file)
    try:
        first.run("""
            CREATE OR REPLACE FUNCTION tripled(n NUMBER) RETURN NUMBER IS
            BEGIN RETURN n * 3; END;
            /
        """)
    finally:
        first.close()

    second = Session(db_file)
    try:
        # A brand new interpreter: this can only work by reading the catalog.
        assert second.value("tripled(5)") == "15"
    finally:
        second.close()


# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------

PKG = """
CREATE OR REPLACE PACKAGE pk IS
  g_count NUMBER := 0;
  e_bad EXCEPTION;
  PROCEDURE bump(n NUMBER DEFAULT 1);
  FUNCTION total RETURN NUMBER;
  FUNCTION fail RETURN NUMBER;
END pk;
/
CREATE OR REPLACE PACKAGE BODY pk IS
  PROCEDURE bump(n NUMBER DEFAULT 1) IS
  BEGIN g_count := g_count + n; END;
  FUNCTION total RETURN NUMBER IS
  BEGIN RETURN g_count; END;
  FUNCTION fail RETURN NUMBER IS
  BEGIN RAISE e_bad; END;
BEGIN
  g_count := 10;
END pk;
/
"""


def test_package_state_persists_within_a_session(session):
    session.run(PKG)
    out = session.block("""
        pk.bump;
        pk.bump(5);
        DBMS_OUTPUT.PUT_LINE(pk.total);
    """)
    assert out == ["16"]                      # 10 from init, +1, +5


def test_package_initialisation_runs_once(session):
    session.run(PKG)
    session.block("pk.bump;")
    out = session.block("pk.bump; DBMS_OUTPUT.PUT_LINE(pk.total);")
    assert out == ["12"]                      # init did not run a second time


def test_package_variable_is_readable_and_writable(session):
    session.run(PKG)
    out = session.block("pk.g_count := 100; DBMS_OUTPUT.PUT_LINE(pk.g_count);")
    assert out == ["100"]


def test_package_exception_is_catchable_by_qualified_name(session):
    session.run(PKG)
    out = session.block("""
        DECLARE v NUMBER;
        BEGIN
          v := pk.fail;
        EXCEPTION
          WHEN pk.e_bad THEN DBMS_OUTPUT.PUT_LINE('caught');
        END;
    """)
    assert out == ["caught"]


def test_packages_persist_across_sessions(db_file):
    from conftest import Session

    first = Session(db_file)
    try:
        first.run(PKG)
    finally:
        first.close()

    second = Session(db_file)
    try:
        assert second.value("pk.total") == "10"
    finally:
        second.close()


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

def test_user_defined_exception(session):
    out = session.block("""
        BEGIN RAISE e; EXCEPTION WHEN e THEN DBMS_OUTPUT.PUT_LINE('caught'); END;
    """, "e EXCEPTION;")
    assert out == ["caught"]


def test_two_blocks_declaring_the_same_name_are_distinct(session):
    # Both declare "e", but the inner handler must not catch the outer's
    # exception -- identity, not name, decides.
    out = session.block("""
        BEGIN
          DECLARE e EXCEPTION;
          BEGIN
            RAISE outer_e;
          EXCEPTION
            WHEN e THEN DBMS_OUTPUT.PUT_LINE('wrong handler');
          END;
        EXCEPTION
          WHEN outer_e THEN DBMS_OUTPUT.PUT_LINE('right handler');
        END;
    """, "outer_e EXCEPTION;")
    assert out == ["right handler"]


def test_when_others_catches_everything(session):
    out = session.block("""
        BEGIN
          RAISE ZERO_DIVIDE;
        EXCEPTION
          WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE(SQLCODE || ' ' || SQLERRM);
        END;
    """)
    assert out[0].startswith("-1476 ORA-01476")


def test_when_others_does_not_catch_exit(session):
    # EXIT is control flow, not a condition: WHEN OTHERS must let it through.
    out = session.block("""
        LOOP
          BEGIN
            EXIT;
          EXCEPTION
            WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE('swallowed');
          END;
        END LOOP;
        DBMS_OUTPUT.PUT_LINE('loop exited');
    """)
    assert out == ["loop exited"]


def test_handler_list_with_or(session):
    out = session.block("""
        BEGIN
          RAISE NO_DATA_FOUND;
        EXCEPTION
          WHEN TOO_MANY_ROWS OR NO_DATA_FOUND THEN
            DBMS_OUTPUT.PUT_LINE('caught');
        END;
    """)
    assert out == ["caught"]


def test_bare_raise_reraises(session):
    out = session.block("""
        BEGIN
          BEGIN
            RAISE ZERO_DIVIDE;
          EXCEPTION
            WHEN OTHERS THEN
              DBMS_OUTPUT.PUT_LINE('inner');
              RAISE;
          END;
        EXCEPTION
          WHEN ZERO_DIVIDE THEN DBMS_OUTPUT.PUT_LINE('outer');
        END;
    """)
    assert out == ["inner", "outer"]


def test_exception_propagates_out_of_a_subprogram(session):
    out = session.block("""
        BEGIN
          boom;
        EXCEPTION
          WHEN ZERO_DIVIDE THEN DBMS_OUTPUT.PUT_LINE('caught in caller');
        END;
    """, "PROCEDURE boom IS BEGIN RAISE ZERO_DIVIDE; END;")
    assert out == ["caught in caller"]


def test_exception_init_binds_a_code(session):
    out = session.block("""
        BEGIN
          RAISE e;
        EXCEPTION
          WHEN e THEN DBMS_OUTPUT.PUT_LINE(SQLCODE);
        END;
    """, "e EXCEPTION;\n  PRAGMA EXCEPTION_INIT(e, -20123);")
    assert out == ["-20123"]


def test_raise_application_error(session):
    out = session.block("""
        BEGIN
          RAISE_APPLICATION_ERROR(-20001, 'nope');
        EXCEPTION
          WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE(SQLERRM);
        END;
    """)
    assert out == ["ORA-20001: nope"]


def test_raise_application_error_rejects_out_of_range_codes(session):
    with pytest.raises(PlsqlError) as info:
        session.block("RAISE_APPLICATION_ERROR(-1, 'bad');")
    assert info.value.code == -21000


def test_unhandled_exception_escapes_to_the_caller(session):
    with pytest.raises(PlsqlError) as info:
        session.block("RAISE ZERO_DIVIDE;")
    assert info.value.code == -1476


def test_handler_runs_after_partial_work(session):
    out = session.block("""
        BEGIN
          DBMS_OUTPUT.PUT_LINE('step 1');
          RAISE VALUE_ERROR;
          DBMS_OUTPUT.PUT_LINE('never');
        EXCEPTION
          WHEN VALUE_ERROR THEN DBMS_OUTPUT.PUT_LINE('step 2');
        END;
    """)
    assert out == ["step 1", "step 2"]


def test_sqlcode_is_zero_outside_a_handler(session):
    assert session.value("SQLCODE") == "0"


# ---------------------------------------------------------------------------
# CREATE versus CREATE OR REPLACE
# ---------------------------------------------------------------------------

PROC = "CREATE %s PROCEDURE p IS BEGIN NULL; END;\n/\n"
SPEC = "CREATE %s PACKAGE pk IS FUNCTION g RETURN NUMBER; END;\n/\n"
BODY = ("CREATE %s PACKAGE BODY pk IS FUNCTION g RETURN NUMBER IS "
        "BEGIN RETURN 1; END; END;\n/\n")


def test_or_replace_overwrites(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE OR REPLACE PROCEDURE p IS "
                "BEGIN DBMS_OUTPUT.PUT_LINE('v1'); END;\n/\n"
                "CREATE OR REPLACE PROCEDURE p IS "
                "BEGIN DBMS_OUTPUT.PUT_LINE('v2'); END;\n/\n")
    assert session.run("BEGIN p; END;\n/\n") == ["v2"]


def test_a_plain_create_over_an_existing_unit_is_rejected(session):
    """Overwriting is what OR REPLACE is for -- ORA-00955 without it."""
    session.run(PROC % "OR REPLACE")
    with pytest.raises(PlsqlError) as caught:
        session.run(PROC % "")
    assert caught.value.code == -955
    assert "already used" in str(caught.value)


def test_procedures_functions_and_packages_share_a_namespace(session):
    session.run(PROC % "OR REPLACE")
    for clashing in ("CREATE FUNCTION p RETURN NUMBER IS BEGIN RETURN 1; END;\n/\n",
                     "CREATE PACKAGE p IS FUNCTION g RETURN NUMBER; END;\n/\n"):
        with pytest.raises(PlsqlError) as caught:
            session.run(clashing)
        assert caught.value.code == -955


def test_or_replace_does_not_replace_another_kind(session):
    """OR REPLACE replaces a unit of its own kind: CREATE OR REPLACE PACKAGE
    over a procedure of that name is ORA-00955 in Oracle 26ai (it was a raw
    unique-constraint error from the catalog), and the procedure stays."""
    session.run(PROC % "OR REPLACE")
    for clashing in ("CREATE OR REPLACE FUNCTION p RETURN NUMBER IS BEGIN RETURN 1; END;\n/\n",
                     "CREATE OR REPLACE PACKAGE p IS FUNCTION g RETURN NUMBER; END;\n/\n"):
        with pytest.raises(PlsqlError) as caught:
            session.run(clashing)
        assert caught.value.code == -955
    session.run("BEGIN p; END;\n/\n")


def test_a_wrapped_unit_is_reported_and_the_script_goes_on(session):
    """Wrapped (obfuscated) PL/SQL only Oracle can read: an export of an old
    schema carries supplied packages that way."""
    out = session.run(
        "CREATE OR REPLACE PACKAGE BODY sealed wrapped \na000000\n1\nabcd\nabcd\n"
        "3\nb\n2 :e:\n1PACKAGE:\n/\n"
        "CREATE OR REPLACE PROCEDURE sealed_too wrapped\n0\nabcd\n/\n"
        "BEGIN DBMS_OUTPUT.PUT_LINE('after'); END;\n/\n")
    assert out == ["PACKAGE BODY SEALED (wrapped: only Oracle can read it) ignored.",
                   "PROCEDURE SEALED_TOO (wrapped: only Oracle can read it) ignored.",
                   "after"], out


def test_a_package_body_may_share_its_spec_s_name(session):
    """The body is not a clash with its own spec -- that is the whole point."""
    session.run("SET FEEDBACK OFF\n" + SPEC % "" + BODY % "")
    assert session.run("BEGIN DBMS_OUTPUT.PUT_LINE(pk.g); END;\n/\n") == ["1"]


def test_a_second_package_body_is_rejected(session):
    session.run("SET FEEDBACK OFF\n" + SPEC % "" + BODY % "")
    with pytest.raises(PlsqlError) as caught:
        session.run(BODY % "")
    assert caught.value.code == -955


def test_drop_then_plain_create_is_allowed(session):
    session.run("SET FEEDBACK OFF\n" + PROC % "OR REPLACE")
    session.run("DROP PROCEDURE p;\n" + PROC % "")


def test_replacing_a_standalone_unit_does_not_overload_it(session):
    """Oracle cannot overload a standalone unit, so the second one wins."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE OR REPLACE PROCEDURE q(a NUMBER) IS "
                "BEGIN DBMS_OUTPUT.PUT_LINE('number'); END;\n/\n"
                "CREATE OR REPLACE PROCEDURE q(a VARCHAR2) IS "
                "BEGIN DBMS_OUTPUT.PUT_LINE('varchar'); END;\n/\n")
    assert session.run("BEGIN q(1); END;\n/\n") == ["varchar"]


def test_forward_declaration_in_package_body(session):
    """A package body may declare a private subprogram up front and
    define it later.  Two mutually-recursive private helpers rely on
    this: each must see the other's name before its body is parsed."""
    out = session.run(
        "CREATE PACKAGE pkg AS\n"
        "  PROCEDURE public_proc;\n"
        "END;\n/\n"
        "CREATE PACKAGE BODY pkg AS\n"
        "  PROCEDURE odd(n IN NUMBER);\n"      # forward
        "  PROCEDURE even(n IN NUMBER) IS\n"
        "  BEGIN\n"
        "    IF n = 0 THEN DBMS_OUTPUT.PUT_LINE('even 0');\n"
        "    ELSE odd(n - 1);\n"
        "    END IF;\n"
        "  END;\n"
        "  PROCEDURE odd(n IN NUMBER) IS\n"    # matches the forward
        "  BEGIN\n"
        "    IF n = 0 THEN DBMS_OUTPUT.PUT_LINE('odd 0');\n"
        "    ELSE even(n - 1);\n"
        "    END IF;\n"
        "  END;\n"
        "  PROCEDURE public_proc IS\n"
        "  BEGIN even(4); END;\n"
        "END;\n/\n"
        "BEGIN pkg.public_proc; END;\n/\n")
    assert "even 0" in out


def test_alter_compile_with_a_quoted_name(session):
    """exp writes ALTER PACKAGE "P" COMPILE TIMESTAMP '...' after each unit;
    the quoted name made it a syntax error that stopped the script."""
    session.run(SPEC % "OR REPLACE")
    out = session.run("ALTER PACKAGE \"PK\" COMPILE TIMESTAMP '2003-01-29:15:40:59';\n"
                      "ALTER PACKAGE \"PK\" COMPILE BODY;\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE('after'); END;\n/\n")
    assert out[-1] == "after", out
