"""A unit created after ALTER SESSION SET CURRENT_SCHEMA = APP belongs to APP.

Oracle makes no difference between CREATE FUNCTION f under CURRENT_SCHEMA = APP
and CREATE FUNCTION app.f: APP.F is callable from any schema and runs as APP
(definer's rights), reading APP's tables.  sqlingpl stores such a unit under its
bare name and records the owner beside it; before that, APP.F from another
schema was "must be declared" in PL/SQL and a silent NULL in SQL.
"""
from sqlingpl.interpreter import Interpreter

APP = """
CREATE USER app IDENTIFIED BY x;
ALTER SESSION SET CURRENT_SCHEMA = app;
CREATE TABLE t (k VARCHAR2(10), v VARCHAR2(20));
INSERT INTO t VALUES ('a', 'from app.t');
CREATE OR REPLACE FUNCTION f(p IN VARCHAR2) RETURN VARCHAR2 IS
  r VARCHAR2(20);
BEGIN
  FOR rec IN (SELECT v FROM t WHERE k = p) LOOP r := rec.v; END LOOP;
  RETURN nvl(r, 'fallback');
END;
/
CREATE OR REPLACE PROCEDURE put(p IN VARCHAR2) IS BEGIN INSERT INTO t VALUES ('p', p); END;
/
CREATE OR REPLACE PACKAGE pk IS FUNCTION h(p VARCHAR2) RETURN VARCHAR2; END;
/
CREATE OR REPLACE PACKAGE BODY pk IS
  FUNCTION h(p VARCHAR2) RETURN VARCHAR2 IS r VARCHAR2(20);
  BEGIN SELECT max(v) INTO r FROM t WHERE k = p; RETURN nvl(r, 'pk-fallback'); END;
END;
/
CREATE USER other IDENTIFIED BY x;
ALTER SESSION SET CURRENT_SCHEMA = other;
"""


def make(tmp_path=None):
    interp = Interpreter(str(tmp_path / "db.sqlite") if tmp_path else ":memory:")
    interp.run_source(APP)
    return interp


def test_sql_calls_another_schemas_function_as_its_owner():
    interp = make()
    assert interp.query("SELECT app.f('a'), app.f('zz'), app.pk.h('a') FROM dual")[1] == \
        [("from app.t", "fallback", "from app.t")]


def test_plsql_calls_another_schemas_units_as_their_owner():
    interp = make()
    interp.run_source("""
CREATE TABLE res (x VARCHAR2(40));
BEGIN
  INSERT INTO res VALUES (app.f('a'));
  INSERT INTO res VALUES (app.pk.h('a'));
  app.put('written by app.put');
END;
/""")
    assert interp.query("SELECT x FROM res")[1] == [("from app.t",), ("from app.t",)]
    assert interp.query("SELECT v FROM app.t WHERE k = 'p'")[1] == [("written by app.put",)]


def test_the_owner_survives_a_new_session(tmp_path):
    make(tmp_path)
    again = Interpreter(str(tmp_path / "db.sqlite"))
    again.run_source("ALTER SESSION SET CURRENT_SCHEMA = other;")
    assert again.query("SELECT app.f('a') FROM dual")[1] == [("from app.t",)]


def test_a_catalog_written_before_the_owner_column_still_opens(tmp_path):
    # A Save database bundle: main.sqlite plus the catalog in sqlingpl_sys.sqlite,
    # written before OWNER existed.  SQLite has no ADD COLUMN IF NOT EXISTS, so the
    # column must be added only when missing -- a swallowed failure left every
    # CREATE writing a column that was not there ("has no column named owner").
    import sqlite3
    main, system = tmp_path / "main.sqlite", tmp_path / "sqlingpl_sys.sqlite"
    con = sqlite3.connect(system)
    con.executescript("""
CREATE TABLE sqlingpl_source (name VARCHAR PRIMARY KEY, type VARCHAR NOT NULL, source VARCHAR NOT NULL,
                              created VARCHAR, last_ddl VARCHAR);
INSERT INTO sqlingpl_source VALUES ('OLD_F', 'FUNCTION',
  'CREATE OR REPLACE FUNCTION old_f RETURN NUMBER IS BEGIN RETURN 7; END;', NULL, NULL);""")
    con.commit()
    con.close()
    sqlite3.connect(main).close()
    again = Interpreter(database=str(main), system=str(system))
    assert again.query("SELECT old_f() FROM dual")[1] == [(7,)]
    again.run_source("CREATE OR REPLACE FUNCTION new_f RETURN NUMBER IS BEGIN RETURN 8; END;\n/")
    assert again.query("SELECT new_f() FROM dual")[1] == [(8,)]
