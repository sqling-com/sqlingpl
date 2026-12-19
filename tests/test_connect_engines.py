"""CONNECT target [engine] switches engine as well as database (2026-12-19).

The README said so, but CONNECT :memory: duckdb kept the adapter the session
had started with and opened SQLite again; an engine word other than DUCKDB was
not read at all; a postgresql://user@host URL was taken for an Oracle login and
ignored; and a CONNECT that failed left the session on nothing.
"""
import os

import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


def _pg_target():
    try:
        import psycopg
    except ImportError:
        return None
    for url in (os.environ.get("SQLINGPL_PG_URL"), "postgresql:///sqlingpl_test"):
        if not url:
            continue
        try:
            psycopg.connect(url, connect_timeout=2).close()
            return url
        except Exception:
            continue
    return None


PG = _pg_target()


@pytest.fixture
def interp():
    return Interpreter(capture_output=True)


def engine_of(interp):
    return interp.engine.engine, interp.engine.adapter.name


def test_sqlite_to_duckdb_and_back(interp):
    interp.run_source("CONNECT :memory: duckdb\n")
    assert engine_of(interp) == ("duckdb", "duckdb")
    # a DuckDB DATE column keeps its time: the real DuckDB adapter, not SQLite's
    interp.run_source("CREATE TABLE t (d DATE);\n"
                      "INSERT INTO t VALUES (TO_DATE('2026-01-01 10:30', 'YYYY-MM-DD HH24:MI'));\n")
    assert interp.query("SELECT TO_CHAR(d, 'HH24:MI') FROM t")[1] == [("10:30",)]
    assert interp.query("SELECT version() FROM dual")[1][0][0].startswith("v")
    interp.run_source("CONNECT :memory: sqlite\n")
    assert engine_of(interp) == ("sqlite", "sqlite")
    assert interp.query("SELECT sqlite_version() FROM dual")[1][0][0][0].isdigit()


def test_a_file_keeps_the_sessions_engine(interp, tmp_path):
    interp.run_source("CONNECT :memory: duckdb\n")
    interp.run_source("CONNECT %s\n" % (tmp_path / "x.duckdb"))
    assert engine_of(interp) == ("duckdb", "duckdb")


def test_a_failed_connect_leaves_the_session_where_it_was(interp):
    interp.run_source("CONNECT :memory: duckdb\n")
    with pytest.raises(PlsqlError) as raised:
        interp.run_source("CONNECT /no/such/dir/x.db sqlite\n")
    assert "/no/such/dir/x.db" in str(raised.value)
    assert engine_of(interp) == ("duckdb", "duckdb")
    assert interp.query("SELECT 1 FROM dual")[1] == [(1,)]


def test_an_oracle_login_is_still_acknowledged(interp):
    interp.run_source("CONNECT scott/tiger@orcl\n")
    assert engine_of(interp) == ("sqlite", "sqlite")
    assert "SCOTT" in "\n".join(interp.take_output())


@pytest.mark.skipif(PG is None or "://" not in PG, reason="No PostgreSQL URL reachable")
def test_a_postgres_url_is_a_database_not_an_oracle_login(interp):
    interp.run_source("CONNECT %s\n" % PG)
    assert engine_of(interp) == ("postgres", "postgres")
    interp.run_source("CONNECT :memory: sqlite\n")
    assert engine_of(interp) == ("sqlite", "sqlite")
