-- Importing with LOAD, exporting with SET SQLFORMAT and SPOOL.
--
--     cd examples && dbplsql 07_import_export.sql
--
-- Reads employees.csv, which deliberately contains two bad rows so the
-- rejection reporting has something to show.  Paths are relative to the
-- script, so run it from the examples directory.
SET FEEDBACK OFF

DROP TABLE IF EXISTS emp;
DROP TABLE IF EXISTS emp_archive;
DROP TABLE IF EXISTS staff_raw;
DROP TABLE IF EXISTS json_orders;


PROMPT ============================================================
PROMPT 1. LOAD into an existing table
PROMPT ============================================================

CREATE TABLE emp (
  id    INTEGER PRIMARY KEY,
  name  VARCHAR2(30),
  dept  INTEGER,
  sal   NUMBER(10,2),
  hired DATE
);

-- SKIP 1 steps over the "Exported from..." banner line so the real header is
-- read; DATE_FORMAT says how to read the date column.  Two rows are bad and
-- are reported individually -- the rest still load.
LOAD 'employees.csv' INTO emp SKIP 1 DATE_FORMAT DD-MON-YYYY

PROMPT
PROMPT What arrived:
SELECT id, name, dept, TO_CHAR(sal, 'FM$999,990.00') AS sal,
       TO_CHAR(hired, 'YYYY-MM-DD') AS hired
  FROM emp ORDER BY id;


PROMPT
PROMPT ============================================================
PROMPT 2. LOAD ... NEW infers the table from the file
PROMPT ============================================================

-- No CREATE TABLE: column names come from the header and types are inferred
-- from a sample of the data.  Useful for a file whose shape you do not know
-- yet -- and more forgiving: because "not-a-number" appears in the sal column,
-- it is inferred as VARCHAR2 rather than NUMBER, so the row that was rejected
-- above loads here.  ERRORS 99 keeps going past the remaining short row.
LOAD 'employees.csv' INTO staff_raw NEW SKIP 1 ERRORS 99

PROMPT
DESCRIBE staff_raw


PROMPT
PROMPT ============================================================
PROMPT 3. Export with SET SQLFORMAT and SPOOL
PROMPT ============================================================

SET SQLFORMAT CSV
SPOOL emp_export.csv
SELECT id, name, dept, sal, hired FROM emp ORDER BY id;
SPOOL OFF

SET SQLFORMAT INSERT
SPOOL emp_export.sql
SELECT id, name, dept, sal, hired FROM emp ORDER BY id;
SPOOL OFF

SET SQLFORMAT JSON-FORMATTED
SPOOL emp_export.json
SELECT id, name, sal FROM emp ORDER BY id;
SPOOL OFF

SET SQLFORMAT DEFAULT
PROMPT Wrote emp_export.csv, emp_export.sql and emp_export.json


PROMPT
PROMPT ============================================================
PROMPT 4. Round trip: the exported CSV loads straight back
PROMPT ============================================================

CREATE TABLE emp_archive (
  id    INTEGER PRIMARY KEY,
  name  VARCHAR2(30),
  dept  INTEGER,
  sal   NUMBER(10,2),
  hired DATE
);

LOAD 'emp_export.csv' INTO emp_archive

PROMPT
DECLARE
  v_source  NUMBER;
  v_archive NUMBER;
BEGIN
  SELECT COUNT(*) INTO v_source  FROM emp;
  SELECT COUNT(*) INTO v_archive FROM emp_archive;
  DBMS_OUTPUT.PUT_LINE('emp = ' || v_source ||
                       ', emp_archive = ' || v_archive ||
                       CASE WHEN v_source = v_archive
                            THEN '  (round trip intact)'
                            ELSE '  (MISMATCH)' END);
END;
/

-- Commit, so the rollback below has a definite state to return to.
COMMIT;


PROMPT
PROMPT ============================================================
PROMPT 5. JSON loads too -- flat, with nesting kept as JSON text
PROMPT ============================================================

-- The format comes from the extension.  Top-level scalars become columns;
-- anything nested is stored as JSON text, which "->>" can shred on either
-- engine.  NORMALIZE (decomposing into related tables) is reserved.
LOAD 'orders.json' INTO json_orders NEW

PROMPT
SELECT id, customer, total, item->>'$.sku' AS first_sku FROM json_orders ORDER BY id;


PROMPT
PROMPT ============================================================
PROMPT 6. A load is transactional
PROMPT ============================================================

LOAD 'emp_export.csv' INTO emp_archive TRUNCATE
ROLLBACK;

DECLARE
  v_count NUMBER;
BEGIN
  SELECT COUNT(*) INTO v_count FROM emp_archive;
  DBMS_OUTPUT.PUT_LINE('after ROLLBACK, emp_archive has ' || v_count ||
                       ' rows -- back to the committed state, so the'
                       || ' TRUNCATE and the reload were both undone');
END;
/
