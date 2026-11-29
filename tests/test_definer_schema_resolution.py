"""Unqualified names in stored code resolve in the code's own schema.

PURCH's BEFORE INSERT triggers say ``:new.cre_user_eid := get_user_id;``
and the function is PURCH.GET_USER_ID.  Oracle runs a trigger, a stored
function and a package as their owner, so the bare name finds the PURCH
one whoever is inserting.  sqlingpl looked only for a unit literally
named GET_USER_ID: "identifier 'GET_USER_ID' must be declared".
"""
import pytest

from conftest import Session
from sqlingpl.sql_functions import set_session_user_resolver

SCHEMA = '''
CREATE TABLE "PURCH"."T" (eid NUMBER, cre_user_eid NUMBER, note VARCHAR2(20));
CREATE OR REPLACE FUNCTION "PURCH"."GET_USER_ID" RETURN NUMBER IS
BEGIN
  RETURN 42;
END;
/
CREATE OR REPLACE FUNCTION "PURCH"."TWICE" RETURN NUMBER IS
BEGIN
  RETURN get_user_id * 2;
END;
/
CREATE OR REPLACE PACKAGE "PURCH"."NOTES" IS
  FUNCTION stamp RETURN VARCHAR2;
END;
/
CREATE OR REPLACE PACKAGE BODY "PURCH"."NOTES" IS
  FUNCTION stamp RETURN VARCHAR2 IS
  BEGIN
    RETURN 'by ' || twice;
  END;
END;
/
CREATE OR REPLACE TRIGGER "PURCH"."T_BI" BEFORE INSERT ON "PURCH"."T" FOR EACH ROW
BEGIN
  :new.cre_user_eid := get_user_id;
  :new.note := purch.notes.stamp;
END;
/
'''


@pytest.fixture
def session():
    s = Session()
    s.run(SCHEMA)
    yield s
    s.close()
    set_session_user_resolver(None)


def test_a_trigger_finds_its_owners_function_whoever_inserts(session):
    set_session_user_resolver(lambda: "SOMEONE_ELSE")
    session.run('INSERT INTO "PURCH"."T" (eid) VALUES (1);\n')
    out = session.run('SELECT cre_user_eid, note FROM "PURCH"."T";\n')
    assert any("42" in line and "by 84" in line for line in out), out


def test_a_stored_function_and_a_package_resolve_in_their_schema(session):
    set_session_user_resolver(lambda: "SOMEONE_ELSE")
    out = session.run("BEGIN DBMS_OUTPUT.PUT_LINE(purch.twice || ' ' || purch.notes.stamp); END;\n/\n")
    assert out[-1] == "84 by 84"


def test_the_session_users_own_schema_is_searched_too(session):
    set_session_user_resolver(lambda: "PURCH")
    out = session.run("BEGIN DBMS_OUTPUT.PUT_LINE(get_user_id); END;\n/\n")
    assert out[-1] == "42"


def test_someone_elses_unqualified_call_still_fails(session):
    """Outside PURCH's code and not logged on as PURCH, a bare name is not PURCH's."""
    set_session_user_resolver(lambda: "SOMEONE_ELSE")
    with pytest.raises(Exception, match="GET_USER_ID"):
        session.run("BEGIN DBMS_OUTPUT.PUT_LINE(get_user_id); END;\n/\n")
