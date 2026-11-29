"""Roles and grants -- CREATE / DROP / ALTER ROLE, GRANT / REVOKE.

The apps sqlingpl runs use role-based privilege management: scripts declare
roles, grant privileges to those roles, then grant the roles to users. The
tests here lock in that flow -- both the DDL round-trip and the dictionary
views that a form or a report reads to gate a block.

Runtime enforcement is out of scope: nothing checks a privilege before a
statement runs. The recording is the value -- USER_ROLE_PRIVS answers
truthfully, so a form gated on ``:ROLE IN (SELECT granted_role FROM
user_role_privs)`` opens the branch it should.
"""
from __future__ import annotations

import pytest

from sqlingpl.errors import PlsqlError


def _rows(session, sql):
    """The list of tuples from one query."""
    session.interp.run_source(sql)
    result = session.interp.engine.execute(sql.rstrip(";\n"), fetch=True)
    return [tuple(row) for row in result.rows]


def _column(session, sql):
    """First column from one query, upper-cased."""
    result = session.interp.engine.execute(sql.rstrip(";\n"), fetch=True)
    return [row[0] for row in result.rows]


# ---------------------------------------------------------------------------
# CREATE / DROP / ALTER ROLE
# ---------------------------------------------------------------------------

def test_create_role_records_the_role_and_reports_it(session):
    out = session.run("CREATE ROLE clerk;\n")
    assert any("Role CLERK created." in line for line in out)
    assert "CLERK" in _column(session, "SELECT role FROM dba_roles")


def test_create_role_with_identification_is_recorded(session):
    """IDENTIFIED BY / IDENTIFIED EXTERNALLY / NOT IDENTIFIED all parse; the
    authentication clause has no runtime effect but the role must still land."""
    session.run("CREATE ROLE clerk IDENTIFIED BY secret;\n")
    session.run("CREATE ROLE auditor IDENTIFIED EXTERNALLY;\n")
    session.run("CREATE ROLE reader NOT IDENTIFIED;\n")
    assert set(_column(session, "SELECT role FROM dba_roles")) == {
        "CLERK", "AUDITOR", "READER"}


def test_create_role_twice_raises_ora_01921(session):
    session.run("CREATE ROLE clerk;\n")
    with pytest.raises(PlsqlError) as exc:
        session.interp.run_source("CREATE ROLE clerk;\n")
    assert exc.value.code == -1921


def test_drop_role_removes_the_row_and_reports_it(session):
    session.run("CREATE ROLE clerk;\n")
    out = session.run("DROP ROLE clerk;\n")
    assert any("Role CLERK dropped." in line for line in out)
    assert "CLERK" not in _column(session, "SELECT role FROM dba_roles")


def test_drop_role_that_never_existed_is_a_warning(session):
    # Same swallow policy as every other DROP: any DROP that fails is
    # treated as a warning, not a script-stopping error.  Output
    # carries a WARNING line so the operator can see it happened.
    lines = session.run("DROP ROLE clerk;\n")
    assert any("WARNING" in line for line in lines), lines


def test_alter_role_verifies_the_role_still_exists(session):
    session.run("CREATE ROLE clerk;\n")
    session.run("ALTER ROLE clerk IDENTIFIED BY new_secret;\n")
    with pytest.raises(PlsqlError) as exc:
        session.interp.run_source("ALTER ROLE nope IDENTIFIED BY x;\n")
    assert exc.value.code == -1919


# ---------------------------------------------------------------------------
# Role grants
# ---------------------------------------------------------------------------

def test_granting_a_role_to_a_user_lands_in_dba_role_privs(session):
    session.run("CREATE ROLE clerk;\n"
                "CREATE USER scott IDENTIFIED BY tiger;\n"
                "GRANT clerk TO scott;\n")
    rows = _rows(session, "SELECT grantee, granted_role FROM dba_role_privs")
    assert ("SCOTT", "CLERK") in rows


def test_granting_a_role_to_a_role_lands_in_role_role_privs(session):
    session.run("CREATE ROLE clerk;\n"
                "CREATE ROLE senior_clerk;\n"
                "GRANT clerk TO senior_clerk;\n")
    rows = _rows(session, "SELECT role, granted_role FROM role_role_privs")
    assert ("SENIOR_CLERK", "CLERK") in rows


def test_an_unknown_privilege_falls_through_to_a_system_grant(session):
    """sqlingpl does not carry Oracle's full whitelist of system privileges;
    an identifier the role registry doesn't know becomes a SYSTEM grant.
    Better to record what the script said and let the caller inspect than
    to guess at what Oracle would have refused."""
    session.run("CREATE USER scott IDENTIFIED BY tiger;\n"
                "GRANT NOSUCHPRIV TO scott;\n")
    rows = _rows(session,
                  "SELECT privilege FROM dba_sys_privs WHERE grantee = 'SCOTT'")
    assert ("NOSUCHPRIV",) in rows


def test_a_role_cannot_be_granted_to_itself(session):
    session.run("CREATE ROLE clerk;\n")
    with pytest.raises(PlsqlError) as exc:
        session.interp.run_source("GRANT clerk TO clerk;\n")
    assert exc.value.code == -1934


# ---------------------------------------------------------------------------
# System privilege grants
# ---------------------------------------------------------------------------

def test_granting_a_multi_word_sys_priv_to_a_role(session):
    """CREATE TABLE and SELECT ANY TABLE parse as one privilege each; the
    parser reads consecutive identifiers up to a delimiter."""
    session.run("CREATE ROLE app_role;\n"
                "GRANT CREATE TABLE, SELECT ANY TABLE TO app_role;\n")
    rows = _rows(session, "SELECT role, privilege FROM role_sys_privs")
    assert ("APP_ROLE", "CREATE TABLE") in rows
    assert ("APP_ROLE", "SELECT ANY TABLE") in rows


def test_granting_a_sys_priv_to_a_user_is_recorded_in_dba_sys_privs(session):
    session.run("CREATE USER scott IDENTIFIED BY tiger;\n"
                "GRANT CREATE SESSION TO scott;\n")
    rows = _rows(session, "SELECT grantee, privilege FROM dba_sys_privs")
    assert ("SCOTT", "CREATE SESSION") in rows


def test_admin_option_is_stored_and_visible(session):
    session.run("CREATE ROLE app_role;\n"
                "GRANT CREATE SESSION TO app_role WITH ADMIN OPTION;\n")
    rows = _rows(session,
                  "SELECT admin_option FROM role_sys_privs"
                  " WHERE role = 'APP_ROLE'")
    assert rows == [("YES",)]


# ---------------------------------------------------------------------------
# Object privilege grants
# ---------------------------------------------------------------------------

def test_granting_an_object_priv_to_a_role_shows_in_role_tab_privs(session):
    session.run("CREATE ROLE app_role;\n"
                "CREATE TABLE emp (empno NUMBER, ename VARCHAR2(30));\n"
                "GRANT SELECT, INSERT ON emp TO app_role;\n")
    rows = _rows(session,
                  "SELECT role, table_name, privilege FROM role_tab_privs"
                  " ORDER BY privilege")
    assert ("APP_ROLE", "EMP", "INSERT") in rows
    assert ("APP_ROLE", "EMP", "SELECT") in rows


def test_object_grant_owner_defaults_to_current_user(session):
    """A bare table name in GRANT ... ON tbl means the object in the running
    user's schema. DBA_TAB_PRIVS.owner records that so joins on OWNER work."""
    session.run("CREATE TABLE emp (empno NUMBER);\n"
                "CREATE ROLE app_role;\n"
                "GRANT SELECT ON emp TO app_role;\n")
    rows = _rows(session,
                  "SELECT owner FROM dba_tab_privs"
                  " WHERE table_name = 'EMP'")
    assert rows and rows[0][0] is not None


def test_grant_with_grant_option_is_stored(session):
    session.run("CREATE TABLE emp (empno NUMBER);\n"
                "CREATE ROLE app_role;\n"
                "GRANT SELECT ON emp TO app_role WITH GRANT OPTION;\n")
    rows = _rows(session,
                  "SELECT grantable FROM role_tab_privs"
                  " WHERE role = 'APP_ROLE' AND table_name = 'EMP'")
    assert rows == [("YES",)]


def test_dropping_a_table_revokes_its_object_grants(session):
    """Grants against a dropped table are unreachable; Oracle cascades and
    sqlingpl matches it so the dictionary does not carry orphan rows."""
    session.run("CREATE TABLE emp (empno NUMBER);\n"
                "CREATE ROLE app_role;\n"
                "GRANT SELECT ON emp TO app_role;\n")
    assert _rows(session,
                  "SELECT 1 FROM dba_tab_privs WHERE table_name = 'EMP'") \
        == [(1,)]
    session.run("DROP TABLE emp;\n")
    assert _rows(session,
                  "SELECT 1 FROM dba_tab_privs WHERE table_name = 'EMP'") \
        == []


# ---------------------------------------------------------------------------
# REVOKE
# ---------------------------------------------------------------------------

def test_revoke_a_role_removes_the_membership(session):
    session.run("CREATE ROLE clerk;\n"
                "CREATE USER scott IDENTIFIED BY tiger;\n"
                "GRANT clerk TO scott;\n"
                "REVOKE clerk FROM scott;\n")
    assert _rows(session,
                  "SELECT 1 FROM dba_role_privs"
                  " WHERE grantee = 'SCOTT' AND granted_role = 'CLERK'") \
        == []


def test_revoke_a_sys_priv(session):
    session.run("CREATE ROLE app_role;\n"
                "GRANT CREATE SESSION TO app_role;\n"
                "REVOKE CREATE SESSION FROM app_role;\n")
    assert _rows(session,
                  "SELECT 1 FROM dba_sys_privs"
                  " WHERE grantee = 'APP_ROLE'") == []


def test_revoke_an_object_priv(session):
    session.run("CREATE TABLE emp (empno NUMBER);\n"
                "CREATE ROLE app_role;\n"
                "GRANT SELECT, INSERT ON emp TO app_role;\n"
                "REVOKE INSERT ON emp FROM app_role;\n")
    rows = _rows(session,
                  "SELECT privilege FROM role_tab_privs"
                  " WHERE role = 'APP_ROLE' AND table_name = 'EMP'"
                  " ORDER BY privilege")
    assert rows == [("SELECT",)]


def test_revoke_of_a_missing_grant_is_not_an_error(session):
    """Oracle is inconsistent on this; sqlingpl's tracked-but-not-enforced
    model can't be strict about it either. The command completes and the
    ``no matching grants`` line is emitted so a script log shows what
    happened."""
    session.run("CREATE ROLE app_role;\n"
                "SET FEEDBACK ON\n")
    out = session.run("REVOKE CREATE SESSION FROM app_role;\n")
    assert any("no matching grants" in line for line in out)


# ---------------------------------------------------------------------------
# Drop-role cascade
# ---------------------------------------------------------------------------

def test_dropping_a_role_removes_grants_on_both_sides(session):
    session.run(
        "CREATE ROLE clerk;\n"
        "CREATE ROLE senior_clerk;\n"
        "CREATE USER scott IDENTIFIED BY tiger;\n"
        "CREATE TABLE emp (empno NUMBER);\n"
        "GRANT clerk TO scott;\n"
        "GRANT clerk TO senior_clerk;\n"
        "GRANT SELECT ON emp TO clerk;\n"
        "GRANT CREATE SESSION TO clerk;\n"
        "DROP ROLE clerk;\n")
    # Grants OF clerk to anyone: gone.
    assert _rows(session,
                  "SELECT 1 FROM dba_role_privs WHERE granted_role = 'CLERK'") \
        == []
    # Grants TO clerk of anything: gone.
    assert _rows(session,
                  "SELECT 1 FROM dba_sys_privs WHERE grantee = 'CLERK'") == []
    assert _rows(session,
                  "SELECT 1 FROM dba_tab_privs WHERE grantee = 'CLERK'") == []


# ---------------------------------------------------------------------------
# PUBLIC pseudo-role
# ---------------------------------------------------------------------------

def test_public_shows_up_as_a_role_grantee(session):
    """Oracle stores grants to PUBLIC as role-typed grantees. A form that
    reads USER_TAB_PRIVS for the current user should also see PUBLIC's
    grants -- both this test and the view SQL enforce that."""
    session.run("CREATE TABLE emp (empno NUMBER);\n"
                "GRANT SELECT ON emp TO PUBLIC;\n")
    assert ("PUBLIC", "EMP", "SELECT") in _rows(
        session,
        "SELECT grantee, table_name, privilege FROM dba_tab_privs"
        " WHERE table_name = 'EMP'")
