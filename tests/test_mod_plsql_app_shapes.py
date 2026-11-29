"""Shapes from a 2003 mod_plsql application.

Run under owart, it found these, each general Oracle behaviour:

* a package variable named in static SQL is a bind
  (INSERT ... VALUES (app_pkg.app_id, ...));
* DECODE(...)as alias -- no space before AS -- is legal Oracle, and the
  CASE ... END the rewrite makes must not swallow the AS;
* ALTER TABLE t ADD ( CONSTRAINT ... , CONSTRAINT ... ), the parenthesised
  form TOAD exports, lost every key;
* SCHEMA.PROC where SCHEMA is the session's own resolves to PROC;
* a same-name synonym in another schema, for a table or a sequence;
* TO_DATE('1/2002', 'MM/RR') -- RR takes a four-digit year as it is;
* an explicit cursor calls a stored function, and takes the (+) outer join,
  as SELECT ... INTO always did;
* an explicit attachment wins over the path a bundle registered.
"""
import os
import shutil

import pytest

from sqlingpl.errors import PlsqlError
from sqlingpl.interpreter import Interpreter


def test_a_package_variable_in_static_sql_is_a_bind(session):
    session.run("""
CREATE TABLE ses (app_id VARCHAR2(20), user_id VARCHAR2(20));
CREATE OR REPLACE PACKAGE app_pkg IS app_id VARCHAR2(20) := 'HE'; END app_pkg;
/
BEGIN
  INSERT INTO ses (app_id, user_id) VALUES (app_pkg.app_id, 'ADMIN');
  DELETE FROM ses WHERE app_id = upper(app_pkg.app_id) AND user_id = 'NOBODY';
END;
/
""")
    assert session.value("(SELECT app_id FROM ses)") == "HE"


def test_decode_with_no_space_before_as(session):
    session.run("""
CREATE TABLE ins (status VARCHAR2(1));
INSERT INTO ins VALUES ('A');
""")
    out = session.block("""
FOR r IN (SELECT decode(status,'A','Active','I','Inactive',status)as status FROM ins) LOOP
  DBMS_OUTPUT.PUT_LINE(r.status);
END LOOP;""")
    assert out == ["Active"]


def test_alter_table_add_a_parenthesised_constraint_list(session):
    session.run("""
CREATE TABLE p (id NUMBER, code VARCHAR2(5));
CREATE TABLE c (id NUMBER, pid NUMBER);
ALTER TABLE p ADD (
  CONSTRAINT p_pk
 PRIMARY KEY
 (id));
ALTER TABLE p ADD (CONSTRAINT p_uk UNIQUE (code) USING INDEX ENABLE VALIDATE);
ALTER TABLE c ADD (
  CONSTRAINT c_fk
 FOREIGN KEY (pid)
 REFERENCES p (id));
ALTER TABLE c ADD (CONSTRAINT c_pk PRIMARY KEY (id), CONSTRAINT c_ck CHECK (id > 0));
""")
    rows = session.interp.engine.execute(
        "SELECT constraint_name, constraint_type, columns, references_what "
        "FROM sqlingpl_sys.sqlingpl_constraint ORDER BY constraint_name", fetch=True).rows
    assert [tuple(r) for r in rows] == [
        ("C_CK", "C", "ID > 0", ""), ("C_FK", "R", "PID", "P(ID)"),
        ("C_PK", "P", "ID", ""), ("P_PK", "P", "ID", ""), ("P_UK", "U", "CODE", "")]
    session.run("INSERT INTO p VALUES (1, 'A');")
    with pytest.raises(PlsqlError) as info:                    # the key is enforced
        session.run("INSERT INTO p VALUES (1, 'B');")
    assert info.value.code == -1


def test_alter_table_add_a_column_list_is_still_columns(session):
    session.run("CREATE TABLE t (a NUMBER); ALTER TABLE t ADD (b VARCHAR2(10), c DATE);")
    session.run("INSERT INTO t (a, b, c) VALUES (1, 'x', SYSDATE);")
    assert session.value("(SELECT b FROM t)") == "x"


def _two_schemas(session):
    session.run("""
CREATE USER hd IDENTIFIED BY x;
CREATE USER hw IDENTIFIED BY x;
ALTER SESSION SET CURRENT_SCHEMA = hd;
CREATE TABLE app (id NUMBER);
INSERT INTO app VALUES (7);
CREATE SEQUENCE app_seq;
ALTER SESSION SET CURRENT_SCHEMA = hw;
""")


def test_schema_dot_procedure_for_the_sessions_own_schema(session):
    _two_schemas(session)
    session.run("""
CREATE OR REPLACE PROCEDURE app_login IS BEGIN DBMS_OUTPUT.PUT_LINE('login page'); END;
/
""")
    assert session.block("hw.app_login;") == ["login page"]
    assert session.interp._find_subprogram("HW.APP_LOGIN").name.upper() == "APP_LOGIN"
    with pytest.raises(PlsqlError):                   # another schema's prefix is not dropped
        session.interp._find_subprogram("HD.APP_LOGIN")


def test_a_same_name_synonym_in_another_schema(session):
    _two_schemas(session)
    session.run("CREATE OR REPLACE SYNONYM app FOR hd.app;")
    session.run("CREATE OR REPLACE SYNONYM app_seq FOR hd.app_seq;")
    assert session.value("(SELECT id FROM app)") == "7"
    assert session.value("app_seq.NEXTVAL") == "1"


def test_a_synonym_for_a_sequence_under_another_name_says_so(session):
    _two_schemas(session)
    with pytest.raises(PlsqlError) as info:
        session.run("CREATE SYNONYM other_seq FOR hd.app_seq;")
    assert "sequence APP_SEQ" in info.value.message


@pytest.mark.parametrize("text, mask, expected", [
    ("1/2002", "MM/RR", "2002-01"),       # four digits: the year as written
    ("01/02", "MM/RR", "2002-01"),        # two: the RR century rule
    ("1/99", "MM/RR", "1999-01"),
    ("020315", "RRMMDD", "2002-03"),      # packed: still two digits
])
def test_rr_takes_a_four_digit_year(session, text, mask, expected):
    assert session.value("TO_CHAR(TO_DATE('%s','%s'),'YYYY-MM')" % (text, mask)) == expected


def test_an_explicit_cursor_calls_a_stored_function_and_takes_outer_joins(db_file):
    first = Interpreter(database=db_file, capture_output=True)
    first.run_source("""
CREATE TABLE cls (class_id NUMBER, topic VARCHAR2(2));
CREATE TABLE ins (class_id NUMBER);
CREATE TABLE topic (code VARCHAR2(2), name VARCHAR2(20));
INSERT INTO cls VALUES (1, 'A'); INSERT INTO cls VALUES (2, NULL);
INSERT INTO ins VALUES (1); INSERT INTO ins VALUES (1); INSERT INTO ins VALUES (2);
INSERT INTO topic VALUES ('A', 'Archery');
CREATE OR REPLACE FUNCTION volunteers(id NUMBER) RETURN NUMBER IS n NUMBER;
BEGIN SELECT count(*) INTO n FROM ins WHERE class_id = id; RETURN n; END;
/
COMMIT;
""")
    first.close()
    # A fresh session: nothing has registered VOLUNTEERS with the database yet,
    # which is how the cursor used to find it missing.
    second = Interpreter(database=db_file, capture_output=True)
    second.run_source("""
CREATE TABLE result (total NUMBER, named NUMBER);
DECLARE
  CURSOR c(min_id NUMBER) IS SELECT sum(volunteers(a.class_id)) FROM cls a WHERE a.class_id >= min_id;
  total NUMBER;
  named NUMBER := 0;
BEGIN
  OPEN c(1); FETCH c INTO total; CLOSE c;
  FOR r IN (SELECT a.class_id, t.name FROM cls a, topic t WHERE t.code(+) = a.topic ORDER BY 1) LOOP
    IF r.name IS NOT NULL THEN named := named + 1; END IF;
  END LOOP;
  INSERT INTO result VALUES (total, named);
END;
/
""")
    assert second.engine.execute("SELECT total, named FROM result", fetch=True).rows == [(3, 1)]
    second.close()


def test_an_explicit_attachment_wins_over_the_registered_path(tmp_path):
    built = tmp_path / "built"
    built.mkdir()
    main = str(built / "app.db")
    one = Interpreter(database=main, capture_output=True)
    one.run_source("CREATE USER hd IDENTIFIED BY x; CREATE TABLE hd.t (n NUMBER); INSERT INTO hd.t VALUES (5); COMMIT;")
    schema_file = next(f for f in os.listdir(built) if f != "app.db" and f.endswith(".db"))
    one.close()
    # Unpacked somewhere else, as owart does with a bundle: the register still
    # names the old path, and the caller names the new one.
    moved = tmp_path / "moved"
    shutil.copytree(built, moved)
    shutil.rmtree(built)
    two = Interpreter(database=str(moved / "app.db"),
                      attach={"hd": str(moved / schema_file)}, capture_output=True)
    assert two.engine.execute("SELECT n FROM hd.t", fetch=True).rows == [(5,)]
    two.close()


@pytest.mark.parametrize("expression, expected", [
    ("TRUNC(TO_DATE('2026-10-10 15:30','YYYY-MM-DD HH24:MI')) + 1", "2026-10-11 00:00"),
    ("TRUNC(TO_DATE('2026-10-10','YYYY-MM-DD')) - 361", "2025-10-14 00:00"),
    ("ADD_MONTHS(TO_DATE('2026-10-10','YYYY-MM-DD'), -3) - 2", "2026-07-08 00:00"),
    ("LAST_DAY(TO_DATE('02/10/2026','MM/DD/YYYY')) + 1", "2026-03-01 00:00"),
    ("TO_DATE('2026-01-01','YYYY-MM-DD') + 7", "2026-01-08 00:00"),
    ("TRUNC(TO_DATE('2026-03-15','YYYY-MM-DD'), 'MM') + 1", "2026-03-02 00:00"),
])
def test_a_date_valued_call_plus_days_in_sql_is_a_date(session, expression, expected):
    # Sample data written as TRUNC(SYSDATE) - 361 stored the number 1665 --
    # '2026-10-10' read as 2026 -- because only bare SYSDATE and DATE columns
    # were taken for dates in SQL.
    session.run("CREATE TABLE d (x DATE); INSERT INTO d VALUES (%s);" % expression)
    assert session.value("(SELECT TO_CHAR(x, 'YYYY-MM-DD HH24:MI') FROM d)") == expected


def test_numeric_trunc_and_round_plus_one_stay_numbers(session):
    session.run("CREATE TABLE h (n NUMBER, hired DATE); INSERT INTO h VALUES (3.7, DATE '2026-01-31');")
    assert session.value("(SELECT TRUNC(n) + 1 FROM h)") == "4"
    assert session.value("(SELECT ROUND(n) + 1 FROM h)") == "5"
    assert session.value("(SELECT TO_CHAR(TRUNC(hired) + 1, 'YYYY-MM-DD') FROM h)") == "2026-02-01"


def test_fetch_into_a_rowtype_record_gets_dates_from_a_join_and_a_ref_cursor(session):
    # CLSLOOK: c1%ROWTYPE over "a.*, b.x FROM app_class a, app_class_type b", then
    # OPEN code_cv FOR <text>; FETCH code_cv INTO clsrec; TO_CHAR(clsrec.first_class_date, 'MM/DD/YYYY')
    # printed the stored text, '2026-12-27 00:00:00'.
    session.run("""
CREATE TABLE cls (id NUMBER, ctype VARCHAR2(2), first_date DATE);
CREATE TABLE ctype (code VARCHAR2(2), only_ins VARCHAR2(1));
INSERT INTO cls VALUES (1, 'HE', DATE '2026-12-27');
INSERT INTO ctype VALUES ('HE', 'N');
""")
    out = session.block("""
OPEN c1; FETCH c1 INTO r; CLOSE c1;
DBMS_OUTPUT.PUT_LINE(TO_CHAR(r.first_date, 'MM/DD/YYYY'));
OPEN cv FOR 'SELECT a.*, b.only_ins FROM cls a, ctype b WHERE b.code = a.ctype';
FETCH cv INTO r; CLOSE cv;
DBMS_OUTPUT.PUT_LINE(TO_CHAR(r.first_date, 'MM/DD/YYYY'));""",
        declare="""TYPE cur IS REF CURSOR; cv cur;
CURSOR c1 IS SELECT a.*, b.only_ins FROM cls a, ctype b WHERE b.code = a.ctype;
r c1%ROWTYPE;""")
    assert out == ["12/27/2026", "12/27/2026"]


def test_a_schema_qualified_sequence(session):
    # gen_student_num: SELECT app_www.app_student_seq.nextval INTO n FROM dual --
    # ORA-02289 "sequence APP_WWW.APP_STUDENT_SEQ does not exist" broke the sign-up page.
    _two_schemas(session)
    session.run("CREATE SEQUENCE app_student_seq; CREATE TABLE t (n NUMBER);")
    out = session.block("""
SELECT hw.app_student_seq.NEXTVAL INTO n FROM dual;
DBMS_OUTPUT.PUT_LINE(n);
n := hw.app_student_seq.NEXTVAL;
DBMS_OUTPUT.PUT_LINE(n || ' ' || hw.app_student_seq.CURRVAL);
INSERT INTO t VALUES (hw.app_student_seq.NEXTVAL);
SELECT n INTO n FROM t;
DBMS_OUTPUT.PUT_LINE(n);""", declare="n NUMBER;")
    assert out == ["1", "2 2", "3"]
