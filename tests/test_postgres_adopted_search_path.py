"""Adopting a connection must not throw away the search_path it arrived with.

A host application opens a Postgres connection, puts its own schema first on
the search_path, and hands the connection to sqlingpl -- which is how formsrt
keeps one visitor's tables out of another's on a shared database. Attaching
the system schema used to do

    SET search_path = public, sqlingpl_sys

which discards whatever the session had, so every CREATE TABLE after that
landed in public: shared by every session on that database.

The system schema has to be reachable; what it must not do is decide where
the host's tables go.
"""
import os

import pytest

from sqlingpl.interpreter import Interpreter
from sqlingpl.sql_engine import SqlEngine


def _postgres():
    try:
        import psycopg
    except ImportError:
        return None
    for dsn in filter(None, [os.environ.get("SQLINGPL_PG_URL"), "dbname=sqlingpl_test"]):
        try:
            psycopg.connect(dsn, connect_timeout=2).close()
            return dsn
        except Exception:
            continue
    return None


DSN = _postgres()
pytestmark = pytest.mark.skipif(DSN is None, reason="No PostgreSQL reachable")


@pytest.fixture
def host_connection():
    """A connection the way a host application hands one over: its own
    schema, created and put first on the search_path."""
    import psycopg
    conn = psycopg.connect(DSN, autocommit=True)
    conn.execute("DROP SCHEMA IF EXISTS tenant_x CASCADE")
    conn.execute("CREATE SCHEMA tenant_x")
    # public is shared with every other session on this database, including
    # the run of this file that found the bug: start from nothing there too.
    for table in ("lands_here", "mine_only", "plain_one"):
        conn.execute("DROP TABLE IF EXISTS public.%s" % table)
    conn.execute("SET search_path = tenant_x, public")
    yield conn
    try:
        conn.execute("DROP SCHEMA IF EXISTS tenant_x CASCADE")
        conn.close()
    except Exception:
        pass


def _path(conn):
    return conn.execute("SHOW search_path").fetchone()[0]


def test_adopting_a_connection_keeps_its_schema_first(host_connection):
    SqlEngine(connection=host_connection, engine="postgres")
    parts = [p.strip().strip('"') for p in _path(host_connection).split(",")]
    assert parts[0] == "tenant_x"
    assert "sqlingpl_sys" in parts          # still reachable


def test_a_table_lands_in_the_host_s_schema(host_connection):
    interp = Interpreter(connection=host_connection, db_engine="postgres",
                         capture_output=True)
    interp.run_source("CREATE TABLE lands_here (n NUMBER);\n")
    where = host_connection.execute(
        "SELECT table_schema FROM information_schema.tables "
        "WHERE table_name = 'lands_here'").fetchall()
    assert [row[0] for row in where] == ["tenant_x"]


def test_two_adopted_connections_do_not_share_their_tables(host_connection):
    """The point of the schema: one host session's table is not another's."""
    import psycopg
    other = psycopg.connect(DSN, autocommit=True)
    try:
        other.execute("DROP SCHEMA IF EXISTS tenant_y CASCADE")
        other.execute("CREATE SCHEMA tenant_y")
        other.execute("SET search_path = tenant_y, public")
        one = Interpreter(connection=host_connection, db_engine="postgres",
                          capture_output=True)
        two = Interpreter(connection=other, db_engine="postgres",
                          capture_output=True)
        one.run_source("CREATE TABLE mine_only (n NUMBER);\n")
        with pytest.raises(Exception):
            two.run_source("SELECT n FROM mine_only;\n")
    finally:
        try:
            other.execute("DROP SCHEMA IF EXISTS tenant_y CASCADE")
            other.close()
        except Exception:
            pass


def test_a_connection_with_no_schema_of_its_own_still_works(host_connection):
    """The ordinary case: nothing special on the path, so public it is."""
    host_connection.execute("SET search_path = public")
    interp = Interpreter(connection=host_connection, db_engine="postgres",
                         capture_output=True)
    interp.run_source("DROP TABLE IF EXISTS plain_one;\n"
                      "CREATE TABLE plain_one (n NUMBER);\n")
    where = host_connection.execute(
        "SELECT table_schema FROM information_schema.tables "
        "WHERE table_name = 'plain_one'").fetchall()
    assert [row[0] for row in where] == ["public"]
    host_connection.execute("DROP TABLE IF EXISTS public.plain_one")
