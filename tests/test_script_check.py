"""sqlingpl --check: a deployment script against an in-memory copy of its schema
(2026-12-20).  DDL runs on the copy, code units are stored and compile-checked, DML
and blocks are compile-checked (run with --run), every error is reported with its
file and line, past the first; valid Oracle that SQLing does not take is
"unsupported", not an error.  Exit status 0 clean, 1 errors, 2 could not check.
"""
import json
import os

import pytest

from sqlingpl.cli import main

SCHEMA = """
CREATE TABLE customers (cust_id NUMBER PRIMARY KEY, name VARCHAR2(50), email VARCHAR2(100));
CREATE TABLE orders (order_id NUMBER PRIMARY KEY, cust_id NUMBER REFERENCES customers,
                     order_date DATE, total NUMBER(10,2));
CREATE TABLE existing_tab (id NUMBER);
"""

DEPLOY = """-- release 4.2
WHENEVER SQLERROR EXIT FAILURE
CREATE TABLE order_lines (line_id NUMBER PRIMARY KEY, order_id NUMBER REFERENCES orders,
                          qty NUMBER, price NUMBER(10,2));
CREATE TABLE existing_tab (id NUMBER);
INSERT INTO order_lines (line_id, order_id, qty, price) VALUES (1, 1000, 2, 9.99);
UPDATE orders SET statsu = 'SHIPPED' WHERE order_id = 1000;
SELECT name, emial FROM customers;
GRANT SELECT ON orders TO reporting;
CREAT INDEX bad_idx ON orders (cust_id);
@@pkg/order_pkg.sql
CREATE OR REPLACE VIEW order_totals AS SELECT order_id, SUM(qty * price) total
  FROM order_lines GROUP BY order_id;
SELECT order_id, total FROM order_totals;
EXIT
"""

PACKAGE = """CREATE OR REPLACE PACKAGE order_pkg AS
  FUNCTION order_total(p_order_id NUMBER) RETURN NUMBER;
END order_pkg;
/
CREATE OR REPLACE PACKAGE BODY order_pkg AS
  FUNCTION order_total(p_order_id NUMBER) RETURN NUMBER IS
    v_total NUMBER;
  BEGIN
    SELECT SUM(qty * price) INTO v_totl FROM order_lines WHERE order_id = p_order_id;
    RETURN v_total;
  END order_total;
END order_pkg;
/
"""


@pytest.fixture
def kit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "schema.sql").write_text(SCHEMA)
    (tmp_path / "deploy.sql").write_text(DEPLOY)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "order_pkg.sql").write_text(PACKAGE)
    return tmp_path


def check(capsys, *args):
    status = main(["--check", *args])
    return status, capsys.readouterr().out


def test_every_mistake_is_found_with_its_file_and_line(kit, capsys):
    status, out = check(capsys, "deploy.sql", "--schema", "schema.sql")
    assert status == 1
    assert "deploy.sql:5" in out and "ORA-00955" in out              # existing_tab is there already
    assert "deploy.sql:7" in out and "statsu" in out                  # a column misspelt in an UPDATE
    assert "deploy.sql:8" in out and "emial" in out
    assert "deploy.sql:10" in out and "CREAT" in out                  # does not parse; the rest still checked
    assert "pkg/order_pkg.sql:9 (included at deploy.sql:11)" in out and "V_TOTL" in out
    assert "GRANT skipped" in out
    # what is right raises nothing: the new table, the view over it, the query on the view
    assert "deploy.sql:3 " not in out and "deploy.sql:6 " not in out and "deploy.sql:14" not in out


def test_a_clean_script_passes(kit, capsys):
    (kit / "ok.sql").write_text("CREATE TABLE t2 (n NUMBER);\nINSERT INTO t2 VALUES (1);\n"
                                "SELECT name FROM customers WHERE cust_id = 1;\n")
    status, out = check(capsys, "ok.sql", "--schema", "schema.sql")
    assert status == 0 and "0 errors" in out


def test_oracle_only_statements_are_unsupported_not_errors(kit, capsys):
    (kit / "oracle.sql").write_text("ALTER SYSTEM SET open_cursors = 500;\n"
                                    "ALTER TABLE orders MOVE TABLESPACE users;\n"
                                    "CREATE MATERIALIZED VIEW LOG ON orders;\n"
                                    "SELECT * FROM customers@remote;\n")
    status, out = check(capsys, "oracle.sql", "--schema", "schema.sql")
    assert status == 0
    assert out.count("[unsupported]") == 4 and "0 errors" in out
    assert "oracle.sql:3" in out                                       # its own line, not end of file


def test_a_database_file_is_checked_as_a_copy(kit, capsys):
    from sqlingpl import Interpreter
    db = str(kit / "app.sqlite")
    i = Interpreter(database=db, capture_output=True)
    i.run_source(SCHEMA)
    i.engine.commit()
    i.close()
    before = open(db, "rb").read()
    status, _ = check(capsys, "deploy.sql", "-d", db)
    assert status == 1
    assert open(db, "rb").read() == before                             # the original is untouched


def test_run_finds_errors_in_the_scripts_own_data(kit, capsys):
    (kit / "data.sql").write_text("INSERT INTO customers VALUES (1, 'a', 'x');\n"
                                  "INSERT INTO customers VALUES (1, 'b', 'y');\n")
    assert check(capsys, "data.sql", "--schema", "schema.sql")[0] == 0
    status, out = check(capsys, "data.sql", "--schema", "schema.sql", "--run")
    assert status == 1 and "ORA-00001" in out


def test_json_report(kit, capsys):
    status, _ = check(capsys, "deploy.sql", "--schema", "schema.sql", "--format", "json",
                      "--out", "report.json")
    report = json.load(open("report.json"))
    assert status == 1 and report["counts"]["error"] == 5
    assert report["files"] == ["deploy.sql", os.path.join("pkg", "order_pkg.sql")]


def test_an_undefined_variable_is_a_warning_that_names_it(kit, capsys):
    (kit / "subst.sql").write_text("SELECT * FROM customers WHERE cust_id = &cust;\n")
    status, out = check(capsys, "subst.sql", "--schema", "schema.sql")
    assert "&cust is not defined" in out
    assert check(capsys, "subst.sql", "--schema", "schema.sql", "--define", "cust=1")[0] == 0


def test_what_it_will_not_do(kit, capsys):
    assert main(["--check", "deploy.sql", "-e", "postgres"]) == 2      # DDL on a real server
    assert main(["--check", "nosuch.sql"]) == 2


ORDERED_LATER = """CREATE TABLE base_t (id NUMBER, amt NUMBER);
CREATE OR REPLACE FORCE EDITIONABLE VIEW "V_TOP" ("ID", "AMT") AS SELECT id, amt FROM v_base WHERE amt > 5;
CREATE OR REPLACE PROCEDURE p_total (p_out OUT NUMBER) AS
BEGIN
  SELECT SUM(amt) INTO p_out FROM v_top;
END;
/
CREATE OR REPLACE FORCE EDITIONABLE VIEW "V_BASE" ("ID", "AMT") AS SELECT id, amt FROM base_t;
"""


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_what_comes_before_what_it_reads_is_not_an_error(kit, capsys, engine):
    """An export lists views and code by name, not by what they read: a view or a
    procedure often comes before the view it selects from.  Oracle creates it (invalid,
    for a procedure) and it is fine once the view exists; it waits, and is checked again."""
    (kit / "later.sql").write_text(ORDERED_LATER)
    status, out = check(capsys, "later.sql", "-e", engine)
    assert status == 0 and "0 errors" in out, out


def test_what_is_never_made_is_still_an_error_at_its_own_line(kit, capsys):
    (kit / "never.sql").write_text("CREATE TABLE x (a NUMBER);\n"
                                   "CREATE OR REPLACE PROCEDURE p AS v NUMBER;\n"
                                   "BEGIN SELECT COUNT(*) INTO v FROM never_made; END;\n/\n")
    status, out = check(capsys, "never.sql")
    assert status == 1 and "never.sql:3" in out and "never_made" in out     # the SELECT in it
