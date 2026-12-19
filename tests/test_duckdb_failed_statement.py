"""A statement that fails inside a DuckDB transaction (2026-12-19).

DuckDB aborts the transaction on any run-time failure -- an overflow, a bad cast --
and stays aborted until ROLLBACK.  Only a constraint violation used to be cleaned up;
anything else left the next statement, however innocent, failing with "transaction is
aborted".  Now the rollback happens with the failure and the error says the
uncommitted work went with it (DuckDB has no statement-level rollback; Oracle keeps
it).  A failure caught before anything ran leaves the transaction as it was.
"""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


@pytest.fixture
def duck():
    i = Interpreter(db_engine="duckdb", capture_output=True)
    i.run_source("CREATE TABLE t (n NUMBER);\nINSERT INTO t VALUES (1);\n")
    return i


def test_the_next_statement_runs_after_a_run_time_failure(duck):
    with pytest.raises(PlsqlError) as raised:
        duck.query("SELECT CAST('abc' AS INTEGER) FROM dual")
    assert "uncommitted changes" in str(raised.value)
    assert duck.query("SELECT 7 FROM dual")[1] == [(7,)]
    assert duck.query("SELECT COUNT(*) FROM t")[1] == [(0,)]      # the INSERT went with it


def test_a_failure_before_anything_ran_keeps_the_transaction(duck):
    with pytest.raises(PlsqlError) as raised:
        duck.query("SELECT nosuch FROM t")
    assert "uncommitted changes" not in str(raised.value)
    assert duck.query("SELECT COUNT(*) FROM t")[1] == [(1,)]


def test_a_handler_carries_on(duck):
    duck.run_source("COMMIT;\n"
                    "BEGIN\n"
                    "  BEGIN EXECUTE IMMEDIATE 'SELECT CAST(''x'' AS INTEGER) FROM dual';\n"
                    "  EXCEPTION WHEN OTHERS THEN NULL; END;\n"
                    "  INSERT INTO t VALUES (2);\n"
                    "END;\n/\nCOMMIT;\n")
    assert [r[0] for r in duck.query("SELECT n FROM t ORDER BY n")[1]] == [1, 2]
