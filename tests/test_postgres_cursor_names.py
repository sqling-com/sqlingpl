"""Names in a cursor's query, on Postgres, which folds unquoted names to lower
case and keeps quoted ones as written.

A cursor FOR loop went to the database by its own path (open_cursor), which
missed the step that takes the quotes off Oracle's "EMP": SELECT ... INTO
found the table and FOR r IN (the same SELECT) did not. TABLE(v) named its
column "COLUMN_VALUE", quoted, so an unquoted column_value missed it.
"""
import os
import uuid

import pytest

from sqlingpl import Interpreter


def _try_connect(dsn):
    try:
        import psycopg
        psycopg.connect(dsn, connect_timeout=2).close()
        return True
    except Exception:
        return False


def _pick_target():
    env = os.environ.get("SQLINGPL_PG_URL")
    if env and _try_connect(env):
        return env
    if _try_connect("dbname=sqlingpl_test"):
        return "dbname=sqlingpl_test"
    return None


TARGET = _pick_target()
pytestmark = pytest.mark.skipif(TARGET is None, reason="No PostgreSQL reachable")


@pytest.fixture
def pg():
    interp = Interpreter(database=TARGET, db_engine="postgres", capture_output=True)
    yield interp
    interp.close()


def output(interp, source):
    interp.run_source(source)
    return "\n".join(interp.take_output())


def test_a_cursor_reads_a_quoted_upper_case_table(pg):
    name = "T_" + uuid.uuid4().hex[:8].upper()
    try:
        text = output(pg, """
CREATE TABLE "%s" ("ENAME" VARCHAR2(10));
INSERT INTO %s VALUES ('x');
BEGIN
  FOR r IN (SELECT "ENAME" FROM "%s") LOOP
    DBMS_OUTPUT.PUT_LINE('got ' || r.ename);
  END LOOP;
END;
/
""" % (name, name, name))
        assert "got x" in text
    finally:
        pg.run_source("DROP TABLE %s;" % name)


def test_table_of_a_collection_variable_has_column_value(pg):
    text = output(pg, """
DECLARE
  TYPE nt IS TABLE OF NUMBER;
  v nt := nt(4, 5);
BEGIN
  FOR r IN (SELECT column_value c FROM TABLE(v) ORDER BY 1) LOOP
    DBMS_OUTPUT.PUT_LINE('v ' || r.c);
  END LOOP;
  FOR r IN (SELECT "COLUMN_VALUE" c FROM TABLE(v) WHERE column_value > 4) LOOP
    DBMS_OUTPUT.PUT_LINE('q ' || r.c);
  END LOOP;
END;
/
""")
    assert "v 4" in text and "v 5" in text and "q 5" in text



def test_user_synonyms_and_drop_synonym_on_postgres(pg):
    # The dictionary's user was WEB_USER until a CONNECT or ALTER SESSION
    # (so USER_SYNONYMS showed none), and DROP SYNONYM's lookup passed ? to
    # psycopg, failed in silence, and said ORA-01434 for one that was there.
    name = "us_" + uuid.uuid4().hex[:6]
    pg.run_source("CREATE TABLE %s_t (id NUMBER);\nCREATE SYNONYM %s FOR %s_t;" % (name, name, name))
    try:
        rows = pg.query("SELECT table_name FROM user_synonyms WHERE synonym_name = '%s'" % name.upper())[1]
        assert [r[0] for r in rows] == [name.upper() + "_T"]
        pg.run_source("DROP SYNONYM %s;" % name)
        assert pg.query("SELECT COUNT(*) FROM all_synonyms WHERE synonym_name = '%s'" % name.upper())[1][0][0] == 0
    finally:
        pg.run_source("DROP SYNONYM IF EXISTS %s;\nDROP TABLE %s_t;" % (name, name))

