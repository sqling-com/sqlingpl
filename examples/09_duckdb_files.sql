-- Querying files in place, with no loading step -- DuckDB only.
--
--     cd examples && dbplsql -e duckdb 09_duckdb_files.sql
--
-- REQUIRES -e duckdb.  On SQLite every query below fails with ORA-00942,
-- because reading a file as though it were a table is DuckDB's trick, not
-- something this interpreter provides.  The portable alternative is LOAD,
-- which reads CSV, JSON and XML into a real table on either engine --
-- see 07_import_export.sql, and section 7 below for when to prefer it.
--
-- Nothing here needed adding to dbplsql: SQL reaches the engine as written,
-- so DuckDB's file functions simply work.  Paths are relative to the script,
-- so run it from the examples directory.
SET FEEDBACK OFF

DROP TABLE IF EXISTS rep_target;
DROP TABLE IF EXISTS sales_archive;
DROP TABLE IF EXISTS parquet_sales;


PROMPT ============================================================
PROMPT 1. A CSV is a table
PROMPT ============================================================

-- No CREATE TABLE, no LOAD, no copy of the data: the file *is* the table.
-- The format comes from the extension, and column names and types from the
-- header and a sample of the rows.
SELECT * FROM 'sales_q1.csv' ORDER BY id;

PROMPT
PROMPT Which means it aggregates like one:
SELECT region, COUNT(*) AS deals, SUM(amount) AS total
  FROM 'sales_q1.csv'
 GROUP BY region
 ORDER BY total DESC;


PROMPT
PROMPT ============================================================
PROMPT 2. read_csv when the file is not so tidy
PROMPT ============================================================

-- employees.csv opens with a banner line, so SKIP steps over it.  It also
-- carries a deliberately short row -- "6,Frank,30", three fields where the
-- rest have five -- and that is the interesting part: a ragged row leaves no
-- comma dialect that fits every line, so DuckDB's sniffer gives up and reads
-- each line as a single column.  Naming the delimiter does not help, because
-- the field counts still disagree.
--
-- NULL_PADDING is the option that wants: it fills the absent trailing fields
-- with NULL and keeps the row.  IGNORE_ERRORS would also let the file parse,
-- but by discarding row 6 entirely -- padding is almost always what you
-- meant, since a short row is usually a truncated row, not a bad one.
SELECT id, name, dept, sal, hired
  FROM read_csv('employees.csv', skip=1, null_padding=true)
 ORDER BY id;

PROMPT
PROMPT Frank survives, with NULL where the file simply stopped.  Note the cost
PROMPT of letting the types be inferred: "not-a-number" sits in the sal column,
PROMPT so the whole column comes back as text rather than a number.

PROMPT
PROMPT The strict alternative: declare the types, and ask DuckDB to keep what
PROMPT it had to throw away.  Padding and rejecting are alternatives -- pad and
PROMPT nothing is rejected, because nothing failed.
SELECT id, name, sal
  FROM read_csv('employees.csv', skip=1, store_rejects=true,
                columns={'id':'INTEGER','name':'VARCHAR','dept':'INTEGER',
                         'sal':'INTEGER','hired':'VARCHAR'})
 ORDER BY id;

PROMPT
PROMPT sal really is a number now, and every value that would not fit is in
PROMPT the reject_errors table, with the line it came from:
SELECT line, column_name, error_type FROM reject_errors ORDER BY line, column_name;


PROMPT
PROMPT ============================================================
PROMPT 3. JSON, including what is nested inside it
PROMPT ============================================================

-- Top-level scalars behave like columns; "->>" reaches into the nesting, and
-- reads the same on both engines.
SELECT id, customer, total, item->>'$.sku' AS first_sku
  FROM 'orders.json'
 ORDER BY id;


PROMPT
PROMPT ============================================================
PROMPT 4. Many files at once
PROMPT ============================================================

-- A glob reads every match as one table, which is how a directory of monthly
-- extracts becomes a single query.
SELECT COUNT(*) AS rows_in_all_files, SUM(amount) AS year_to_date
  FROM 'sales_q*.csv';

PROMPT
PROMPT Per quarter, using the filename to say where each row came from:
SELECT REGEXP_SUBSTR(filename, 'q[0-9]') AS quarter, COUNT(*) AS deals
  FROM read_csv('sales_q*.csv', filename=true)
 GROUP BY 1
 ORDER BY 1;


PROMPT
PROMPT ============================================================
PROMPT 5. Parquet, written and read back
PROMPT ============================================================

COPY (SELECT * FROM 'sales_q*.csv') TO 'sales.parquet' (FORMAT PARQUET);
PROMPT Wrote sales.parquet

PROMPT
SELECT region, SUM(amount) AS total
  FROM 'sales.parquet'
 GROUP BY region
 ORDER BY region;

PROMPT
PROMPT LOAD reads Parquet too, into a real table -- and unlike the query
PROMPT above, that works on SQLite as well: DuckDB does the reading whichever
PROMPT engine the rows are going into.  It is the one format LOAD cannot read
PROMPT with the standard library, so it needs the duckdb package installed.
LOAD 'sales.parquet' INTO parquet_sales NEW

PROMPT
DESCRIBE parquet_sales

PROMPT
PROMPT Parquet carries its types, so they arrive as types -- the date is a
PROMPT DATE and the amount a number, with no format model needed:
SELECT rep, TO_CHAR(SUM(amount), 'FM$999,990.00') AS sold,
       TO_CHAR(MAX(sold), 'Month YYYY') AS latest
  FROM parquet_sales GROUP BY rep ORDER BY rep;


PROMPT
PROMPT ============================================================
PROMPT 6. A file joined to a real table, inside PL/SQL
PROMPT ============================================================

CREATE TABLE rep_target (rep VARCHAR2(20), target NUMBER(10,2));
INSERT INTO rep_target VALUES ('Alice', 6000);
INSERT INTO rep_target VALUES ('Bob',   3000);
INSERT INTO rep_target VALUES ('Carol', 3000);
COMMIT;

-- A file can appear anywhere a table can, SELECT INTO included, so a cursor
-- can walk a join between stored data and a file that was never loaded.
DECLARE
  CURSOR c_progress IS
    SELECT t.rep, t.target, SUM(s.amount) AS sold
      FROM 'sales_q*.csv' s
      JOIN rep_target t ON t.rep = s.rep
     GROUP BY t.rep, t.target
     ORDER BY t.rep;
BEGIN
  FOR r IN c_progress LOOP
    DBMS_OUTPUT.PUT_LINE(
      RPAD(r.rep, 8) ||
      LPAD(TO_CHAR(r.sold,   'FM$999,990.00'), 12) || ' of ' ||
      LPAD(TO_CHAR(r.target, 'FM$999,990.00'), 12) ||
      CASE WHEN r.sold >= r.target THEN '   (target met)' ELSE '' END);
  END LOOP;
END;
/


PROMPT
PROMPT ============================================================
PROMPT 7. When to stop querying and start loading
PROMPT ============================================================

-- Querying in place re-reads and re-sniffs the file every time, and cannot
-- enforce a type or a key.  Once the data is worth keeping, CREATE TABLE AS
-- makes it an ordinary table -- indexed, typed, and transactional.
CREATE TABLE sales_archive AS SELECT * FROM 'sales_q*.csv';
COMMIT;

SELECT COUNT(*) AS archived FROM sales_archive;

PROMPT
PROMPT LOAD is the alternative, and the difference is narrower than it looks:
PROMPT DuckDB accounts for bad rows too, as section 2 showed.  What LOAD adds
PROMPT is portability -- it works on SQLite as well -- and loading into a
PROMPT table you declared, so a column stays NUMBER rather than being inferred
PROMPT as text the moment one value is wrong.  See 07_import_export.sql.


PROMPT
PROMPT ============================================================
PROMPT 8. The report commands work over a file query too
PROMPT ============================================================

-- A page break mid-group would only distract here; 08_classic_report.sql
-- is where pagination is the point.
SET PAGESIZE 40

COLUMN region HEADING 'Region' FORMAT A8
COLUMN rep    HEADING 'Rep'    FORMAT A8
COLUMN amount HEADING 'Amount' FORMAT $99,990.00
BREAK ON region SKIP 1
COMPUTE SUM OF amount ON region
COMPUTE SUM LABEL 'ALL' OF amount ON REPORT

SELECT region, rep, amount
  FROM 'sales_q*.csv'
 ORDER BY region, rep, amount;

CLEAR COLUMNS BREAKS COMPUTES
