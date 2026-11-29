"""COMPOUND TRIGGER: one trigger whose timing sections share their declarations
for the length of one statement (checked against Oracle 26ai in
tests/oracle_diff/modern_plsql.sql, 11g_compound_trigger)."""
from sqlingpl import Interpreter

TRIGGER = """CREATE TABLE t (n NUMBER PRIMARY KEY, tag VARCHAR2(10));
CREATE TABLE audit_t (msg VARCHAR2(50));
CREATE OR REPLACE TRIGGER t_ct FOR INSERT OR UPDATE ON t COMPOUND TRIGGER
  cnt PLS_INTEGER := 0;
  TYPE nt IS TABLE OF NUMBER;
  seen nt := nt();
  PROCEDURE note(m VARCHAR2) IS BEGIN DBMS_OUTPUT.PUT_LINE(m); END;
  BEFORE STATEMENT IS
  BEGIN
    note('before ' || CASE WHEN INSERTING THEN 'insert' ELSE 'update' END);
  END BEFORE STATEMENT;
  BEFORE EACH ROW IS
  BEGIN
    :NEW.tag := 'row' || :NEW.n;
  END BEFORE EACH ROW;
  AFTER EACH ROW IS
  BEGIN
    cnt := cnt + 1;
    seen.EXTEND;
    seen(seen.LAST) := :NEW.n;
  END AFTER EACH ROW;
  AFTER STATEMENT IS
  BEGIN
    note('rows ' || cnt || ' last ' || seen(seen.LAST));
    FORALL k IN 1 .. seen.COUNT INSERT INTO audit_t VALUES ('saw ' || seen(k));
  END AFTER STATEMENT;
END t_ct;
/
"""


def test_the_sections_share_state_for_one_statement_and_start_afresh_for_the_next():
    i = Interpreter(capture_output=True)
    i.run_source(TRIGGER)
    i.take_output()
    i.run_source("BEGIN INSERT INTO t (n) SELECT level FROM dual CONNECT BY level <= 3; END;\n/\n"
                 "INSERT INTO t (n) VALUES (9);\nUPDATE t SET n = n + 100 WHERE n < 3;\n")
    assert i.take_output() == ["before insert", "rows 3 last 3", "before insert", "rows 1 last 9",
                               "1 row created.", "before update", "rows 2 last 102", "2 rows updated."]
    assert i.query("SELECT n, tag FROM t ORDER BY n")[1] == [(3, "row3"), (9, "row9"), (101, "row101"),
                                                            (102, "row102")]
    assert i.query("SELECT COUNT(*) FROM audit_t")[1] == [(6,)]
    i.close()


def test_a_failed_statement_leaves_no_state_behind():
    i = Interpreter(capture_output=True)
    i.run_source(TRIGGER)
    i.run_source("INSERT INTO t (n) VALUES (1);\n")
    i.take_output()
    try:
        i.run_source("INSERT INTO t (n) VALUES (1);\n")
    except Exception:
        pass
    i.take_output()
    assert all(not stack for stack in i._compound_states.values())
    i.run_source("INSERT INTO t (n) VALUES (2);\n")
    assert i.take_output()[:2] == ["before insert", "rows 1 last 2"]
    i.close()
