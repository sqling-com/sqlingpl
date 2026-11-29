"""The Oracle backend: connection strings, and live round trips.

Every other backend here exists to run Oracle code somewhere that is not
Oracle.  This one is the opposite case, and the reason a customer asks for
it: stop paying for the middleware, keep the database.  Their packages,
views, triggers and sequences stay exactly where they are, and the only
thing that changes is what runs the forms and the reports.

So the rule the whole adapter turns on is that nothing is rewritten.  The
translations -- SYSDATE to a Postgres function, a sequence to a table,
CONNECT BY to a recursive CTE -- exist to reach a database that is not
Oracle; running them against one that is would only damage valid SQL.
``test_the_statement_is_not_rewritten`` is the test that says so.

The parsing tests need no server.  The live ones are skipped unless an
Oracle answers at ``SQLINGPL_ORACLE_DSN`` (default the local container).
Each works in tables named ``ot_*`` and drops them on the way out.
"""
from __future__ import annotations

import os
import uuid
from decimal import Decimal

import pytest

from sqlingpl.oracle import split_dsn


# ---------------------------------------------------------------------------
# Connection strings (no server)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("scott/tiger@host:1521/SERVICE", ("scott", "tiger", "host:1521/SERVICE")),
    ("scott@host/SERVICE", ("scott", None, "host/SERVICE")),
    ("  scott/tiger@host/S  ", ("scott", "tiger", "host/S")),
    # An Oracle password may hold the punctuation a URL would choke on; only
    # the first "@" after the user separates the credentials from the target.
    ("scott/p@ss@host/S", ("scott", "p", "ss@host/S")),
    ("scott/tiger@TNSALIAS", ("scott", "tiger", "TNSALIAS")),
])
def test_a_connection_string_splits_into_user_password_and_target(monkeypatch, text, expected):
    monkeypatch.delenv("ORACLE_USER", raising=False)
    monkeypatch.delenv("ORACLE_PASSWORD", raising=False)
    assert split_dsn(text) == expected


def test_the_environment_fills_in_what_the_string_leaves_out(monkeypatch):
    """So a deployment can carry the credentials and a configuration file can
    carry the address, without the password being in either."""
    monkeypatch.setenv("ORACLE_USER", "scott")
    monkeypatch.setenv("ORACLE_PASSWORD", "tiger")
    assert split_dsn("host:1521/FREEPDB1") == ("scott", "tiger", "host:1521/FREEPDB1")


def test_a_password_in_the_string_wins_over_the_environment(monkeypatch):
    monkeypatch.setenv("ORACLE_PASSWORD", "fromenv")
    assert split_dsn("scott/instring@host/S")[1] == "instring"


def test_an_empty_password_is_not_the_environments(monkeypatch):
    """``scott/@host`` says the password is empty, which is different from
    not having said anything about it."""
    monkeypatch.setenv("ORACLE_PASSWORD", "fromenv")
    assert split_dsn("scott/@host/S")[1] == ""


def test_the_adapter_declares_itself_native(monkeypatch):
    from sqlingpl import adapters
    adapter = adapters.for_name("oracle")
    assert adapter.native_oracle is True
    # BEGIN is PL/SQL on Oracle; a transaction opens on the first DML.
    assert adapter.begin_transaction_sql == ""


def test_ora_is_the_same_adapter():
    from sqlingpl import adapters
    assert adapters.for_name("ora").name == "oracle"


# ---------------------------------------------------------------------------
# Live
# ---------------------------------------------------------------------------

DSN = os.environ.get("SQLINGPL_ORACLE_DSN",
                     "sqling/sqling@127.0.0.1:1521/FREEPDB1")


def _reachable():
    try:
        import oracledb
    except ImportError:
        return False
    try:
        user, password, dsn = split_dsn(DSN)
        oracledb.connect(user=user, password=password, dsn=dsn).close()
        return True
    except Exception:
        return False


live = pytest.mark.skipif(
    not _reachable(),
    reason="no Oracle at SQLINGPL_ORACLE_DSN (default the local container)")


@pytest.fixture
def ora():
    """An interpreter on Oracle, with its test tables dropped afterwards."""
    import io
    from sqlingpl.interpreter import Interpreter
    stream = io.StringIO()
    interp = Interpreter(database=DSN, db_engine="oracle", stream=stream)
    interp.stream_for_tests = stream
    made = []
    interp.made_for_tests = made
    try:
        yield interp
    finally:
        for sql in reversed(made):
            try:
                interp.engine.execute(sql)
            except Exception:
                pass
        interp.close()


def _run(interp, source):
    """Run source, returning what it printed."""
    stream = interp.stream_for_tests
    before = stream.tell()
    interp.run_source(source)
    stream.seek(before)
    text = stream.read()
    stream.seek(0, 2)
    return text.splitlines()


def _table(interp, name, ddl):
    interp.made_for_tests.append("DROP TABLE %s" % name)
    try:
        interp.engine.execute("DROP TABLE %s" % name)
    except Exception:
        pass
    interp.engine.execute(ddl)


def _rows(interp, sql, params=()):
    return [tuple(r) for r in interp.engine.execute(sql, list(params), fetch=True)]


@live
def test_the_statement_is_not_rewritten(ora):
    """The point of the backend.  SYSDATE, DUAL, ROWNUM, (+) joins and a
    sequence's NEXTVAL all reach Oracle as the script wrote them -- no
    rewriting, because there is nothing to rewrite them into."""
    _table(ora, "ot_emp", "CREATE TABLE ot_emp (id NUMBER, name VARCHAR2(20), hired DATE)")
    ora.engine.execute(
        "INSERT INTO ot_emp VALUES (1, 'ALLEN', TO_DATE('2020-01-15', 'YYYY-MM-DD'))")
    sent = []
    ora.engine.trace_hook = lambda sql, params, rows, error: sent.append(sql)
    asked = ("SELECT name FROM ot_emp WHERE hired < SYSDATE AND ROWNUM = 1")
    assert _rows(ora, asked) == [("ALLEN",)]
    assert sent[-1] == asked


@live
def test_ddl_dml_and_commit_round_trip(ora):
    _table(ora, "ot_dept", "CREATE TABLE ot_dept (deptno NUMBER PRIMARY KEY, "
                           "dname VARCHAR2(30))")
    ora.engine.execute("INSERT INTO ot_dept VALUES (?, ?)", [10, "ACCOUNTING"])
    ora.engine.execute("INSERT INTO ot_dept VALUES (?, ?)", [20, "RESEARCH"])
    ora.engine.commit()
    assert _rows(ora, "SELECT deptno, dname FROM ot_dept ORDER BY deptno") == \
        [(Decimal(10), "ACCOUNTING"), (Decimal(20), "RESEARCH")]
    ora.engine.execute("UPDATE ot_dept SET dname = ? WHERE deptno = ?", ["SALES", 20])
    ora.engine.execute("DELETE FROM ot_dept WHERE deptno = ?", [10])
    ora.engine.commit()
    assert _rows(ora, "SELECT deptno, dname FROM ot_dept") == [(Decimal(20), "SALES")]


@live
def test_a_rolled_back_statement_leaves_no_rows(ora):
    """Oracle opens the transaction itself on the first DML -- there is no
    BEGIN to send -- so the engine's rollback has to find one open."""
    _table(ora, "ot_roll", "CREATE TABLE ot_roll (n NUMBER)")
    ora.engine.execute("INSERT INTO ot_roll VALUES (1)")
    ora.engine.rollback()
    assert _rows(ora, "SELECT COUNT(*) FROM ot_roll") == [(Decimal(0),)]


@live
def test_a_package_goes_to_the_database_and_sql_can_call_it(ora):
    """A function in a package is not translated into something else: the
    source is what Oracle compiles, so ``pkg.f(col)`` in a SELECT is resolved
    by the database, exactly as it was before the middleware was replaced."""
    _table(ora, "ot_pay", "CREATE TABLE ot_pay (ename VARCHAR2(10), sal NUMBER)")
    ora.engine.execute("INSERT INTO ot_pay VALUES ('ALLEN', 1600)")
    ora.made_for_tests.append("DROP PACKAGE ot_pay_pkg")
    out = _run(ora, """
CREATE OR REPLACE PACKAGE ot_pay_pkg AS
  FUNCTION annual(p_sal NUMBER) RETURN NUMBER;
END;
/
CREATE OR REPLACE PACKAGE BODY ot_pay_pkg AS
  FUNCTION annual(p_sal NUMBER) RETURN NUMBER IS BEGIN RETURN p_sal * 12; END;
END;
/
""")
    assert any("PACKAGE BODY OT_PAY_PKG compiled." in line for line in out)
    assert not any("cannot be called from SQL" in line for line in out)
    assert _rows(ora, "SELECT ot_pay_pkg.annual(sal) FROM ot_pay") == [(Decimal(19200),)]


@live
def test_a_unit_that_does_not_compile_says_so_rather_than_failing_later(ora):
    """Oracle does not raise on a package body with an error in it, any more
    than SQL*Plus does.  USER_ERRORS is read back so the install says what
    went wrong at the CREATE, not at the first call."""
    ora.made_for_tests.append("DROP PACKAGE ot_bad_pkg")
    out = _run(ora, """
CREATE OR REPLACE PACKAGE ot_bad_pkg AS
  FUNCTION f RETURN NUMBER;
END;
/
CREATE OR REPLACE PACKAGE BODY ot_bad_pkg AS
  FUNCTION f RETURN NUMBER IS BEGIN RETURN no_such_thing_at_all; END;
END;
/
""")
    said = "\n".join(out)
    assert "compiled with errors" in said and "PLS-00201" in said


@live
def test_a_trigger_is_created_in_the_database_and_fires_once(ora):
    """A recorded trigger would fire in the engine as well as in Oracle, and
    every total it maintained would double.  It is created in the database
    and the engine stops firing its copy."""
    _table(ora, "ot_notes", "CREATE TABLE ot_notes (id NUMBER, body VARCHAR2(40), "
                            "hits NUMBER DEFAULT 0)")
    ora.made_for_tests.append("DROP TRIGGER ot_notes_bi")
    out = _run(ora, """
CREATE OR REPLACE TRIGGER ot_notes_bi BEFORE INSERT ON ot_notes FOR EACH ROW
BEGIN :NEW.hits := NVL(:NEW.hits, 0) + 1; END;
/
""")
    assert any("TRIGGER OT_NOTES_BI compiled." in line for line in out)
    ora.engine.execute("INSERT INTO ot_notes (id, body) VALUES (1, 'x')")
    assert _rows(ora, "SELECT hits FROM ot_notes") == [(Decimal(1),)]


@live
def test_interpreted_plsql_reads_and_writes_oracle_rows(ora):
    """A cursor FOR loop in a trigger body the engine runs, over rows that
    are in Oracle: the SQL inside it goes to the database and the loop runs
    here, which is what a form's trigger does."""
    _table(ora, "ot_sal", "CREATE TABLE ot_sal (ename VARCHAR2(10), sal NUMBER)")
    for name, sal in (("ALLEN", 1600), ("WARD", 1250), ("JONES", 800)):
        ora.engine.execute("INSERT INTO ot_sal VALUES (?, ?)", [name, sal])
    out = _run(ora, """
DECLARE
  total NUMBER := 0;
BEGIN
  FOR r IN (SELECT ename, sal FROM ot_sal ORDER BY ename) LOOP
    total := total + r.sal;
  END LOOP;
  DBMS_OUTPUT.PUT_LINE('total ' || total);
  UPDATE ot_sal SET sal = sal + 1 WHERE ename = 'JONES';
  DBMS_OUTPUT.PUT_LINE('updated ' || SQL%ROWCOUNT);
END;
/
""")
    assert "total 3650" in out
    assert "updated 1" in out


@live
def test_a_package_only_the_database_has_is_called_from_plsql(ora):
    """The reason to run against Oracle at all: a package the interpreter has
    no source for -- it has been in the customer's database for twenty years
    -- is called in the database rather than refused."""
    conn = ora.engine.connection
    cursor = conn.cursor()
    cursor.execute("""
CREATE OR REPLACE PACKAGE ot_legacy AS
  FUNCTION annual(p_sal NUMBER) RETURN NUMBER;
END;
""")
    cursor.execute("""
CREATE OR REPLACE PACKAGE BODY ot_legacy AS
  FUNCTION annual(p_sal NUMBER) RETURN NUMBER IS BEGIN RETURN p_sal * 12; END;
END;
""")
    ora.made_for_tests.append("DROP PACKAGE ot_legacy")
    # A fresh interpreter: this one has never seen the source, as a runtime
    # pointed at the customer's database never would.
    out = _run(ora, "BEGIN DBMS_OUTPUT.PUT_LINE('annual ' || ot_legacy.annual(800)); END;\n/\n")
    assert "annual 9600" in out


@live
@pytest.mark.parametrize("declared, filter_expression", [
    ("NUMBER", "e.deptno = NVL(p, e.deptno)"),
    ("NUMBER", "e.deptno = COALESCE(p, e.deptno)"),
    ("VARCHAR2(20)", "e.dname = NVL(p, e.dname)"),
    ("DATE", "e.opened = NVL(p, e.opened)"),
])
def test_a_null_parameter_keeps_its_declared_type(ora, declared, filter_expression):
    """The optional filter: ``WHERE col = NVL(p_param, col)``, with the
    parameter left NULL so the clause matches everything.

    python-oracledb has nothing to infer a type from in a Python None, so it
    binds VARCHAR2, and Oracle will not convert the first argument of NVL --
    ORA-00932, on a clause that is in every Forms and mod_plsql application
    ever written.  The declared type travels with the NULL so the bind has
    the type the PL/SQL said it had.
    """
    _table(ora, "ot_filter", "CREATE TABLE ot_filter (deptno NUMBER, "
                             "dname VARCHAR2(20), opened DATE)")
    ora.engine.execute("INSERT INTO ot_filter VALUES (10, 'ACCOUNTING', DATE '2020-01-01')")
    ora.engine.execute("INSERT INTO ot_filter VALUES (20, 'RESEARCH', DATE '2021-06-30')")
    out = _run(ora, """
DECLARE
  p %s := NULL;
  n NUMBER;
BEGIN
  SELECT COUNT(*) INTO n FROM ot_filter e WHERE %s;
  DBMS_OUTPUT.PUT_LINE('rows ' || n);
END;
/
""" % (declared, filter_expression))
    assert "rows 2" in out


@live
def test_a_null_parameter_is_typed_in_a_cursor_loop_too(ora):
    """Every path that binds, not only the one: a cursor FOR loop opens its
    own cursor, and a TypedNull that reached the driver would be DPY-3002."""
    _table(ora, "ot_loop", "CREATE TABLE ot_loop (id NUMBER, name VARCHAR2(10))")
    for id_, name in ((1, "ONE"), (2, "TWO")):
        ora.engine.execute("INSERT INTO ot_loop VALUES (?, ?)", [id_, name])
    out = _run(ora, """
DECLARE
  p NUMBER := NULL;
  seen VARCHAR2(40) := '';
BEGIN
  FOR r IN (SELECT name FROM ot_loop t WHERE t.id = NVL(p, t.id) ORDER BY id) LOOP
    seen := seen || r.name || ' ';
  END LOOP;
  DBMS_OUTPUT.PUT_LINE('seen ' || seen);
END;
/
""")
    assert "seen ONE TWO " in out


@live
def test_a_null_record_field_keeps_the_fields_type(ora):
    """``rec.deptno`` binds the field, so the type that matters is the
    field's and not the record's."""
    _table(ora, "ot_rec", "CREATE TABLE ot_rec (deptno NUMBER, dname VARCHAR2(20))")
    ora.engine.execute("INSERT INTO ot_rec VALUES (10, 'ACCOUNTING')")
    out = _run(ora, """
DECLARE
  rec ot_rec%ROWTYPE;
  n NUMBER;
BEGIN
  SELECT COUNT(*) INTO n FROM ot_rec e WHERE e.deptno = NVL(rec.deptno, e.deptno);
  DBMS_OUTPUT.PUT_LINE('rows ' || n);
END;
/
""")
    assert "rows 1" in out


@live
def test_the_dictionary_is_oracles_own(ora):
    """USER_TAB_COLUMNS and the rest are not emulated here -- the database
    has them -- so a form that reads the dictionary to size an item gets the
    real answer."""
    _table(ora, "ot_shape", "CREATE TABLE ot_shape (code VARCHAR2(7), amount NUMBER(9,2))")
    assert sorted(_rows(ora, "SELECT column_name, data_length FROM user_tab_columns "
                             "WHERE table_name = 'OT_SHAPE' AND data_type = 'VARCHAR2'")) == \
        [("CODE", Decimal(7))]
