"""``ALTER SESSION SET CURRENT_SCHEMA = X`` routes bare DDL to X.

An Oracle schema export (``stocks.ddl`` / ``ledger.ddl``) writes bare
``CREATE TABLE "T"`` with no schema prefix and expects the surrounding
session's CURRENT_SCHEMA to decide where ``T`` lands.  On SQLite, each
schema is an attached database -- without the prefix the DDL would land
in ``main`` regardless of CURRENT_SCHEMA.  This suite drives the
rewrite that puts ``X.`` in front of a bare name when X is already
attached.
"""

from __future__ import annotations

import io
import os
import sqlite3
import pytest

from sqlingpl.interpreter import Interpreter


@pytest.fixture
def workspace(tmp_path):
    """A fresh directory + a database handle.  Each test's attached
    schemas live beside the main db in the tmp dir."""
    main_path = str(tmp_path / "wk.db")
    stream = io.StringIO()
    db = Interpreter(database=main_path, db_engine="sqlite", stream=stream)
    yield db, tmp_path, main_path
    try:
        db.close()
    except Exception:
        pass


def _tables_in(path):
    try:
        return sorted(r[0] for r in
                      sqlite3.connect(path).execute(
                          "SELECT name FROM sqlite_master "
                          "WHERE type='table' AND name != 'dual'"
                      ).fetchall())
    except sqlite3.DatabaseError:
        return []


def _views_in(path):
    try:
        return sorted(r[0] for r in
                      sqlite3.connect(path).execute(
                          "SELECT name FROM sqlite_master "
                          "WHERE type='view'"
                      ).fetchall())
    except sqlite3.DatabaseError:
        return []


# ---------------------------------------------------------------------------
# The core promise
# ---------------------------------------------------------------------------

def test_bare_create_table_lands_in_current_schema(workspace):
    db, folder, main = workspace
    db.run_source("""
        CREATE USER ledger IDENTIFIED BY ledger;
        ALTER SESSION SET CURRENT_SCHEMA = ledger;
        CREATE TABLE bare (x NUMBER);
    """)
    db.close()
    assert _tables_in(main) == []
    assert _tables_in(str(folder / "wk_ledger.db")) == ["bare"]


def test_explicit_prefix_still_routes_to_that_schema(workspace):
    """``ledger.marked`` -- an explicit qualifier is unchanged by the
    rewrite; the view routes to ledger.db the same way a bare name
    would under CURRENT_SCHEMA=ledger."""
    db, folder, main = workspace
    db.run_source("""
        CREATE USER ledger IDENTIFIED BY ledger;
        ALTER SESSION SET CURRENT_SCHEMA = main;
        CREATE TABLE ledger.marked (x NUMBER);
    """)
    db.close()
    assert _tables_in(main) == []
    assert _tables_in(str(folder / "wk_ledger.db")) == ["marked"]


def test_bare_create_view_routes_too(workspace):
    """VIEW DDL takes the same path as TABLE DDL -- Oracle schema
    exports mix the two freely, and a view that lands in main while
    its base table lands in ledger would never resolve."""
    db, folder, main = workspace
    db.run_source("""
        CREATE USER ledger IDENTIFIED BY ledger;
        ALTER SESSION SET CURRENT_SCHEMA = ledger;
        CREATE TABLE src (x NUMBER);
        CREATE OR REPLACE FORCE EDITIONABLE VIEW "V1" AS SELECT * FROM src;
    """)
    db.close()
    assert _tables_in(main) == []
    assert _views_in(main) == []
    ledger_db = str(folder / "wk_ledger.db")
    assert _tables_in(ledger_db) == ["src"]
    assert _views_in(ledger_db) == ["V1"]


def test_bare_create_sequence_and_index_route(workspace):
    """SEQUENCE and INDEX ride on the same rewrite -- CREATE INDEX
    carries two names (the index itself and the ON-table), and both
    get the schema prefix when the ON-table is bare."""
    db, folder, main = workspace
    db.run_source("""
        CREATE USER ledger IDENTIFIED BY ledger;
        ALTER SESSION SET CURRENT_SCHEMA = ledger;
        CREATE SEQUENCE seq_x;
        CREATE TABLE t (id NUMBER, name VARCHAR2(20));
        CREATE INDEX ix_t_name ON t (name);
    """)
    db.close()
    assert _tables_in(str(folder / "wk_ledger.db")) == ["t"]


def test_main_schema_is_a_no_op(workspace):
    """``CURRENT_SCHEMA = main`` is the default -- the rewrite must
    not fire for it, since prefixing with ``main.`` is correct but
    adds noise.  (The condition reads ``schema_lower != 'main'``.)"""
    db, folder, main = workspace
    db.run_source("""
        ALTER SESSION SET CURRENT_SCHEMA = main;
        CREATE TABLE t_in_main (x NUMBER);
    """)
    db.close()
    assert _tables_in(main) == ["t_in_main"]


def test_alter_session_auto_attaches_new_schema(workspace):
    """``ALTER SESSION SET CURRENT_SCHEMA = ghost`` on a name that
    was never ``CREATE USER``'d still auto-attaches ghost.db -- the
    interpreter treats the SET as "bring the schema into being"
    the same way Oracle creates the schema implicitly when the
    first object lands in it.  The subsequent bare DDL then
    routes to ghost.db by the normal rewrite."""
    db, folder, main = workspace
    db.run_source("""
        ALTER SESSION SET CURRENT_SCHEMA = ghost;
        CREATE TABLE t (x NUMBER);
    """)
    db.close()
    assert _tables_in(main) == []
    assert _tables_in(str(folder / "wk_ghost.db")) == ["t"]


# ---------------------------------------------------------------------------
# Cross-session persistence
# ---------------------------------------------------------------------------

def test_users_persist_across_sessions(workspace, tmp_path):
    """The ``CREATE USER X`` that attaches X.db on first use must stay
    attached (or re-attach) in a later session -- the stocks + ledger
    workflow runs stocks.ddl first, closes, then runs ledger.ddl against
    the same main.  Both schemas keep their routing."""
    db, folder, main = workspace
    db.run_source("""
        CREATE USER stocks IDENTIFIED BY stocks;
        CREATE USER ledger  IDENTIFIED BY ledger;
    """)
    db.close()
    # Second session over the same main.
    stream = io.StringIO()
    db2 = Interpreter(database=main, db_engine="sqlite", stream=stream)
    db2.run_source("""
        ALTER SESSION SET CURRENT_SCHEMA = ledger;
        CREATE TABLE invoice (id NUMBER);
    """)
    db2.close()
    assert _tables_in(main) == []
    assert _tables_in(str(folder / "wk_ledger.db")) == ["invoice"]


# ---------------------------------------------------------------------------
# DML: the same table in two schemas
# ---------------------------------------------------------------------------

def _rows_in(path, table):
    return sorted(r[0] for r in sqlite3.connect(path).execute('SELECT * FROM "%s"' % table).fetchall())


def test_bare_dml_reaches_the_current_schemas_table(workspace):
    """A full export loads HR's T, then FIN's T: SQLite resolves a bare
    name to the first attached database that has it, so FIN's rows went
    into HR's table.  INSERT / UPDATE / DELETE now take CURRENT_SCHEMA's."""
    db, folder, main = workspace
    db.run_source("""
        ALTER SESSION SET CURRENT_SCHEMA = hrx;
        CREATE TABLE "T" ("ID" NUMBER);
        INSERT INTO "T" ("ID") VALUES (1);
        ALTER SESSION SET CURRENT_SCHEMA = finx;
        CREATE TABLE "T" ("ID" NUMBER);
        INSERT INTO "T" ("ID") VALUES (2);
        UPDATE t SET id = id + 10;
        ALTER SESSION SET CURRENT_SCHEMA = hrx;
        INSERT INTO t VALUES (3);
        DELETE FROM T WHERE id = 1;
        COMMIT;
    """)
    db.close()
    assert _rows_in(str(folder / "wk_hrx.db"), "T") == [3]
    assert _rows_in(str(folder / "wk_finx.db"), "T") == [12]


def test_bare_dml_falls_through_when_the_schema_lacks_the_table(workspace):
    """A table only another schema has is still found the way SQLite
    finds it -- the prefix goes on only when the current schema holds
    the name."""
    db, folder, main = workspace
    db.run_source("""
        ALTER SESSION SET CURRENT_SCHEMA = hrx;
        CREATE TABLE only_hr (id NUMBER);
        ALTER SESSION SET CURRENT_SCHEMA = finx;
        INSERT INTO only_hr VALUES (7);
        COMMIT;
    """)
    db.close()
    assert _rows_in(str(folder / "wk_hrx.db"), "only_hr") == [7]
