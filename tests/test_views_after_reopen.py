"""Views that only work once the session around them is ready.

Found loading an Oracle export of several schemas: views that answered when
created failed after the database was opened again, or never answered.

* a package function called inside a view: SQLite stores the call under a
  flattened name, and functions last only as long as the connection;
* a zero-argument function called without brackets (``purch.get_budget_year``),
  which SQLite reads as a column;
* SYSDATE in a materialized view, which skipped the statement rewrites;
* a view through a database link, replayed without the link stripped;
* ``IS NOT DISTINCT FROM`` read as a FROM clause, so select-list aliases
  became schemas -- made empty on every open, each taking an attach slot;
* ``REFERENCES "OWNER"."T"`` inside CREATE TABLE "OWNER"."C".
"""
import pytest

from conftest import Session
from sqlingpl import Interpreter
from sqlingpl.cross_views import table_schemas

SETUP = """
CREATE TABLE "STOCKS"."CONTRACTS" (PK NUMBER, VENDOR NUMBER, YR NUMBER);
CREATE TABLE "PURCH"."VENDORS" (PK NUMBER, NAME VARCHAR2(20));
INSERT INTO "STOCKS"."CONTRACTS" VALUES (1, 7, 2020);
INSERT INTO "PURCH"."VENDORS" VALUES (7, 'acme');
CREATE OR REPLACE PACKAGE "PURCH"."PKG_V" AS
  FUNCTION vendor_name(p NUMBER) RETURN VARCHAR2;
END;
/
CREATE OR REPLACE PACKAGE BODY "PURCH"."PKG_V" AS
  FUNCTION vendor_name(p NUMBER) RETURN VARCHAR2 IS
    v VARCHAR2(20);
  BEGIN
    SELECT name INTO v FROM purch.vendors WHERE pk = p;
    RETURN v;
  END;
END;
/
CREATE OR REPLACE FUNCTION "PURCH"."BUDGET_YEAR" RETURN NUMBER IS
BEGIN
  RETURN 2030;
END;
/
CREATE OR REPLACE VIEW "PURCH"."NAMED_V" AS
  SELECT c.pk, purch.pkg_v.vendor_name(c.vendor) AS vendor
    FROM stocks.contracts c;
CREATE OR REPLACE VIEW "PURCH"."CURRENT_V" AS
  SELECT c.pk FROM stocks.contracts c WHERE c.yr <= purch.budget_year;
COMMIT;
"""


def _reopened(tmp_path, setup):
    main = str(tmp_path / "main.db")
    i = Interpreter(database=main)
    i.run_source(setup)
    i.close()
    return Interpreter(database=main)


def _rows(interp, sql):
    prepared, params = interp.engine.prepare(sql, interp.make_resolver(interp.globals))
    return [tuple(r) for r in interp.engine.execute(prepared, params, fetch=True)]


def test_package_function_in_a_view_after_reopen(tmp_path):
    j = _reopened(tmp_path, SETUP)
    try:
        assert _rows(j, 'SELECT vendor FROM "PURCH"."NAMED_V"') == [("acme",)]
    finally:
        j.close()


def test_function_without_brackets_in_a_view(tmp_path):
    j = _reopened(tmp_path, SETUP)
    try:
        assert _rows(j, 'SELECT pk FROM "PURCH"."CURRENT_V"') == [(1,)]
        assert _rows(j, "SELECT purch.budget_year FROM dual") == [(2030,)]
    finally:
        j.close()


def test_a_misspelt_function_is_still_an_error():
    s = Session()
    try:
        with pytest.raises(Exception, match="no such function"):
            s.run("SELECT no_such_fn(1) FROM dual;\n")
    finally:
        s.close()


def test_sysdate_in_a_materialized_view():
    s = Session()
    try:
        out = "\n".join(s.run(
            "CREATE TABLE T (D DATE);\n"
            "INSERT INTO T VALUES (DATE '2020-01-01');\n"
            "CREATE MATERIALIZED VIEW MV BUILD IMMEDIATE REFRESH COMPLETE ON DEMAND AS\n"
            "  SELECT * FROM T WHERE D <= SYSDATE;\n"
            "SELECT COUNT(*) AS n FROM MV;\n"))
        assert "| 1 " in out, out
    finally:
        s.close()


def test_view_through_a_database_link_after_reopen(tmp_path):
    j = _reopened(tmp_path, """
CREATE TABLE "EIS"."DOCS" (ID NUMBER);
INSERT INTO "EIS"."DOCS" VALUES (5);
CREATE OR REPLACE VIEW "LEDGER"."DOCS_V" AS SELECT d.id FROM eis.docs@agr@ledger d;
COMMIT;
""")
    try:
        assert _rows(j, 'SELECT id FROM "LEDGER"."DOCS_V"') == [(5,)]
    finally:
        j.close()


def test_distinct_from_is_not_a_from_clause():
    sql = ("SELECT CASE WHEN st.x IS NOT DISTINCT FROM ('A') THEN 1 END,\n"
           "       po.issue_date\n"
           "  FROM purch.orders po, purch.status st")
    assert table_schemas(sql) == {"PURCH"}


def test_no_empty_schemas_made_on_reopen(tmp_path):
    j = _reopened(tmp_path, """
CREATE TABLE "STOCKS"."C" (PK NUMBER, S VARCHAR2(1));
CREATE TABLE "PURCH"."P" (PK NUMBER, ISSUED DATE);
CREATE OR REPLACE VIEW "PURCH"."P_V" AS
  SELECT DECODE(c.s, 'A', 1, 0) AS a, po.issued
    FROM purch.p po, stocks.c c WHERE po.pk = c.pk;
COMMIT;
""")
    try:
        names = {r[1].upper() for r in j.engine.connection.execute("PRAGMA database_list")}
        assert "PO" not in names and "C" not in names, names
    finally:
        j.close()


def test_references_the_tables_own_schema():
    s = Session()
    try:
        out = "\n".join(s.run(
            'CREATE TABLE "LEDGER"."SITE" (PK NUMBER PRIMARY KEY);\n'
            'CREATE TABLE "LEDGER"."FLOOR" (PK NUMBER PRIMARY KEY, SITE_FK NUMBER REFERENCES "LEDGER"."SITE");\n'
            'CREATE TABLE LEDGER.ROOM (PK NUMBER, FLOOR_FK NUMBER,\n'
            '  CONSTRAINT ROOM_FK FOREIGN KEY (FLOOR_FK) REFERENCES LEDGER.FLOOR (PK));\n'
            'INSERT INTO LEDGER.SITE VALUES (1);\n'
            'INSERT INTO LEDGER.FLOOR VALUES (1, 1);\n'
            'SELECT COUNT(*) AS n FROM LEDGER.FLOOR;\n'))
        assert "ORA-" not in out and "| 1 " in out, out
    finally:
        s.close()


def test_write_through_a_simple_view_after_reopen(tmp_path):
    # Forms code deletes its locks through PURCH.TBLPWF_PROCESS_LOCK_V; the
    # view-to-table mapping used to exist only in the session that made it.
    j = _reopened(tmp_path, """
CREATE TABLE "PURCH"."LOCKS" (EID NUMBER, USER_EID NUMBER);
INSERT INTO "PURCH"."LOCKS" VALUES (1, 5);
INSERT INTO "PURCH"."LOCKS" VALUES (2, 6);
CREATE OR REPLACE EDITIONABLE VIEW "PURCH"."LOCKS_V" ("EID", "USER_EID") AS
  SELECT "EID","USER_EID" FROM PURCH.LOCKS;
COMMIT;
""")
    try:
        j.run_source("""
BEGIN
  DELETE PURCH.LOCKS_V WHERE USER_EID = 5;
  UPDATE PURCH.LOCKS_V SET USER_EID = 7 WHERE EID = 2;
  INSERT INTO PURCH.LOCKS_V (EID, USER_EID) VALUES (3, 8);
END;
/
""")
        assert _rows(j, "SELECT eid, user_eid FROM purch.locks ORDER BY eid") == [(2, 7), (3, 8)]
    finally:
        j.close()


def test_delete_without_from():
    s = Session()
    try:
        out = "\n".join(s.run(
            'CREATE TABLE "PURCH"."T" (A NUMBER);\n'
            'INSERT INTO "PURCH"."T" VALUES (1);\n'
            'INSERT INTO "PURCH"."T" VALUES (2);\n'
            'DELETE PURCH.T WHERE A = 1;\n'
            'DELETE /*+ hint */ "PURCH"."T" WHERE A = 2;\n'
            'SELECT COUNT(*) AS n FROM PURCH.T;\n'))
        assert "ORA-" not in out and "| 0 " in out, out
    finally:
        s.close()


def test_all_objects_lists_every_schemas_tables_and_views():
    # Forms code checks its objects exist before using them (CATS1010's
    # check_for_object); ALL_OBJECTS saw only the session's own schema.
    s = Session()
    try:
        s.run(SETUP)
        out = "\n".join(s.run(
            "SELECT owner, object_name, object_type FROM all_objects\n"
            " WHERE object_name IN ('CONTRACTS', 'NAMED_V', 'VENDORS')\n"
            " ORDER BY object_name;\n"))
        assert "STOCKS" in out and "CONTRACTS" in out and "TABLE" in out, out
        # NAMED_V reads STOCKS from PURCH: kept in temp, listed under PURCH.
        assert "PURCH" in out and "NAMED_V" in out and "TEMP" not in out, out
    finally:
        s.close()


def test_a_synonym_for_a_cross_schema_view():
    s = Session()
    try:
        s.run(SETUP)
        out = "\n".join(s.run(
            'CREATE OR REPLACE SYNONYM "PURCH"."NAMED_S" FOR "PURCH"."NAMED_V";\n'
            "SELECT vendor FROM purch.named_s;\n"))
        assert "acme" in out and "ORA-" not in out, out
    finally:
        s.close()
