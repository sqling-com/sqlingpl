"""Shared test helpers."""

from __future__ import annotations

import io
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# The Postgres tests look for SQLINGPL_PG_URL.  Unset, they ran only against a local
# socket's sqlingpl_test and otherwise skipped -- silently, on a machine whose Postgres is
# the local container.  Default to that container, as the MariaDB tests default to theirs.
os.environ.setdefault("SQLINGPL_PG_URL", "postgresql://postgres:pg@127.0.0.1:55432/sqlingpl_test")

from sqlingpl.interpreter import Interpreter          # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_session_user():
    """USER is process-wide (CONNECT and ALTER SESSION SET CURRENT_SCHEMA set
    it), so one test's ALTER SESSION used to become the next test's owner --
    its triggers then sat under CS_B or HW, out of reach of a fixture's
    DROP.  Every test starts and ends as the OS user."""
    from sqlingpl.sql_functions import set_session_user, set_session_user_resolver
    set_session_user(None)
    yield
    set_session_user(None)
    set_session_user_resolver(None)


# Which engine the suite runs against.  Set SQLINGPL_TEST_ENGINE=duckdb to run
# the whole suite a second time on DuckDB; behaviour should be identical.
ENGINE = os.environ.get("SQLINGPL_TEST_ENGINE", "sqlite")


class Session:
    """An interpreter with its output captured, for assertions."""

    def __init__(self, database=":memory:", engine=None):
        engine = engine or ENGINE
        self.stream = io.StringIO()
        self.interp = Interpreter(database=database, db_engine=engine,
                                  stream=self.stream)

    def run(self, source):
        """Run source and return everything it printed, as a list of lines."""
        before = self.stream.tell()
        self.interp.run_source(source)
        self.stream.seek(before)
        text = self.stream.read()
        self.stream.seek(0, io.SEEK_END)
        return [line for line in text.splitlines()]

    def raw(self, source):
        """Run source and return exactly what it printed, unsplit."""
        before = self.stream.tell()
        self.interp.run_source(source)
        self.stream.seek(before)
        text = self.stream.read()
        self.stream.seek(0, io.SEEK_END)
        return text

    def block(self, body, declare=""):
        """Run a bare block body, saving the DECLARE/BEGIN/END boilerplate."""
        head = "DECLARE\n%s\n" % declare if declare else ""
        return self.run("%sBEGIN\n%s\nEND;\n/\n" % (head, body))

    def value(self, expression, declare=""):
        """Evaluate one expression and return the printed result."""
        lines = self.block("DBMS_OUTPUT.PUT_LINE(%s);" % expression, declare)
        return lines[0] if lines else ""

    def close(self):
        self.interp.close()


@pytest.fixture
def session():
    s = Session()
    yield s
    s.close()


@pytest.fixture
def db_file(tmp_path):
    return str(tmp_path / "test.db")
