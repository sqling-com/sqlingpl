"""What the PL/SQL Web Toolkit gateway (owart) met when its applications -- the App
Builder, the Wiki -- first ran on Postgres. Each test is one of those gaps."""
import os

import pytest

from sqlingpl.cli import _engine_of
from sqlingpl.interpreter import Interpreter
from sqlingpl.sql_engine import rewrite_keep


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
needs_pg = pytest.mark.skipif(DSN is None, reason="No PostgreSQL reachable")

TABLES = ("gw_lov", "gw_menu", "gw_keep")
PACKAGES = ("gw_ping", "gw_pong")


@pytest.fixture
def pg():
    interp = Interpreter(database=DSN, db_engine="postgres", capture_output=True)

    def clean():
        conn = interp.engine.connection
        conn.rollback()
        for table in TABLES:
            conn.execute("DROP TABLE IF EXISTS %s CASCADE" % table)
        for package in PACKAGES:
            conn.execute("DROP SCHEMA IF EXISTS %s CASCADE" % package)
        conn.commit()
    clean()
    yield interp
    clean()
    interp.engine.connection.close()


@needs_pg
def test_an_apostrophe_in_a_ddl_comment_does_not_hide_the_types_after_it(pg):
    """'-- its first column's name' was read as a string opening, and VARCHAR2(400)
    on the next line reached Postgres untranslated."""
    pg.run_source("CREATE TABLE gw_lov (\n"
                  "  key_column VARCHAR2(128) NOT NULL,   -- with a query: its first column's name\n"
                  "  show_expr  VARCHAR2(400) NOT NULL,   -- LASTNAME || ', ' || FIRSTNAME\n"
                  "  note       VARCHAR2(10)              /* it's a note */\n"
                  ");\n")
    pg.run_source("INSERT INTO gw_lov VALUES ('a', 'b', 'c');\n")
    assert pg.query("SELECT key_column, show_expr, note FROM gw_lov")[1] == [("a", "b", "c")]


@needs_pg
def test_a_bind_tested_only_for_null_is_typed(pg):
    """`:p IS NULL` with a NULL bind gave Postgres nothing to type it by."""
    pg.run_source("CREATE TABLE gw_menu (app_id VARCHAR2(5), page_id NUMBER);\n"
                  "INSERT INTO gw_menu VALUES ('SH', NULL);\nINSERT INTO gw_menu VALUES ('SH', 3);\n")
    got = pg.query("SELECT COUNT(*) FROM gw_menu WHERE app_id = ? AND (page_id = ? OR (? IS NULL AND page_id IS NULL))",
                   ["SH", None, None])[1]
    assert int(got[0][0]) == 1
    got = pg.query("SELECT COUNT(*) FROM gw_menu WHERE (page_id = ? OR (? IS NULL AND page_id IS NULL))", [3, 3])[1]
    assert int(got[0][0]) == 1


@needs_pg
def test_keep_dense_rank_on_postgres_counts_ties_as_oracle_does(pg):
    pg.run_source("CREATE TABLE gw_keep (g NUMBER, who VARCHAR2(5), d DATE);\n"
                  "INSERT INTO gw_keep VALUES (1, 'a', DATE '2024-01-03');\n"
                  "INSERT INTO gw_keep VALUES (1, 'b', DATE '2024-01-01');\n"
                  "INSERT INTO gw_keep VALUES (1, 'c', DATE '2024-01-01');\n"
                  "INSERT INTO gw_keep VALUES (2, 'z', NULL);\n"
                  "INSERT INTO gw_keep VALUES (2, 'y', DATE '2024-01-01');\n")
    rows = pg.query("SELECT g, MAX(who) KEEP (DENSE_RANK FIRST ORDER BY d),"
                    " MIN(who) KEEP (DENSE_RANK LAST ORDER BY d),"
                    " COUNT(*) KEEP (DENSE_RANK FIRST ORDER BY d),"
                    " MAX(who) KEEP (DENSE_RANK FIRST ORDER BY d DESC),"
                    " MIN(who) KEEP (DENSE_RANK LAST ORDER BY d DESC) FROM gw_keep GROUP BY g ORDER BY g")[1]
    # the same answers as on SQLite (test_web_toolkit_gaps), which match Oracle's
    assert [(int(g), a, b, int(n), c, d) for g, a, b, n, c, d in rows] == [
        (1, "c", "a", 2, "a", "b"), (2, "y", "z", 1, "z", "y")]


def test_keep_rewrites_for_postgres_through_a_subquery():
    sql = rewrite_keep("SELECT MAX(x) KEEP (DENSE_RANK LAST ORDER BY y) FROM t", "postgres")
    assert "unnest(array_agg(x))" in sql and "ORDER BY y DESC NULLS FIRST" in sql


@needs_pg
def test_two_packages_that_call_each_other_compile_once(pg):
    """Each partial native compile retried the other package, unchanged, for ever."""
    pg.run_source(
        "CREATE OR REPLACE PACKAGE gw_ping AS FUNCTION f(n NUMBER) RETURN NUMBER; FUNCTION g RETURN NUMBER; END;\n/\n"
        "CREATE OR REPLACE PACKAGE gw_pong AS FUNCTION f(n NUMBER) RETURN NUMBER; FUNCTION g RETURN NUMBER; END;\n/\n"
        "CREATE OR REPLACE PACKAGE BODY gw_ping AS\n"
        "  FUNCTION f(n NUMBER) RETURN NUMBER IS BEGIN RETURN CASE WHEN n > 0 THEN gw_pong.f(n - 1) ELSE 0 END; END;\n"
        "  FUNCTION g RETURN NUMBER IS BEGIN RETURN 1; END;\n"
        "END;\n/\n"
        "CREATE OR REPLACE PACKAGE BODY gw_pong AS\n"
        "  FUNCTION f(n NUMBER) RETURN NUMBER IS BEGIN RETURN CASE WHEN n > 0 THEN gw_ping.f(n - 1) ELSE 0 END; END;\n"
        "  FUNCTION g RETURN NUMBER IS BEGIN RETURN 2; END;\n"
        "END;\n/\n")
    pg.run_source("BEGIN dbms_output.put_line(gw_ping.f(3) || gw_ping.g || gw_pong.g); END;\n/\n")
    assert pg.take_output()[-1] == "012"


@pytest.mark.parametrize("database, engine", [
    ("postgresql://u@h/d", "postgres"), ("postgres://u@h/d", "postgres"),
    ("mariadb://u@h/d", "mariadb"), ("app.db", "sqlite"), (None, "sqlite")])
def test_the_command_line_takes_the_engine_from_a_database_url(database, engine):
    assert _engine_of(database) == engine


@needs_pg
def test_to_date_with_a_mask_plus_days(pg):
    """The PL/SQL playground on pgLite: TO_DATE('01-01-1999','MM-DD-YYYY') + 10 reached
    Postgres as timestamp + integer -- the date arithmetic did not know TO_DATE with a
    mask had become sqlingpl_to_timestamp by then."""
    rows = pg.query("SELECT to_date('01-01-1999','MM-DD-YYYY')+10, TO_DATE('1999-01-01', 'YYYY-MM-DD') - 1,"
                    " TO_DATE('1999-01-11','YYYY-MM-DD') - TO_DATE('1999-01-01','YYYY-MM-DD') FROM dual")[1][0]
    assert [str(rows[0])[:10], str(rows[1])[:10], int(rows[2])] == ["1999-01-11", "1998-12-31", 10]
