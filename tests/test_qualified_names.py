"""A parameter or local qualified by its subprogram's name or a block label.

Inside PROCEDURE list(deptno ...), WHERE deptno = list.deptno compares the
column with the parameter -- Oracle's way of telling the two apart.  sqlingpl
read list.deptno as a table column (ORA-00904) and, in PL/SQL, as an
undeclared identifier.
"""


def _setup(session):
    session.run("""CREATE TABLE emp (empno NUMBER, ename VARCHAR2(20), deptno NUMBER);
    INSERT INTO emp VALUES (1, 'KING', 10); INSERT INTO emp VALUES (2, 'SMITH', 20);
    CREATE OR REPLACE PROCEDURE list(deptno IN NUMBER DEFAULT NULL) IS
    BEGIN
      FOR r IN (SELECT ename FROM emp WHERE deptno = NVL(list.deptno, deptno)
                ORDER BY empno) LOOP
        DBMS_OUTPUT.PUT_LINE(r.ename);
      END LOOP;
      DBMS_OUTPUT.PUT_LINE('param=' || list.deptno);
    END;
    /""")


def test_procedure_name_qualifies_a_parameter_in_sql_and_plsql(session):
    _setup(session)
    assert session.run("SET SERVEROUTPUT ON\nBEGIN list(20); END;\n/") == ["SMITH", "param=20"]
    assert session.run("BEGIN list; END;\n/") == ["KING", "SMITH", "param="]


def test_a_block_label_qualifies_its_variable(session):
    out = session.run("SET SERVEROUTPUT ON\nBEGIN <<outer>> DECLARE x NUMBER := 5; BEGIN "
                      "DECLARE x NUMBER := 7; BEGIN DBMS_OUTPUT.PUT_LINE(outer.x || '/' || x); "
                      "END; END; END;\n/")
    assert out == ["5/7"]
