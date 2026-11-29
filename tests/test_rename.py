"""RENAME old TO new, ALTER TABLE ... RENAME TO / RENAME COLUMN.

Oracle's RENAME was a syntax error (PLS-00103), and an ALTER TABLE rename
left every view over the table reading a name that no longer existed:
Python's sqlite3 on macOS runs with legacy_alter_table on, which renames the
table and nothing else.  A rename now brings along the views, the
constraints, comments and grants, the PL/SQL triggers on the table, and the
Oracle text kept for every view.
"""
import pytest

from conftest import ENGINE

sqlite_only = pytest.mark.skipif(ENGINE != "sqlite",
                                 reason="view rewriting is SQLite's ALTER TABLE")


def _rows(session, sql):
    return session.interp.engine.connection.execute(sql).fetchall()


SCHEMA = """
CREATE TABLE dept (deptno NUMBER, dname VARCHAR2(10));
CREATE TABLE emp (empno NUMBER, deptno NUMBER, ename VARCHAR2(10));
ALTER TABLE dept ADD CONSTRAINT dept_pk PRIMARY KEY (deptno);
ALTER TABLE emp ADD CONSTRAINT emp_fk FOREIGN KEY (deptno) REFERENCES dept (deptno);
COMMENT ON TABLE dept IS 'departments';
COMMENT ON COLUMN dept.dname IS 'name';
INSERT INTO dept VALUES (10, 'SALES');
INSERT INTO emp VALUES (1, 10, 'KING');
CREATE VIEW emp_v AS SELECT e.ename, d.dname FROM emp e JOIN dept d ON d.deptno = e.deptno;
CREATE VIEW top_v AS SELECT ename FROM emp_v;
"""


@sqlite_only
def test_rename_a_table_keeps_its_views_and_records(session):
    session.run(SCHEMA)
    session.run("RENAME dept TO division;")
    assert "| SALES |" in session.run("SELECT dname FROM emp_v;")
    catalog = session.interp.engine.system_table("sqlingpl_constraint")
    rows = dict((r[2], r) for r in _rows(session, "SELECT * FROM %s" % catalog))
    assert rows["DEPT_PK"][1] == "DIVISION"
    assert rows["EMP_FK"][5] == "DIVISION(DEPTNO)"
    comments = _rows(session, "SELECT object_name, column_name FROM %s"
                     % session.interp.engine.system_table("sqlingpl_comment"))
    assert set(comments) == {("DIVISION", ""), ("DIVISION", "DNAME")}


@sqlite_only
def test_alter_table_rename_to(session):
    session.run(SCHEMA)
    session.run("ALTER TABLE emp RENAME TO staff;")
    assert any("KING" in line for line in session.run("SELECT * FROM top_v;"))
    assert any("KING" in line for line in session.run("SELECT ename FROM staff;"))


@sqlite_only
def test_a_column_rename_keeps_the_views_column_names(session):
    """SQLite rewrote d.dname to d.division_name, renaming the view's own
    column -- every query reading emp_v.dname broke."""
    session.run(SCHEMA)
    session.run("ALTER TABLE dept RENAME COLUMN dname TO division_name;")
    assert any("SALES" in line for line in session.run("SELECT dname FROM emp_v;"))
    assert any("SALES" in line for line in session.run("SELECT division_name FROM dept;"))
    comments = _rows(session, "SELECT column_name FROM %s"
                     % session.interp.engine.system_table("sqlingpl_comment"))
    assert ("DIVISION_NAME",) in comments


@sqlite_only
def test_rename_a_view_and_the_views_that_read_it(session):
    session.run(SCHEMA)
    session.run("RENAME emp_v TO staff_v;")
    assert any("KING" in line for line in session.run("SELECT * FROM staff_v;"))
    assert any("KING" in line for line in session.run("SELECT * FROM top_v;"))


def test_rename_a_sequence_keeps_its_counter(session):
    session.run("CREATE SEQUENCE s1; SELECT s1.NEXTVAL FROM dual;")
    session.run("RENAME s1 TO s2;")
    assert "| 2 |" in session.run("SELECT s2.NEXTVAL AS n FROM dual;")


@sqlite_only
def test_a_broken_view_does_not_block_a_rename(session):
    """SQLite refuses any rename while any view is broken, related or not."""
    session.run(SCHEMA + "CREATE VIEW broken_v AS SELECT x FROM nowhere;")
    session.run("RENAME dept TO division;")
    session.run("ALTER TABLE division RENAME COLUMN dname TO division_name;")
    names = {r[0].upper() for r in _rows(session,
                                         "SELECT name FROM sqlite_master WHERE type = 'view'")}
    assert "BROKEN_V" in names


@sqlite_only
def test_a_cross_schema_view_follows_a_rename(session):
    session.run("""CREATE USER fa IDENTIFIED BY x; CREATE USER purch IDENTIFIED BY x;
      CREATE TABLE fa.vendors (pk NUMBER, name VARCHAR2(20));
      INSERT INTO fa.vendors VALUES (1, 'ACME');
      CREATE VIEW purch.vendor_v AS SELECT pk, name FROM fa.vendors;""")
    session.run("ALTER TABLE fa.vendors RENAME TO suppliers;")
    assert any("ACME" in line for line in session.run("SELECT * FROM purch.vendor_v;"))
    session.run("ALTER TABLE fa.suppliers RENAME COLUMN name TO supplier_name;")
    assert any("ACME" in line for line in session.run("SELECT name FROM purch.vendor_v;"))


def test_renaming_what_is_not_there(session):
    with pytest.raises(Exception, match="ORA-00942"):
        session.run("RENAME nothere TO x;")


def test_renaming_onto_an_existing_name(session):
    session.run("CREATE TABLE a (x NUMBER); CREATE TABLE b (x NUMBER);")
    with pytest.raises(Exception, match="ORA-00955"):
        session.run("RENAME a TO b;")


def test_rename_is_still_an_ordinary_name_in_plsql(session):
    """Only RENAME name TO name is the statement."""
    assert session.value("rename", "rename NUMBER := 7;") == "7"


@sqlite_only
def test_legacy_alter_table_is_left_as_it_was(session):
    conn = session.interp.engine.connection
    before = conn.execute("PRAGMA legacy_alter_table").fetchone()[0]
    session.run("CREATE TABLE a (x NUMBER); RENAME a TO b;")
    assert conn.execute("PRAGMA legacy_alter_table").fetchone()[0] == before


@sqlite_only
def test_rename_in_another_schema(session):
    """Oracle's RENAME takes no schema; here the old name may carry one, so a
    bundle's views and sequences can be renamed where they are."""
    session.run("""CREATE USER fa IDENTIFIED BY x; CREATE SEQUENCE fa.s1;
      CREATE TABLE fa.t (a NUMBER); INSERT INTO fa.t VALUES (5);
      CREATE VIEW fa.v AS SELECT a FROM fa.t;""")
    session.run("RENAME fa.s1 TO s2; RENAME fa.v TO v2;")
    assert "| 1 |" in session.run("SELECT fa.s2.NEXTVAL AS n FROM dual;")
    assert "| 5 |" in session.run("SELECT a FROM fa.v2;")
