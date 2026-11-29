"""COMMENT ON -- Oracle object comments, emulated on both engines.

Neither engine can be left to do this: SQLite has no COMMENT statement, and
DuckDB has one but keeps the text where Oracle's dictionary views cannot see
it.  Both are intercepted so a script behaves the same either way.
"""

import pytest

from sqlingpl.errors import PlsqlError, PlsqlSyntaxError

SCHEMA = ("SET FEEDBACK OFF\n"
          "CREATE TABLE emp (id INTEGER NOT NULL, sal NUMBER, hired DATE);\n")


@pytest.fixture
def emp(session):
    session.run(SCHEMA)
    return session


def cells(rows):
    return "\n".join(line for line in rows if line.startswith("|"))


# ---------------------------------------------------------------------------
# Storing and reading back
# ---------------------------------------------------------------------------

def test_a_table_comment_reaches_user_tab_comments(emp):
    emp.run("COMMENT ON TABLE emp IS 'Staff records';\n")
    out = emp.run("SELECT table_name, comments FROM user_tab_comments;\n")
    assert "EMP" in cells(out) and "Staff records" in cells(out)


def test_a_column_comment_reaches_user_col_comments(emp):
    emp.run("COMMENT ON COLUMN emp.sal IS 'Monthly pay';\n")
    out = emp.run("SELECT table_name, column_name, comments"
                  " FROM user_col_comments;\n")
    assert "SAL" in cells(out) and "Monthly pay" in cells(out)


def test_the_all_views_see_the_same_rows(emp):
    emp.run("COMMENT ON TABLE emp IS 'Staff';\n"
            "COMMENT ON COLUMN emp.id IS 'Key';\n")
    assert "Staff" in cells(emp.run("SELECT comments FROM all_tab_comments;\n"))
    assert "Key" in cells(emp.run("SELECT comments FROM all_col_comments;\n"))


def test_commenting_again_replaces_the_text(emp):
    emp.run("COMMENT ON TABLE emp IS 'first';\n"
            "COMMENT ON TABLE emp IS 'second';\n")
    out = cells(emp.run("SELECT comments FROM user_tab_comments;\n"))
    assert "second" in out and "first" not in out


def test_is_null_removes_the_comment(emp):
    """Oracle's way of taking one back.

    The table keeps its row -- these views list objects, not comments -- so
    what goes away is the text, not the line.
    """
    emp.run("COMMENT ON TABLE emp IS 'temporary';\n"
            "COMMENT ON TABLE emp IS NULL;\n")
    out = cells(emp.run("SELECT table_name, comments FROM user_tab_comments;\n"))
    assert "EMP" in out and "temporary" not in out


def test_an_uncommented_table_is_still_listed(emp):
    """A comment editor drives off these views: you cannot add the first
    comment to a table that does not appear."""
    out = cells(emp.run("SELECT table_name, comments FROM user_tab_comments;\n"))
    assert "EMP" in out


def test_every_column_is_listed_before_any_is_commented(emp):
    emp.run("COMMENT ON COLUMN emp.id IS 'Key';\n")
    out = cells(emp.run(
        "SELECT column_name FROM user_col_comments WHERE table_name = 'EMP';\n"))
    assert "ID" in out and "SAL" in out and "HIRED" in out


def test_a_comment_survives_into_the_next_session(tmp_path):
    from conftest import Session
    path = str(tmp_path / "c.db")
    first = Session(path)
    first.run(SCHEMA + "COMMENT ON TABLE emp IS 'Staff records';\n")
    first.close()
    second = Session(path)
    try:
        out = second.run("SELECT comments FROM user_tab_comments;\n")
        assert "Staff records" in cells(out)
    finally:
        second.close()


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------

def test_dropping_the_table_drops_its_comments(emp):
    emp.run("COMMENT ON TABLE emp IS 'Staff';\n"
            "COMMENT ON COLUMN emp.sal IS 'Pay';\n"
            "DROP TABLE emp;\n")
    assert "| 0" in cells(emp.run("SELECT COUNT(*) AS n"
                                  " FROM user_tab_comments;\n"))
    assert "| 0" in cells(emp.run("SELECT COUNT(*) AS n"
                                  " FROM user_col_comments;\n"))


def test_the_machinery_is_not_listed_as_a_user_table(emp):
    """A script asking what tables exist did not mean the dictionary."""
    emp.run("COMMENT ON TABLE emp IS 'Staff';\n")
    listed = cells(emp.run("SHOW TABLES")).lower()
    assert "emp" in listed
    assert "sqlingpl_comment" not in listed
    assert "tab_comments" not in listed


# ---------------------------------------------------------------------------
# DESCRIBE
# ---------------------------------------------------------------------------

def test_describe_is_unchanged_when_nothing_is_commented(emp):
    described = emp.run("DESCRIBE emp")
    assert "Comments" not in "\n".join(described)


def test_describe_shows_the_comments_once_there_are_some(emp):
    emp.run("COMMENT ON TABLE emp IS 'Staff records';\n"
            "COMMENT ON COLUMN emp.sal IS 'Monthly pay';\n")
    described = "\n".join(emp.run("DESCRIBE emp"))
    assert "TABLE EMP -- Staff records" in described
    assert "Comments" in described and "Monthly pay" in described


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

def test_commenting_on_a_missing_table_is_rejected(emp):
    with pytest.raises(PlsqlError) as caught:
        emp.run("COMMENT ON TABLE nosuch IS 'x';\n")
    assert caught.value.code == -942


def test_commenting_on_a_missing_column_is_rejected(emp):
    with pytest.raises(PlsqlError) as caught:
        emp.run("COMMENT ON COLUMN emp.nosuch IS 'x';\n")
    assert caught.value.code == -904


def test_an_unsupported_object_kind_says_which_are_supported(emp):
    with pytest.raises(PlsqlSyntaxError) as caught:
        emp.run("COMMENT ON SEQUENCE s IS 'x';\n")
    assert "TABLE, VIEW or COLUMN" in str(caught.value)


def test_the_text_must_be_a_string(emp):
    with pytest.raises(PlsqlSyntaxError):
        emp.run("COMMENT ON TABLE emp IS 42;\n")


def test_comment_on_column_needs_a_qualified_name(emp):
    with pytest.raises(PlsqlSyntaxError):
        emp.run("COMMENT ON COLUMN sal IS 'x';\n")


# ---------------------------------------------------------------------------
# The shape Oracle gives these views
# ---------------------------------------------------------------------------

def headings(rows):
    """The heading row of a grid, as a list of column names."""
    for line in rows:
        if line.startswith("|"):
            return [cell.strip() for cell in line.strip("|").split("|")]
    return []


def test_user_tab_comments_has_table_type_but_no_owner(emp):
    """USER_ views describe one schema, so there is no owner to name."""
    names = headings(emp.run("SELECT * FROM user_tab_comments;\n"))
    assert names == ["table_name", "table_type", "comments"]


def test_all_tab_comments_adds_owner(emp):
    names = headings(emp.run("SELECT * FROM all_tab_comments;\n"))
    assert names == ["owner", "table_name", "table_type", "comments"]


def test_user_col_comments_and_its_all_form(emp):
    assert headings(emp.run("SELECT * FROM user_col_comments;\n")) \
        == ["table_name", "column_name", "comments"]
    assert headings(emp.run("SELECT * FROM all_col_comments;\n")) \
        == ["owner", "table_name", "column_name", "comments"]


def test_table_type_distinguishes_a_view_from_a_table(emp):
    emp.run("CREATE VIEW v AS SELECT id FROM emp;\n"
            "COMMENT ON TABLE emp IS 'Staff';\n"
            "COMMENT ON VIEW v IS 'A view';\n")
    out = cells(emp.run("SELECT table_name, table_type, comments"
                        " FROM user_tab_comments ORDER BY table_name;\n"))
    assert "| EMP" in out and "TABLE" in out
    assert "| V " in out and "VIEW" in out


def test_an_uncommented_table_still_appears(emp):
    """Oracle lists every table, with COMMENTS null until something is said."""
    out = cells(emp.run("SELECT table_name, comments FROM user_tab_comments;\n"))
    assert "EMP" in out


def test_owner_matches_what_user_returns(emp):
    """"WHERE owner = USER" is the idiom; if the two disagree it silently
    returns nothing, which is how DuckDB behaved before USER was aligned."""
    emp.run("COMMENT ON TABLE emp IS 'Staff';\n")
    matched = cells(emp.run("SELECT comments FROM all_tab_comments"
                            " WHERE owner = USER AND table_name = 'EMP';\n"))
    assert "Staff" in matched


def test_a_comment_keeps_the_table_s_schema(emp):
    """hr.employees and abc.employees are different tables, so their
    comments must not share a row."""
    emp.run("SET FEEDBACK OFF\n"
            "CREATE TABLE hr.employees (id INTEGER);\n"
            "CREATE TABLE abc.employees (id INTEGER);\n"
            "COMMENT ON TABLE hr.employees IS 'HR staff';\n"
            "COMMENT ON TABLE abc.employees IS 'ABC staff';\n")
    out = cells(emp.run("SELECT owner, comments FROM all_tab_comments"
                        " WHERE table_name = 'EMPLOYEES'"
                        "   AND comments IS NOT NULL ORDER BY owner;\n"))
    assert "HR staff" in out and "ABC staff" in out


def test_a_column_comment_keeps_the_schema_too(emp):
    emp.run("SET FEEDBACK OFF\n"
            "CREATE TABLE hr.employees (id INTEGER, salary NUMBER);\n"
            "COMMENT ON COLUMN hr.employees.salary IS 'Monthly';\n")
    out = cells(emp.run("SELECT owner, column_name, comments"
                        " FROM all_col_comments"
                        " WHERE comments IS NOT NULL;\n"))
    assert "HR" in out and "SALARY" in out and "Monthly" in out


# ---------------------------------------------------------------------------
# Semicolons inside the text
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Phone number of the employee; includes country code and area code",
    "Ends with a semicolon;",
    "Several; semicolons; in; a; row;",
    "it's; got an apostrophe too",
])
def test_a_comment_may_contain_semicolons(emp, text):
    """The statement terminator is not a terminator inside a literal."""
    emp.run("COMMENT ON TABLE emp IS '%s';\n" % text.replace("'", "''"))
    out = cells(emp.run("SELECT comments FROM user_tab_comments"
                        " WHERE comments IS NOT NULL;\n"))
    assert text.split(";")[0] in out


def test_a_multi_line_comment_with_a_semicolon_on_the_first_line(emp):
    """Both hazards at once: a ";" that does not end the statement and a
    continuation line beginning with a word that is otherwise a command."""
    emp.run("COMMENT ON COLUMN emp.sal IS 'Monthly salary; must be positive\n"
            "column of the employees table';\n")
    out = "\n".join(emp.run("SELECT comments FROM user_col_comments"
                            " WHERE comments IS NOT NULL;\n"))
    assert "Monthly salary; must be positive" in out
    assert "column of the employees table" in out
