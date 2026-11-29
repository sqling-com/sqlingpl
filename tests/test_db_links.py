"""Database links: recorded, then ignored where they are referenced.

Scripts that set up an Oracle schema create links to other databases, and there
is nothing on the other end of one here. Failing would stop a script with
hundreds of useful lines after it, so the link is recorded -- name, user,
service -- and a reference through it is read as the local table::

    SELECT ... FROM PURCH.TBLLEASES@PRODLINK    ->    PURCH.TBLLEASES

which is what makes the module runnable against stand-in tables. The
substitution is reported so it is visible rather than silent, and the link
itself stays on record in USER_DB_LINKS for a backend that can follow one.
"""
import pytest

from sqlingpl import PlsqlError


@pytest.fixture
def linked(session):
    session.run(
        "CREATE TABLE emp (id NUMBER, nm VARCHAR2(20));\n"
        "INSERT INTO emp VALUES (1, 'local');\n"
        "CREATE DATABASE LINK prod CONNECT TO scott IDENTIFIED BY tiger"
        " USING 'prd';\n")
    return session


def links(session):
    return session.interp.catalog.links()


# ------------------------------------------------------ declaring one

def test_creating_a_link_does_not_fail(session):
    """The whole point: a script gets past it."""
    session.run("CREATE DATABASE LINK prod USING 'prd';\n")
    assert [row[0] for row in links(session)] == ["PROD"]


def test_the_connection_detail_is_kept(linked):
    assert links(linked) == [("PROD", "scott", "prd")]


def test_the_password_is_not_kept(linked):
    """Nothing here can use it, Oracle's own USER_DB_LINKS does not give it
    back, and a credential on disk for no reader is a liability."""
    assert "tiger" not in str(links(linked))


def test_a_public_link_is_the_same_here(session):
    session.run("CREATE PUBLIC DATABASE LINK pub USING 'p';\n")
    assert [row[0] for row in links(session)] == ["PUB"]


def test_a_link_with_no_clauses_is_still_a_link(session):
    session.run("CREATE DATABASE LINK bare;\n")
    assert links(session) == [("BARE", None, None)]


def test_dropping_a_link_forgets_it(linked):
    """DROP used to be swallowed before it reached the recorder, so a dropped
    link stayed on record for ever."""
    linked.run("DROP DATABASE LINK prod;\n")
    assert links(linked) == []


def test_altering_a_link_changes_only_what_it_names(linked):
    """ALTER names some clauses and leaves the others. Taking the statement at
    face value erased the service of a link altered for its user."""
    linked.run("ALTER DATABASE LINK prod CONNECT TO jones IDENTIFIED BY x;\n")
    assert links(linked) == [("PROD", "jones", "prd")]


# ------------------------------------------------------ the dictionary view

def test_user_db_links_answers(linked):
    assert linked.value(
        "(SELECT username FROM USER_DB_LINKS WHERE db_link = 'PROD')") == "scott"


def test_all_db_links_carries_an_owner(linked):
    """As Oracle's ALL_ views do -- they span schemas, so a row says whose it
    is. Generated master-detail code joins on OWNER."""
    assert linked.value(
        "(SELECT COUNT(*) FROM ALL_DB_LINKS WHERE db_link = 'PROD'"
        " AND owner IS NOT NULL)") == "1"


def test_the_link_table_is_not_itself_listed(linked):
    """It is the interpreter's bookkeeping, not the user's schema."""
    assert linked.value(
        "(SELECT COUNT(*) FROM USER_TABLES"
        " WHERE UPPER(table_name) LIKE 'SQLINGPL%')") == "0"


# --------------------------------------------------- referencing through one

def test_a_query_through_a_link_reads_the_local_table(linked):
    linked.run("SELECT nm FROM emp@prod;\n")        # the note is said once
    assert linked.value("(SELECT nm FROM emp@prod WHERE id = 1)") == "local"


def test_the_object_keeps_its_own_qualification(session):
    """PURCH.TBLLEASES@L is PURCH.TBLLEASES locally, not TBLLEASES -- the schema
    belongs to the object and only the link is dropped."""
    from sqlingpl import db_links
    out, seen = db_links.strip("SELECT * FROM PURCH.TBLLEASES@PRODLINK a")
    assert out == "SELECT * FROM PURCH.TBLLEASES a"
    assert seen == ["PRODLINK"]


def test_dml_through_a_link_writes_the_local_table(linked):
    linked.run("INSERT INTO emp@prod (id, nm) VALUES (2, 'written');\n")
    linked.run("UPDATE emp@prod SET nm = 'changed' WHERE id = 2;\n")
    assert linked.value("(SELECT nm FROM emp WHERE id = 2)") == "changed"


def test_a_local_and_a_linked_table_can_be_joined(linked):
    """Which is the case that matters: a form's query mixes the two."""
    linked.run("SELECT nm FROM emp@prod;\n")
    assert linked.value(
        "(SELECT COUNT(*) FROM emp a, emp@prod b WHERE a.id = b.id)") == "1"


def test_the_substitution_is_reported(linked):
    printed = linked.run("SELECT nm FROM emp@prod WHERE id = 1;\n")
    assert any("@PROD ignored" in line for line in printed)


def test_it_says_so_when_the_link_was_never_declared(linked):
    """A script whose CREATE lives in another file must not be told the link is
    on record when it is not."""
    printed = linked.run("SELECT nm FROM emp@elsewhere WHERE id = 1;\n")
    assert any("No link of that name" in line for line in printed)


def test_it_is_said_once_per_link(linked):
    """A module can name the same link in fifty statements."""
    linked.run("SELECT nm FROM emp@prod WHERE id = 1;\n")
    again = linked.run("SELECT nm FROM emp@prod WHERE id = 1;\n")
    assert not any("ignored" in line for line in again)


# ------------------------------------------------------------- not a link

def test_an_at_sign_in_a_string_is_left_alone(session):
    session.run("CREATE TABLE person (email VARCHAR2(40));\n")
    session.run("INSERT INTO person VALUES ('user@example.com');\n")
    assert session.value("(SELECT email FROM person)") == "user@example.com"


def test_an_at_sign_in_a_comment_is_left_alone(session):
    from sqlingpl import db_links
    sql = "SELECT * FROM emp -- one day this joins emp@prod"
    assert db_links.strip(sql) == (sql, [])


def test_a_default_that_looks_like_an_address_survives(session):
    """The "@" is inside a string, so the column default has to reach the
    table intact and then be applied."""
    session.run("CREATE TABLE d (id NUMBER, e VARCHAR2(40) DEFAULT 'a@b.test');\n")
    session.run("INSERT INTO d (id) VALUES (1);\n")
    assert session.value("(SELECT e FROM d)") == "a@b.test"
