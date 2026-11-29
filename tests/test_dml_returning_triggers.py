"""DML with RETURNING runs its triggers and writes through simple views (execute_dml_returning)."""
from sqlingpl import Interpreter


def interp():
    i = Interpreter(database=":memory:")
    i.run_source("""
CREATE TABLE t (id INTEGER PRIMARY KEY, v VARCHAR2(10));
CREATE TABLE audit_log (msg VARCHAR2(40));
CREATE VIEW t_v AS SELECT id, v FROM t;
CREATE OR REPLACE TRIGGER t_ai AFTER INSERT ON t FOR EACH ROW
BEGIN INSERT INTO audit_log VALUES ('after ' || :NEW.v); END;
/
""")
    i.take_output()
    return i


def test_returning_into_fires_an_after_row_trigger_alone():
    i = interp()
    i.run_source("""DECLARE n NUMBER; BEGIN
  INSERT INTO t (v) VALUES ('a') RETURNING id INTO n;
  INSERT INTO audit_log VALUES ('id ' || n);
END;
/""")
    assert i.engine.connection.execute("SELECT msg FROM audit_log ORDER BY msg").fetchall() == [("after a",), ("id 1",)]


def test_execute_dml_returning_through_a_view():
    i = interp()
    prepared, params = i.engine.prepare("INSERT INTO t_v (v) VALUES ('b') RETURNING id", lambda n: (False, None))
    result = i.execute_dml_returning(prepared, params)
    assert result.rows == [(1,)]
    assert i.engine.connection.execute("SELECT msg FROM audit_log").fetchall() == [("after b",)]


def test_update_replay_keeps_each_bind_with_its_column():
    """A BEFORE ROW trigger makes the UPDATE replay row by row, with the SET list
    rebuilt in table column order; the binds have to move with their expressions."""
    i = Interpreter(database=":memory:")
    i.run_source("""
CREATE TABLE s (num VARCHAR2(5), sex VARCHAR2(1), passed VARCHAR2(1), reason VARCHAR2(5), score VARCHAR2(5), email VARCHAR2(30), stamp DATE);
INSERT INTO s VALUES ('1', 'M', 'Y', NULL, '86', NULL, NULL);
CREATE OR REPLACE TRIGGER s_bu BEFORE UPDATE ON s FOR EACH ROW BEGIN :new.stamp := SYSDATE; END;
/
CREATE OR REPLACE PROCEDURE upd(p_email VARCHAR2, p_sex VARCHAR2, p_score VARCHAR2, p_passed VARCHAR2, p_reason VARCHAR2, p_num VARCHAR2) IS
BEGIN
  UPDATE s SET email = p_email, sex = upper(p_sex), score = p_score,
               passed = upper(substr(upper(p_passed), 1, 1)), reason = p_reason
   WHERE num = p_num;
END;
/
BEGIN upd('a@example.com', 'm', '90', 'no', 'FA', '1'); END;
/
""")
    assert i.engine.connection.execute("SELECT sex, passed, reason, score, email FROM s").fetchall() == \
        [("M", "N", "FA", "90", "a@example.com")]
    assert i.engine.connection.execute("SELECT stamp IS NOT NULL FROM s").fetchall() == [(1,)]
