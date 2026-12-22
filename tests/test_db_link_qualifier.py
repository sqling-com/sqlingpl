"""A database link with a connection qualifier (2026-12-21):

    FROM hr.employees@hq@payroll

is link HQ reached through qualifier PAYROLL -- several links to one remote database,
each as its own user or instance (CREATE DATABASE LINK hq@payroll ...).  The second
"@" was left in the statement: ORA-00900 near "@payroll".  The link is HQ@PAYROLL now,
in a reference and in CREATE / DROP DATABASE LINK, which said "Database created."
"""
from sqlingpl import Interpreter
from sqlingpl import db_links


def test_strip_takes_the_qualifier_with_the_link():
    assert db_links.strip("SELECT * FROM hr.t@hq@payroll p") == ("SELECT * FROM hr.t p", ["HQ@PAYROLL"])
    assert db_links.strip("SELECT * FROM t@hq.world@payroll")[1] == ["HQ.WORLD@PAYROLL"]
    assert db_links.strip("SELECT * FROM t @ hq @ payroll")[1] == ["HQ@PAYROLL"]
    assert db_links.strip("SELECT 'x@hq@payroll' FROM dual")[1] == []


def test_create_query_drop():
    i = Interpreter(capture_output=True)
    i.run_source("CREATE DATABASE LINK hq@payroll CONNECT TO payroll IDENTIFIED BY x USING 'hqdb';\n"
                 "CREATE TABLE emp_t (n NUMBER);\nINSERT INTO emp_t VALUES (1);\n")
    out = i.take_output()
    assert "Database link created." in out and "Database created." not in out
    assert i.query("SELECT COUNT(*) FROM emp_t@hq@payroll")[1] == [(1,)]
    assert i.query("SELECT db_link, username, host FROM user_db_links")[1] == [("HQ@PAYROLL", "payroll", "hqdb")]
    i.run_source("DROP DATABASE LINK hq@payroll;\n")
    assert "Database link dropped." in i.take_output()
    assert i.query("SELECT COUNT(*) FROM user_db_links")[1] == [(0,)]
