"""A catalog written by an older sqlingpl gets the columns it lacks.

Trigger STATUS, constraint STATUS and source OWNER were each added after
bundles existed.  The retro-fits used ALTER TABLE ... ADD COLUMN IF NOT EXISTS,
which SQLite rejects as a syntax error; the error was swallowed, and an old
catalog then failed every ADD CONSTRAINT and ALTER TRIGGER ("no column named
status").  This builds a bundle-shaped catalog (sqlingpl_sys.sqlite) without
them and uses it.
"""
import re
import sqlite3

from sqlingpl import catalog
from sqlingpl.interpreter import Interpreter


def _without(ddl, table, column):
    ddl = re.sub(r"\n\s*%s\s[^\n]*" % column, "", ddl % table)
    return ddl.replace(",\n)", "\n)")


def old_bundle(tmp_path):
    main, system = tmp_path / "main.sqlite", tmp_path / "sqlingpl_sys.sqlite"
    con = sqlite3.connect(system)
    con.executescript(";\n".join([
        _without(catalog._TRIGGER_DDL, catalog.TRIGGER_TABLE, "status"),
        _without(catalog._CONSTRAINT_DDL, catalog.CONSTRAINT_TABLE, "status"),
        _without(catalog._DDL, catalog.TABLE, "owner")]) + ";")
    con.commit()
    con.close()
    sqlite3.connect(main).close()
    return Interpreter(database=str(main), system=str(system), capture_output=True), system


def test_constraints_and_triggers_work_on_an_old_catalog(tmp_path):
    interp, system = old_bundle(tmp_path)
    interp.run_source("""
CREATE TABLE dept (deptno NUMBER, dname VARCHAR2(20));
ALTER TABLE dept ADD CONSTRAINT dept_pk PRIMARY KEY (deptno);
CREATE TABLE emp (empno NUMBER, deptno NUMBER);
ALTER TABLE emp ADD CONSTRAINT emp_dept_fk FOREIGN KEY (deptno) REFERENCES dept (deptno);
CREATE OR REPLACE TRIGGER dept_bi BEFORE INSERT ON dept FOR EACH ROW
BEGIN :new.dname := upper(:new.dname); END;
/
INSERT INTO dept VALUES (10, 'sales');
ALTER TRIGGER dept_bi DISABLE;
INSERT INTO dept VALUES (20, 'ops');
""")
    assert interp.query("SELECT dname FROM dept ORDER BY deptno")[1] == [("SALES",), ("ops",)]
    assert interp.query("SELECT trigger_name, status FROM user_triggers")[1] == [("DEPT_BI", "DISABLED")]
    assert [r[0] for r in interp.query("SELECT constraint_name FROM user_constraints ORDER BY 1")[1]] == \
        ["DEPT_PK", "EMP_DEPT_FK"]
    con = sqlite3.connect(system)
    for table, column in (("sqlingpl_trigger", "status"), ("sqlingpl_constraint", "status"),
                          ("sqlingpl_source", "owner")):
        assert column in [r[1] for r in con.execute("PRAGMA table_info(%s)" % table)], table
