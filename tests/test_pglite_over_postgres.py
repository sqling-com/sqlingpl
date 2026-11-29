"""The Playground's engine -- the pgLite adapter -- driven over a real Postgres
(``PsycopgBridge``), for what only shows up there: a failed statement aborts
the whole transaction, and SQL reaches Postgres's own parser.

Each of these broke a Playground example on sqling.com (2026-10-14):
  - a catalog lookup that failed inside the user's transaction took the rows
    before it with it (database.sql: dept seeded, then "no dept 10");
  - JSON paths were sent as ``value#>>'{a}'``, which the Oracle ``#``-name
    rule read as an identifier (modern.sql's JSON_TABLE);
  - UPDATING / DELETING inside a native trigger's SQL reached Postgres as
    column names (modern.sql's salary audit).
"""
import os

import pytest

from sqlingpl import Interpreter

URL = os.environ.get("SQLINGPL_PG_URL",
                     "postgresql://postgres:pg@127.0.0.1:55432/sqlingpl_test")
SERVER = URL.rsplit("/", 1)[0] + "/"


def _reachable():
    try:
        import psycopg
        psycopg.connect(SERVER + "postgres", connect_timeout=2).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _reachable(), reason="No PostgreSQL reachable")


@pytest.fixture
def db():
    import psycopg
    from sqlingpl.pglite_bridge import PsycopgBridge
    with psycopg.connect(SERVER + "postgres", autocommit=True) as c:
        c.execute("DROP DATABASE IF EXISTS sqlingpl_pglite WITH (FORCE)")
        c.execute("CREATE DATABASE sqlingpl_pglite")
    interp = Interpreter(database=PsycopgBridge(SERVER + "sqlingpl_pglite"),
                         db_engine="pglite", capture_output=True)
    yield interp
    interp.close()


def output(db, source):
    db.run_source(source)
    return "\n".join(db.take_output())


def test_rows_inserted_before_a_plsql_block_survive_its_catalog_lookups(db):
    text = output(db, """
CREATE TABLE dept (id INTEGER PRIMARY KEY, name VARCHAR(30));
CREATE TABLE emp (id INTEGER PRIMARY KEY, dept INTEGER REFERENCES dept(id));
INSERT INTO dept VALUES (10, 'Engineering');
BEGIN
  INSERT INTO emp (id, dept) VALUES (1, 10);
  COMMIT;
END;
/
SELECT COUNT(*) AS n FROM emp;
""")
    assert "| 1 " in text


def test_a_failed_lookup_leaves_the_transaction_usable(db):
    db.run_source("CREATE TABLE t (n NUMBER);\nINSERT INTO t VALUES (1);\n")
    assert db.engine.probe("SELECT * FROM no_such_table_here") is None
    db.run_source("INSERT INTO t VALUES (2);\nCOMMIT;\n")
    assert "2 rows selected" in output(db, "SELECT n FROM t;")


def test_json_table_and_nested_json_value(db):
    text = output(db, """
SELECT jt.sku, jt.qty FROM JSON_TABLE('[{"sku":"A","qty":2},{"sku":"B","qty":5}]', '$[*]'
  COLUMNS (sku VARCHAR2(10) PATH '$.sku', qty NUMBER PATH '$.qty')) jt;
SELECT JSON_VALUE('{"user":{"name":"ADA"}}', '$.user.name') AS name FROM dual;
""")
    assert "| B " in text and "| ADA " in text


def test_trigger_event_words_inside_a_native_triggers_sql(db):
    text = output(db, """
CREATE TABLE t1 (a NUMBER);
CREATE TABLE aud (op VARCHAR2(10));
INSERT INTO t1 VALUES (1);
CREATE OR REPLACE TRIGGER t1_aud AFTER UPDATE OR DELETE ON t1 FOR EACH ROW
BEGIN
  INSERT INTO aud (op) VALUES (CASE WHEN UPDATING THEN 'UPDATE' WHEN DELETING THEN 'DELETE' END);
END;
/
UPDATE t1 SET a = 2;
DELETE FROM t1;
SELECT op FROM aud ORDER BY op;
""")
    assert "| DELETE |" in text and "| UPDATE |" in text


def test_a_number_field_of_a_cursor_record_is_a_number(db):
    # pgLite returns NUMERIC as text; the record field kept it as a string,
    # and TO_CHAR of a string is the string -- the quick start printed
    # "Gizmo 99.5" in the browser where SQLite printed "$99.50" (2026-11-29).
    text = output(db, """
SET SERVEROUTPUT ON
CREATE TABLE product (name VARCHAR(40), price NUMBER);
INSERT INTO product VALUES ('Gizmo', 99.50);
BEGIN
  FOR p IN (SELECT name, price FROM product) LOOP
    DBMS_OUTPUT.PUT_LINE(p.name || ' ' || TO_CHAR(p.price, 'FM$9,990.00')
                         || ' ' || (p.price + 1));
  END LOOP;
END;
/
""")
    assert "Gizmo $99.50 100.5" in text
