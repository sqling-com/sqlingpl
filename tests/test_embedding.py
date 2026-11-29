"""The Python-facing API: using sqlingpl as a library inside another project."""

import sqlite3
from decimal import Decimal

import pytest

from conftest import ENGINE
from sqlingpl import Interpreter, PlsqlError, run

FACT = """
CREATE OR REPLACE FUNCTION fact(n NUMBER) RETURN NUMBER IS
BEGIN
  IF n <= 1 THEN RETURN 1; END IF;
  RETURN n * fact(n - 1);
END;
/
"""

DIVMOD = """
CREATE OR REPLACE PROCEDURE divmod_(a NUMBER, b NUMBER,
                                    q OUT NUMBER, r OUT NUMBER) IS
BEGIN
  q := TRUNC(a / b);
  r := MOD(a, b);
END;
/
"""


@pytest.fixture
def db():
    interpreter = Interpreter(db_engine=ENGINE, capture_output=True)
    yield interpreter
    interpreter.close()


# ---------------------------------------------------------------------------
# Calling PL/SQL from Python
# ---------------------------------------------------------------------------

def test_call_a_function(db):
    db.run_source(FACT)
    assert db.call("fact", 10) == Decimal("3628800")


def test_call_returns_decimal_not_float(db):
    db.run_source(FACT)
    assert isinstance(db.call("fact", 5), Decimal)


def test_call_a_procedure_returns_its_out_parameters(db):
    db.run_source(DIVMOD)
    assert db.call("divmod_", 17, 5) == {"q": Decimal(3), "r": Decimal(2)}


def test_call_with_named_arguments(db):
    db.run_source(DIVMOD)
    assert db.call("divmod_", a=22, b=7) == {"q": Decimal(3), "r": Decimal(1)}


def test_call_applies_declared_defaults(db):
    db.run_source("""
        CREATE OR REPLACE FUNCTION greet(who VARCHAR2 DEFAULT 'world')
          RETURN VARCHAR2 IS
        BEGIN RETURN 'hello ' || who; END;
        /
    """)
    assert db.call("greet") == "hello world"
    assert db.call("greet", "ada") == "hello ada"


def test_call_a_package_member(db):
    db.run_source("""
        CREATE OR REPLACE PACKAGE pk IS
          FUNCTION double(n NUMBER) RETURN NUMBER;
        END pk;
        /
        CREATE OR REPLACE PACKAGE BODY pk IS
          FUNCTION double(n NUMBER) RETURN NUMBER IS BEGIN RETURN n * 2; END;
        END pk;
        /
    """)
    assert db.call("pk.double", 21) == Decimal(42)


def test_call_an_unknown_name_raises(db):
    with pytest.raises(PlsqlError) as info:
        db.call("nope")
    assert "callable program unit" in str(info.value)


def test_call_missing_argument_raises(db):
    db.run_source(FACT)
    with pytest.raises(PlsqlError):
        db.call("fact")


def test_exceptions_surface_as_python_exceptions(db):
    with pytest.raises(PlsqlError) as info:
        db.run_source("BEGIN RAISE_APPLICATION_ERROR(-20001,'nope'); END;\n/\n")
    assert info.value.code == -20001
    assert info.value.sqlerrm == "ORA-20001: nope"


# ---------------------------------------------------------------------------
# Values across the boundary
# ---------------------------------------------------------------------------

def test_set_and_get(db):
    db.set("v_name", "Ada")
    db.set("v_n", 42)
    assert db.get("v_name") == "Ada"
    assert db.get("v_n") == 42


def test_a_python_float_keeps_its_decimal_value(db):
    # Decimal(0.075) would be 0.07500000000000000277...; the conversion goes
    # through repr so the value a caller wrote is the value PL/SQL sees.
    db.set("v_rate", 0.075)
    assert db.get("v_rate") == Decimal("0.075")


def test_variables_set_from_python_are_visible_to_plsql(db):
    db.set("v_rate", 0.075)
    db.set("v_total", 0)
    db.run_source("BEGIN v_total := 1000 * (1 + v_rate); END;\n/\n")
    assert db.get("v_total") == Decimal("1075")


def test_get_of_an_undeclared_name_raises(db):
    with pytest.raises(PlsqlError):
        db.get("never_declared")


def test_a_python_list_is_rejected_with_an_explanation(db):
    with pytest.raises(PlsqlError) as info:
        db.set("v", [1, 2, 3])
    assert "element type" in str(info.value)


def test_evaluate_expression(db):
    assert db.evaluate_expression("0.1 + 0.2") == Decimal("0.3")
    assert db.evaluate_expression("UPPER('abc') || '!'") == "ABC!"


def test_evaluate_expression_sees_host_variables(db):
    db.set("v_x", 10)
    assert db.evaluate_expression("v_x * 3") == Decimal(30)


def test_evaluate_expression_rejects_trailing_text(db):
    from sqlingpl.errors import PlsqlSyntaxError
    with pytest.raises(PlsqlSyntaxError):
        db.evaluate_expression("1 + 1 garbage")


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def test_take_output_collects_and_drains(db):
    db.run_source("BEGIN DBMS_OUTPUT.PUT_LINE('one');"
                  " DBMS_OUTPUT.PUT_LINE('two'); END;\n/\n")
    assert db.take_output() == ["one", "two"]
    assert db.take_output() == []


def test_output_is_not_captured_without_the_flag():
    interpreter = Interpreter(db_engine=ENGINE)
    try:
        assert interpreter.take_output() == []
    finally:
        interpreter.close()


def test_context_manager_closes():
    with Interpreter(db_engine=ENGINE, capture_output=True) as interpreter:
        interpreter.run_source("BEGIN NULL; END;\n/\n")
    assert interpreter.engine.connection is None


def test_run_helper_returns_a_usable_interpreter():
    interpreter = run(FACT, db_engine=ENGINE, capture_output=True)
    try:
        assert interpreter.call("fact", 6) == Decimal(720)
    finally:
        interpreter.close()


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

def test_query_returns_columns_and_rows(db):
    db.run_source("CREATE TABLE t (a INTEGER, b VARCHAR2(10));\n"
                  "INSERT INTO t VALUES (1,'x');\n"
                  "INSERT INTO t VALUES (2,'y');\n")
    columns, rows = db.query("SELECT a, b FROM t ORDER BY a")
    assert columns == ["a", "b"]
    assert rows == [(Decimal(1), "x"), (Decimal(2), "y")]


def test_query_binds_host_variables(db):
    db.run_source("CREATE TABLE t (a INTEGER);\n"
                  "INSERT INTO t VALUES (1);\nINSERT INTO t VALUES (5);\n")
    db.set("cutoff", 3)
    _, rows = db.query("SELECT a FROM t WHERE a > cutoff")
    assert rows == [(Decimal(5),)]


# ---------------------------------------------------------------------------
# Adopting the host's connection
# ---------------------------------------------------------------------------

def test_adopted_connection_shares_data():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE emp (id INTEGER, name TEXT)")
    connection.execute("INSERT INTO emp VALUES (1,'Alice')")
    connection.commit()

    interpreter = Interpreter(connection=connection, capture_output=True)
    try:
        interpreter.run_source("""
            DECLARE v VARCHAR2(30);
            BEGIN
              SELECT name INTO v FROM emp WHERE id = 1;
              INSERT INTO emp VALUES (2, v || '-copy');
              COMMIT;
            END;
            /
        """)
    finally:
        interpreter.close()

    # The host sees what PL/SQL wrote, on its own connection object.
    rows = connection.execute("SELECT name FROM emp ORDER BY id").fetchall()
    assert rows == [("Alice",), ("Alice-copy",)]
    connection.close()


def test_adopted_connection_is_not_closed_by_the_interpreter():
    connection = sqlite3.connect(":memory:")
    interpreter = Interpreter(connection=connection)
    interpreter.close()
    # Still usable: closing the interpreter must not close a borrowed handle.
    assert connection.execute("SELECT 1").fetchone() == (1,)
    connection.close()


def test_engine_is_detected_from_the_connection():
    connection = sqlite3.connect(":memory:")
    interpreter = Interpreter(connection=connection, db_engine=None)
    try:
        assert interpreter.engine.engine == "sqlite"
    finally:
        interpreter.close()
        connection.close()


def test_connect_is_refused_on_an_adopted_connection():
    connection = sqlite3.connect(":memory:")
    interpreter = Interpreter(connection=connection, capture_output=True)
    try:
        with pytest.raises(PlsqlError) as info:
            interpreter.run_source("CONNECT other.db\n")
        assert "supplied by the host" in str(info.value)
    finally:
        interpreter.close()
        connection.close()


def test_oracle_functions_are_installed_into_an_adopted_connection():
    connection = sqlite3.connect(":memory:")
    interpreter = Interpreter(connection=connection, capture_output=True)
    try:
        assert interpreter.evaluate_expression("1") == Decimal(1)
        # The UDFs went into the host's connection, so its own cursor sees them.
        assert connection.execute(
            "SELECT NVL(NULL,'d')").fetchone() == ("d",)
    finally:
        interpreter.close()
        connection.close()


def test_connect_oracle_shape_binds_session_user():
    """``CONNECT scott/tiger`` doesn't switch databases here -- we run
    against one engine per session -- but it should bind USER so a
    following ``SELECT USER FROM DUAL`` returns 'SCOTT' and DDL owners
    line up.  Without this, browser sessions (where getpass reads
    'web_user') showed WEB_USER on every USER read."""
    from sqlingpl.sql_functions import set_session_user
    set_session_user(None)
    try:
        db = Interpreter(database=":memory:", capture_output=True)
        db.run_source("CONNECT scott/tiger\n")
        db.take_output()
        db.run_source("SELECT USER FROM DUAL;\n")
        assert any("SCOTT" in line for line in db.take_output())
        db.close()
    finally:
        set_session_user(None)


def test_alter_session_set_current_schema_binds_session_user():
    """Oracle exports open with ``ALTER SESSION SET CURRENT_SCHEMA =
    STOCKS`` and expect USER / owner reads to answer STOCKS afterwards.
    Ignored before -- STOCKS DDL was owned by whichever OS user launched
    the runtime."""
    from sqlingpl.sql_functions import set_session_user
    set_session_user(None)
    try:
        db = Interpreter(database=":memory:", capture_output=True)
        db.run_source("ALTER SESSION SET CURRENT_SCHEMA = STOCKS;\n")
        db.take_output()
        db.run_source("SELECT USER FROM DUAL;\n")
        assert any("STOCKS" in line for line in db.take_output())
        db.close()
    finally:
        set_session_user(None)
