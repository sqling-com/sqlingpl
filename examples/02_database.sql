-- SQL integration: bind variables, cursors, DML, transactions, dynamic SQL.
--
--   dbplsql examples/02_database.sql
--
-- Runs on SQLite (the default).  The final section uses SAVEPOINT, which
-- DuckDB does not implement -- on "-e duckdb" that section reports the
-- limitation and stops.  Everything before it works on both engines.
SET SERVEROUTPUT ON

DROP TABLE IF EXISTS emp;
DROP TABLE IF EXISTS dept;

CREATE TABLE dept (
  id   INTEGER PRIMARY KEY,
  name VARCHAR(30)
);

CREATE TABLE emp (
  id     INTEGER PRIMARY KEY,
  name   VARCHAR(30) NOT NULL,
  dept   INTEGER REFERENCES dept(id),
  sal    NUMBER,
  hired  DATE
);

-- Seed data: quiet the per-row feedback while loading.
SET FEEDBACK OFF
INSERT INTO dept VALUES (10, 'Engineering');
INSERT INTO dept VALUES (20, 'Sales');
SET FEEDBACK ON


PROMPT
PROMPT === Loading rows from PL/SQL ===

DECLARE
  -- A record shaped like the table, so the whole row moves as one value.
  r_emp  emp%ROWTYPE;

  PROCEDURE hire(p_id NUMBER, p_name VARCHAR2, p_dept NUMBER, p_sal NUMBER) IS
  BEGIN
    -- p_name and p_sal are PL/SQL variables used directly inside SQL.
    INSERT INTO emp (id, name, dept, sal, hired)
    VALUES (p_id, p_name, p_dept, p_sal, SYSDATE);
  EXCEPTION
    WHEN DUP_VAL_ON_INDEX THEN
      DBMS_OUTPUT.PUT_LINE('  skipping duplicate id ' || p_id);
  END hire;
BEGIN
  hire(1, 'Alice', 10, 5000);
  hire(2, 'Bob',   10, 4000);
  hire(3, 'Carol', 20, 6000);
  hire(4, 'Dan',   20, 3500);
  COMMIT;

  -- Commit first: DuckDB aborts the entire transaction on a constraint
  -- violation, where Oracle and SQLite roll back only the failing statement.
  hire(1, 'Clash', 10, 1);            -- caught by the handler above

  SELECT * INTO r_emp FROM emp WHERE id = 3;
  DBMS_OUTPUT.PUT_LINE('  id 3 is ' || r_emp.name || ' in dept ' || r_emp.dept);
  COMMIT;
END;
/

PROMPT
PROMPT === Cursors ===

DECLARE
  -- A parameterised cursor, plus a record anchored to its own select list.
  CURSOR c_by_dept(p_dept NUMBER) IS
    SELECT e.id, e.name, e.sal, d.name AS dept_name
      FROM emp e JOIN dept d ON d.id = e.dept
     WHERE e.dept = p_dept
     ORDER BY e.sal DESC;

  r c_by_dept%ROWTYPE;
BEGIN
  -- Explicit OPEN / FETCH / CLOSE.
  OPEN c_by_dept(10);
  LOOP
    FETCH c_by_dept INTO r;
    EXIT WHEN c_by_dept%NOTFOUND;
    DBMS_OUTPUT.PUT_LINE('  ' || c_by_dept%ROWCOUNT || '. ' ||
                         RPAD(r.name, 8) || TO_CHAR(r.sal, 'FM999,999') ||
                         '  (' || r.dept_name || ')');
  END LOOP;
  CLOSE c_by_dept;

  -- A cursor FOR loop: opens, fetches, and closes on its own.
  DBMS_OUTPUT.PUT_LINE('  --');
  FOR e IN c_by_dept(20) LOOP
    DBMS_OUTPUT.PUT_LINE('  ' || RPAD(e.name, 8) || e.sal);
  END LOOP;

  -- ... including over an inline query.
  DBMS_OUTPUT.PUT_LINE('  --');
  FOR s IN (SELECT d.name, COUNT(*) AS headcount, SUM(e.sal) AS payroll
              FROM emp e JOIN dept d ON d.id = e.dept
             GROUP BY d.name
             ORDER BY payroll DESC) LOOP
    DBMS_OUTPUT.PUT_LINE('  ' || RPAD(s.name, 14) ||
                         s.headcount || ' people, ' ||
                         TO_CHAR(s.payroll, 'FM$999,999'));
  END LOOP;
END;
/

PROMPT
PROMPT === Bulk operations and dynamic SQL ===

DECLARE
  TYPE t_names IS TABLE OF VARCHAR2(30);
  TYPE t_sals  IS TABLE OF NUMBER;
  v_names  t_names;
  v_sals   t_sals;
  v_count  NUMBER;
  v_sql    VARCHAR2(200);
BEGIN
  SELECT name, sal BULK COLLECT INTO v_names, v_sals FROM emp ORDER BY id;
  DBMS_OUTPUT.PUT_LINE('  bulk collected ' || v_names.COUNT || ' rows');

  FOR i IN 1 .. v_names.COUNT LOOP
    DBMS_OUTPUT.PUT_LINE('    ' || RPAD(v_names(i), 8) || v_sals(i));
  END LOOP;

  v_sql := 'SELECT COUNT(*) FROM emp WHERE sal > :1';
  EXECUTE IMMEDIATE v_sql INTO v_count USING 4000;
  DBMS_OUTPUT.PUT_LINE('  earning over 4000: ' || v_count);
END;
/

PROMPT
PROMPT === Transactions ===

DECLARE
  v_before NUMBER;
  v_after  NUMBER;
BEGIN
  SELECT COUNT(*) INTO v_before FROM emp;

  DELETE FROM emp WHERE sal < 4000;
  DBMS_OUTPUT.PUT_LINE('  deleted ' || SQL%ROWCOUNT || ' low earners');

  SAVEPOINT after_delete;
  DELETE FROM emp;
  DBMS_OUTPUT.PUT_LINE('  deleted everyone else');

  ROLLBACK TO after_delete;
  SELECT COUNT(*) INTO v_after FROM emp;
  DBMS_OUTPUT.PUT_LINE('  after ROLLBACK TO SAVEPOINT: ' || v_after || ' rows');

  ROLLBACK;
  SELECT COUNT(*) INTO v_after FROM emp;
  DBMS_OUTPUT.PUT_LINE('  after full ROLLBACK: ' || v_after ||
                       ' rows (was ' || v_before || ')');
END;
/

PROMPT
PROMPT === The final state of the table ===

SELECT e.id, e.name, d.name AS dept, e.sal
  FROM emp e JOIN dept d ON d.id = e.dept
 ORDER BY e.id;
