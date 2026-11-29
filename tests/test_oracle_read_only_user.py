"""A form's database user need not be allowed to create tables.

An Oracle application user with SELECT, INSERT, UPDATE and DELETE on the
application's tables and no DDL right is the ordinary case, not a broken one.
The catalog -- sqlingpl's own bookkeeping, not anything the application asked
for -- was created on demand, so every name lookup went through a CREATE
TABLE: NORTHWIND could not open a single form, and what came back was
ORA-01031 "insufficient privileges", which says nothing about what was
attempted.

The database holds its own PL/SQL and resolves it natively, so a catalog that
cannot be created is an empty one. Only a write that actually needed it
complains, and it says what to grant.

Gated on the local Oracle, like the rest of tests/test_oracle*.py.
"""
import os

import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError

DSN = os.environ.get("SQLINGPL_ORACLE_DSN",
                     "sqling/sqling@127.0.0.1:1521/FREEPDB1")


def oracle(user=None):
    try:
        return Interpreter(database=user or DSN, db_engine="oracle",
                           capture_output=True)
    except Exception as exc:                      # pragma: no cover
        pytest.skip("no Oracle at %s (%s)" % (DSN, exc))


@pytest.fixture(scope="module")
def privileged():
    i = oracle()
    yield i
    i.close()


@pytest.fixture(scope="module")
def least_privileged():
    """A user with CREATE SESSION and nothing else.

    Made through the driver rather than through sqlingpl: this is about what
    a session without DDL rights can do, and the making of the user is not
    part of it.
    """
    oracledb = pytest.importorskip("oracledb")
    user, _, rest = DSN.partition("/")
    password, _, host = rest.partition("@")
    name, secret = "SQLINGPL_RO", "ro_password"
    try:
        admin = oracledb.connect(user=user, password=password, dsn=host)
    except Exception as exc:                      # pragma: no cover
        pytest.skip("no Oracle at %s (%s)" % (DSN, exc))
    cursor = admin.cursor()
    for statement in ("DROP USER %s CASCADE" % name,):
        try:
            cursor.execute(statement)
        except Exception:
            pass
    try:
        cursor.execute("CREATE USER %s IDENTIFIED BY %s" % (name, secret))
        cursor.execute("GRANT CREATE SESSION TO %s" % name)
    except Exception as exc:
        pytest.skip("cannot make a least-privileged user here (%s)" % exc)
    session = oracle("%s/%s@%s" % (name, secret, host))
    yield session
    session.close()
    try:
        cursor.execute("DROP USER %s CASCADE" % name)
    except Exception:
        pass
    admin.close()


def test_a_session_opens_without_the_right_to_create_a_table(least_privileged):
    least_privileged.take_output()
    least_privileged.run_source("SELECT 1 AS n FROM dual;")
    assert "1" in "".join(least_privileged.take_output())


def test_the_catalog_says_why_it_is_not_there(least_privileged):
    least_privileged.catalog.ensure()
    reason = least_privileged.catalog.unavailable_reason()
    assert reason and "ORA-" in reason


def test_a_name_lookup_answers_nothing_rather_than_raising(least_privileged):
    assert least_privileged.catalog.load("NO_SUCH_PKG", "PACKAGE") is None
    assert least_privileged.catalog.load_any("NO_SUCH_PKG") == (None, None)
    assert least_privileged.catalog.owners() == {}
    assert least_privileged.catalog.list_objects() == []


def test_a_write_says_what_to_grant(least_privileged):
    with pytest.raises(PlsqlError) as raised:
        least_privileged.catalog.save("P", "PROCEDURE", "PROCEDURE p IS BEGIN NULL; END;")
    message = str(raised.value)
    assert "catalog" in message and "CREATE TABLE" in message


def test_the_dictionary_is_oracle_s_own(privileged):
    """Not ours: definitions() has no Oracle shapes, and a view named
    USER_TABLES in a customer's schema would shadow the real one."""
    privileged.take_office = None
    privileged.take_output()
    privileged.run_source(
        "SELECT COUNT(*) AS n FROM user_views WHERE view_name = 'USER_TABLES';")
    assert "0" in "".join(privileged.take_output())
