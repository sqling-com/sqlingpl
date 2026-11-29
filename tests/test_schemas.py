"""Schema-qualified stored code.

A stored unit is a row in a catalog table rather than a database object, so
its schema can simply be part of its name: HR.GREET and PAYROLL.GREET are two
different names, and both are callable.  This is what lets an application that
reads out of several schemas keep writing them as it always has.
"""

import pytest

from conftest import Session
from sqlingpl.errors import PlsqlError

TWO_SCHEMAS = (
    "SET FEEDBACK OFF\n"
    "CREATE OR REPLACE PROCEDURE hr.greet IS"
    " BEGIN DBMS_OUTPUT.PUT_LINE('hr'); END;\n/\n"
    "CREATE OR REPLACE PROCEDURE payroll.greet IS"
    " BEGIN DBMS_OUTPUT.PUT_LINE('payroll'); END;\n/\n")


@pytest.fixture
def schemas(session):
    session.run(TWO_SCHEMAS)
    return session


def cells(rows):
    return "\n".join(line for line in rows if line.startswith("|"))


# ---------------------------------------------------------------------------
# The name keeps its schema
# ---------------------------------------------------------------------------

def test_a_qualified_unit_compiles_under_the_name_it_was_given(session):
    """It used to compile as GREET and report success, then not be callable."""
    out = session.run("CREATE OR REPLACE PROCEDURE hr.greet IS"
                      " BEGIN NULL; END;\n/\n")
    assert out == ["PROCEDURE HR.GREET compiled."]


def test_the_same_name_in_two_schemas_is_two_procedures(schemas):
    assert schemas.run("BEGIN hr.greet; END;\n/\n") == ["hr"]
    assert schemas.run("BEGIN payroll.greet; END;\n/\n") == ["payroll"]


def test_a_qualified_function_returns_its_value(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE OR REPLACE FUNCTION hr.double(n NUMBER)"
                " RETURN NUMBER IS BEGIN RETURN n * 2; END;\n/\n")
    out = session.run("BEGIN DBMS_OUTPUT.PUT_LINE(hr.double(21)); END;\n/\n")
    assert out == ["42"]


def test_an_unqualified_call_does_not_find_a_qualified_unit(schemas):
    """HR.GREET is not called GREET, so nothing should answer to that."""
    with pytest.raises(PlsqlError) as caught:
        schemas.run("BEGIN greet; END;\n/\n")
    assert caught.value.code == -6550


def test_a_qualified_package_is_called_with_three_parts(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE OR REPLACE PACKAGE hr.util IS"
                " FUNCTION tag RETURN VARCHAR2; END;\n/\n"
                "CREATE OR REPLACE PACKAGE BODY hr.util IS"
                " FUNCTION tag RETURN VARCHAR2 IS"
                " BEGIN RETURN 'from hr'; END; END;\n/\n")
    out = session.run("BEGIN DBMS_OUTPUT.PUT_LINE(hr.util.tag); END;\n/\n")
    assert out == ["from hr"]


def test_an_unqualified_package_still_works(session):
    """Two-part calls must keep meaning package.member, not schema.unit."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE OR REPLACE PACKAGE util IS"
                " FUNCTION tag RETURN VARCHAR2; END;\n/\n"
                "CREATE OR REPLACE PACKAGE BODY util IS"
                " FUNCTION tag RETURN VARCHAR2 IS"
                " BEGIN RETURN 'plain'; END; END;\n/\n")
    assert session.run("BEGIN DBMS_OUTPUT.PUT_LINE(util.tag); END;\n/\n") \
        == ["plain"]


# ---------------------------------------------------------------------------
# Lifetime
# ---------------------------------------------------------------------------

def test_qualified_units_survive_into_the_next_session(tmp_path):
    path = str(tmp_path / "s.db")
    first = Session(path)
    first.run(TWO_SCHEMAS)
    first.close()
    second = Session(path)
    try:
        assert second.run("BEGIN hr.greet; END;\n/\n") == ["hr"]
        assert second.run("BEGIN payroll.greet; END;\n/\n") == ["payroll"]
    finally:
        second.close()


def test_dropping_one_schema_s_copy_leaves_the_other(schemas):
    schemas.run("DROP PROCEDURE payroll.greet;\n")
    assert schemas.run("BEGIN hr.greet; END;\n/\n") == ["hr"]
    with pytest.raises(PlsqlError):
        schemas.run("BEGIN payroll.greet; END;\n/\n")


def test_describe_accepts_a_qualified_name(session):
    """The name arrives as three tokens; only the first used to be read."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE OR REPLACE FUNCTION hr.double(n NUMBER)"
                " RETURN NUMBER IS BEGIN RETURN n * 2; END;\n/\n")
    described = "\n".join(session.run("DESCRIBE hr.double"))
    assert "HR.DOUBLE" in described and "NUMBER" in described


# ---------------------------------------------------------------------------
# What the dictionary reports
# ---------------------------------------------------------------------------

def test_all_objects_reports_the_schema_as_owner(schemas):
    out = cells(schemas.run("SELECT owner, object_name FROM all_objects"
                            " WHERE object_name = 'GREET' ORDER BY owner;\n"))
    assert "HR" in out and "PAYROLL" in out
    assert "GREET" in out


def test_owner_can_be_queried_the_way_an_application_would(schemas):
    out = cells(schemas.run("SELECT object_name FROM all_objects"
                            " WHERE owner = 'HR';\n"))
    assert "GREET" in out


def test_user_source_reports_the_bare_name(schemas):
    """NAME is the object's name; the schema is OWNER's job, as in Oracle."""
    out = cells(schemas.run("SELECT name FROM user_source WHERE line = 1;\n"))
    assert "GREET" in out and "HR.GREET" not in out


def test_all_source_carries_the_owner(schemas):
    out = cells(schemas.run("SELECT owner, name FROM all_source"
                            " WHERE line = 1 ORDER BY owner;\n"))
    assert "HR" in out and "PAYROLL" in out


def test_an_unqualified_unit_is_owned_by_the_session_user(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE OR REPLACE PROCEDURE plain IS BEGIN NULL; END;\n/\n")
    out = cells(session.run("SELECT object_name FROM all_objects"
                            " WHERE owner = USER AND object_name = 'PLAIN';\n"))
    assert "PLAIN" in out


# ---------------------------------------------------------------------------
# Attaching other schemas at startup
# ---------------------------------------------------------------------------

@pytest.fixture
def other_schema(tmp_path):
    """A second database holding one table, ready to be attached."""
    path = str(tmp_path / "hr.db")
    builder = Session(path)
    builder.run("SET FEEDBACK OFF\n"
                "CREATE TABLE emp (id INTEGER, name VARCHAR2(20));\n"
                "INSERT INTO emp VALUES (1,'Alice');\nCOMMIT;\n")
    builder.close()
    return path


def attached(tmp_path, other, **kwargs):
    from conftest import ENGINE
    from sqlingpl import Interpreter
    return Interpreter(database=str(tmp_path / "main.db"), db_engine=ENGINE,
                       capture_output=True, attach={"hr": other}, **kwargs)


def printed(interpreter):
    out = interpreter.take_output()
    return "\n".join(out if isinstance(out, list) else out.splitlines())


def test_an_attached_schema_is_available_immediately(tmp_path, other_schema):
    """An ATTACH lasts only as long as its connection, so a pooled caller
    would otherwise replay one on every checkout."""
    interpreter = attached(tmp_path, other_schema)
    try:
        interpreter.run_source("SET FEEDBACK OFF\n"
                               "SELECT name FROM hr.emp;\n")
        assert "Alice" in printed(interpreter)
    finally:
        interpreter.close()


def test_a_schema_can_be_joined_to_the_main_database(tmp_path, other_schema):
    interpreter = attached(tmp_path, other_schema)
    try:
        interpreter.run_source(
            "SET FEEDBACK OFF\n"
            "CREATE TABLE local_pay (id INTEGER, amount NUMBER);\n"
            "INSERT INTO local_pay VALUES (1, 5000);\n"
            "SELECT e.name, p.amount FROM hr.emp e"
            " JOIN local_pay p ON p.id = e.id;\n")
        shown = printed(interpreter)
        assert "Alice" in shown and "5000" in shown
    finally:
        interpreter.close()


def test_the_pairs_may_be_given_as_strings(tmp_path, other_schema):
    from conftest import ENGINE
    from sqlingpl import Interpreter
    interpreter = Interpreter(database=str(tmp_path / "m2.db"),
                              db_engine=ENGINE, capture_output=True,
                              attach=["hr=%s" % other_schema])
    try:
        interpreter.run_source("SET FEEDBACK OFF\nSELECT name FROM hr.emp;\n")
        assert "Alice" in printed(interpreter)
    finally:
        interpreter.close()


def test_a_schema_file_that_does_not_exist_yet_is_made(tmp_path):
    """Onboarding a schema should not need a separate step to create an
    empty file for it first."""
    from conftest import ENGINE
    from sqlingpl import Interpreter
    import os
    path = str(tmp_path / "hr_data.db")
    interpreter = Interpreter(database=str(tmp_path / "app.db"),
                              db_engine=ENGINE, capture_output=True,
                              attach={"hr": path})
    try:
        interpreter.run_source("SET FEEDBACK OFF\n"
                               "CREATE TABLE hr.employees (id INTEGER);\n"
                               "SELECT owner FROM all_tables;\n")
        assert "HR" in printed(interpreter)
    finally:
        interpreter.close()
    assert os.path.exists(path)


def test_a_path_that_cannot_be_opened_is_still_reported(tmp_path):
    """Creating a file is one thing; a directory that is not there is not."""
    from conftest import ENGINE
    from sqlingpl import Interpreter
    with pytest.raises(PlsqlError) as caught:
        Interpreter(database=":memory:", db_engine=ENGINE,
                    attach={"hr": "/nonexistent-dir/hr.db"})
    assert caught.value.code == -12154
    assert "HR" in str(caught.value)


def test_a_malformed_pair_is_reported(tmp_path):
    from conftest import ENGINE
    from sqlingpl import Interpreter
    with pytest.raises(PlsqlError) as caught:
        Interpreter(database=":memory:", db_engine=ENGINE, attach=["garbage"])
    assert "NAME=PATH" in str(caught.value)


# ---------------------------------------------------------------------------
# What the dictionary reports about other schemas
# ---------------------------------------------------------------------------

def test_all_tables_names_the_schema_as_owner(tmp_path, other_schema):
    """It used to report every table as owned by the session user, which for
    an attached schema is simply wrong."""
    interpreter = attached(tmp_path, other_schema)
    try:
        interpreter.run_source("SET FEEDBACK OFF\n"
                               "CREATE TABLE local_t (x INTEGER);\n"
                               "SELECT owner, table_name FROM all_tables"
                               " ORDER BY 1, 2;\n")
        shown = printed(interpreter)
        assert "HR" in shown and "EMP" in shown
        assert "LOCAL_T" in shown
    finally:
        interpreter.close()


def test_a_schema_can_be_asked_what_it_holds(tmp_path, other_schema):
    interpreter = attached(tmp_path, other_schema)
    try:
        interpreter.run_source("SET FEEDBACK OFF\n"
                               "SELECT table_name FROM all_tables"
                               " WHERE owner = 'HR';\n")
        assert "EMP" in printed(interpreter)
    finally:
        interpreter.close()


def test_all_tab_columns_reaches_into_another_schema(tmp_path, other_schema):
    interpreter = attached(tmp_path, other_schema)
    try:
        interpreter.run_source("SET FEEDBACK OFF\n"
                               "SELECT column_name FROM all_tab_columns"
                               " WHERE owner = 'HR' ORDER BY column_name;\n")
        shown = printed(interpreter)
        assert "ID" in shown and "NAME" in shown
    finally:
        interpreter.close()


def test_user_tables_stays_with_the_session_s_own_schema(tmp_path, other_schema):
    """USER_ means mine; the attached schema's tables are not."""
    interpreter = attached(tmp_path, other_schema)
    try:
        interpreter.run_source("SET FEEDBACK OFF\n"
                               "CREATE TABLE local_t (x INTEGER);\n"
                               "SELECT table_name FROM user_tables;\n")
        shown = printed(interpreter)
        assert "LOCAL_T" in shown and "EMP" not in shown
    finally:
        interpreter.close()


def test_opening_a_session_takes_no_write_lock(tmp_path, other_schema):
    """The dictionary is stamped, so an up-to-date session writes nothing.

    Rebuilding the views on every connect took a write lock each time, which
    blocked behind any other session's open transaction -- for a pooled
    application, every checkout would stall on whoever was mid-write.
    """
    from conftest import Session
    path = str(tmp_path / "locked.db")
    writer = Session(path)
    writer.run("SET FEEDBACK OFF\nCREATE TABLE t (x INTEGER);\nCOMMIT;\n")
    writer.run("INSERT INTO t VALUES (1);\n")      # left open on purpose
    reader = Session(path)                          # must not block
    try:
        reader.run("SET FEEDBACK OFF\nSELECT COUNT(*) AS n FROM t;\n")
    finally:
        reader.close()
        writer.close()


def test_a_missing_schema_says_so_and_how_to_fix_it(session):
    """SQLite calls it an unknown database and DuckDB an unknown schema;
    neither says the schema has to exist before a table can go in it."""
    session.run("SET AUTOSCHEMA OFF\n")     # else the schema is simply made
    with pytest.raises(PlsqlError) as caught:
        session.run("CREATE TABLE hr.employees (id INTEGER);\n")
    assert caught.value.code == -942
    message = str(caught.value)
    assert "no schema HR" in message
    assert "--attach" in message


def test_a_missing_table_is_still_reported_as_a_missing_table(session):
    """The schema rule must not claim every ORA-00942."""
    with pytest.raises(PlsqlError) as caught:
        session.run("SELECT * FROM nosuchtable;\n")
    assert caught.value.code == -942
    assert "no schema" not in str(caught.value)


def test_a_procedure_may_name_a_schema_that_does_not_exist(session):
    """Stored code carries its schema as a name, not as a place -- so unlike
    a table, it does not need the schema to exist."""
    out = session.run("SET FEEDBACK OFF\n"
                      "CREATE OR REPLACE PROCEDURE hr.greet IS"
                      " BEGIN DBMS_OUTPUT.PUT_LINE('ran'); END;\n/\n"
                      "BEGIN hr.greet; END;\n/\n")
    assert out[-1] == "ran"
    assert "PROCEDURE HR.GREET compiled." in out


# ---------------------------------------------------------------------------
# Schemas that make themselves
# ---------------------------------------------------------------------------

def sessions_in(tmp_path):
    from conftest import ENGINE, Session
    return ENGINE, Session(str(tmp_path / "main.db"))


def test_two_schemas_need_no_setup_at_all(tmp_path):
    """Oracle has the schema already; a script that says hr.employees expects
    it to be there.  Naming one brings it into being."""
    _, s = sessions_in(tmp_path)
    try:
        s.run("SET FEEDBACK OFF\n"
              "CREATE TABLE hr.employees (id INTEGER, name VARCHAR2(20));\n"
              "CREATE TABLE abc.employees (id INTEGER, name VARCHAR2(20));\n"
              "INSERT INTO hr.employees VALUES (1,'from HR');\n"
              "INSERT INTO abc.employees VALUES (1,'from ABC');\nCOMMIT;\n")
        assert "from HR" in cells(s.run("SELECT name FROM hr.employees;\n"))
        assert "from ABC" in cells(s.run("SELECT name FROM abc.employees;\n"))
    finally:
        s.close()


def test_the_two_tables_stay_apart(tmp_path):
    _, s = sessions_in(tmp_path)
    try:
        s.run("SET FEEDBACK OFF\n"
              "CREATE TABLE hr.employees (id INTEGER);\n"
              "CREATE TABLE abc.employees (id INTEGER);\n"
              "INSERT INTO hr.employees VALUES (1);\nCOMMIT;\n")
        assert "| 1" in cells(s.run("SELECT COUNT(*) AS n FROM hr.employees;\n"))
        assert "| 0" in cells(s.run("SELECT COUNT(*) AS n FROM abc.employees;\n"))
    finally:
        s.close()


def test_all_tables_reports_each_schema_as_its_owner(tmp_path):
    _, s = sessions_in(tmp_path)
    try:
        s.run("SET FEEDBACK OFF\n"
              "CREATE TABLE hr.employees (id INTEGER);\n"
              "CREATE TABLE abc.employees (id INTEGER);\n")
        shown = cells(s.run("SELECT owner, table_name FROM all_tables"
                            " WHERE table_name = 'EMPLOYEES' ORDER BY 1;\n"))
        assert "HR" in shown and "ABC" in shown
    finally:
        s.close()


def test_a_made_schema_is_there_in_the_next_session(tmp_path):
    from conftest import Session
    path = str(tmp_path / "main.db")
    first = Session(path)
    first.run("SET FEEDBACK OFF\n"
              "CREATE TABLE hr.employees (id INTEGER, name VARCHAR2(20));\n"
              "INSERT INTO hr.employees VALUES (1,'kept');\nCOMMIT;\n")
    first.close()
    second = Session(path)
    try:
        assert "kept" in cells(second.run("SELECT name FROM hr.employees;\n"))
    finally:
        second.close()


def test_stored_code_and_tables_agree_on_the_schema(tmp_path):
    _, s = sessions_in(tmp_path)
    try:
        s.run("SET FEEDBACK OFF\n"
              "CREATE TABLE hr.employees (id INTEGER, name VARCHAR2(20));\n"
              "INSERT INTO hr.employees VALUES (1,'from HR');\nCOMMIT;\n"
              "CREATE OR REPLACE PROCEDURE hr.load_emp IS v VARCHAR2(20);\n"
              "BEGIN SELECT name INTO v FROM hr.employees WHERE id = 1;\n"
              "  DBMS_OUTPUT.PUT_LINE(v); END;\n/\n")
        assert s.run("BEGIN hr.load_emp; END;\n/\n") == ["from HR"]
    finally:
        s.close()


def test_autoschema_off_leaves_the_error_in_place(tmp_path):
    _, s = sessions_in(tmp_path)
    try:
        s.run("SET AUTOSCHEMA OFF\n")
        with pytest.raises(PlsqlError) as caught:
            s.run("CREATE TABLE hr.employees (id INTEGER);\n")
        assert caught.value.code == -942
    finally:
        s.close()


def test_making_a_schema_is_reported(tmp_path):
    """On SQLite it put a file on disk, which is worth a word."""
    _, s = sessions_in(tmp_path)
    try:
        out = s.run("CREATE TABLE hr.employees (id INTEGER);\n")
        assert any("Schema HR created." in line for line in out)
    finally:
        s.close()


# ---------------------------------------------------------------------------
# The system database
# ---------------------------------------------------------------------------

def sqlite_tables(path):
    import sqlite3
    c = sqlite3.connect(path)
    try:
        return {row[0] for row in c.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%'")}
    finally:
        c.close()


def test_the_users_database_holds_only_user_tables_and_dual(tmp_path):
    """The interpreter's own tables live apart from the data.

    DUAL is the exception, and deliberately: it belongs in every database a
    session can see, so that Oracle code selecting from it works wherever it
    is pointed -- including when something else opens the file directly.
    """
    from conftest import ENGINE, Session
    if ENGINE == "duckdb":
        pytest.skip("DuckDB keeps them in a schema of the same file")
    path = str(tmp_path / "app.db")
    s = Session(path)
    try:
        s.run("SET FEEDBACK OFF\nCREATE TABLE emp (id INTEGER);\n"
              "CREATE OR REPLACE PROCEDURE p IS BEGIN NULL; END;\n/\n"
              "CREATE SEQUENCE q;\nCOMMENT ON TABLE emp IS 'Staff';\n")
    finally:
        s.close()
    assert sqlite_tables(path) == {"emp", "dual"}


def test_the_system_database_holds_the_rest(tmp_path):
    from conftest import ENGINE, Session
    if ENGINE == "duckdb":
        pytest.skip("DuckDB keeps them in a schema of the same file")
    path = str(tmp_path / "app.db")
    s = Session(path)
    try:
        s.run("SET FEEDBACK OFF\n"
              "CREATE OR REPLACE PROCEDURE p IS BEGIN NULL; END;\n/\n")
    finally:
        s.close()
    kept = sqlite_tables(str(tmp_path / "app_system.db"))
    assert "sqlingpl_source" in kept
    assert "dual" in kept


def test_a_schema_file_holds_only_that_schemas_data(tmp_path):
    from conftest import ENGINE, Session
    if ENGINE == "duckdb":
        pytest.skip("DuckDB schemas are not separate files")
    s = Session(str(tmp_path / "app.db"))
    try:
        s.run("SET FEEDBACK OFF\n"
              "CREATE TABLE hr.employees (id INTEGER);\n"
              "CREATE OR REPLACE PROCEDURE hr.p IS BEGIN NULL; END;\n/\n")
    finally:
        s.close()
    assert sqlite_tables(str(tmp_path / "app_hr.db")) == {"employees", "dual"}


def test_the_register_records_where_a_schema_lives(tmp_path):
    """Guessing the filename only works while schemas sit beside the
    database; the register is what lets one live anywhere."""
    from conftest import Session
    s = Session(str(tmp_path / "app.db"))
    try:
        s.run("SET FEEDBACK OFF\nCREATE TABLE hr.employees (id INTEGER);\n")
        shown = cells(s.run("SELECT name FROM sqlingpl_schema;\n"))
        assert "HR" in shown
    finally:
        s.close()


def test_a_registered_schema_is_attached_before_it_is_named(tmp_path):
    from conftest import Session
    path = str(tmp_path / "app.db")
    first = Session(path)
    first.run("SET FEEDBACK OFF\n"
              "CREATE TABLE hr.employees (id INTEGER);\nCOMMIT;\n")
    first.close()
    second = Session(path)
    try:
        # Straight to the dictionary: nothing has referred to hr yet.
        assert "HR" in cells(second.run(
            "SELECT owner, table_name FROM all_tables;\n"))
    finally:
        second.close()


def test_the_system_tables_are_not_listed_as_user_tables(tmp_path):
    from conftest import Session
    s = Session(str(tmp_path / "app.db"))
    try:
        s.run("SET FEEDBACK OFF\nCREATE TABLE emp (id INTEGER);\n")
        listed = cells(s.run("SELECT owner, table_name FROM all_tables;\n"))
        assert "EMP" in listed
        for internal in ("SQLINGPL_SOURCE", "SQLINGPL_SCHEMA", "DUAL"):
            assert internal not in listed
    finally:
        s.close()


def test_dual_exists_in_every_database_the_session_can_see(tmp_path):
    """A script may write hr.dual, and something opening the file on its own
    should still find DUAL there."""
    from conftest import Session
    s = Session(str(tmp_path / "app.db"))
    try:
        s.run("SET FEEDBACK OFF\nCREATE TABLE hr.employees (id INTEGER);\n")
        assert "| 1" in cells(s.run("SELECT 1 AS a FROM dual;\n"))
        assert "| 2" in cells(s.run("SELECT 2 AS b FROM hr.dual;\n"))
    finally:
        s.close()


def test_a_database_that_already_has_dual_is_left_alone(tmp_path):
    """It belongs to whoever made it, whatever they put in it."""
    from conftest import ENGINE, Session
    if ENGINE == "duckdb":
        pytest.skip("the check reads the SQLite file directly")
    import sqlite3
    path = str(tmp_path / "app.db")
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE dual (x TEXT)")
    c.executemany("INSERT INTO dual VALUES (?)", [("a",), ("b",), ("c",)])
    c.commit()
    c.close()

    s = Session(path)
    try:
        s.run("SET FEEDBACK OFF\nSELECT x FROM dual;\n")
    finally:
        s.close()
    c = sqlite3.connect(path)
    try:
        assert c.execute("SELECT COUNT(*) FROM dual").fetchone()[0] == 3
        assert [d[0] for d in c.execute("SELECT * FROM dual").description] == ["x"]
    finally:
        c.close()


# ---------------------------------------------------------------------------
# Anchoring on a qualified table
#
# %TYPE and %ROWTYPE name a table, and a table may be qualified. The schema
# has to survive the lookup: dropping it anchors the declaration to whichever
# table of that name the search finds first, which is a wrong type rather than
# an error, and the module runs on quietly holding it.
# ---------------------------------------------------------------------------

SAME_NAME_TWICE = (
    "SET FEEDBACK OFF\n"
    "CREATE TABLE mytable (mycol NUMBER);\n"
    "CREATE TABLE purch.mytable (mycol VARCHAR2(9));\n")


@pytest.fixture
def two_tables(session):
    session.run(SAME_NAME_TWICE)
    return session


def test_a_qualified_type_anchors_on_the_qualified_table(two_tables):
    """PURCH.MYTABLE.MYCOL is VARCHAR2, so a string fits."""
    out = two_tables.run("SET SERVEROUTPUT ON\n"
                         "DECLARE v purch.mytable.mycol%TYPE;\n"
                         "BEGIN v := 'abcdefgh';"
                         " DBMS_OUTPUT.PUT_LINE('got ' || v); END;\n/\n")
    assert "got abcdefgh" in out


def test_an_unqualified_type_still_anchors_on_the_unqualified_table(two_tables):
    """The other half of the same question: MYTABLE.MYCOL is still NUMBER."""
    with pytest.raises(PlsqlError) as raised:
        two_tables.run("DECLARE v mytable.mycol%TYPE;\n"
                       "BEGIN v := 'abcdefgh'; END;\n/\n")
    assert raised.value.code == -1722          # invalid number


def test_a_qualified_rowtype_anchors_on_the_qualified_table(two_tables):
    out = two_tables.run("SET SERVEROUTPUT ON\n"
                         "DECLARE r purch.mytable%ROWTYPE;\n"
                         "BEGIN r.mycol := 'abcdefgh';"
                         " DBMS_OUTPUT.PUT_LINE('got ' || r.mycol); END;\n/\n")
    assert "got abcdefgh" in out


def test_a_schema_this_database_has_not_got_falls_back_to_the_bare_name(session):
    """A module written against a schema that was never attached here still
    declares, rather than refusing: the table of that name is the best answer
    available and is nearly always the same table."""
    session.run("SET FEEDBACK OFF\nCREATE TABLE mytable (mycol VARCHAR2(9));\n")
    out = session.run("SET SERVEROUTPUT ON\n"
                      "DECLARE v elsewhere.mytable.mycol%TYPE;\n"
                      "BEGIN v := 'abcdefgh';"
                      " DBMS_OUTPUT.PUT_LINE('got ' || v); END;\n/\n")
    assert "got abcdefgh" in out
