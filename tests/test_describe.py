"""DESCRIBE and INFO, for tables, views and stored program units."""

import pytest

from sqlingpl.errors import PlsqlError

SCHEMA = """
CREATE TABLE dept (id INTEGER PRIMARY KEY, name VARCHAR2(20));
CREATE TABLE emp (
  id    INTEGER PRIMARY KEY,
  name  VARCHAR2(20) NOT NULL,
  dept  INTEGER REFERENCES dept(id),
  sal   NUMBER(10,2) DEFAULT 0,
  hired DATE);
CREATE UNIQUE INDEX emp_name_ix ON emp(name);
CREATE VIEW high_earners AS SELECT id, name FROM emp WHERE sal > 1000;
"""

UNITS = """
CREATE OR REPLACE PROCEDURE give_raise(p_id IN NUMBER, p_pct IN NUMBER DEFAULT 5,
                                       p_new_sal OUT NUMBER) IS
BEGIN NULL; END;
/
CREATE OR REPLACE FUNCTION bonus(p_hired emp.hired%TYPE) RETURN NUMBER IS
BEGIN RETURN 0; END;
/
CREATE OR REPLACE PACKAGE hr IS
  g_count NUMBER;
  PROCEDURE hire(p_name VARCHAR2, p_dept NUMBER);
  FUNCTION headcount(p_dept NUMBER DEFAULT NULL) RETURN NUMBER;
END hr;
/
CREATE OR REPLACE PACKAGE BODY hr IS
  PROCEDURE hire(p_name VARCHAR2, p_dept NUMBER) IS BEGIN NULL; END;
  FUNCTION headcount(p_dept NUMBER DEFAULT NULL) RETURN NUMBER IS
  BEGIN RETURN 0; END;
END hr;
/
"""


@pytest.fixture
def schema(session):
    session.run("SET FEEDBACK OFF\n" + SCHEMA)
    return session


@pytest.fixture
def units(schema):
    schema.run(UNITS)
    return schema


def cells(lines):
    """Split a bordered grid into its data cells."""
    return [[c.strip() for c in line.strip("|").split("|")]
            for line in lines if line.startswith("|")]


# ---------------------------------------------------------------------------
# Tables and views
# ---------------------------------------------------------------------------

def test_describe_a_table(schema):
    out = schema.run("DESCRIBE emp\n")
    assert out[0] == "TABLE EMP"
    rows = cells(out)
    assert rows[0] == ["Name", "Null?", "Type"]
    assert ["id", "NOT NULL", "INTEGER"] in rows


def test_a_not_null_column_is_marked(schema):
    row = [r for r in cells(schema.run("DESCRIBE emp\n")) if r[0] == "name"][0]
    assert row[1] == "NOT NULL"
    # SQLite keeps the declared spelling; DuckDB normalises VARCHAR2(20) to
    # VARCHAR, so only the family is common to both.
    assert row[2].startswith("VARCHAR")


def test_a_nullable_column_is_blank(schema):
    assert ["hired", "", "DATE"] in cells(schema.run("DESCRIBE emp\n"))


def test_a_primary_key_counts_as_not_null(schema):
    # SQLite reports notnull as 0 for an INTEGER PRIMARY KEY, but it is one.
    row = [r for r in cells(schema.run("DESCRIBE emp\n")) if r[0] == "id"][0]
    assert row[1] == "NOT NULL"


def test_a_default_is_shown_with_the_type(schema):
    row = [r for r in cells(schema.run("DESCRIBE emp\n")) if r[0] == "sal"][0]
    assert "DEFAULT 0" in row[2]


def test_desc_is_accepted_as_an_abbreviation(schema):
    assert schema.run("DESC dept\n")[0] == "TABLE DEPT"


def test_describe_a_view(schema):
    out = schema.run("DESCRIBE high_earners\n")
    assert out[0] == "VIEW HIGH_EARNERS"
    assert [r[0].lower() for r in cells(out)[1:]] == ["id", "name"]


def test_describe_is_case_insensitive(schema):
    assert schema.run("DESCRIBE EMP\n")[0] == "TABLE EMP"


def test_describing_a_missing_object_is_an_error(schema):
    with pytest.raises(PlsqlError) as info:
        schema.run("DESCRIBE nope\n")
    assert info.value.code == -4043


def test_describe_needs_a_name(session):
    with pytest.raises(PlsqlError):
        session.run("DESCRIBE\n")


# ---------------------------------------------------------------------------
# INFO adds constraints and indexes
# ---------------------------------------------------------------------------

def test_info_lists_constraints(schema):
    text = "\n".join(schema.run("INFO emp\n"))
    assert "PRIMARY KEY" in text
    assert "FOREIGN KEY" in text


def test_info_lists_standalone_indexes(schema):
    text = "\n".join(schema.run("INFO emp\n"))
    assert "emp_name_ix" in text


def test_describe_does_not_list_constraints(schema):
    assert "PRIMARY KEY" not in "\n".join(schema.run("DESCRIBE emp\n"))


# ---------------------------------------------------------------------------
# Stored program units
# ---------------------------------------------------------------------------

def test_describe_a_procedure_lists_its_parameters(units):
    out = units.run("DESCRIBE give_raise\n")
    assert out[0] == "PROCEDURE GIVE_RAISE"
    rows = cells(out)
    assert rows[0] == ["Argument", "Type", "In/Out", "Optional?"]
    assert ["P_ID", "NUMBER", "IN", ""] in rows
    assert ["P_NEW_SAL", "NUMBER", "OUT", ""] in rows


def test_an_optional_parameter_is_marked(units):
    row = [r for r in cells(units.run("DESCRIBE give_raise\n"))
           if r[0] == "P_PCT"][0]
    assert row[3] == "DEFAULT"


def test_describe_a_function_shows_its_return_type(units):
    assert units.run("DESCRIBE bonus\n")[0] == "FUNCTION BONUS RETURN NUMBER"


def test_an_anchored_parameter_type_is_readable(units):
    row = cells(units.run("DESCRIBE bonus\n"))[1]
    assert row[1] == "EMP.HIRED%TYPE"


def test_describe_a_package_lists_its_subprograms(units):
    out = units.run("DESCRIBE hr\n")
    assert out[0] == "PACKAGE HR"
    text = "\n".join(out)
    assert "PROCEDURE HR.HIRE" in text
    assert "FUNCTION HR.HEADCOUNT RETURN NUMBER" in text


def test_a_package_subprogram_is_listed_once(units):
    # It is declared in the spec and again in the body; only one entry should
    # survive, or every call site sees a phantom overload too.
    out = units.run("DESCRIBE hr\n")
    assert "\n".join(out).count("PROCEDURE HR.HIRE") == 1


def test_info_on_a_package_shows_its_state(units):
    text = "\n".join(units.run("INFO hr\n"))
    assert "G_COUNT" in text


def test_a_procedure_is_not_mistaken_for_a_package(units):
    # A PROCEDURE and a PACKAGE share a catalog key, so the type has to be
    # part of the lookup.
    assert units.run("DESCRIBE give_raise\n")[0].startswith("PROCEDURE")


def test_a_procedure_with_no_arguments(session):
    session.run("CREATE OR REPLACE PROCEDURE nothing IS BEGIN NULL; END;\n/\n")
    out = session.run("DESCRIBE nothing\n")
    assert out[0] == "PROCEDURE NOTHING"
    assert out[1].strip() == "(no arguments)"


def test_describe_works_on_a_unit_from_an_earlier_session(db_file):
    from conftest import Session
    first = Session(db_file)
    try:
        first.run("CREATE OR REPLACE FUNCTION doubled(n NUMBER) RETURN NUMBER IS\n"
                  "BEGIN RETURN n * 2; END;\n/\n")
    finally:
        first.interp.close()

    second = Session(db_file)
    try:
        out = second.run("DESCRIBE doubled\n")
        assert out[0] == "FUNCTION DOUBLED RETURN NUMBER"
    finally:
        second.interp.close()
