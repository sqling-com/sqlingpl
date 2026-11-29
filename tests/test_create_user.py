"""``CREATE USER`` and its dictionary views.

A sqlingpl user is a schema label -- there is no password to validate and no
grant to enforce. The statement is honoured because scripts and reports need
it: an Oracle export opens with ``CREATE USER ...`` before its ``CREATE
TABLE``s, and every non-trivial dictionary report joins on the users view.
Recording the name is what those need.
"""
import pytest

from sqlingpl import Interpreter, PlsqlError


@pytest.fixture
def db():
    interp = Interpreter(database=":memory:", capture_output=True)
    yield interp
    interp.close()


def _users(db):
    r = db.engine.execute("SELECT username FROM all_users ORDER BY username",
                          fetch=True)
    return [row[0] for row in r.rows]


def _user_ids(db):
    r = db.engine.execute("SELECT username, user_id FROM all_users"
                          " ORDER BY username", fetch=True)
    return {row[0]: int(row[1]) for row in r.rows}


# ------------------------------------------------------------ opening state

def test_the_running_user_is_present_at_open(db):
    """USER_USERS has to answer without anyone declaring a user first: a report
    that reads its own username has to see one."""
    r = db.engine.execute("SELECT username FROM user_users", fetch=True)
    assert len(r.rows) == 1
    assert r.rows[0][0]


def test_all_users_has_at_least_the_running_user_at_open(db):
    assert len(_users(db)) >= 1


# ---------------------------------------------------------- CREATE USER

def test_creating_a_user_adds_it_to_all_users(db):
    db.run_source("CREATE USER SCOTT;\n")
    assert "SCOTT" in _users(db)


def test_the_password_is_parsed_and_discarded(db):
    """IDENTIFIED BY is Oracle syntax we accept; the value is never stored,
    because nothing here can validate a credential and Oracle's own views
    hide it too. The statement has to *succeed*, not fail on the clause."""
    db.run_source("CREATE USER SCOTT IDENTIFIED BY tiger;\n")
    assert "SCOTT" in _users(db)


def test_user_ids_are_assigned_and_stable(db):
    db.run_source("CREATE USER SCOTT;\nCREATE USER APPS;\n")
    ids = _user_ids(db)
    assert ids["SCOTT"] > 100
    assert ids["APPS"] > ids["SCOTT"]


def test_re_creating_a_user_keeps_its_user_id(db):
    """The id survives a DROP + re-CREATE so a report that joined on it stays
    consistent."""
    db.run_source("CREATE USER SCOTT;\n")
    original = _user_ids(db)["SCOTT"]
    db.run_source("DROP USER SCOTT;\nCREATE USER SCOTT;\n")
    assert _user_ids(db)["SCOTT"] == original


def test_the_owner_of_a_table_created_by_a_user_is_the_user(db):
    """The schema attaches too, so ``SCOTT.EMP`` is a table in schema SCOTT,
    and ALL_TABLES.owner reports it as such. This is the whole reason CREATE
    USER matters -- an Oracle export lives on this."""
    db.run_source("CREATE USER SCOTT;\nCREATE TABLE scott.emp (id NUMBER);\n")
    r = db.engine.execute("SELECT owner, table_name FROM all_tables"
                          " WHERE table_name = 'EMP'", fetch=True)
    assert ('SCOTT', 'EMP') in [tuple(row) for row in r.rows]


# ---------------------------------------------------------- DROP USER

def test_dropping_a_user_removes_it(db):
    db.run_source("CREATE USER SCOTT;\nDROP USER SCOTT;\n")
    assert "SCOTT" not in _users(db)


def test_dropping_a_user_that_does_not_exist_is_a_warning(db):
    """Any DROP that fails is treated as a warning, not a script-stopping
    error, so installer scripts do not have to open with WHENEVER SQLERROR
    CONTINUE just to survive first-time-vs-reinstall.  A misnamed user in a
    real DROP list will still surface elsewhere -- the CREATE that follows
    would collide, or the schema the user was meant to own would be
    visibly missing."""
    db.run_source("DROP USER NOSUCH;\n")
    # And catalog is unchanged.
    assert not db.catalog.user_exists("NOSUCH")


def test_drop_user_cascade_is_accepted(db):
    """Every Oracle export writes DROP USER foo CASCADE. sqlingpl does not
    detach the schema (SQLite ATTACH has no matching DETACH story here), so
    the CASCADE is parsed and honoured as a user removal -- objects in the
    schema stay reachable by qualified name. The statement must at least
    succeed."""
    db.run_source("CREATE USER SCOTT;\nDROP USER SCOTT CASCADE;\n")
    assert "SCOTT" not in _users(db)


# ----------------------------------------------------------- DBA_USERS

def test_dba_users_carries_account_status_and_tablespaces(db):
    """Report code selects account_status and default_tablespace. Both have
    to exist as columns whether or not sqlingpl can supply a value."""
    db.run_source("CREATE USER SCOTT;\n")
    r = db.engine.execute(
        "SELECT username, account_status, default_tablespace,"
        " temporary_tablespace FROM dba_users WHERE username = 'SCOTT'",
        fetch=True)
    rows = list(r.rows)
    assert rows
    _, status, _default_ts, _temp_ts = rows[0]
    assert status == 'OPEN'
