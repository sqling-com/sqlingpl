"""USER per session, and the Oracle text behind a traced statement.

Both exist for hosts like formsrt that run many sessions in one process
and show the operator a log of the SQL a form sent:

* ``set_session_user_resolver`` lets the host say who USER is for the
  session being served, instead of the OS login (which in Pyodide is
  "web_user", whatever name the operator logged on with).
* ``engine.trace_source`` carries the statement as the PL/SQL wrote it
  (``USER``, variables by name) while the hook sees the rewritten text
  (``USER()``, ``?``).
"""
import pytest

from sqlingpl.sql_functions import set_session_user_resolver
from conftest import Session


@pytest.fixture
def session():
    s = Session()
    yield s
    s.close()
    set_session_user_resolver(None)


def _out(session, src):
    return session.run(src)


def test_the_resolver_answers_user_in_sql_and_plsql(session):
    set_session_user_resolver(lambda: "purch")
    out = _out(session,
               "DECLARE a VARCHAR2(30); b VARCHAR2(30);\n"
               "BEGIN\n"
               "  a := USER;\n"
               "  SELECT USER INTO b FROM dual;\n"
               "  DBMS_OUTPUT.PUT_LINE(a || ' ' || b);\n"
               "END;\n/\n")
    assert out[-1] == "PURCH PURCH"


def test_a_falsy_resolver_falls_through(session):
    import getpass
    set_session_user_resolver(lambda: "")
    out = _out(session,
               "BEGIN DBMS_OUTPUT.PUT_LINE(USER); END;\n/\n")
    assert out[-1] == getpass.getuser().upper()


def test_the_hook_can_read_the_oracle_text(session):
    seen = []
    engine = session.interp.engine

    def hook(sql, params, rows, err):
        seen.append((sql, engine.trace_source))
    engine.trace_hook = hook
    try:
        session.run(
            "DECLARE v VARCHAR2(10); n VARCHAR2(30) := 'X';\n"
            "BEGIN\n"
            "  SELECT 'YES' INTO v FROM dual\n"
            "   WHERE n = 'X' AND USER IS NOT NULL;\n"
            "END;\n/\n")
    finally:
        engine.trace_hook = None
    sent, source = next((s, src) for s, src in seen if "'YES'" in s)
    assert "USER()" in sent and "?" in sent
    assert source is not None
    assert "USER()" not in source and "USER" in source
    assert "n = 'X'" in source and "INTO" not in source.upper().split("FROM")[0]
    assert engine.trace_source is None          # only during the call
