"""ALL_CONS_COLUMNS / USER_CONS_COLUMNS / ALL_CONSTRAINTS on SQLite.

ALL_CONS_COLUMNS did not exist; USER_CONS_COLUMNS knew only SQLite's own
keys in main, not the constraints recorded from Oracle DDL; ALL_CONSTRAINTS
had two OWNER columns.  And ALTER TABLE ... ADD PRIMARY KEY made an empty
INFORMATION_SCHEMA schema.
"""
from sqlingpl.interpreter import Interpreter

SETUP = """
CREATE TABLE p (a NUMBER, b NUMBER, CONSTRAINT p_pk PRIMARY KEY (a, b));
CREATE TABLE c (id NUMBER PRIMARY KEY, a NUMBER, b NUMBER,
  CONSTRAINT c_fk FOREIGN KEY (a, b) REFERENCES p (a, b));
CREATE TABLE HR.D (ID NUMBER, X NUMBER);
ALTER TABLE HR.D ADD CONSTRAINT D_PK PRIMARY KEY (ID);
ALTER TABLE HR.D ADD CONSTRAINT D_CK CHECK (X > 0);
"""


def _it():
    it = Interpreter(":memory:")
    it.run_source(SETUP)
    return it


def test_all_cons_columns_lists_every_key_column_in_position():
    it = _it()
    rows = it.engine.connection.execute(
        "SELECT owner, constraint_name, column_name, position FROM all_cons_columns "
        "WHERE constraint_name IN ('P_PK', 'D_PK') ORDER BY 1, 2, 4").fetchall()
    assert [r[1:] for r in rows if r[1] == "P_PK"] == [("P_PK", "A", 1), ("P_PK", "B", 2)]
    assert ("HR", "D_PK", "ID", 1) in rows
    # A CHECK names a condition, not columns.
    assert not it.engine.connection.execute(
        "SELECT 1 FROM all_cons_columns WHERE constraint_name = 'D_CK'").fetchall()
    it.close()


def test_user_cons_columns_is_the_sessions_own():
    it = _it()
    owners = {r[0] for r in it.engine.connection.execute(
        "SELECT DISTINCT owner FROM user_cons_columns")}
    assert "HR" not in owners and owners
    it.close()


def test_all_constraints_has_one_owner_column():
    it = _it()
    cols = [r[1] for r in it.engine.connection.execute("PRAGMA table_info(all_constraints)")]
    assert cols.count("owner") == 1 and not any(":" in c for c in cols)
    it.close()


def test_add_primary_key_makes_no_information_schema():
    it = _it()
    names = {r[1].upper() for r in it.engine.connection.execute("PRAGMA database_list")}
    assert "INFORMATION_SCHEMA" not in names
    it.close()


def test_a_foreign_key_names_its_parents_key():
    it = Interpreter(":memory:")
    it.run_source("""
CREATE TABLE LEDGER.LU (PK NUMBER, D VARCHAR2(9));
ALTER TABLE LEDGER.LU ADD CONSTRAINT LU_PK PRIMARY KEY (PK);
CREATE TABLE STOCKS.K (ID NUMBER, LU_FK NUMBER);
ALTER TABLE STOCKS.K ADD CONSTRAINT K_LU_FK FOREIGN KEY (LU_FK) REFERENCES LEDGER.LU (PK);
""")
    rows = it.engine.connection.execute("""
      SELECT cc.column_name, pc.owner, pc.table_name, pc.column_name
        FROM all_constraints c
        JOIN all_cons_columns cc ON cc.owner = c.owner AND cc.constraint_name = c.constraint_name
        JOIN all_cons_columns pc ON pc.owner = c.r_owner
                                AND pc.constraint_name = c.r_constraint_name
                                AND pc.position = cc.position
       WHERE c.constraint_name = 'K_LU_FK'""").fetchall()
    assert rows == [("LU_FK", "LEDGER", "LU", "PK")]
    it.close()
