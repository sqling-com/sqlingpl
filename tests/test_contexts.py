"""Application contexts -- CREATE / DROP CONTEXT, and what reads them back.

An Oracle application declares a namespace, binds it to the one package
allowed to set it, and then reads values out of it with SYS_CONTEXT:

    CREATE OR REPLACE CONTEXT app_ctx USING app_session_pkg;

A customer's schema script carries that line near the top, and before this
existed the script stopped on it.  SET_CONTEXT and SYS_CONTEXT already
worked; what was missing was the declaration -- so these tests are mostly
about the statement and the dictionary rows behind it, with one test for the
whole round trip a VPD-style package actually makes.

The binding is recorded and not enforced: Oracle lets only the named package
call DBMS_SESSION.SET_CONTEXT on the namespace, and SET_CONTEXT here is
deliberately open so a form can exercise its security predicate without the
package ceremony.  That decision predates this statement, and
test_any_caller_can_set_a_bound_namespace pins it so it is a choice rather
than a surprise.
"""
from __future__ import annotations

import pytest

from sqlingpl.errors import PlsqlError


def _rows(session, sql):
    result = session.interp.engine.execute(sql, fetch=True)
    return [tuple(row) for row in result.rows]


# ------------------------------------------------------------ the statement

def test_create_context_records_the_namespace_and_reports_it(session):
    out = session.run("CREATE CONTEXT app_ctx USING app_session_pkg;\n")
    assert any("Context APP_CTX created." in line for line in out)
    assert _rows(session, "SELECT namespace, package FROM dba_context") == \
        [("APP_CTX", "APP_SESSION_PKG")]


def test_the_package_may_be_schema_qualified(session):
    session.run("CREATE CONTEXT app_ctx USING app.session_pkg;\n")
    assert _rows(session, "SELECT namespace, schema, package FROM dba_context") == \
        [("APP_CTX", "APP", "SESSION_PKG")]


@pytest.mark.parametrize("clause, recorded", [
    ("", "ACCESSED LOCALLY"),
    ("ACCESSED GLOBALLY", "ACCESSED GLOBALLY"),
    ("INITIALIZED EXTERNALLY", "INITIALIZED EXTERNALLY"),
    ("INITIALIZED GLOBALLY", "INITIALIZED GLOBALLY"),
])
def test_the_sharing_clause_is_kept(session, clause, recorded):
    """DBA_CONTEXT.TYPE is what the clause is for; nothing here acts on it,
    but a script that carries one must still load."""
    session.run("CREATE CONTEXT app_ctx USING pkg %s;\n" % clause)
    assert _rows(session, "SELECT type FROM dba_context") == [(recorded,)]


def test_creating_the_same_namespace_twice_raises_ora_00955(session):
    session.run("CREATE CONTEXT app_ctx USING pkg;\n")
    with pytest.raises(PlsqlError) as caught:
        session.interp.run_source("CREATE CONTEXT app_ctx USING pkg;\n")
    assert caught.value.code == -955


def test_or_replace_rebinds_the_namespace(session):
    session.run("CREATE CONTEXT app_ctx USING first_pkg;\n")
    session.run("CREATE OR REPLACE CONTEXT app_ctx USING second_pkg;\n")
    assert _rows(session, "SELECT namespace, package FROM dba_context") == \
        [("APP_CTX", "SECOND_PKG")]


def test_drop_context_forgets_the_namespace(session):
    session.run("CREATE CONTEXT app_ctx USING pkg;\n")
    out = session.run("DROP CONTEXT app_ctx;\n")
    assert any("Context APP_CTX dropped." in line for line in out)
    assert _rows(session, "SELECT namespace FROM dba_context") == []


def test_dropping_one_that_was_never_declared_says_so(session):
    out = session.run("DROP CONTEXT nope;\n")
    assert any("NOPE" in line for line in out)


def test_all_context_lists_the_namespace_without_the_sharing_clause(session):
    """ALL_CONTEXT is the view an application reads; the TYPE column is
    DBA_CONTEXT's alone, as it is in Oracle."""
    session.run("CREATE CONTEXT app_ctx USING pkg;\n")
    assert _rows(session, "SELECT namespace, schema, package FROM all_context") == \
        [("APP_CTX", None, "PKG")]


# -------------------------------------------------------- the whole round trip

def test_a_package_sets_the_context_and_a_view_reads_it(session):
    """What the statement is for: the session-state package an application
    calls at logon, and a predicate that reads the namespace back.

    This is the shape of row-level security in an Oracle Forms application --
    one table, one view over it, and which rows the view shows decided by a
    value the logon package put in the context.
    """
    session.run("""
CREATE CONTEXT app_ctx USING app_session_pkg;
CREATE TABLE orders (id NUMBER, region VARCHAR2(10), total NUMBER);
INSERT INTO orders VALUES (1, 'NORTH', 100);
INSERT INTO orders VALUES (2, 'SOUTH', 200);
INSERT INTO orders VALUES (3, 'NORTH', 300);
CREATE OR REPLACE PACKAGE app_session_pkg AS
  PROCEDURE set_region(p_region VARCHAR2);
END;
/
CREATE OR REPLACE PACKAGE BODY app_session_pkg AS
  PROCEDURE set_region(p_region VARCHAR2) IS
  BEGIN
    DBMS_SESSION.SET_CONTEXT('APP_CTX', 'REGION', p_region);
  END;
END;
/
CREATE VIEW my_orders AS
  SELECT id, region, total FROM orders
   WHERE region = SYS_CONTEXT('APP_CTX', 'REGION');
""")
    session.run("BEGIN app_session_pkg.set_region('NORTH'); END;\n/\n")
    assert _rows(session, "SELECT id FROM my_orders ORDER BY id") == [(1,), (3,)]
    assert session.value("SYS_CONTEXT('APP_CTX', 'REGION')") == "NORTH"
    session.run("BEGIN app_session_pkg.set_region('SOUTH'); END;\n/\n")
    assert _rows(session, "SELECT id FROM my_orders") == [(2,)]


def test_any_caller_can_set_a_bound_namespace(session):
    """Oracle would raise ORA-01031 here -- only APP_SESSION_PKG may set
    APP_CTX.  sqlingpl does not enforce the binding: a form being tested
    without its logon package still needs to put a value in the namespace
    its predicates read, and refusing would make the predicate untestable.
    The binding is recorded for DBA_CONTEXT, not policed.
    """
    session.run("CREATE CONTEXT app_ctx USING app_session_pkg;\n")
    session.run("BEGIN DBMS_SESSION.SET_CONTEXT('APP_CTX', 'REGION', 'WEST'); END;\n/\n")
    assert session.value("SYS_CONTEXT('APP_CTX', 'REGION')") == "WEST"


def test_a_namespace_never_declared_still_holds_values(session):
    """SET_CONTEXT is open the same way: an undeclared namespace is not an
    error here.  Oracle would raise ORA-44723."""
    session.run("BEGIN DBMS_SESSION.SET_CONTEXT('LOOSE', 'K', 'V'); END;\n/\n")
    assert session.value("SYS_CONTEXT('LOOSE', 'K')") == "V"
    assert _rows(session, "SELECT namespace FROM dba_context") == []
