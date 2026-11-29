"""A view that reads another schema works on SQLite.

Each schema is its own attached SQLite database, and SQLite refuses a
stored view that reads another one.  sqlingpl used to strip the schema
prefixes -- and with them aliases like C.PK -- leaving PURCH.CONTRACT_DETAILS_V
a view of tables PURCH does not have.  Now such a view is a TEMP view with
its SQL intact, OWNER.VIEW is routed to it, and it is rebuilt when the
database is opened again.
"""
import sqlite3

from conftest import Session
from sqlingpl import Interpreter

SETUP = """
CREATE TABLE "STOCKS"."CONTRACTS" (PK NUMBER, NAME VARCHAR2(20));
CREATE TABLE "PURCH"."REQUESTS" (EID NUMBER, CONTRACT_FK NUMBER, NOTE VARCHAR2(20));
INSERT INTO "STOCKS"."CONTRACTS" VALUES (1, 'roads');
INSERT INTO "STOCKS"."CONTRACTS" VALUES (2, 'bridges');
INSERT INTO "PURCH"."REQUESTS" VALUES (10, 1, 'first');
INSERT INTO "PURCH"."REQUESTS" VALUES (11, 2, 'second');
CREATE OR REPLACE FORCE EDITIONABLE VIEW "PURCH"."REQ_CONTRACTS_V" ("EID", "NAME", "NOTE") AS
  SELECT R.EID, C.NAME, R.NOTE
    FROM PURCH.REQUESTS R, STOCKS.CONTRACTS C
   WHERE C.PK = R.CONTRACT_FK;
"""


def test_cross_schema_view_answers():
    s = Session()
    try:
        s.run(SETUP)
        out = "\n".join(s.run('SELECT eid, name FROM "PURCH"."REQ_CONTRACTS_V" ORDER BY eid;\n'))
        assert "roads" in out and "bridges" in out, out
        # unqualified, from PURCH's point of view, and from a further view
        out = "\n".join(s.run("SELECT count(*) AS n FROM req_contracts_v;\n"
                              "CREATE VIEW \"STOCKS\".\"ROADS_V\" AS SELECT V.EID FROM "
                              "PURCH.REQ_CONTRACTS_V V WHERE V.NAME = 'roads';\n"
                              "SELECT * FROM stocks.roads_v;\n"))
        assert "| 2 " in out and "| 10 " in out, out
    finally:
        s.close()


def test_rebuilt_when_the_database_opens_again(tmp_path):
    main = str(tmp_path / "main.db")
    i = Interpreter(database=main)
    i.run_source(SETUP + "COMMIT;\n")
    i.close()
    j = Interpreter(database=main)
    j.run_source('SELECT name FROM "PURCH"."REQ_CONTRACTS_V" WHERE eid = 11;\n')
    out = j.take_output() if hasattr(j, "take_output") else None
    rows = j.engine.connection.execute(
        'SELECT name FROM temp."REQ_CONTRACTS_V" WHERE eid = 11').fetchall()
    assert rows == [("bridges",)]
    j.close()


def test_drop_view_forgets_it():
    s = Session()
    try:
        s.run(SETUP)
        s.run('DROP VIEW "PURCH"."REQ_CONTRACTS_V";\n')
        eng = s.interp.engine
        assert ("PURCH", "REQ_CONTRACTS_V") not in eng.temp_views
        assert eng.connection.execute(
            "SELECT count(*) FROM %s" % eng.system_table("sqlingpl_xview")).fetchone()[0] == 0
    finally:
        s.close()


def test_a_view_made_before_the_one_it_reads_turns_temp_too():
    # PURCH.A_V is created first, reading PURCH.REQ_CONTRACTS_V, which is
    # only then created -- and reads STOCKS.  A_V must end up working.
    s = Session()
    try:
        s.run('''CREATE TABLE "STOCKS"."CONTRACTS" (PK NUMBER, NAME VARCHAR2(20));
CREATE TABLE "PURCH"."REQUESTS" (EID NUMBER, CONTRACT_FK NUMBER);
INSERT INTO "STOCKS"."CONTRACTS" VALUES (1, 'roads');
INSERT INTO "PURCH"."REQUESTS" VALUES (10, 1);
CREATE OR REPLACE FORCE VIEW "PURCH"."A_V" AS SELECT X.NAME FROM PURCH.REQ_CONTRACTS_V X;
CREATE OR REPLACE VIEW "PURCH"."REQ_CONTRACTS_V" AS
  SELECT R.EID, C.NAME FROM PURCH.REQUESTS R, STOCKS.CONTRACTS C WHERE C.PK = R.CONTRACT_FK;
''')
        out = "\n".join(s.run('SELECT name FROM "PURCH"."A_V";\n'))
        assert "roads" in out, out
        assert ("PURCH", "A_V") in s.interp.engine.temp_views
    finally:
        s.close()


def test_a_temp_view_reading_a_later_temp_view(tmp_path):
    # Both read STOCKS; A_V (first in name order) reads Z_V.  After a reopen,
    # A_V is replayed before Z_V and must still find it.
    sql = '''CREATE TABLE "STOCKS"."C" (PK NUMBER, NAME VARCHAR2(9));
CREATE TABLE "PURCH"."R" (EID NUMBER, C_FK NUMBER);
INSERT INTO "STOCKS"."C" VALUES (1, 'roads');
INSERT INTO "PURCH"."R" VALUES (10, 1);
CREATE OR REPLACE VIEW "PURCH"."A_V" AS
  SELECT Z.EID, C.NAME FROM PURCH.Z_V Z, STOCKS.C C WHERE C.PK = Z.C_FK;
CREATE OR REPLACE VIEW "PURCH"."Z_V" AS
  SELECT R.EID, R.C_FK FROM PURCH.R R, STOCKS.C C WHERE C.PK = R.C_FK;
COMMIT;
'''
    main = str(tmp_path / "m.db")
    i = Interpreter(database=main)
    i.run_source(sql)
    assert i.engine.connection.execute('SELECT name FROM temp."A_V"').fetchall() == [("roads",)]
    i.close()
    j = Interpreter(database=main)
    assert j.engine.connection.execute('SELECT name FROM temp."A_V"').fetchall() == [("roads",)]
    j.close()


def test_a_bare_reference_inside_the_owners_view():
    s = Session()
    try:
        s.run('''CREATE TABLE "STOCKS"."C" (PK NUMBER, NAME VARCHAR2(9));
CREATE TABLE "PURCH"."R" (EID NUMBER, C_FK NUMBER);
INSERT INTO "STOCKS"."C" VALUES (1, 'roads');
INSERT INTO "PURCH"."R" VALUES (10, 1);
CREATE OR REPLACE VIEW "PURCH"."ORIG_V" AS
  SELECT R.EID, C.NAME FROM PURCH.R R, STOCKS.C C WHERE C.PK = R.C_FK;
CREATE OR REPLACE VIEW "PURCH"."USES_V" AS SELECT O.NAME FROM ORIG_V O;
''')
        out = "\n".join(s.run('SELECT name FROM "PURCH"."USES_V";\n'))
        assert "roads" in out, out
    finally:
        s.close()


def test_a_cursor_loop_reads_a_cross_schema_view():
    # SELECT ... INTO routed PURCH.REQ_CONTRACTS_V to its temp view; a FOR loop's cursor did not,
    # and every one failed "no such table: PURCH.REQ_CONTRACTS_V" (AMENDMENTS.fmb's record groups).
    s = Session()
    try:
        s.run(SETUP)
        out = s.block("""
  FOR r IN (SELECT v.name, c.pk FROM PURCH.REQ_CONTRACTS_V v, STOCKS.CONTRACTS c WHERE c.name (+) = v.name ORDER BY v.eid) LOOP
    DBMS_OUTPUT.PUT_LINE(r.name || '/' || r.pk);
  END LOOP;""")
        assert out == ["roads/1", "bridges/2"]
    finally:
        s.close()
