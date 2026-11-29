"""Transaction control on its own, as a worksheet runs each statement: the ``;``
may be left off at the end of the input, and COMMIT takes Oracle's clauses."""
import io

import pytest

from sqlingpl.interpreter import Interpreter


@pytest.fixture
def interp():
    i = Interpreter(stream=io.StringIO())
    i.run_source("CREATE TABLE tx_t (a NUMBER);\n")
    yield i
    i.close()


@pytest.mark.parametrize("text", [
    "commit", "commit;", "COMMIT WORK", "commit work;", "rollback", "rollback;",
    "rollback work", "rollback work;", "savepoint sp1", "commit comment 'nightly load'",
    "commit write nowait;", "commit write batch nowait", "commit force '1.2.3'",
    "rollback force '1.2.3'", "commit\n/",
])
def test_transaction_control_without_its_semicolon(interp, text):
    interp.run_source(text)


def test_rollback_to_a_savepoint_without_its_semicolon(interp):
    interp.run_source("INSERT INTO tx_t VALUES (1);\nsavepoint sp1;\nINSERT INTO tx_t VALUES (2);\n")
    interp.run_source("rollback to savepoint sp1")
    interp.run_source("commit")
    assert [r[0] for r in interp.engine.execute("SELECT a FROM tx_t", fetch=True).rows] == [1]


def test_commit_clauses_inside_a_block(interp):
    interp.run_source("BEGIN\n  INSERT INTO tx_t VALUES (3);\n  COMMIT WRITE NOWAIT;\n"
                      "  INSERT INTO tx_t VALUES (4);\n  ROLLBACK WORK;\nEND;\n/\n")
    assert [r[0] for r in interp.engine.execute("SELECT a FROM tx_t", fetch=True).rows] == [3]


def test_a_missing_semicolon_mid_script_is_still_an_error(interp):
    with pytest.raises(Exception):
        interp.run_source("commit\nselect 1 from dual;\n")
