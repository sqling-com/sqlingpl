"""DDL shapes an Oracle schema export writes that sqlingpl must swallow.

Scoped to the Oracle 21c dump shape used by the ``pgrecon`` project
(https://github.com/Muzzammil242/pgrecon) -- a short but dense
sample of IDENTITY columns, inline constraint-state keywords,
``USING INDEX`` on PK/UK constraints, schema-qualified inline FK
targets, GLOBAL TEMPORARY TABLE, and the usual CLOB / BLOB / RAW
column types.  Each test is a shape that used to make the engine
raise.
"""

from __future__ import annotations

import io
import os
import pytest

from sqlingpl.interpreter import Interpreter


_ENGINES = ["sqlite", "duckdb"]
_DSN = os.environ.get("SQLINGPL_POSTGRES_DSN")
if _DSN:
    try:
        import psycopg  # noqa: F401
        _ENGINES.append("postgres")
    except ImportError:
        pass


@pytest.fixture(params=_ENGINES)
def interp(request):
    stream = io.StringIO()
    engine = request.param
    kwargs = {"stream": stream, "db_engine": engine}
    if engine == "postgres":
        kwargs["database"] = _DSN
        import psycopg
        with psycopg.connect(
                _DSN if "=" in _DSN or "://" in _DSN else "dbname=%s" % _DSN,
                autocommit=True) as c:
            # The inline-FK test creates its tables inside the
            # ``recon_test`` schema; wipe both namespaces so a
            # retry after a failure starts clean.
            for schema in ("public", "recon_test"):
                for t in ("audit_log", "dept_rec", "emp_rec",
                          "product_specs", "staging_rows"):
                    try:
                        c.execute("DROP TABLE IF EXISTS %s.%s CASCADE"
                                  % (schema, t))
                    except Exception:
                        pass
            try:
                c.execute("DROP SCHEMA IF EXISTS recon_test CASCADE")
            except Exception:
                pass
            try:
                c.execute("DELETE FROM sqlingpl_sys.sqlingpl_user "
                          "WHERE UPPER(username) = 'RECON_TEST'")
            except Exception:
                pass
    else:
        kwargs["database"] = ":memory:"
    db = Interpreter(**kwargs)
    yield db, stream, engine
    try:
        db.close()
    except Exception:
        pass
    # ``ALTER SESSION SET CURRENT_SCHEMA = recon_test`` writes
    # process-global state via ``set_session_user``; the next test
    # on the shared Postgres fixture would otherwise inherit the
    # schema switch.  Reset it explicitly.
    try:
        from sqlingpl.sql_functions import set_session_user
        set_session_user(None)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# IDENTITY with the 19c clause bag + NOT NULL ENABLE suffix
# ---------------------------------------------------------------------------

def test_identity_column_with_trailing_not_null_enable(interp):
    """``AUDIT_ID NUMBER GENERATED ALWAYS AS IDENTITY ... NOCYCLE
    NOKEEP NOSCALE NOT NULL ENABLE`` -- the IDENTITY rewriter now
    drops the trailing ENABLE / DISABLE / VALIDATE words from the
    remainder, so the column text that reaches the backend reads
    ``INTEGER NOT NULL PRIMARY KEY``."""
    db, _s, _e = interp
    db.run_source("""
        CREATE TABLE audit_log (
            audit_id NUMBER GENERATED ALWAYS AS IDENTITY
                MINVALUE 1 MAXVALUE 9999999999 INCREMENT BY 1 START WITH 1
                CACHE 20 NOORDER NOCYCLE NOKEEP NOSCALE NOT NULL ENABLE,
            action VARCHAR2(10)
        );
        INSERT INTO audit_log (action) VALUES ('CREATE');
        INSERT INTO audit_log (action) VALUES ('UPDATE');
    """)
    rewritten, _ = db.engine.prepare(
        "SELECT COUNT(*) FROM audit_log", lambda _n: (False, None))
    rows = db.engine.execute(rewritten, fetch=True).rows
    assert rows[0][0] == 2


# ---------------------------------------------------------------------------
# USING INDEX inline on PK/UK
# ---------------------------------------------------------------------------

def test_inline_using_index_on_primary_key(interp):
    """``CONSTRAINT PK_DEPT PRIMARY KEY (DEPTNO) USING INDEX ENABLE``
    -- ``USING INDEX`` adds nothing on the target engines (the
    backing index is implicit); strip it from the column-list and
    its ENABLE tail along with it."""
    db, _s, _e = interp
    db.run_source("""
        CREATE TABLE dept_rec (
            deptno NUMBER(2),
            dname  VARCHAR2(14) NOT NULL ENABLE,
            CONSTRAINT pk_dept PRIMARY KEY (deptno) USING INDEX ENABLE
        );
        INSERT INTO dept_rec VALUES (10, 'Accounting');
    """)
    rewritten, _ = db.engine.prepare(
        "SELECT dname FROM dept_rec WHERE deptno = 10",
        lambda _n: (False, None))
    rows = db.engine.execute(rewritten, fetch=True).rows
    assert rows == [("Accounting",)]


# ---------------------------------------------------------------------------
# Inline FK with the self-schema qualifier
# ---------------------------------------------------------------------------

def test_inline_fk_with_self_schema_qualifier(interp):
    """``REFERENCES "RECON_TEST"."DEPT" (deptno)`` inside an inline
    CREATE TABLE constraint -- Oracle dumps carry the fully qualified
    name even for same-schema references.  Strip the owner schema
    when it matches CURRENT_SCHEMA so SQLite / DuckDB accept the
    inline FK as written."""
    db, _s, engine = interp
    db.run_source("""
        CREATE USER recon_test IDENTIFIED BY recon_test;
        ALTER SESSION SET CURRENT_SCHEMA = recon_test;
        CREATE TABLE "RECON_TEST"."DEPT_REC" (
            deptno NUMBER(2),
            dname  VARCHAR2(14),
            CONSTRAINT pk_dept_rec PRIMARY KEY (deptno) USING INDEX ENABLE
        );
        CREATE TABLE "RECON_TEST"."EMP_REC" (
            empno  NUMBER(4),
            ename  VARCHAR2(10) NOT NULL ENABLE,
            deptno NUMBER(2),
            CONSTRAINT pk_emp_rec PRIMARY KEY (empno) USING INDEX ENABLE,
            CONSTRAINT fk_emp_dept FOREIGN KEY (deptno)
                REFERENCES "RECON_TEST"."DEPT_REC" (deptno) ENABLE
        );
    """)


# ---------------------------------------------------------------------------
# Global temporary table
# ---------------------------------------------------------------------------

def test_global_temporary_table_on_commit_delete_rows(interp):
    """``CREATE GLOBAL TEMPORARY TABLE t (...) ON COMMIT DELETE
    ROWS`` -- Oracle's temp-rows model made as a plain table on
    the target; the ON COMMIT policy is captured in the catalog
    and acted on at commit time."""
    db, _s, engine = interp
    db.run_source("""
        CREATE GLOBAL TEMPORARY TABLE staging_rows (
            row_id   NUMBER(10),
            payload  VARCHAR2(4000)
        ) ON COMMIT DELETE ROWS;
        INSERT INTO staging_rows VALUES (1, 'hello');
    """)
    rewritten, _ = db.engine.prepare(
        "SELECT COUNT(*) FROM staging_rows", lambda _n: (False, None))
    rows = db.engine.execute(rewritten, fetch=True).rows
    assert rows[0][0] == 1


# ---------------------------------------------------------------------------
# BLOB / CLOB / RAW column types
# ---------------------------------------------------------------------------

def test_timestamp_with_local_time_zone_lands_on_every_engine(interp):
    """Oracle's ``TIMESTAMP(6) WITH LOCAL TIME ZONE`` -- a timestamp
    rendered in the session's time zone -- isn't understood anywhere
    else.  On SQLite it collapses to plain TIMESTAMP; on DuckDB and
    Postgres it becomes ``TIMESTAMP WITH TIME ZONE`` (TIMESTAMPTZ)."""
    db, _s, _e = interp
    db.run_source("""
        CREATE TABLE audit_log (
            audit_id NUMBER(10) PRIMARY KEY,
            created_at TIMESTAMP(6) WITH LOCAL TIME ZONE
                        DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO audit_log (audit_id) VALUES (1);
    """)
    rewritten, _ = db.engine.prepare(
        "SELECT COUNT(*) FROM audit_log", lambda _n: (False, None))
    rows = db.engine.execute(rewritten, fetch=True).rows
    assert rows[0][0] == 1


def test_blob_clob_raw_column_types_land_on_every_engine(interp):
    """A CREATE TABLE declaring BLOB + CLOB + RAW(n) columns must
    survive the DDL rewrite on every target.  SQLite stores BLOB
    with BLOB affinity natively; DuckDB has a native BLOB type;
    Postgres remaps BLOB / RAW to BYTEA via ``rewrite_ddl_types``.
    The point of this test is that the DDL round-trips -- binding
    hex / byte literals is a separate concern."""
    db, _s, _e = interp
    db.run_source("""
        CREATE TABLE product_specs (
            product_id NUMBER(10),
            manual     CLOB,
            thumbnail  BLOB,
            checksum   RAW(32)
        );
        INSERT INTO product_specs (product_id, manual) VALUES (1, 'hello');
    """)
    rewritten, _ = db.engine.prepare(
        "SELECT product_id, manual FROM product_specs",
        lambda _n: (False, None))
    rows = db.engine.execute(rewritten, fetch=True).rows
    assert rows[0][0] == 1
    assert rows[0][1] == "hello"
