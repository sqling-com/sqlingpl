"""Transaction control: nothing is committed until something says so.

Durability is checked by reopening the database in a *new* session, because
that is the only thing that proves a commit actually happened.
"""

import os
import subprocess
import sys

import pytest

from conftest import Session
from sqlingpl import Interpreter, PlsqlError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def db(tmp_path):
    """A file database with an empty table, committed and closed."""
    path = str(tmp_path / "tx.db")
    session = Session(path)
    session.run("CREATE TABLE t (a INTEGER);\n")
    session.interp.close()
    return path


def rows(path):
    """Row count as seen by a brand new session."""
    session = Session(path)
    try:
        return int(session.interp.query("SELECT COUNT(*) FROM t")[1][0][0])
    finally:
        session.interp.close()


def run_script(path, source, expect_failure=False):
    session = Session(path)
    try:
        session.run(source)
    except PlsqlError:
        if not expect_failure:
            raise
    finally:
        session.interp.close()


# ---------------------------------------------------------------------------
# The basic promise
# ---------------------------------------------------------------------------

def test_uncommitted_work_is_invisible_to_another_session(db):
    session = Session(db)
    try:
        session.run("INSERT INTO t VALUES (1);\n")
        # Still pending: a separate session must not see it.
        assert rows(db) == 0
        session.run("COMMIT;\n")
        assert rows(db) == 1
    finally:
        session.interp.close()


def test_rollback_discards(db):
    run_script(db, "INSERT INTO t VALUES (1);\nROLLBACK;\n")
    assert rows(db) == 0


def test_commit_persists(db):
    run_script(db, "INSERT INTO t VALUES (1);\nCOMMIT;\n")
    assert rows(db) == 1


def test_a_clean_end_of_session_commits(db):
    # SQL*Plus commits on a normal EXIT; so does closing an interpreter.
    run_script(db, "INSERT INTO t VALUES (1);\n")
    assert rows(db) == 1


def test_rollback_after_commit_keeps_the_committed_work(db):
    run_script(db, "INSERT INTO t VALUES (1);\nCOMMIT;\n"
                   "INSERT INTO t VALUES (2);\nROLLBACK;\n")
    assert rows(db) == 1


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

def test_an_error_rolls_back_pending_work(db):
    # The defect this suite exists for: a script that fails half way must not
    # leave the first half committed.
    run_script(db, "INSERT INTO t VALUES (1);\n"
                   "BEGIN RAISE_APPLICATION_ERROR(-20001,'boom'); END;\n/\n",
               expect_failure=True)
    assert rows(db) == 0


def test_an_error_after_a_commit_keeps_the_committed_part(db):
    run_script(db, "INSERT INTO t VALUES (1);\nCOMMIT;\n"
                   "INSERT INTO t VALUES (2);\n"
                   "BEGIN RAISE_APPLICATION_ERROR(-20001,'boom'); END;\n/\n",
               expect_failure=True)
    assert rows(db) == 1


def test_a_failing_sql_statement_rolls_back_the_transaction(db):
    run_script(db, "INSERT INTO t VALUES (1);\n"
                   "INSERT INTO no_such_table VALUES (1);\n",
               expect_failure=True)
    assert rows(db) == 0


def test_an_exception_handled_in_plsql_does_not_roll_back(db):
    # The block handles its own error, so the session never fails and the
    # work stands.
    run_script(db, """
        BEGIN
          INSERT INTO t VALUES (1);
          RAISE ZERO_DIVIDE;
        EXCEPTION
          WHEN ZERO_DIVIDE THEN NULL;
        END;
        /
    """)
    assert rows(db) == 1


# ---------------------------------------------------------------------------
# Internal housekeeping must not commit for you
# ---------------------------------------------------------------------------

def test_the_program_catalog_does_not_commit_pending_work(db):
    # Creating the catalog table is DDL, and DDL commits -- but it is the
    # interpreter's bookkeeping, triggered by a name lookup, and must be
    # invisible to the user's transaction.
    session = Session(db)
    try:
        session.run("INSERT INTO t VALUES (1);\n")
        # Any unresolved name sends the interpreter to the catalog.
        session.run("BEGIN DBMS_OUTPUT.PUT_LINE('x'); END;\n/\n")
        assert rows(db) == 0, "catalog access committed the user's transaction"
        session.run("ROLLBACK;\n")
        assert rows(db) == 0
    finally:
        session.interp.close()


def test_creating_a_stored_procedure_commits_like_oracle_ddl(db):
    # Oracle's CREATE PROCEDURE is DDL and does commit; that part is faithful.
    session = Session(db)
    try:
        session.run("INSERT INTO t VALUES (1);\n")
        session.run("CREATE OR REPLACE PROCEDURE p IS BEGIN NULL; END;\n/\n")
        assert rows(db) == 1
    finally:
        session.interp.close()


# ---------------------------------------------------------------------------
# AUTOCOMMIT
# ---------------------------------------------------------------------------

def test_autocommit_is_off_by_default(db):
    session = Session(db)
    try:
        session.run("INSERT INTO t VALUES (1);\n")
        assert rows(db) == 0
    finally:
        session.interp.close()


def test_autocommit_on_commits_each_statement(db):
    session = Session(db)
    try:
        session.run("SET AUTOCOMMIT ON\nINSERT INTO t VALUES (1);\n")
        assert rows(db) == 1
    finally:
        session.interp.close()


def test_autocommit_survives_a_later_error(db):
    run_script(db, "SET AUTOCOMMIT ON\n"
                   "INSERT INTO t VALUES (1);\n"
                   "BEGIN RAISE_APPLICATION_ERROR(-20001,'boom'); END;\n/\n",
               expect_failure=True)
    assert rows(db) == 1


def test_autocommit_n_commits_every_n_statements(db):
    session = Session(db)
    try:
        session.run("SET AUTOCOMMIT 2\nINSERT INTO t VALUES (1);\n")
        assert rows(db) == 0, "should still be waiting for the second statement"
        session.run("INSERT INTO t VALUES (2);\n")
        assert rows(db) == 2
    finally:
        session.interp.close()


def test_show_autocommit(session):
    assert session.run("SHOW AUTOCOMMIT\n") == ["autocommit OFF"]
    assert session.run("SET AUTOCOMMIT ON\nSHOW AUTOCOMMIT\n") == ["autocommit 1"]


# ---------------------------------------------------------------------------
# EXIT and WHENEVER SQLERROR
# ---------------------------------------------------------------------------

def test_exit_rollback_discards(db):
    run_script(db, "INSERT INTO t VALUES (1);\nEXIT ROLLBACK\n")
    assert rows(db) == 0


def test_exit_commit_persists(db):
    run_script(db, "INSERT INTO t VALUES (1);\nEXIT COMMIT\n")
    assert rows(db) == 1


def test_whenever_sqlerror_continue_carries_on(db):
    run_script(db, "WHENEVER SQLERROR CONTINUE\n"
                   "INSERT INTO t VALUES (1);\n"
                   "BEGIN RAISE_APPLICATION_ERROR(-20001,'ignored'); END;\n/\n"
                   "INSERT INTO t VALUES (2);\n")
    assert rows(db) == 2


def test_whenever_sqlerror_continue_rollback_discards_but_carries_on(db):
    run_script(db, "WHENEVER SQLERROR CONTINUE ROLLBACK\n"
                   "INSERT INTO t VALUES (1);\n"
                   "BEGIN RAISE_APPLICATION_ERROR(-20001,'boom'); END;\n/\n"
                   "INSERT INTO t VALUES (2);\n")
    assert rows(db) == 1, "the first insert was rolled back, the second stands"


def test_whenever_sqlerror_exit_commit_keeps_the_work(db):
    run_script(db, "WHENEVER SQLERROR EXIT COMMIT\n"
                   "INSERT INTO t VALUES (1);\n"
                   "BEGIN RAISE_APPLICATION_ERROR(-20001,'boom'); END;\n/\n",
               expect_failure=True)
    assert rows(db) == 1


def test_whenever_needs_a_condition(session):
    with pytest.raises(PlsqlError):
        session.run("WHENEVER NONSENSE EXIT\n")


def test_whenever_oserror_is_accepted(session):
    session.run("WHENEVER OSERROR EXIT\n")


# ---------------------------------------------------------------------------
# The command line
# ---------------------------------------------------------------------------

def test_cli_script_failure_rolls_back(tmp_path):
    database = str(tmp_path / "cli.db")
    setup = subprocess.run(
        [sys.executable, "-m", "sqlingpl", "-d", database, "-c",
         "CREATE TABLE t (a INTEGER);"],
        cwd=ROOT, capture_output=True, text=True)
    assert setup.returncode == 0, setup.stderr

    failed = subprocess.run(
        [sys.executable, "-m", "sqlingpl", "-d", database, "-c",
         "INSERT INTO t VALUES (1);\n"
         "BEGIN RAISE_APPLICATION_ERROR(-20001,'boom'); END;"],
        cwd=ROOT, capture_output=True, text=True)
    assert failed.returncode == 1

    check = subprocess.run(
        [sys.executable, "-m", "sqlingpl", "-d", database, "-c",
         "SET FEEDBACK OFF\nSET HEADING OFF\nSELECT COUNT(*) FROM t;"],
        cwd=ROOT, capture_output=True, text=True)
    assert "0" in check.stdout, check.stdout


# ---------------------------------------------------------------------------
# Adopted connections
# ---------------------------------------------------------------------------

def test_an_adopted_connection_is_left_for_the_host_to_resolve(tmp_path):
    import sqlite3
    path = str(tmp_path / "host.db")
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE t (a INTEGER)")
    connection.commit()

    interpreter = Interpreter(connection=connection, capture_output=True)
    interpreter.run_source("INSERT INTO t VALUES (1);\n")
    interpreter.close()

    # sqlingpl neither committed nor rolled back: the host still decides.
    assert connection.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
    connection.rollback()
    assert connection.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    connection.close()
