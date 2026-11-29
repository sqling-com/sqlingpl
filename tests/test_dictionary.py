"""Oracle's data dictionary views, over either engine.

The point of these is that one script works on both: SQLite answers from
sqlite_master and pragma_table_info, DuckDB from information_schema and
duckdb_indexes(), and the script sees USER_TABLES either way.
"""

import pytest

SCHEMA = (
    "SET FEEDBACK OFF\n"
    "CREATE TABLE emp (id INTEGER NOT NULL PRIMARY KEY,"
    " sal NUMBER DEFAULT 0, hired DATE);\n"
    "CREATE VIEW high_paid AS SELECT id FROM emp WHERE sal > 100;\n"
    "CREATE INDEX i_sal ON emp(sal);\n"
)

FUNCTION = ("CREATE OR REPLACE FUNCTION bonus(p NUMBER) RETURN NUMBER IS\n"
            "BEGIN\n"
            "  RETURN p * 0.1;\n"
            "END;\n/\n")


@pytest.fixture
def schema(session):
    session.run(SCHEMA)
    return session


def cells(rows):
    return "\n".join(line for line in rows if line.startswith("|"))


def column(session, sql):
    """The values of a one-column query, in order."""
    rows = session.run(sql)
    body = [line for line in rows if line.startswith("|")][1:]
    return [line.strip("| ").strip() for line in body]


# ---------------------------------------------------------------------------
# Tables, columns, views
# ---------------------------------------------------------------------------

def test_user_tables_lists_user_tables(schema):
    assert column(schema, "SELECT table_name FROM user_tables ORDER BY 1;\n") \
        == ["EMP"]


def test_names_are_uppercase_as_in_oracle(schema):
    """Scripts are written WHERE table_name = 'EMP'; lowercase finds nothing."""
    assert column(schema, "SELECT table_name FROM user_tables"
                          " WHERE table_name = 'EMP';\n") == ["EMP"]


def test_user_tab_columns_reports_type_nullability_and_position(schema):
    out = cells(schema.run(
        "SELECT column_name, nullable, column_id FROM user_tab_columns"
        " WHERE table_name = 'EMP' ORDER BY column_id;\n"))
    assert "| ID" in out and "| N " in out          # NOT NULL
    assert "SAL" in out and "HIRED" in out
    assert "| 3" in out                             # three columns, in order


def test_user_views_lists_views_not_tables(schema):
    names = column(schema, "SELECT view_name FROM user_views ORDER BY 1;\n")
    assert "HIGH_PAID" in names and "EMP" not in names


def test_a_view_is_not_a_table(schema):
    assert "HIGH_PAID" not in column(
        schema, "SELECT table_name FROM user_tables ORDER BY 1;\n")


# ---------------------------------------------------------------------------
# Objects and stored source
# ---------------------------------------------------------------------------

def test_user_objects_covers_tables_views_and_program_units(schema):
    schema.run(FUNCTION)
    out = cells(schema.run("SELECT object_name, object_type FROM user_objects"
                           " ORDER BY 1;\n"))
    assert "BONUS" in out and "FUNCTION" in out
    assert "EMP" in out and "TABLE" in out
    assert "HIGH_PAID" in out and "VIEW" in out


def test_user_source_returns_one_row_per_line(schema):
    """Oracle's shape: NAME, TYPE, LINE, TEXT -- and scripts ORDER BY line."""
    schema.run(FUNCTION)
    lines = column(schema, "SELECT text FROM user_source"
                           " WHERE name = 'BONUS' ORDER BY line;\n")
    assert lines[1].strip() == "BEGIN"
    assert "RETURN p * 0.1;" in lines[2]


def test_user_procedures_lists_program_units(schema):
    schema.run(FUNCTION)
    assert "BONUS" in column(schema, "SELECT object_name FROM user_procedures"
                                     " ORDER BY 1;\n")


# ---------------------------------------------------------------------------
# Indexes and constraints
# ---------------------------------------------------------------------------

def test_user_indexes_reports_uniqueness(schema):
    out = cells(schema.run("SELECT index_name, uniqueness FROM user_indexes"
                           " ORDER BY 1;\n"))
    assert "I_SAL" in out and "NONUNIQUE" in out


def test_user_constraints_finds_the_primary_key(schema):
    out = cells(schema.run("SELECT constraint_name, constraint_type"
                           " FROM user_constraints ORDER BY 1;\n"))
    assert "EMP_PK" in out and "| P " in out


# ---------------------------------------------------------------------------
# The ALL_ aliases, and hiding the dictionary from itself
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("pair", [
    ("user_tables", "all_tables"),
    ("user_tab_columns", "all_tab_columns"),
    ("user_objects", "all_objects"),
    # A form that reports on a schema asks for the ALL_ spelling of these
    # two -- TABRPT of the SQL*Forms 3 corpus does -- and got ORA-00942.
    ("user_indexes", "all_indexes"),
    ("user_ind_columns", "all_ind_columns"),
])
def test_the_all_views_answer_the_same(schema, pair):
    user, every = pair
    assert (column(schema, "SELECT COUNT(*) AS n FROM %s;\n" % user)
            == column(schema, "SELECT COUNT(*) AS n FROM %s;\n" % every))


def test_all_indexes_names_an_owner(schema):
    """Which is the column a dictionary query filters on, and the reason the
    ALL_ view exists at all."""
    out = cells(schema.run("SELECT owner, index_name FROM all_indexes"
                           " WHERE index_name = 'I_SAL';\n"))
    assert "I_SAL" in out and "|" in out


def test_all_ind_columns_names_the_indexed_column(schema):
    out = cells(schema.run("SELECT index_name, column_name, column_position"
                           " FROM all_ind_columns WHERE index_name = 'I_SAL';\n"))
    assert "I_SAL" in out and "SAL" in out


def test_the_dictionary_does_not_list_itself(schema):
    listed = " ".join(column(schema, "SELECT table_name FROM user_tables"
                                     " ORDER BY 1;\n")).upper()
    assert "USER_TABLES" not in listed
    assert "SQLINGPL_SOURCE" not in listed
    assert "SQLINGPL_COMMENT" not in listed
    assert "DUAL" not in listed


def test_user_objects_does_not_list_the_dictionary(schema):
    listed = " ".join(column(schema, "SELECT object_name FROM user_objects"
                                     " ORDER BY 1;\n")).upper()
    assert "ALL_TABLES" not in listed and "SQLINGPL_COMMENT" not in listed


def test_comments_are_reachable_through_the_dictionary(schema):
    schema.run("COMMENT ON TABLE emp IS 'Staff';\n")
    assert "Staff" in cells(schema.run(
        "SELECT comments FROM user_tab_comments;\n"))


def test_every_all_view_carries_owner(schema):
    """Oracle's ALL_ views name the owner; the USER_ ones cannot need to."""
    for view in ("all_tables", "all_tab_columns", "all_views", "all_objects",
                 "all_source", "all_tab_comments", "all_col_comments"):
        rows = schema.run("SELECT * FROM %s;\n" % view)
        heading = next(line for line in rows if line.startswith("|"))
        assert heading.strip("|").split("|")[0].strip() == "owner", view


def test_owner_is_the_name_user_returns_on_both_engines(schema):
    """They are one value: a mismatch makes "WHERE owner = USER" empty."""
    who = column(schema, "SELECT USER AS u FROM dual;\n")
    owners = column(schema, "SELECT DISTINCT owner AS o FROM all_tables;\n")
    assert owners == who


def test_the_owner_idiom_finds_every_kind_of_object(schema):
    schema.run(FUNCTION)
    for view in ("all_tables", "all_views", "all_objects", "all_source"):
        found = column(schema, "SELECT COUNT(*) AS n FROM %s"
                               " WHERE owner = USER;\n" % view)
        assert found != ["0"], view


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------
# The role and grant views are backed by sqlingpl_role and sqlingpl_grant --
# CREATE ROLE / GRANT populate them. A fresh session has neither, so the
# views return no rows; a script that asks whether the user holds a role
# still gets a truthful "no" instead of failing on a missing table.

def test_user_role_privs_is_empty_on_a_fresh_session(session):
    assert column(session, "SELECT granted_role FROM user_role_privs") == []


def test_a_role_test_answers_false_rather_than_failing(session):
    """The shape a form actually uses: the row is kept or dropped by whether
    the user holds a role, and no role means the unprivileged branch."""
    assert column(session, """
        SELECT CASE WHEN 'APPCO_ADMIN' IN
                         (SELECT granted_role FROM user_role_privs
                           WHERE username = USER)
                    THEN 'admin' ELSE 'ordinary' END AS who FROM dual
    """) == ["ordinary"]


def test_it_carries_oracle_s_columns(session):
    session.run("SELECT username, granted_role, admin_option,"
                " default_role, os_granted FROM user_role_privs")


def test_the_dictionary_does_not_list_it_as_a_user_table(session):
    """Like every other dictionary view, it hides itself."""
    assert "USER_ROLE_PRIVS" not in column(
        session, "SELECT table_name FROM user_tables")
