"""Oracle triggers as native Postgres triggers (sqlingpl.native).

Run in the engine only, a trigger fired for statements that went through
sqlingpl -- an INSERT from psql, a report tool or an ETL job skipped it.  Now
each is created in the database as well, and the engine stops firing its own
copy, so it fires once, whoever writes.  "Another client" below is a second,
plain psycopg connection.
"""
import os

import pytest

from sqlingpl.interpreter import Interpreter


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

TRIGGERS = ["nt_emp_bi", "nt_emp_ai", "nt_emp_aud", "nt_emp_chk", "nt_emp_safe", "nt_emp_stmt",
            "nt_v_ins", "nt_emp_count"]


@pytest.fixture
def pg():
    import psycopg
    interp = Interpreter(database=DSN, db_engine="postgres", capture_output=True)
    conn = interp.engine.connection
    # Earlier tests' triggers out of the engine's catalog too, not just the
    # database: a trigger dropped only with its table stays in the catalog.
    interp.run_source("WHENEVER SQLERROR CONTINUE\n" + "\n".join(
        "DROP TRIGGER %s;" % t for t in TRIGGERS) + "\nDROP PACKAGE nt_state;\nDROP FUNCTION nt_who;\nDROP FUNCTION nt_who2;")
    for t in ("nt_v",):
        conn.execute("DROP VIEW IF EXISTS %s" % t)
    for t in ("nt_emp", "nt_log", "nt_tally"):
        conn.execute("DROP TABLE IF EXISTS %s CASCADE" % t)
    conn.execute("DROP SEQUENCE IF EXISTS nt_seq")
    interp.run_source("""
CREATE TABLE nt_emp (id NUMBER, name VARCHAR2(30), sal NUMBER, note VARCHAR2(60), created DATE);
CREATE TABLE nt_log (what VARCHAR2(60));
CREATE TABLE nt_tally (n NUMBER);
INSERT INTO nt_tally VALUES (0);
CREATE SEQUENCE nt_seq START WITH 100;
COMMIT;
""")
    other = psycopg.connect(DSN, autocommit=True)
    interp.other = other
    yield interp
    other.close()
    conn.rollback()
    conn.execute("DROP VIEW IF EXISTS nt_v")
    for t in ("nt_emp", "nt_log", "nt_tally"):
        conn.execute("DROP TABLE IF EXISTS %s CASCADE" % t)
    conn.execute("DROP SEQUENCE IF EXISTS nt_seq")
    conn.commit()
    conn.close()


def rows(pg, sql):
    return pg.other.execute(sql).fetchall()


def test_a_before_row_trigger_fires_for_another_client(pg):
    pg.run_source("""
CREATE OR REPLACE TRIGGER nt_emp_bi BEFORE INSERT ON nt_emp FOR EACH ROW
BEGIN
  IF :NEW.id IS NULL THEN SELECT nt_seq.NEXTVAL INTO :NEW.id FROM dual; END IF;
  :NEW.name := UPPER(:NEW.name);
  :NEW.created := SYSDATE;
END;
/
COMMIT;""")
    assert pg.native_triggers["NT_EMP_BI"] is None
    pg.other.execute("INSERT INTO nt_emp (name, sal) VALUES ('king', 5000)")
    (id_, name, created), = rows(pg, "SELECT id, name, created FROM nt_emp")
    assert (int(id_), name) == (100, "KING") and created is not None


def test_it_fires_once_through_the_engine_too(pg):
    pg.run_source("""
CREATE OR REPLACE TRIGGER nt_emp_ai AFTER INSERT ON nt_emp FOR EACH ROW
BEGIN INSERT INTO nt_log VALUES ('added ' || :NEW.name); END;
/
INSERT INTO nt_emp (id, name) VALUES (1, 'a');
INSERT INTO nt_emp (id, name) VALUES (2, 'b');
COMMIT;""")
    assert rows(pg, "SELECT what FROM nt_log ORDER BY 1") == [("added a",), ("added b",)]


def test_events_update_of_and_when(pg):
    pg.run_source("""
CREATE OR REPLACE TRIGGER nt_emp_aud
AFTER INSERT OR UPDATE OF sal OR DELETE ON nt_emp
REFERENCING NEW AS n OLD AS o
FOR EACH ROW
WHEN (n.sal IS NULL OR n.sal > 0 OR o.sal IS NOT NULL)
BEGIN
  IF INSERTING THEN INSERT INTO nt_log VALUES ('ins ' || :n.sal);
  ELSIF UPDATING('SAL') THEN INSERT INTO nt_log VALUES ('sal ' || :o.sal || '->' || :n.sal);
  ELSIF DELETING THEN INSERT INTO nt_log VALUES ('del ' || :o.id);
  END IF;
END;
/
COMMIT;""")
    pg.other.execute("INSERT INTO nt_emp (id, sal) VALUES (7, 10)")
    pg.other.execute("UPDATE nt_emp SET note = 'x' WHERE id = 7")        # not UPDATE OF sal
    pg.other.execute("UPDATE nt_emp SET sal = 20 WHERE id = 7")
    pg.other.execute("DELETE FROM nt_emp WHERE id = 7")
    assert [r[0] for r in rows(pg, "SELECT what FROM nt_log")] == ["ins 10", "sal 10->20", "del 7"]


def test_raise_application_error_stops_the_statement(pg):
    pg.run_source("""
CREATE OR REPLACE TRIGGER nt_emp_chk BEFORE INSERT OR UPDATE ON nt_emp FOR EACH ROW
BEGIN
  IF :NEW.sal < 0 THEN RAISE_APPLICATION_ERROR(-20001, 'negative salary'); END IF;
END;
/
COMMIT;""")
    with pytest.raises(Exception) as info:
        pg.other.execute("INSERT INTO nt_emp (id, sal) VALUES (1, -5)")
    assert "ORA-20001: negative salary" in str(info.value)
    assert rows(pg, "SELECT count(*) FROM nt_emp") == [(0,)]


def test_a_handler_that_carries_on_still_returns_the_row(pg):
    pg.run_source("""
CREATE OR REPLACE TRIGGER nt_emp_safe BEFORE INSERT ON nt_emp FOR EACH ROW
DECLARE v NUMBER;
BEGIN
  SELECT n INTO v FROM nt_tally WHERE n = 999;
EXCEPTION WHEN NO_DATA_FOUND THEN :NEW.note := 'no tally';
END;
/
COMMIT;""")
    pg.other.execute("INSERT INTO nt_emp (id) VALUES (1)")
    assert rows(pg, "SELECT note FROM nt_emp") == [("no tally",)]


def test_statement_trigger_and_instead_of(pg):
    pg.run_source("""
CREATE OR REPLACE TRIGGER nt_emp_stmt AFTER INSERT ON nt_emp
BEGIN UPDATE nt_tally SET n = n + 1; END;
/
CREATE OR REPLACE VIEW nt_v AS SELECT id, name FROM nt_emp;
CREATE OR REPLACE TRIGGER nt_v_ins INSTEAD OF INSERT ON nt_v FOR EACH ROW
BEGIN INSERT INTO nt_emp (id, name, note) VALUES (:NEW.id, :NEW.name, 'via view'); END;
/
COMMIT;""")
    pg.other.execute("INSERT INTO nt_emp (id) SELECT g FROM generate_series(1, 3) g")   # one statement
    pg.other.execute("INSERT INTO nt_v (id, name) VALUES (9, 'nine')")
    assert rows(pg, "SELECT n FROM nt_tally")[0][0] == 2                  # once per statement
    assert rows(pg, "SELECT note FROM nt_emp WHERE id = 9") == [("via view",)]


def test_set_triggers_off_alter_and_drop(pg):
    pg.run_source("""
CREATE OR REPLACE TRIGGER nt_emp_ai AFTER INSERT ON nt_emp FOR EACH ROW
BEGIN INSERT INTO nt_log VALUES ('added'); END;
/
COMMIT;
SET TRIGGERS OFF
INSERT INTO nt_emp (id) VALUES (1);
COMMIT;
SET TRIGGERS ON
ALTER TRIGGER nt_emp_ai DISABLE;""")
    pg.other.execute("INSERT INTO nt_emp (id) VALUES (2)")
    assert rows(pg, "SELECT count(*) FROM nt_log") == [(0,)]              # off, then disabled
    pg.run_source("ALTER TRIGGER nt_emp_ai ENABLE;")
    pg.other.execute("INSERT INTO nt_emp (id) VALUES (3)")
    assert rows(pg, "SELECT count(*) FROM nt_log") == [(1,)]
    pg.run_source("DROP TRIGGER nt_emp_ai;")
    pg.other.execute("INSERT INTO nt_emp (id) VALUES (4)")
    assert rows(pg, "SELECT count(*) FROM nt_log") == [(1,)]
    assert rows(pg, "SELECT count(*) FROM pg_trigger WHERE tgname = 'nt_emp_ai'") == [(0,)]


def test_one_that_cannot_be_translated_still_fires_through_the_engine(pg):
    pg.run_source("""
CREATE OR REPLACE PACKAGE nt_state IS g_count NUMBER := 0; END;
/
CREATE OR REPLACE TRIGGER nt_emp_count AFTER INSERT ON nt_emp FOR EACH ROW
BEGIN
  nt_state.g_count := nt_state.g_count + 1;
  INSERT INTO nt_log VALUES ('engine ' || nt_state.g_count);
END;
/
INSERT INTO nt_emp (id) VALUES (1);
COMMIT;""")
    assert "package variable" in pg.native_triggers["NT_EMP_COUNT"]
    assert rows(pg, "SELECT what FROM nt_log") == [("engine 1",)]


def test_a_bare_function_name_created_later(pg):
    # :NEW.created_by := nt_who -- a function called without brackets, defined
    # after the trigger (as purch.ddl does with GET_USER_ID).  Translated as a
    # call; and when the function cannot be given a copy, the trigger goes
    # back to the engine rather than failing when it fires.
    pg.run_source("""
CREATE OR REPLACE TRIGGER nt_emp_bi BEFORE INSERT ON nt_emp FOR EACH ROW
BEGIN :NEW.note := nt_who; END;
/
CREATE OR REPLACE FUNCTION nt_who RETURN VARCHAR2 IS BEGIN RETURN 'native'; END;
/
COMMIT;""")
    assert pg.native_triggers["NT_EMP_BI"] is None
    pg.other.execute("INSERT INTO nt_emp (id) VALUES (1)")
    assert rows(pg, "SELECT note FROM nt_emp") == [("native",)]
    pg.run_source("""
CREATE OR REPLACE FUNCTION nt_who RETURN VARCHAR2 IS BEGIN COMMIT; RETURN 'engine'; END;
/
INSERT INTO nt_emp (id) VALUES (2);
COMMIT;""")
    assert pg.native_triggers["NT_EMP_BI"]              # refused now: nt_who has no copy
    assert rows(pg, "SELECT note FROM nt_emp WHERE id = 2") == [("engine",)]


def test_a_schema_qualified_function_without_a_copy(pg):
    # The function is recorded as OWNER.NAME (created qualified); the trigger
    # calls it bare.  With no copy in the database the trigger stays in the engine.
    owner = pg.engine.connection.execute("SELECT current_schema()").fetchone()[0].upper()
    pg.run_source("""
CREATE OR REPLACE TRIGGER nt_emp_bi BEFORE INSERT ON nt_emp FOR EACH ROW
BEGIN :NEW.note := nt_who2; END;
/
CREATE OR REPLACE FUNCTION %s.nt_who2 RETURN VARCHAR2 IS BEGIN COMMIT; RETURN 'engine'; END;
/
COMMIT;""" % owner)
    assert "NT_WHO2" in pg.native_triggers["NT_EMP_BI"]
    assert rows(pg, "SELECT count(*) FROM pg_trigger WHERE tgname = 'nt_emp_bi'") == [(0,)]
