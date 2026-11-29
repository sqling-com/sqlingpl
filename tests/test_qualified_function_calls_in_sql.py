"""Stored functions called from SQL, in every spelling PURCH uses.

``purch.get_user_id()`` was read as package PURCH / member GET_USER_ID,
found nothing and was stubbed to NULL; ``"PURCH"."GET_USER_ID"()`` was a
syntax error; ``pkg.f(x)`` missed packages stored as PURCH.PKG; and a
bare ``get_user_id`` in SQL (``VALUES (..., get_user_id)``) was "no
such column".
"""
import pytest

from conftest import Session
from sqlingpl.sql_functions import set_session_user_resolver

SCHEMA = '''
CREATE TABLE "PURCH"."LOG" (eid NUMBER, who NUMBER, what VARCHAR2(40));
CREATE TABLE "PURCH"."HAS_COL" (get_user_id NUMBER);
INSERT INTO "PURCH"."HAS_COL" VALUES (7);
CREATE OR REPLACE FUNCTION "PURCH"."GET_USER_ID" RETURN NUMBER IS BEGIN RETURN 42; END;
/
CREATE OR REPLACE FUNCTION "PURCH"."TWICE" (n NUMBER) RETURN NUMBER IS BEGIN RETURN n * 2; END;
/
CREATE OR REPLACE PACKAGE "PURCH"."PKG_CONTRACTS" IS FUNCTION label (n NUMBER) RETURN VARCHAR2; END;
/
CREATE OR REPLACE PACKAGE BODY "PURCH"."PKG_CONTRACTS" IS
  FUNCTION label (n NUMBER) RETURN VARCHAR2 IS BEGIN RETURN 'contract ' || n; END;
END;
/
CREATE OR REPLACE PROCEDURE "PURCH"."ADD_LOG" (p_what VARCHAR2) IS
  v NUMBER;
BEGIN
  INSERT INTO "PURCH"."LOG" (eid, who, what) VALUES (1, get_user_id, pkg_contracts.label(3));
  SELECT eid INTO v FROM "PURCH"."LOG" WHERE who = (select get_user_id from dual);
END;
/
'''


@pytest.fixture
def session():
    set_session_user_resolver(lambda: "SOMEONE_ELSE")
    s = Session()
    s.run(SCHEMA)
    yield s
    s.close()
    set_session_user_resolver(None)


def value(session, expr):
    out = session.run("SELECT %s AS v FROM dual;\n" % expr)
    return [line.strip(" |") for line in out if line.startswith("|")][1]


@pytest.mark.parametrize("expr, expected", [
    ("purch.get_user_id()", "42"),
    ('"PURCH"."GET_USER_ID"()', "42"),
    ("purch.get_user_id", "42"),
    ("purch.twice(21)", "42"),
    ("PURCH.PKG_CONTRACTS.LABEL(7)", "contract 7"),
])
def test_each_spelling_calls_the_function(session, expr, expected):
    assert value(session, expr) == expected


def test_purch_code_uses_bare_and_package_names_in_its_sql(session):
    session.run("BEGIN purch.add_log('x'); END;\n/\n")
    out = session.run('SELECT who, what FROM "PURCH"."LOG";\n')
    assert any("42" in line and "contract 3" in line for line in out), out


def test_a_purch_login_finds_the_package_unqualified():
    set_session_user_resolver(lambda: "PURCH")
    s = Session()
    try:
        s.run(SCHEMA)
        assert value(s, "pkg_contracts.label(7)") == "contract 7"
        assert value(s, "get_user_id") == "42"
    finally:
        s.close()
        set_session_user_resolver(None)


def test_a_column_of_the_same_name_still_wins(session):
    out = session.run('SELECT get_user_id FROM "PURCH"."HAS_COL";\n')
    assert any(line.strip(" |") == "7" for line in out), out
