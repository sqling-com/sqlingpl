"""Live PostgreSQL round-trip tests.

Skipped unless a Postgres instance is reachable. The suite picks a
target database in this order:

1. ``SQLINGPL_PG_URL`` env var -- a full DSN / URL if set.
2. ``sqlingpl_test`` on the default libpq host (Postgres.app on macOS
   answers here without credentials) if psycopg is installed *and* the
   connection succeeds.

Anything else skips the file. Each test creates its own table under a
distinctive name and drops it on the way out so a real database is not
polluted; a schema of its own is not used so ordinary users of the
target database can still see what happened.
"""
from __future__ import annotations

import os
import uuid

import pytest


def _try_connect(dsn):
    try:
        import psycopg
        conn = psycopg.connect(dsn, connect_timeout=2)
        conn.close()
        return True
    except Exception:
        return False


def _pick_target():
    env = os.environ.get("SQLINGPL_PG_URL")
    if env and _try_connect(env):
        return env
    if _try_connect("dbname=sqlingpl_test"):
        return "dbname=sqlingpl_test"
    return None


TARGET = _pick_target()
pytestmark = pytest.mark.skipif(
    TARGET is None,
    reason="No PostgreSQL reachable -- set SQLINGPL_PG_URL or create "
           "sqlingpl_test on the default libpq host to enable.")


@pytest.fixture
def engine():
    from sqlingpl.sql_engine import SqlEngine
    eng = SqlEngine(database=TARGET, engine="postgres")
    yield eng
    try:
        eng.close(commit=False)
    except Exception:
        pass


@pytest.fixture
def tbl(engine):
    """A uniquely named table this test can create and drop without
    stepping on parallel runs."""
    name = "t_" + uuid.uuid4().hex[:10]
    yield name
    try:
        engine.execute("DROP TABLE IF EXISTS %s" % name)
        engine.commit()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Connection and describe()
# ---------------------------------------------------------------------------

def test_describe_reports_the_server_version(engine):
    label, database, notes = engine.describe()
    assert "PostgreSQL" in label
    # A version string appears after the label.
    assert any(ch.isdigit() for ch in label)


def test_the_adapter_is_the_postgres_one(engine):
    from sqlingpl.adapters import PostgresAdapter
    assert isinstance(engine.adapter, PostgresAdapter)


# ---------------------------------------------------------------------------
# DDL, DML, SELECT
# ---------------------------------------------------------------------------

def test_create_insert_select_round_trips(engine, tbl):
    """CREATE with Oracle sized types, INSERT with ? placeholders,
    SELECT the rows back -- the acceptance test for the psycopg wiring."""
    engine.execute(
        "CREATE TABLE %s (empno INTEGER PRIMARY KEY, "
        "ename VARCHAR2(30), sal NUMBER(10,2))" % tbl)
    engine.execute("INSERT INTO %s VALUES (?, ?, ?)" % tbl,
                    [7369, "SMITH", 800])
    engine.execute("INSERT INTO %s VALUES (?, ?, ?)" % tbl,
                    [7499, "ALLEN", 1600])
    engine.commit()

    result = engine.execute(
        "SELECT empno, ename, sal FROM %s ORDER BY empno" % tbl,
        fetch=True)
    assert result.columns == ["empno", "ename", "sal"]
    assert len(result.rows) == 2
    assert result.rows[0][1] == "SMITH"
    assert result.rows[1][1] == "ALLEN"


def test_numeric_columns_come_back_as_decimal(engine, tbl):
    """A NUMBER column round-trips through psycopg as Decimal."""
    from decimal import Decimal
    engine.execute(
        "CREATE TABLE %s (id INTEGER PRIMARY KEY, amount NUMBER(10,2))"
        % tbl)
    engine.execute("INSERT INTO %s VALUES (?, ?)" % tbl,
                    [1, Decimal("123.45")])
    engine.commit()
    result = engine.execute(
        "SELECT amount FROM %s WHERE id = 1" % tbl, fetch=True)
    assert result.rows[0][0] == Decimal("123.45")


def test_placeholders_survive_percent_signs_in_literals(engine, tbl):
    """psycopg treats bare % as a format token when params are supplied;
    the adapter has to escape any surviving % in string literals so the
    server sees the original text."""
    engine.execute(
        "CREATE TABLE %s (id INTEGER PRIMARY KEY, name VARCHAR2(50))"
        % tbl)
    engine.execute("INSERT INTO %s VALUES (?, ?)" % tbl,
                    [1, "10% off"])
    engine.commit()
    result = engine.execute(
        "SELECT name FROM %s WHERE id = ?" % tbl, [1], fetch=True)
    assert result.rows[0][0] == "10% off"


def test_double_apostrophe_escape_survives_the_placeholder_pass(engine, tbl):
    """SQL '' escaping stays intact through the placeholder rewrite."""
    engine.execute(
        "CREATE TABLE %s (id INTEGER PRIMARY KEY, name VARCHAR2(50))"
        % tbl)
    engine.execute(
        "INSERT INTO %s VALUES (1, 'O''Brien')" % tbl)
    engine.commit()
    result = engine.execute(
        "SELECT name FROM %s WHERE id = 1" % tbl, fetch=True)
    assert result.rows[0][0] == "O'Brien"


# ---------------------------------------------------------------------------
# Introspection
# ---------------------------------------------------------------------------

def test_table_names_lists_the_table(engine, tbl):
    engine.execute("CREATE TABLE %s (id INTEGER)" % tbl)
    engine.commit()
    assert tbl in engine.adapter.table_names(engine)


def test_table_columns_are_upper_cased(engine, tbl):
    engine.execute("CREATE TABLE %s (Empno INTEGER, Ename VARCHAR2(30))"
                    % tbl)
    engine.commit()
    cols = engine.adapter.table_columns(engine, tbl)
    assert cols == {"EMPNO", "ENAME"}


def test_object_kind_distinguishes_tables_from_views(engine, tbl):
    engine.execute("CREATE TABLE %s (id INTEGER)" % tbl)
    engine.commit()
    assert engine.adapter.object_kind(engine, tbl) == "TABLE"


def test_table_description_reports_primary_key_and_nullability(engine, tbl):
    engine.execute(
        "CREATE TABLE %s (id INTEGER PRIMARY KEY, "
        "name VARCHAR2(30), note VARCHAR2(100))" % tbl)
    engine.commit()
    described = engine.adapter.table_description(engine, tbl)
    columns = {c["name"]: c for c in described}
    assert columns["id"]["primary_key"] is True
    # PostgreSQL PK columns are implicitly NOT NULL.
    assert columns["id"]["nullable"] is False
    assert columns["name"]["primary_key"] is False


# ---------------------------------------------------------------------------
# Transaction semantics
# ---------------------------------------------------------------------------

def test_uncommitted_rows_disappear_on_rollback(engine, tbl):
    engine.execute("CREATE TABLE %s (id INTEGER PRIMARY KEY)" % tbl)
    engine.commit()
    engine.execute("INSERT INTO %s VALUES (?)" % tbl, [1])
    engine.rollback()
    result = engine.execute("SELECT COUNT(*) FROM %s" % tbl, fetch=True)
    assert result.rows[0][0] == 0


# ---------------------------------------------------------------------------
# TO_CHAR with one argument
# ---------------------------------------------------------------------------

def test_one_argument_to_char(engine, tbl):
    """Postgres has only the two-argument to_char; TO_CHAR(n) failed with
    "function to_char(numeric) does not exist".  Same answers as SQLite."""
    def one(expr):
        return engine.execute("SELECT %s FROM dual" % expr, fetch=True).rows[0][0]
    assert one("TO_CHAR(12.50)") == "12.5"
    assert one("TO_CHAR(100)") == "100"
    assert one("TO_CHAR(-0.5)") == "-0.5"
    assert one("TO_CHAR(DATE '2026-01-05')") == "2026-01-05"
    assert one("TO_CHAR('abc')") == "abc"
    assert one("TO_CHAR(NULL)") is None
    assert one("TO_CHAR(12.5, '999.00')").strip() == "12.50"      # untouched
    engine.execute("CREATE TABLE %s (n NUMBER(10,2), i INTEGER)" % tbl)
    engine.execute("INSERT INTO %s VALUES (105, 7)" % tbl)
    rows = engine.execute("SELECT TO_CHAR(n), TO_CHAR(i) FROM %s WHERE TO_CHAR(n) LIKE '1%%'"
                          % tbl, fetch=True).rows
    assert [tuple(r) for r in rows] == [("105", "7")]


def test_a_foreign_key_between_number_and_number_n():
    """NUMBER(5) is integer here and NUMBER numeric, and Postgres keys neither
    to the other ("cannot be implemented"); Oracle has the one NUMBER.  The
    foreign key's column takes the referenced key's type and the key is added
    -- it was recorded, unenforced."""
    import io
    from sqlingpl.interpreter import Interpreter
    from sqlingpl import PlsqlError
    suffix = uuid.uuid4().hex[:8]
    parent, child = "fkp_" + suffix, "fkc_" + suffix
    stream = io.StringIO()
    interp = Interpreter(database=TARGET, db_engine="postgres", stream=stream)
    try:
        interp.run_source(
            "CREATE TABLE %s (id NUMBER(5) NOT NULL);\n"
            "ALTER TABLE %s ADD CONSTRAINT %s_pk PRIMARY KEY (id);\n"
            "CREATE TABLE %s (n NUMBER, parent_id NUMBER DEFAULT 1 NOT NULL);\n"
            "ALTER TABLE %s ADD CONSTRAINT %s_fk FOREIGN KEY (parent_id) REFERENCES %s (id);\n"
            "INSERT INTO %s VALUES (1);\nINSERT INTO %s VALUES (10, 1);\n"
            % (parent, parent, parent, child, child, child, parent, parent, child))
        assert "not enforced" not in stream.getvalue(), stream.getvalue()
        with pytest.raises(PlsqlError) as caught:
            interp.run_source("INSERT INTO %s VALUES (11, 2);\n" % child)
        assert caught.value.code == -2291
    finally:
        try:
            interp.run_source("DROP TABLE %s;\nDROP TABLE %s;\n" % (child, parent))
        finally:
            interp.close()



def test_columns_named_like_types_on_postgres():
    """BINARY_DOUBLE / CLOB / BLOB column names became DOUBLE PRECISION / TEXT /
    BYTEA -- a syntax error in the CREATE, the wrong column in a query."""
    import io
    from sqlingpl.interpreter import Interpreter
    name = "nl_" + uuid.uuid4().hex[:8]
    stream = io.StringIO()
    interp = Interpreter(database=TARGET, db_engine="postgres", stream=stream)
    try:
        interp.run_source(
            "SET SERVEROUTPUT ON\n"
            "CREATE TABLE %s (timestamp DATE, clob VARCHAR2(5), binary_double NUMBER, blob NUMBER);\n"
            "INSERT INTO %s VALUES (SYSDATE, 'y', 2.5, 7);\n"
            "BEGIN FOR r IN (SELECT clob, binary_double, CAST(clob AS CLOB) c2 FROM %s WHERE blob = 7) LOOP"
            " DBMS_OUTPUT.PUT_LINE(r.clob || ' ' || r.binary_double || ' ' || r.c2); END LOOP; END;\n/\n"
            % (name, name, name))
        assert "y 2.5 y" in stream.getvalue(), stream.getvalue()
    finally:
        try:
            interp.run_source("DROP TABLE %s;\n" % name)
        finally:
            interp.close()


def test_a_data_pump_style_row_on_postgres():
    """FLOAT(126) (Oracle's: a decimal counted in bits; Postgres stops at 53), a
    ROWID column (became ctid::text, a syntax error), N'...', 1.25f, the binary
    NaN, an interval literal and TO_TIMESTAMP_TZ, as an export writes them."""
    import io
    from sqlingpl.interpreter import Interpreter
    name = "dp_" + uuid.uuid4().hex[:8]
    stream = io.StringIO()
    interp = Interpreter(database=TARGET, db_engine="postgres", stream=stream)
    try:
        interp.run_source(
            "SET FEEDBACK OFF\n"
            'CREATE TABLE "%s" (\n  "F" FLOAT(126),\n  "RID" ROWID,\n  "NV" NVARCHAR2(10),\n'
            '  "BF" BINARY_FLOAT,\n  "BD" BINARY_DOUBLE,\n  "IYM" INTERVAL YEAR(4) TO MONTH,\n'
            '  "TSTZ" TIMESTAMP(3) WITH TIME ZONE\n);\n'
            "INSERT INTO \"%s\" VALUES (3.14159, NULL, N'Ωmega', 1.25f, BINARY_DOUBLE_NAN,"
            " INTERVAL '12-3' YEAR(9) TO MONTH,"
            " TO_TIMESTAMP_TZ('2024-02-29 13:14:15.123 -05:00','YYYY-MM-DD HH24:MI:SS.FF TZH:TZM'));\n"
            "SELECT f, nv, bf, bd, iym FROM %s;\n" % (name, name, name))
        out = stream.getvalue()
        assert "ERROR" not in out and "ORA-" not in out, out
        assert "3.14159" in out and "Ωmega" in out and "1.25" in out and "NaN" in out and "12-3" in out, out
        utc = interp.engine.execute("SELECT to_char(tstz AT TIME ZONE 'UTC', 'HH24:MI:SS.MS') FROM %s" % name,
                                    fetch=True)
        assert list(utc.rows)[0][0] == "18:14:15.123"
    finally:
        try:
            interp.run_source("DROP TABLE %s;\n" % name)
        finally:
            interp.close()


def test_to_timestamp_tz_reads_a_region_on_postgres():
    """TZR (and TZR TZD): Postgres's to_timestamp has no region; the local
    time is placed in the region, so the instant is the region's."""
    import io
    from sqlingpl.interpreter import Interpreter
    name = "tzr_" + uuid.uuid4().hex[:8]
    stream = io.StringIO()
    interp = Interpreter(database=TARGET, db_engine="postgres", stream=stream)
    try:
        interp.run_source(
            "SET FEEDBACK OFF\n"
            'CREATE TABLE "%s" ("N" NUMBER, "T" TIMESTAMP(3) WITH TIME ZONE);\n'
            "INSERT INTO \"%s\" VALUES (1, TO_TIMESTAMP_TZ('2024-01-01 00:15:00.125 America/New_York',"
            "'YYYY-MM-DD HH24:MI:SS.FF TZR'));\n"
            "INSERT INTO \"%s\" VALUES (2, TO_TIMESTAMP_TZ('2024-07-01 09:30:00 Europe/London BST',"
            "'YYYY-MM-DD HH24:MI:SS TZR TZD'));\n" % (name, name, name))
        out = stream.getvalue()
        assert "ERROR" not in out and "ORA-" not in out, out
        utc = interp.engine.execute("SELECT to_char(t AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.MS') FROM %s ORDER BY n"
                                    % name, fetch=True)
        assert [r[0] for r in utc.rows] == ["2024-01-01 05:15:00.125", "2024-07-01 08:30:00.000"]
    finally:
        try:
            interp.run_source("DROP TABLE %s;\n" % name)
        finally:
            interp.close()
