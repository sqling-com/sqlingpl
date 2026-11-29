"""%ROWTYPE: a record shaped like a table, a view or a cursor.

The field types are the column types, and they have to be applied to the
values as they arrive. SQLite has no DATE, so a DATE column comes back as
text; left uncoerced, a fetched record held a string that concatenated
perfectly well and formatted as nothing like a date.
"""

import pytest

SCHEMA = (
    "SET FEEDBACK OFF\n"
    "CREATE TABLE emp (id NUMBER(5), name VARCHAR2(10) NOT NULL,"
    " hired DATE DEFAULT SYSDATE, note VARCHAR2(3));\n"
    "INSERT INTO emp (id, name, hired, note) VALUES"
    " (1, 'ada', TO_DATE('2020-01-01','YYYY-MM-DD'), 'x');\n"
    "INSERT INTO emp (id, name, hired, note) VALUES"
    " (2, 'bob', TO_DATE('2021-02-02','YYYY-MM-DD'), 'y');\n"
    "CREATE VIEW v_emp AS SELECT id, name FROM emp;\nCOMMIT;\n")


@pytest.fixture
def emp(session):
    session.run(SCHEMA)
    return session


def value(session, body):
    out = session.run("SET SERVEROUTPUT ON\nDECLARE\n%s\n/\n" % body)
    return out[-1].strip() if out else ""


# ---------------------------------------------------------------------------
# Shape
# ---------------------------------------------------------------------------

def test_fields_start_null(emp):
    assert value(emp, "  r emp%ROWTYPE;\nBEGIN IF r.id IS NULL AND r.name IS NULL"
                      " THEN DBMS_OUTPUT.PUT_LINE('null'); END IF; END;") == "null"


def test_a_rowtype_does_not_inherit_not_null(emp):
    """%ROWTYPE takes the column's type, not its constraints."""
    assert value(emp, "  r emp%ROWTYPE;\nBEGIN r.name := NULL;"
                      " DBMS_OUTPUT.PUT_LINE('accepted'); END;") == "accepted"


def test_a_rowtype_does_not_inherit_the_column_default(emp):
    assert value(emp, "  r emp%ROWTYPE;\nBEGIN IF r.hired IS NULL THEN"
                      " DBMS_OUTPUT.PUT_LINE('null'); END IF; END;") == "null"


def test_field_names_are_case_insensitive(emp):
    assert value(emp, "  r emp%ROWTYPE;\nBEGIN SELECT * INTO r FROM emp WHERE id = 1;"
                      " DBMS_OUTPUT.PUT_LINE(r.NaMe); END;") == "ada"


def test_a_record_assigns_to_a_record_of_the_same_shape(emp):
    assert value(emp, "  a emp%ROWTYPE; b emp%ROWTYPE;\nBEGIN"
                      " SELECT * INTO a FROM emp WHERE id = 1; b := a;"
                      " DBMS_OUTPUT.PUT_LINE(b.name); END;") == "ada"


def test_a_field_can_be_anchored_with_type(emp):
    assert value(emp, "  r emp%ROWTYPE; v r.name%TYPE;\nBEGIN v := 'ok';"
                      " DBMS_OUTPUT.PUT_LINE(v); END;") == "ok"


def test_a_view_has_a_rowtype_too(emp):
    assert value(emp, "  r v_emp%ROWTYPE;\nBEGIN"
                      " SELECT * INTO r FROM v_emp WHERE id = 1;"
                      " DBMS_OUTPUT.PUT_LINE(r.name); END;") == "ada"


# ---------------------------------------------------------------------------
# The values arrive as their field's type, not as the database stored them
# ---------------------------------------------------------------------------

def test_select_into_a_record_gives_a_real_date(emp):
    assert value(emp, "  r emp%ROWTYPE;\nBEGIN SELECT * INTO r FROM emp WHERE id = 1;"
                      " DBMS_OUTPUT.PUT_LINE(TO_CHAR(r.hired, 'YYYY-MM-DD')); END;"
                      ) == "2020-01-01"


def test_date_arithmetic_works_on_a_fetched_record(emp):
    """The proof it is a DATE and not text that merely looks like one."""
    assert value(emp, "  r emp%ROWTYPE;\nBEGIN SELECT * INTO r FROM emp WHERE id = 1;"
                      " DBMS_OUTPUT.PUT_LINE(TO_CHAR(r.hired + 1, 'YYYY-MM-DD')); END;"
                      ) == "2020-01-02"


def test_bulk_collect_into_records_gives_real_dates(emp):
    assert value(emp, "  TYPE t IS TABLE OF emp%ROWTYPE INDEX BY PLS_INTEGER; rs t;\n"
                      "BEGIN SELECT * BULK COLLECT INTO rs FROM emp ORDER BY id;"
                      " DBMS_OUTPUT.PUT_LINE(TO_CHAR(rs(1).hired, 'YYYY-MM-DD')); END;"
                      ) == "2020-01-01"


# ---------------------------------------------------------------------------
# Cursors
# ---------------------------------------------------------------------------

def test_a_cursor_has_a_rowtype(emp):
    assert value(emp, "  CURSOR c IS SELECT id, name FROM emp ORDER BY id; r c%ROWTYPE;\n"
                      "BEGIN OPEN c; FETCH c INTO r; CLOSE c;"
                      " DBMS_OUTPUT.PUT_LINE(r.name); END;") == "ada"


def test_a_cursor_rowtype_takes_the_select_list_alias(emp):
    assert value(emp, "  CURSOR c IS SELECT name || '!' AS shout FROM emp WHERE id = 1;"
                      " r c%ROWTYPE;\nBEGIN OPEN c; FETCH c INTO r; CLOSE c;"
                      " DBMS_OUTPUT.PUT_LINE(r.shout); END;") == "ada!"


def test_a_for_loop_record_carries_the_columns(emp):
    assert value(emp, "  n NUMBER := 0;\nBEGIN"
                      " FOR r IN (SELECT id, name FROM emp ORDER BY id) LOOP"
                      " n := n + 1; EXIT WHEN n = 1; END LOOP;"
                      " DBMS_OUTPUT.PUT_LINE(n); END;") == "1"
