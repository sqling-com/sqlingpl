-- A parameterised, spooled report.
--
--     sqlingpl -d hr.sqlite examples/06_report.sql 10        -- &1 is the department
--     sqlingpl -d hr.sqlite examples/06_report.sql           -- prompts for it
--
-- Writes to the terminal and to report.lst at the same time.
SET FEEDBACK OFF
SET VERIFY OFF

-- Seed data, so the example stands alone.
DROP TABLE IF EXISTS emp;
CREATE TABLE emp (deptno INTEGER, ename VARCHAR2(20), job VARCHAR2(12), sal NUMBER);
INSERT INTO emp VALUES (10,'CLARK','MANAGER',  2450);
INSERT INTO emp VALUES (10,'KING', 'PRESIDENT',5000);
INSERT INTO emp VALUES (10,'MILLER','CLERK',   1300);
INSERT INTO emp VALUES (20,'SMITH','CLERK',     800);
INSERT INTO emp VALUES (20,'FORD', 'ANALYST',  3000);
COMMIT;

-- The first command-line argument arrives as a positional parameter; naming it
-- here means the rest of the script refers to it by name.
--
-- Note: substitution applies to comment text too, so writing a variable
-- reference in a comment above its definition would prompt for it.  Use
-- SET ESCAPE, or SET DEFINE OFF around such a comment.
SET DEFINE ON
DEFINE dept = &1
DEFINE title = "Salary report"

SPOOL report.lst

PROMPT ============================================
PROMPT  &title -- department &dept
PROMPT ============================================

SELECT ename, job, sal FROM emp WHERE deptno = &dept ORDER BY sal DESC;

-- A block can use the same values, and print its own summary.
DECLARE
  v_count NUMBER;
  v_total NUMBER;
  v_avg   NUMBER;
BEGIN
  SELECT COUNT(*), NVL(SUM(sal),0), NVL(AVG(sal),0)
    INTO v_count, v_total, v_avg
    FROM emp
   WHERE deptno = &dept;

  DBMS_OUTPUT.PUT_LINE('--------------------------------------------');
  DBMS_OUTPUT.PUT_LINE(RPAD('Employees', 14) || LPAD(v_count, 12));
  DBMS_OUTPUT.PUT_LINE(RPAD('Total', 14) || LPAD(TO_CHAR(v_total, 'FM$999,990.00'), 12));
  DBMS_OUTPUT.PUT_LINE(RPAD('Average', 14) || LPAD(TO_CHAR(v_avg, 'FM$999,990.00'), 12));

  IF v_count = 0 THEN
    DBMS_OUTPUT.PUT_LINE('(no such department)');
  END IF;
END;
/

PROMPT
PROMPT Written to report.lst
SPOOL OFF
