-- The classic SQL*Plus report: COLUMN, BREAK, COMPUTE, TTITLE, BTITLE.
--
--     sqlingpl -d hr.sqlite examples/08_classic_report.sql
--
-- These five commands are a formatting language of their own.  Between them
-- they turn a flat result set into a paginated report with headings, grouped
-- subtotals and a grand total -- none of which the query itself knows about.
SET FEEDBACK OFF

DROP TABLE IF EXISTS emp;
CREATE TABLE emp (deptno INTEGER, dname VARCHAR2(14), ename VARCHAR2(20),
                  job VARCHAR2(12), sal NUMBER, comm NUMBER);
INSERT INTO emp VALUES (10,'ACCOUNTING','CLARK', 'MANAGER',  2450,NULL);
INSERT INTO emp VALUES (10,'ACCOUNTING','KING',  'PRESIDENT',5000,NULL);
INSERT INTO emp VALUES (10,'ACCOUNTING','MILLER','CLERK',    1300,NULL);
INSERT INTO emp VALUES (20,'RESEARCH',  'SMITH', 'CLERK',     800,NULL);
INSERT INTO emp VALUES (20,'RESEARCH',  'FORD',  'ANALYST',  3000,NULL);
INSERT INTO emp VALUES (20,'RESEARCH',  'ADAMS', 'CLERK',    1100,NULL);
INSERT INTO emp VALUES (30,'SALES',     'ALLEN', 'SALESMAN', 1600, 300);
INSERT INTO emp VALUES (30,'SALES',     'WARD',  'SALESMAN', 1250, 500);
INSERT INTO emp VALUES (30,'SALES',     'BLAKE', 'MANAGER',  2850,NULL);
COMMIT;


PROMPT ============================================================
PROMPT 1. COLUMN -- headings, widths and number formats
PROMPT ============================================================

-- "|" starts a new heading line.  A FORMAT sets the width too: A12 is twelve
-- characters, and a number mask is as wide as the mask plus room for a sign.
COLUMN deptno HEADING 'Dept|No'    FORMAT 999
COLUMN ename  HEADING 'Employee'   FORMAT A12
COLUMN job    HEADING 'Job'        FORMAT A10
COLUMN sal    HEADING 'Salary'     FORMAT $99,990.00
COLUMN comm   HEADING 'Commission' FORMAT $9,990.00 NULL '--'

SELECT deptno, ename, job, sal, comm FROM emp ORDER BY deptno, ename;


PROMPT
PROMPT ============================================================
PROMPT 2. BREAK and COMPUTE -- groups, subtotals and a grand total
PROMPT ============================================================

-- BREAK suppresses the repeated department number and separates the groups;
-- COMPUTE puts a subtotal at each break.  Both name the same column, which is
-- what ties a subtotal to its group.
BREAK ON deptno SKIP 1 ON REPORT
COMPUTE SUM OF sal ON deptno
-- A label is truncated to its column's width when that width came from an
-- explicit FORMAT, as in Oracle -- 'ALL' fits the three digits of deptno.
COMPUTE SUM LABEL 'ALL' OF sal ON REPORT

SELECT deptno, ename, job, sal FROM emp ORDER BY deptno, ename;


PROMPT
PROMPT ============================================================
PROMPT 3. A grouping column need not be printed
PROMPT ============================================================

-- NOPRINT keeps deptno available to BREAK and COMPUTE while hiding it, so the
-- department name can carry the grouping instead.
COLUMN deptno NOPRINT
COLUMN dname HEADING 'Department' FORMAT A12

BREAK ON deptno SKIP 1
COMPUTE SUM OF sal ON deptno

SELECT deptno, dname, ename, sal FROM emp ORDER BY deptno, ename;


PROMPT
PROMPT ============================================================
PROMPT 4. TTITLE and BTITLE -- pages, headers and footers
PROMPT ============================================================

-- PAGESIZE counts every line on the page, titles and headings included, so a
-- title reappears at a predictable interval.  SQL.PNO is the page number, and
-- the space before it lives inside the quotes: title elements are joined
-- without a separator.
SET PAGESIZE 16
COLUMN deptno PRINT

TTITLE LEFT 'ACME Inc' CENTER 'Payroll' RIGHT 'Page ' FORMAT 990 SQL.PNO -
       SKIP 1 CENTER '=========' SKIP 2
BTITLE CENTER 'confidential -- internal use only'

BREAK ON deptno SKIP 1
COMPUTE SUM OF sal ON deptno

SELECT deptno, ename, job, sal FROM emp ORDER BY deptno, ename;


PROMPT
PROMPT ============================================================
PROMPT 5. Putting the formatting away
PROMPT ============================================================

-- Titles go off on their own; CLEAR handles the rest.  With no report
-- formatting left, results return to the bordered grid.
TTITLE OFF
BTITLE OFF
CLEAR COLUMNS BREAKS COMPUTES
SET PAGESIZE 14

SELECT deptno, ename, sal FROM emp ORDER BY ename;
