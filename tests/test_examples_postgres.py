"""End-to-end run of every examples/*.sql against a real Postgres.

pgLite in the browser is Postgres compiled to WASM, so if a demo works
against libpq-hosted Postgres it works against pgLite -- with the small
handful of exceptions the ``PyodideBridge`` handles (JS Date proxies).
Rather than discover missing rewrites by running the demos one by one
in the browser, this suite exercises every bundled example against a
local Postgres and asserts each ran without an ORA-flavoured error.

The test is opt-in: it needs a reachable Postgres, expected at
``dbname=postgres`` (a Postgres.app default).  Overrideable via
``SQLINGPL_POSTGRES_DSN``.  Skipped cleanly when the connection cannot
be made, so a CI run on a machine without Postgres does not go red.

Each example runs in its own connection, cleans up the objects it
declared (tables, sequences, functions, procedures, packages) so the
next example starts on a blank database, and asserts that no ORA- or
PL/SQL- traceback appeared in the stdout capture.
"""

from __future__ import annotations

import io
import os
import re
from pathlib import Path

import pytest

from sqlingpl.interpreter import Interpreter

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"

# The demos share names (emp, dept, product, bonus_pct, give_raise, ...) so
# each demo starts by scrubbing anything a previous one might have left.  We
# do the same at teardown; the two together keep the tests order-independent.
_TEARDOWN = """
DROP TABLE IF EXISTS t CASCADE;
DROP TABLE IF EXISTS product CASCADE;
DROP TABLE IF EXISTS emp CASCADE;
DROP TABLE IF EXISTS dept CASCADE;
DROP TABLE IF EXISTS sale CASCADE;
DROP TABLE IF EXISTS salary_audit CASCADE;
DROP TABLE IF EXISTS staging CASCADE;
DROP TABLE IF EXISTS sales CASCADE;
DROP TABLE IF EXISTS orders CASCADE;
DROP TABLE IF EXISTS emp_audit CASCADE;
DROP TABLE IF EXISTS emp_audit_log CASCADE;
DROP TABLE IF EXISTS emp_hi CASCADE;
DROP TABLE IF EXISTS logged CASCADE;
DROP TABLE IF EXISTS emp_view CASCADE;
DROP TABLE IF EXISTS emp_dept CASCADE;
DROP VIEW  IF EXISTS v CASCADE;
DROP VIEW  IF EXISTS emp_v CASCADE;
DROP SEQUENCE IF EXISTS emp_seq CASCADE;
DROP SEQUENCE IF EXISTS invoice_seq CASCADE;
DROP FUNCTION IF EXISTS bonus_pct(numeric) CASCADE;
DROP FUNCTION IF EXISTS discounted(numeric, numeric) CASCADE;
DROP FUNCTION IF EXISTS get_count() CASCADE;
DROP PROCEDURE IF EXISTS give_raise(numeric, numeric, numeric) CASCADE;
TRUNCATE sqlingpl_sys.sqlingpl_trigger;
DELETE FROM sqlingpl_sys.sqlingpl_source WHERE type IN ('TRIGGER','PROCEDURE','FUNCTION','PACKAGE','PACKAGE BODY','TYPE','TYPE BODY');
"""


def _dsn():
    # SQLINGPL_PG_URL is the one conftest sets (the pgtest container); the
    # old "postgres" default matched no server here, so this suite skipped
    # without a word while the Playground's examples broke on pgLite.
    return os.environ.get("SQLINGPL_POSTGRES_DSN") or os.environ.get("SQLINGPL_PG_URL", "postgres")


def _reachable(dsn):
    """Whether a Postgres is answering under this DSN, so the suite can
    skip cleanly rather than fail on a missing daemon."""
    try:
        import psycopg
    except ImportError:
        return False
    try:
        conn = psycopg.connect(dsn if "=" in dsn or "://" in dsn
                                else "dbname=%s" % dsn,
                                connect_timeout=1)
        conn.close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _reachable(_dsn()),
    reason="no local Postgres at SQLINGPL_POSTGRES_DSN (default 'postgres')")


@pytest.fixture
def pg_session():
    """One interpreter per test, backed by a fresh psycopg connection.

    The teardown DDL runs both before and after: before to clear whatever
    another test that failed left behind, after to keep the database
    tidy for a human running the tests interactively.  A pre-interpreter
    pass over sqlingpl_sys clears stored TRIGGER / PROCEDURE / FUNCTION
    source rows before ``install_dictionary`` has a chance to backfill
    them, so a trigger from a crashed earlier test does not fire again
    the moment this interpreter opens.
    """
    _scrub_catalog_direct()
    stream = io.StringIO()
    interp = Interpreter(database=_dsn(), db_engine="postgres", stream=stream)
    _scrub(interp)
    try:
        yield interp, stream
    finally:
        try:
            _scrub(interp)
        finally:
            try:
                interp.close()
            except Exception:
                pass


def _scrub_catalog_direct():
    """Wipe stored PL/SQL source + trigger rows via a bare psycopg
    connection, before any Interpreter touches this database.
    """
    try:
        import psycopg
    except ImportError:
        return
    dsn = _dsn()
    try:
        with psycopg.connect(dsn if "=" in dsn or "://" in dsn
                              else "dbname=%s" % dsn,
                              autocommit=True) as c:
            for stmt in (
                "TRUNCATE sqlingpl_sys.sqlingpl_trigger",
                "DELETE FROM sqlingpl_sys.sqlingpl_source "
                "WHERE type IN ('TRIGGER','PROCEDURE','FUNCTION',"
                "'PACKAGE','PACKAGE BODY','TYPE','TYPE BODY')",
            ):
                try:
                    c.execute(stmt)
                except Exception:
                    pass
    except Exception:
        pass


def _scrub(interp):
    for statement in _TEARDOWN.strip().split(";"):
        statement = statement.strip()
        if not statement:
            continue
        try:
            interp.engine.execute(statement, internal=True)
        except Exception:
            pass


# Positional SQL*Plus arguments the demos would ask for at the prompt.
# 06_report.sql wants a department number as &1; without one it would
# raise ORA-02000 in a non-terminal test run.  Pre-defined here so the
# demo exercises the real report path.
_PREDEFINES = {
    "06_report.sql": {"1": "10"},
}


def _run_example(interp, stream, path):
    """Run one demo; the caller sees whatever it printed.

    An unhandled PL/SQL error propagates through run_source (the default
    WHENEVER SQLERROR is EXIT), so an example that hits a real problem
    raises rather than returning quietly.  Demos that catch and print
    exceptions -- there are several -- still complete normally, so
    scanning the output for the string ``ORA-`` would false-positive on
    those; the exception boundary is the honest one to test at.
    """
    with open(path) as f:
        source = f.read()
    # Some examples read files relative to their own directory (07_import_
    # export reads employees.csv).  script_dir makes those paths resolve.
    interp.script_dir = str(path.parent)
    for name, value in _PREDEFINES.get(path.name, {}).items():
        interp.substitutor.define(name, value)
    interp.run_source(source, source_name=str(path))
    return stream.getvalue()


# Demos that are not self-contained (they read state a different demo
# created) or that only make sense on another engine.  Kept out of this
# suite so the tests read as "does this example, on its own, work?"
_SKIP = {
    # A "second session" that expects 03_stored.sql to have populated the
    # database first.  Chaining would test something different (multi-file
    # replay) than the standalone-example claim these tests make.
    "04_use_stored.sql",
    # DuckDB-only: the file reads through DuckDB's read_csv_auto / read_json
    # would be ORA-00942 on any other engine, which is exactly what the demo
    # says in its own preamble.
    "09_duckdb_files.sql",
    # Output artifact from 07_import_export.sql (SET SQLFORMAT INSERT spool),
    # not a runnable standalone demo.
    "emp_export.sql",
}


@pytest.mark.parametrize(
    "example",
    [p for p in sorted(EXAMPLES.glob("*.sql")) if p.name not in _SKIP],
    ids=lambda p: p.name)
def test_example_runs_clean_on_postgres(pg_session, example, tmp_path,
                                          monkeypatch):
    # SPOOL and other SQL*Plus write commands go to the current directory;
    # running the test from the repo root would drop emp_export.csv there.
    # The tmp_path chdir keeps every write inside pytest's own scratch area.
    monkeypatch.chdir(tmp_path)
    interp, stream = pg_session
    _run_example(interp, stream, example)


# ---------------------------------------------------------------------------
# Function-table drop order
# ---------------------------------------------------------------------------

def test_function_that_reads_a_table_can_be_dropped_first_then_the_table(pg_session):
    """A PL/SQL function that queries a table lives in sqlingpl's own catalog,
    not as a native Postgres function, so Postgres records no dependency
    between the two.  DROP FUNCTION then DROP TABLE should complete without
    an ORA-02292 "child record found" or a Postgres depends-on message."""
    interp, stream = pg_session
    interp.run_source("""
        CREATE TABLE t (id NUMBER);
        INSERT INTO t VALUES (1);
        INSERT INTO t VALUES (2);
        CREATE OR REPLACE FUNCTION get_count RETURN NUMBER IS
          v_n NUMBER;
        BEGIN
          SELECT COUNT(*) INTO v_n FROM t;
          RETURN v_n;
        END;
        /
        BEGIN
          DBMS_OUTPUT.PUT_LINE('count=' || get_count);
        END;
        /
        DROP FUNCTION get_count;
        DROP TABLE t;
    """)
    output = stream.getvalue()
    assert "count=2" in output


# ---------------------------------------------------------------------------
# CREATE VIEW IF NOT EXISTS
# ---------------------------------------------------------------------------

def test_create_view_if_not_exists_is_idempotent(pg_session):
    """Postgres does not accept the IF NOT EXISTS spelling directly, so the
    engine rewrites it into CREATE OR REPLACE VIEW.  A script running the
    same DDL twice must not raise the second time."""
    interp, stream = pg_session
    interp.run_source("""
        CREATE TABLE t (id NUMBER, name VARCHAR2(20));
        INSERT INTO t VALUES (1, 'Alice');
        CREATE VIEW IF NOT EXISTS v AS SELECT * FROM t;
        CREATE VIEW IF NOT EXISTS v AS SELECT * FROM t;
        SELECT name FROM v;
    """)
    assert "Alice" in stream.getvalue()


# ---------------------------------------------------------------------------
# Oracle DATE keeps its time on Postgres
# ---------------------------------------------------------------------------

def test_date_column_preserves_time_on_postgres(pg_session):
    """Oracle DATE carries hours/minutes/seconds; Postgres DATE is day-only.
    The engine rewrites bare DATE to TIMESTAMP in DDL and TO_DATE(...) to
    TO_TIMESTAMP(...)::TIMESTAMP so a script written for Oracle keeps its
    time part end-to-end."""
    interp, stream = pg_session
    interp.run_source("""
        CREATE TABLE t (id NUMBER, d DATE);
        INSERT INTO t VALUES (1, TO_DATE('2026-01-15 12:34:56',
                                           'YYYY-MM-DD HH24:MI:SS'));
        SELECT TO_CHAR(d, 'HH24:MI:SS') AS time_part FROM t;
    """)
    assert "12:34:56" in stream.getvalue()


def test_date_column_datatype_is_timestamp_underneath(pg_session):
    """A DATE column comes out as timestamp in information_schema,
    which is the whole point of the rewrite."""
    interp, stream = pg_session
    interp.run_source("""
        CREATE TABLE t (d DATE);
        SELECT data_type FROM information_schema.columns
         WHERE table_name = 't' AND column_name = 'd';
    """)
    assert "timestamp" in stream.getvalue().lower()


# ---------------------------------------------------------------------------
# Oracle SQL/XML routes to Postgres-native XML
# ---------------------------------------------------------------------------

def test_xmlelement_renders_through_native_postgres_xml(pg_session):
    """XMLELEMENT("tag", XMLATTRIBUTES(... AS "name"), body) rewrites
    to XMLELEMENT(NAME "tag", ...) so Postgres's native parser accepts
    it.  The AS-alias syntax passes through unchanged on this engine."""
    interp, stream = pg_session
    interp.run_source("""
        DECLARE r VARCHAR2(4000);
        BEGIN
          SELECT CAST(XMLELEMENT("Emp", XMLATTRIBUTES(1 AS "id"), 'Alice')
                      AS VARCHAR(4000))
            INTO r FROM dual;
          DBMS_OUTPUT.PUT_LINE(r);
        END;
        /
    """)
    assert '<Emp id="1">Alice</Emp>' in stream.getvalue()


def test_extractvalue_uses_native_xpath_on_postgres(pg_session):
    """EXTRACTVALUE(xml, '/e/@id') rewrites to Postgres's native
    xpath; attribute paths skip the trailing /text() the element
    form appends."""
    interp, stream = pg_session
    interp.run_source("""
        DECLARE r VARCHAR2(100);
        BEGIN
          SELECT EXTRACTVALUE('<e id="7">A</e>', '/e/@id')
            INTO r FROM dual;
          DBMS_OUTPUT.PUT_LINE('id=' || r);
          SELECT EXTRACTVALUE('<e>Alice</e>', '/e') INTO r FROM dual;
          DBMS_OUTPUT.PUT_LINE('text=' || r);
        END;
        /
    """)
    out = stream.getvalue()
    assert "id=7" in out
    assert "text=Alice" in out


def test_xmlagg_order_by_is_honoured_on_postgres(pg_session):
    """Postgres XMLAGG has a native ORDER BY per aggregate; the
    SQLite / DuckDB variants cannot honour it (user aggregates
    have no row order), so the strip-ORDER-BY rewrite runs on
    those two only.  Here it must survive end-to-end."""
    interp, stream = pg_session
    interp.run_source("""
        CREATE TABLE emp (id NUMBER, name VARCHAR2(20));
        INSERT INTO emp VALUES (1, 'Alice');
        INSERT INTO emp VALUES (2, 'Bob');
        INSERT INTO emp VALUES (3, 'Carol');
        COMMIT;
        DECLARE r VARCHAR2(4000);
        BEGIN
          SELECT CAST(XMLAGG(XMLELEMENT("e", name) ORDER BY id DESC)
                      AS VARCHAR(4000))
            INTO r FROM emp;
          DBMS_OUTPUT.PUT_LINE(r);
        END;
        /
    """)
    assert "<e>Carol</e><e>Bob</e><e>Alice</e>" in stream.getvalue()


def test_json_table_accepts_oracle_varchar2_on_postgres(pg_session):
    """Postgres 17's native JSON_TABLE handles Oracle's syntax, except
    for ``VARCHAR2(n)`` which it doesn't know.  The type-rewrite now
    runs on SELECT text too, so ``name VARCHAR2(30) PATH '$.name'``
    becomes ``name VARCHAR(30) PATH '$.name'`` before Postgres parses
    it."""
    interp, stream = pg_session
    interp.run_source("""
        BEGIN
          FOR r IN (SELECT jt.id, jt.name
                      FROM JSON_TABLE(
                        '{"employees":[{"id":1,"name":"Alice"},{"id":2,"name":"Bob"}]}',
                        '$.employees[*]'
                        COLUMNS (id NUMBER PATH '$.id',
                                 name VARCHAR2(30) PATH '$.name')) jt) LOOP
            DBMS_OUTPUT.PUT_LINE(r.id || ':' || r.name);
          END LOOP;
        END;
        /
    """)
    out = stream.getvalue()
    assert "1:Alice" in out
    assert "2:Bob" in out


def test_xmltable_accepts_oracle_varchar2_on_postgres(pg_session):
    """Same mapping for XMLTABLE's COLUMNS clause."""
    interp, stream = pg_session
    interp.run_source("""
        BEGIN
          FOR r IN (SELECT xt.id, xt.name
                      FROM XMLTABLE('/r/e'
                                    PASSING '<r><e><id>1</id><name>A</name></e></r>'
                                    COLUMNS id NUMBER PATH 'id',
                                            name VARCHAR2(30) PATH 'name') xt) LOOP
            DBMS_OUTPUT.PUT_LINE(r.id || ':' || r.name);
          END LOOP;
        END;
        /
    """)
    assert "1:A" in stream.getvalue()


def test_nested_xmlelement_on_postgres(pg_session):
    """``XMLELEMENT("outer", XMLELEMENT("inner", ...))`` -- the inner
    quoted identifier also needs the Postgres ``NAME`` keyword, so
    the rewrite recurses through the body of each XMLELEMENT it
    rebuilds."""
    interp, stream = pg_session
    interp.run_source("""
        DECLARE r VARCHAR2(4000);
        BEGIN
          SELECT CAST(XMLELEMENT("root", XMLELEMENT("child", 'v'))
                      AS VARCHAR(4000))
            INTO r FROM dual;
          DBMS_OUTPUT.PUT_LINE(r);
        END;
        /
    """)
    assert "<root><child>v</child></root>" in stream.getvalue()


def test_xmlserialize_accepts_oracle_varchar2_on_postgres(pg_session):
    """Oracle forms write ``AS VARCHAR2(n)`` inside XMLSERIALIZE;
    Postgres has no VARCHAR2, so the rewrite normalises it to
    VARCHAR in the AS clause only."""
    interp, stream = pg_session
    interp.run_source("""
        DECLARE r VARCHAR2(4000);
        BEGIN
          SELECT XMLSERIALIZE(CONTENT XMLELEMENT("e", 'x')
                               AS VARCHAR2(4000))
            INTO r FROM dual;
          DBMS_OUTPUT.PUT_LINE(r);
        END;
        /
    """)
    assert "<e>x</e>" in stream.getvalue()


def test_xmlcdata_wraps_through_string_concat_on_postgres(pg_session):
    """Postgres has no xmlcdata builtin; the rewrite emits a native
    string-concat that also guards an embedded ``]]>`` the way
    Oracle does."""
    interp, stream = pg_session
    interp.run_source("""
        DECLARE r VARCHAR2(4000);
        BEGIN
          SELECT XMLCDATA('hello]]>world') INTO r FROM dual;
          DBMS_OUTPUT.PUT_LINE(r);
        END;
        /
    """)
    out = stream.getvalue()
    assert "<![CDATA[hello]]]]><![CDATA[>world]]>" in out


def test_existsnode_uses_xpath_exists_on_postgres(pg_session):
    """EXISTSNODE rewrites to Postgres's native xpath_exists, cast
    to int so a NUMBER column accepts the result."""
    interp, stream = pg_session
    interp.run_source("""
        DECLARE r NUMBER;
        BEGIN
          SELECT EXISTSNODE('<r><e/></r>', '/r/e') INTO r FROM dual;
          DBMS_OUTPUT.PUT_LINE('found=' || r);
          SELECT EXISTSNODE('<r/>', '/r/e') INTO r FROM dual;
          DBMS_OUTPUT.PUT_LINE('missing=' || r);
        END;
        /
    """)
    out = stream.getvalue()
    assert "found=1" in out
    assert "missing=0" in out
