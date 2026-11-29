"""Shapes a PL/SQL Web Toolkit application uses, found running one on owart.

Each one was an ordinary Oracle idiom sqlingpl got wrong.
"""
from conftest import Session  # noqa: F401  (fixture module)


def _emp(session):
    session.run("""CREATE TABLE dept (deptno NUMBER, dname VARCHAR2(14));
    CREATE TABLE emp (empno NUMBER, ename VARCHAR2(10), hiredate DATE, deptno NUMBER);
    INSERT INTO dept VALUES (20, 'RESEARCH');
    INSERT INTO emp VALUES (1, 'KING', DATE '1981-11-17', 20);""")


def test_call_passes_by_name_so_a_skipped_default_does_not_shift_the_rest(session):
    session.run("""CREATE OR REPLACE FUNCTION f(a IN NUMBER DEFAULT 1, b IN NUMBER DEFAULT 2,
                                                c IN NUMBER DEFAULT 3) RETURN VARCHAR2 IS
    BEGIN RETURN a || ',' || b || ',' || c; END;
    /""")
    assert session.interp.call("f", c=9) == "1,2,9"
    assert session.interp.call("f", b=7) == "1,7,3"


def test_call_takes_a_list_for_a_collection_parameter(session):
    session.run("""CREATE OR REPLACE PACKAGE t AS TYPE arr IS TABLE OF VARCHAR2(10) INDEX BY BINARY_INTEGER; END;
    /
    CREATE OR REPLACE FUNCTION joined(a IN t.arr) RETURN VARCHAR2 IS s VARCHAR2(100);
    BEGIN FOR i IN 1 .. a.COUNT LOOP s := s || a(i); END LOOP; RETURN s; END;
    /""")
    assert session.interp.call("joined", ["x", "y", "z"]) == "xyz"


def test_update_and_delete_take_an_alias_without_as(session):
    _emp(session)
    session.run("UPDATE emp x SET ename = 'Z' WHERE x.empno = 1;")
    session.run("DELETE FROM emp y WHERE y.empno = 99;")
    assert "| Z     |" in session.run("SELECT ename FROM emp;")


def test_an_aliased_table_is_not_a_qualifier_so_proc_name_param_binds(session):
    """Inside PROCEDURE dept(deptno ...), FROM dept d ... = dept.deptno is the
    parameter: once aliased, the table is known only as d."""
    _emp(session)
    session.run("""CREATE OR REPLACE PROCEDURE dept(deptno IN NUMBER) IS n VARCHAR2(14);
    BEGIN SELECT dname INTO n FROM dept d WHERE d.deptno = dept.deptno;
          DBMS_OUTPUT.PUT_LINE(n); END;
    /""")
    assert session.run("SET SERVEROUTPUT ON\nBEGIN dept(20); END;\n/") == ["RESEARCH"]


def test_insert_values_reads_plsql_names_not_the_target_columns(session):
    _emp(session)
    session.run("""CREATE OR REPLACE PROCEDURE add_emp(empno IN NUMBER, ename IN VARCHAR2) IS
    BEGIN INSERT INTO emp (empno, ename, deptno) VALUES (empno, UPPER(ename), 20); END;
    /
    BEGIN add_emp(2, 'ada'); END;
    /""")
    assert "| ADA   |" in session.run("SELECT ename FROM emp WHERE empno = 2;")


def test_a_cursor_records_date_column_is_a_date(session):
    """TO_CHAR(r.hiredate, mask) returned the stored text untouched."""
    _emp(session)
    session.run("UPDATE emp SET hiredate = TO_DATE('1987-04-19 00:00:00', "
                "'YYYY-MM-DD HH24:MI:SS');")
    out = session.run("""SET SERVEROUTPUT ON
    BEGIN
      FOR e IN (SELECT ename, hiredate, TO_CHAR(hiredate, 'DD/MM') d FROM emp) LOOP
        DBMS_OUTPUT.PUT_LINE(TO_CHAR(e.hiredate, 'YYYY-MM-DD') || ' ' || e.d);
      END LOOP;
      FOR e IN (SELECT * FROM emp) LOOP DBMS_OUTPUT.PUT_LINE(TO_CHAR(e.hiredate, 'DD-MON-YYYY')); END LOOP;
    END;
    /""")
    assert out == ["1987-04-19 19/04", "19-APR-1987"]


def test_a_blob_variable_keeps_its_bytes(session):
    """A BLOB / RAW variable made str() of the bytes -- "b'..'" -- so every
    uploaded file read back through PL/SQL was text."""
    session.run("CREATE TABLE t (id NUMBER, b BLOB);")
    session.interp.engine.execute("INSERT INTO t VALUES (1, ?)", [b"\x00\x01PNG"], internal=True)
    session.run("""CREATE OR REPLACE FUNCTION f RETURN VARCHAR2 IS v BLOB; r RAW(10); s VARCHAR2(20);
    BEGIN SELECT b INTO v FROM t WHERE id = 1; r := v; s := r;
          RETURN s || ' ' || DBMS_LOB.GETLENGTH(v); END;
    /""")
    assert session.interp.call("f") == "0001504E47 5"     # RAW to VARCHAR2 is hex, as Oracle's


def test_call_takes_a_parameter_called_name(session):
    session.run("""CREATE OR REPLACE FUNCTION hello(name IN VARCHAR2) RETURN VARCHAR2 IS
    BEGIN RETURN 'hi ' || name; END;
    /""")
    assert session.interp.call("hello", name="ada") == "hi ada"
