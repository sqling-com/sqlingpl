"""A global temporary table's rows belong to the session that wrote them.

Reported against the README (r/sqlite, 2026-12-03): session A inserts and
commits a row ON COMMIT PRESERVE ROWS; session B must see none of it, and
B closing must not take A's row. The table was one shared table, so B saw
A's rows and B's close emptied it for everyone. Now the shared table keeps
the definition and each connection writes to its own temporary copy.
"""
import os

import pytest

from sqlingpl import Interpreter


def _count(session, table="gtt"):
    return int(session.query("SELECT COUNT(*) FROM %s" % table)[1][0][0])


def _sessions(engine, tmp_path):
    database = str(tmp_path / ("g." + ("duckdb" if engine == "duckdb" else "sqlite")))
    return lambda: Interpreter(database=database, db_engine=engine, capture_output=True)


@pytest.fixture(params=["sqlite", "duckdb"])
def open_session(request, tmp_path):
    if request.param == "duckdb":
        pytest.importorskip("duckdb")
    return _sessions(request.param, tmp_path)


def test_rows_are_private_to_each_session(open_session):
    a = open_session()
    a.run_source("CREATE GLOBAL TEMPORARY TABLE gtt (id NUMBER) ON COMMIT PRESERVE ROWS;\n"
                 "INSERT INTO gtt VALUES (1);\nCOMMIT;")
    b = open_session()
    assert _count(b) == 0
    b.run_source("INSERT INTO gtt VALUES (2);\nINSERT INTO gtt VALUES (3);\nCOMMIT;")
    assert (_count(a), _count(b)) == (1, 2)
    b.close()
    assert _count(a) == 1                    # B's end took none of A's rows
    a.close()
    c = open_session()
    assert _count(c) == 0                    # nor does a new session inherit any
    assert _count(c, "user_tables WHERE table_name = 'GTT'") == 1


def test_delete_rows_clears_only_at_commit(open_session):
    s = open_session()
    s.run_source("CREATE GLOBAL TEMPORARY TABLE gtt (id NUMBER) ON COMMIT DELETE ROWS;\n"
                 "INSERT INTO gtt VALUES (1);")
    assert _count(s) == 1
    s.run_source("COMMIT;")
    assert _count(s) == 0


def test_a_session_opened_before_the_table_still_writes_its_own(open_session):
    b = open_session()
    a = open_session()
    a.run_source("CREATE GLOBAL TEMPORARY TABLE gtt (id NUMBER) ON COMMIT PRESERVE ROWS;\n"
                 "INSERT INTO gtt VALUES (1);\nCOMMIT;")
    b.run_source("INSERT INTO gtt VALUES (2);\nINSERT INTO gtt VALUES (3);\nCOMMIT;")
    assert (_count(a), _count(b)) == (1, 2)


def test_a_private_temporary_table_is_one_sessions(open_session):
    a = open_session()
    a.run_source("CREATE PRIVATE TEMPORARY TABLE ora$ptt_x (id NUMBER) "
                 "ON COMMIT PRESERVE DEFINITION;\nINSERT INTO ora$ptt_x VALUES (5);")
    assert _count(a, "ora$ptt_x") == 1
    with pytest.raises(Exception):
        open_session().query("SELECT COUNT(*) FROM ora$ptt_x")


def test_drop_table_drops_the_definition(open_session):
    a = open_session()
    a.run_source("CREATE GLOBAL TEMPORARY TABLE gtt (id NUMBER) ON COMMIT PRESERVE ROWS;\n"
                 "INSERT INTO gtt VALUES (1);\nDROP TABLE gtt;")
    with pytest.raises(Exception):
        open_session().query("SELECT COUNT(*) FROM gtt")


def test_a_schema_qualified_name_reaches_the_sessions_copy(tmp_path):
    open_session = _sessions("sqlite", tmp_path)
    a = open_session()
    a.run_source("CREATE USER hr IDENTIFIED BY x;\n"
                 "CREATE GLOBAL TEMPORARY TABLE hr.gq (id NUMBER) ON COMMIT PRESERVE ROWS;\n"
                 "INSERT INTO hr.gq VALUES (7);\nCOMMIT;")
    c = open_session()
    assert _count(c, "hr.gq") == 0
    c.run_source("INSERT INTO hr.gq VALUES (8);\nCOMMIT;")
    assert (_count(a, "hr.gq"), _count(c, "hr.gq")) == (1, 1)


def _postgres():
    env = os.environ.get("SQLINGPL_PG_URL")
    for dsn in filter(None, (env, "dbname=sqlingpl_test")):
        try:
            import psycopg
            psycopg.connect(dsn, connect_timeout=2).close()
            return dsn
        except Exception:
            continue
    return None


PG = _postgres()


@pytest.mark.skipif(PG is None, reason="No PostgreSQL reachable")
def test_rows_are_private_to_each_session_on_postgres():
    def open_session():
        return Interpreter(database=PG, db_engine="postgres", capture_output=True)
    a = open_session()
    try:
        a.run_source("DROP TABLE IF EXISTS gtt_pg;")
        a.run_source("CREATE GLOBAL TEMPORARY TABLE gtt_pg (id NUMBER) ON COMMIT PRESERVE ROWS;\n"
                     "INSERT INTO gtt_pg VALUES (1);\nCOMMIT;")
        b = open_session()
        assert _count(b, "gtt_pg") == 0
        b.run_source("INSERT INTO gtt_pg VALUES (2);\nCOMMIT;")
        b.close()
        assert _count(a, "gtt_pg") == 1
    finally:
        a.run_source("DROP TABLE gtt_pg;")
        a.close()
