"""Grants made to a role before the role exists belong to it once it does.

PURCH's export grants 1,540 object privileges to roles it never creates.
They were filed against a "user" of that name, so a later CREATE ROLE left
the role empty: ROLE_TAB_PRIVS had nothing, and a user granted the role
could read nothing through it.
"""
from conftest import Session


def test_create_role_takes_up_earlier_grants():
    s = Session()
    try:
        out = "\n".join(s.run('''CREATE TABLE "PURCH"."T1" (a NUMBER);
GRANT SELECT ON "PURCH"."T1" TO "LEDGER_SELECT";
CREATE ROLE "LEDGER_SELECT";
GRANT "LEDGER_SELECT" TO "PURCH";
SELECT role, owner, table_name, privilege FROM role_tab_privs WHERE role = 'LEDGER_SELECT';
'''))
        assert "| LEDGER_SELECT | PURCH  | T1         | SELECT    |" in out or (
            "LEDGER_SELECT" in out and "T1" in out and "no rows selected" not in out), out
    finally:
        s.close()


def test_a_user_of_that_name_keeps_its_grants():
    s = Session()
    try:
        s.run('''CREATE TABLE "PURCH"."T1" (a NUMBER);
CREATE USER bob IDENTIFIED BY x;
GRANT SELECT ON "PURCH"."T1" TO bob;
''')
        conn = s.interp.engine.connection
        s.run("CREATE ROLE other_role;\n")
        kind = conn.execute(
            "SELECT grantee_type FROM %s WHERE grantee = 'BOB'"
            % s.interp.engine.system_table("sqlingpl_grant")).fetchone()[0]
        assert kind == "USER"
    finally:
        s.close()
