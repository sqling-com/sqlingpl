"""sqlingpl.check: PL/SQL checked against the database without running it."""
import pytest

from sqlingpl import Interpreter
from sqlingpl.check import CheckContext, check_source


@pytest.fixture
def interp():
    i = Interpreter(database=":memory:")
    i.run_source("""
CREATE TABLE customers (id NUMBER PRIMARY KEY, name VARCHAR2(30), city VARCHAR2(30));
CREATE VIEW customers_v AS SELECT id, name FROM customers;
CREATE OR REPLACE PROCEDURE log_it(p VARCHAR2) IS BEGIN NULL; END;
/
CREATE OR REPLACE PACKAGE util IS
  TYPE flags_t IS TABLE OF BOOLEAN INDEX BY BINARY_INTEGER;
  flags flags_t;
  limit_n CONSTANT NUMBER := 10;
  FUNCTION twice(n NUMBER) RETURN NUMBER;
END;
/
""")
    i.take_output()
    return i


def codes(diagnostics):
    return [(d.line, d.code) for d in diagnostics]


def test_a_correct_block_says_nothing(interp):
    src = """DECLARE
  v_name customers.name%TYPE;
  n NUMBER := util.limit_n;
  CURSOR c(p_city VARCHAR2) IS SELECT id, name FROM customers WHERE city = p_city;
  bad EXCEPTION;
BEGIN
  SELECT name INTO v_name FROM customers WHERE id = n;
  FOR r IN c('Tampa') LOOP log_it(r.name); END LOOP;
  FOR r IN (SELECT id FROM customers) LOOP n := util.twice(r.id); END LOOP;
  UPDATE customers_v SET name = v_name WHERE id = n;
  util.flags(1) := TRUE; util.flags.DELETE;
  IF util.flags.EXISTS(1) THEN RAISE bad; END IF;
  dbms_output.put_line(to_char(sysdate) || sqlerrm || SQL%ROWCOUNT);
  standard.commit;
EXCEPTION
  WHEN no_data_found OR bad THEN NULL;
END;"""
    assert check_source(interp, src) == []


def test_syntax_is_the_parsers_error_with_its_line(interp):
    found = check_source(interp, "BEGIN\n  x := ;\nEND;")
    assert codes(found) == [(2, "PLS-00103")]


def test_names_nothing_declares(interp):
    found = check_source(interp, """BEGIN
  undeclared := 1;
  no_such_proc(1);
  util.no_such_member;
  RAISE no_such_exception;
END;""")
    assert codes(found) == [(2, "PLS-00201"), (3, "PLS-00201"), (4, "PLS-00201"), (5, "PLS-00201")]


def test_sql_is_compiled_against_the_schema(interp):
    found = check_source(interp, """DECLARE v VARCHAR2(30);
BEGIN
  SELECT nme INTO v FROM customers;
  SELECT name INTO v FROM custmers;
  DELETE FROM customers WHERE id = v_missing;
END;""")
    assert codes(found) == [(3, "ORA-00904"), (4, "ORA-00942"), (5, "ORA-00904")]


def test_a_semicolon_in_a_comment_does_not_end_the_statement(interp):
    found = check_source(interp, """DECLARE v VARCHAR2(30);
BEGIN
  SELECT name INTO v FROM customers
   WHERE id = 1
     -- AND city = 'OLD';
     AND city = 'NEW';
END;""")
    assert found == []


def test_binds_are_the_contexts_to_judge(interp):
    src = "BEGIN :blk.item := 1; SELECT name INTO :blk.other FROM customers WHERE id = :blk.key; END;"
    assert {d.code for d in check_source(interp, src)} == {"PLS-00049"}        # no context: no binds
    known = {"BLK.ITEM", "BLK.OTHER", "BLK.KEY"}
    ctx = CheckContext(check_bind=lambda n: None if n in known else "bad bind variable ':%s'" % n)
    assert check_source(interp, src, ctx) == []
    found = check_source(interp, "BEGIN :blk.nothere := 1; END;", ctx)
    assert [d.message for d in found] == ["bad bind variable ':BLK.NOTHERE'"]


def test_concatenation_with_comments_between_operands(interp):
    found = check_source(interp, """DECLARE v VARCHAR2(90);
BEGIN
  SELECT DISTINCT
    -- the name
    name ||
    -- the city
    city INTO v FROM customers;
END;""")
    assert found == []


def test_oracle_dml_spellings_the_engines_refuse(interp):
    interp.run_source("""
CREATE TABLE notes (eid NUMBER PRIMARY KEY, note_text VARCHAR2(40), owner NUMBER);
CREATE VIEW notes_v (eid, note, owner) AS SELECT eid, note_text, owner FROM notes;
INSERT INTO notes VALUES (1, 'a', 7);
""")
    interp.take_output()
    interp.run_source("""BEGIN
  UPDATE notes_v n SET n.note = 'b' WHERE n.eid = 1;
  UPDATE notes_v SET note = notes_v.note || 'c' WHERE notes_v.eid IN (SELECT x.eid FROM notes x WHERE x.owner = 7);
  INSERT INTO notes (eid, note_text, owner) (SELECT 2, 'z', owner FROM notes WHERE eid = 1);
  DELETE FROM notes_v v WHERE v.eid = 2;
END;
/""")
    assert interp.engine.connection.execute("SELECT eid, note_text FROM notes ORDER BY eid").fetchall() == [(1, "bc")]


# ----------------------------------- a name the running statement would reach

def test_the_connected_user_s_own_table_qualified_by_name_is_not_a_finding():
    """Forms generates its integrity-constraint cursors schema-qualified --
    ``select 'x' from CLINIC.DEPARTMENTS`` -- and on a single-file database
    the table physically lives in main while the dictionary reports CLINIC
    as its owner. Running it, the engine drops the qualifier (the schema
    names the connected user's own objects) and the query works; checking
    went straight to the adapter and reported ORA-00942 for every one of
    them, five findings in one form of a sample application and none of them
    anything the form did wrong.
    """
    i = Interpreter(database=":memory:")
    i.run_source("CREATE TABLE departments (dept_id NUMBER, head_doctor NUMBER);")
    i.run_source("CONNECT clinic/x")
    i.take_output()
    # It runs.
    i.run_source("SELECT COUNT(*) FROM clinic.departments;")
    assert "ORA-" not in i.take_output()
    # So it must not be a finding.
    found = check_source(
        i, "BEGIN DECLARE n NUMBER; BEGIN"
           " SELECT COUNT(*) INTO n FROM clinic.departments; END; END;")
    assert [(d.line, d.code, d.message) for d in found] == []


def test_a_schema_that_really_is_not_there_is_still_a_finding():
    """The repair is for the connected user's own name, not for any
    qualifier at all: a table in a schema nobody has is still missing."""
    i = Interpreter(database=":memory:")
    i.run_source("CREATE TABLE departments (dept_id NUMBER);")
    i.take_output()
    found = check_source(
        i, "BEGIN DECLARE n NUMBER; BEGIN"
           " SELECT COUNT(*) INTO n FROM payroll.departments; END; END;")
    assert [d.code for d in found] == ["ORA-00942"]
