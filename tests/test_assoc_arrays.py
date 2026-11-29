"""Associative arrays: INDEX BY BINARY_INTEGER, PLS_INTEGER and VARCHAR2.

These live in PL/SQL memory and never reach the database, so none of this is
the engine's doing -- the sparseness, the ordering of the keys and the
navigation methods are all the interpreter's own.
"""

import pytest

SCHEMA = ("SET FEEDBACK OFF\n"
          "CREATE TABLE emp (id NUMBER, name VARCHAR2(10), hired DATE);\n"
          "INSERT INTO emp VALUES (1,'ada',TO_DATE('2020-01-01','YYYY-MM-DD'));\n"
          "INSERT INTO emp VALUES (2,'bob',TO_DATE('2021-02-02','YYYY-MM-DD'));\n"
          "INSERT INTO emp VALUES (3,'cy', TO_DATE('2022-03-03','YYYY-MM-DD'));\n"
          "COMMIT;\n")

NUM = "  TYPE t IS TABLE OF NUMBER INDEX BY BINARY_INTEGER; a t;\n"
STR = "  TYPE t IS TABLE OF NUMBER INDEX BY VARCHAR2(20); a t;\n"


@pytest.fixture
def emp(session):
    session.run(SCHEMA)
    return session


def value(session, body):
    out = session.run("SET SERVEROUTPUT ON\nDECLARE\n%s\n/\n" % body)
    return out[-1].strip() if out else ""


# ---------------------------------------------------------------------------
# Sparseness and navigation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("expression,expected", [
    ("a.COUNT", "2"), ("a.FIRST", "10"), ("a.LAST", "20"),
    ("a.NEXT(10)", "20"), ("a.PRIOR(20)", "10"),
])
def test_navigation_over_a_sparse_array(session, expression, expected):
    assert value(session, NUM + "BEGIN a(10) := 1; a(20) := 2;"
                                " DBMS_OUTPUT.PUT_LINE(%s); END;" % expression) == expected


def test_an_empty_array_has_no_first_and_counts_zero(session):
    assert value(session, NUM + "BEGIN DBMS_OUTPUT.PUT_LINE(a.COUNT ||"
                                " CASE WHEN a.FIRST IS NULL THEN ':null' END); END;") == "0:null"


def test_next_past_the_last_is_null(session):
    assert value(session, NUM + "BEGIN a(10) := 1; IF a.NEXT(10) IS NULL THEN"
                                " DBMS_OUTPUT.PUT_LINE('null'); END IF; END;") == "null"


def test_subscripts_may_be_negative(session):
    assert value(session, NUM + "BEGIN a(-5) := 1; a(5) := 2;"
                                " DBMS_OUTPUT.PUT_LINE(a.FIRST || ':' || a.LAST); END;") == "-5:5"


def test_walking_with_next_visits_every_element(session):
    assert value(session, NUM + "  i BINARY_INTEGER; s VARCHAR2(50) := '';\n"
                                "BEGIN a(1):=1; a(5):=5; a(9):=9; i := a.FIRST;"
                                " WHILE i IS NOT NULL LOOP s := s || i || ',';"
                                " i := a.NEXT(i); END LOOP;"
                                " DBMS_OUTPUT.PUT_LINE(s); END;") == "1,5,9,"


# ---------------------------------------------------------------------------
# Holes: EXISTS asks, subscripting demands
# ---------------------------------------------------------------------------

def test_exists_on_a_hole_is_false_rather_than_an_error(session):
    assert value(session, NUM + "BEGIN a(1) := 1; IF NOT a.EXISTS(7) THEN"
                                " DBMS_OUTPUT.PUT_LINE('no'); END IF; END;") == "no"


def test_reading_a_hole_raises_no_data_found(session):
    assert value(session, NUM + "  v NUMBER;\nBEGIN a(1) := 1; v := a(7);"
                                "\nEXCEPTION WHEN NO_DATA_FOUND THEN"
                                " DBMS_OUTPUT.PUT_LINE(SQLCODE); END;") == "100"


@pytest.mark.parametrize("call,expected", [
    ("a.DELETE(1)", "2:2"),          # one element, leaving 2 and 3
    ("a.DELETE(1,2)", "1:3"),        # an inclusive range
])
def test_delete_removes_elements(session, call, expected):
    assert value(session, NUM + "BEGIN a(1):=1; a(2):=2; a(3):=3; %s;"
                                " DBMS_OUTPUT.PUT_LINE(a.COUNT || ':' || a.FIRST);"
                                " END;" % call) == expected


def test_delete_with_no_argument_empties_it(session):
    assert value(session, NUM + "BEGIN a(1):=1; a(2):=2; a.DELETE;"
                                " DBMS_OUTPUT.PUT_LINE(a.COUNT); END;") == "0"


def test_assignment_copies_rather_than_aliases(session):
    assert value(session, NUM + "  b t;\nBEGIN a(1) := 1; b := a; b(1) := 99;"
                                " DBMS_OUTPUT.PUT_LINE(a(1)); END;") == "1"


# ---------------------------------------------------------------------------
# String keys sort by character code, not by insertion or by number
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("keys,expected", [
    ("a('bob'):=1; a('ada'):=2", "ada"),      # not the first assigned
    ("a('a'):=1; a('Z'):=2", "Z"),            # 'Z' is code 90, 'a' is 97
    ("a('10'):=1; a('9'):=2", "10"),          # text order, not numeric
])
def test_string_keys_order_by_character_code(session, keys, expected):
    assert value(session, STR + "BEGIN %s;"
                                " DBMS_OUTPUT.PUT_LINE(a.FIRST); END;" % keys) == expected


def test_next_walks_string_keys_in_order(session):
    assert value(session, STR + "BEGIN a('c'):=3; a('a'):=1; a('b'):=2;"
                                " DBMS_OUTPUT.PUT_LINE(a.FIRST || a.NEXT('a')"
                                " || a.NEXT('b')); END;") == "abc"


# ---------------------------------------------------------------------------
# Elements that are records, and filling them from the database
# ---------------------------------------------------------------------------

def test_an_element_may_be_a_record(session):
    assert value(session, "  TYPE r IS RECORD (id NUMBER, name VARCHAR2(10));\n"
                          "  TYPE t IS TABLE OF r INDEX BY BINARY_INTEGER; a t; v r;\n"
                          "BEGIN v.id := 7; v.name := 'zed'; a(1) := v;"
                          " DBMS_OUTPUT.PUT_LINE(a(1).id || '=' || a(1).name); END;") == "7=zed"


def test_select_into_an_element_that_does_not_exist_yet(emp):
    """The element is created by being assigned to. Reading it first to see
    what it held reported NO_DATA_FOUND from a query that found its row."""
    assert value(emp, "  TYPE t IS TABLE OF VARCHAR2(10) INDEX BY BINARY_INTEGER; a t;\n"
                      "BEGIN SELECT name INTO a(1) FROM emp WHERE id = 1;"
                      " DBMS_OUTPUT.PUT_LINE(a(1)); END;") == "ada"


def test_select_into_a_record_element_uses_the_element_type(emp):
    assert value(emp, "  TYPE t IS TABLE OF emp%ROWTYPE INDEX BY BINARY_INTEGER; a t;\n"
                      "BEGIN SELECT * INTO a(1) FROM emp WHERE id = 1;"
                      " DBMS_OUTPUT.PUT_LINE(a(1).name || ' ' ||"
                      " TO_CHAR(a(1).hired, 'YYYY')); END;") == "ada 2020"


def test_a_query_that_really_finds_nothing_still_raises(emp):
    assert value(emp, "  TYPE t IS TABLE OF VARCHAR2(10) INDEX BY BINARY_INTEGER; a t;\n"
                      "BEGIN SELECT name INTO a(1) FROM emp WHERE id = 99;"
                      "\nEXCEPTION WHEN NO_DATA_FOUND THEN"
                      " DBMS_OUTPUT.PUT_LINE('raised'); END;") == "raised"


def test_bulk_collect_fills_from_one(emp):
    assert value(emp, "  TYPE t IS TABLE OF NUMBER INDEX BY BINARY_INTEGER; a t;\n"
                      "BEGIN SELECT id BULK COLLECT INTO a FROM emp ORDER BY id;"
                      " DBMS_OUTPUT.PUT_LINE(a.COUNT || ':' || a.FIRST || ':'"
                      " || a.LAST); END;") == "3:1:3"


def test_bulk_collect_of_records_keeps_the_field_types(emp):
    assert value(emp, "  TYPE t IS TABLE OF emp%ROWTYPE INDEX BY BINARY_INTEGER; a t;\n"
                      "BEGIN SELECT * BULK COLLECT INTO a FROM emp ORDER BY id;"
                      " DBMS_OUTPUT.PUT_LINE(a(2).name || ' ' ||"
                      " TO_CHAR(a(2).hired, 'YYYY')); END;") == "bob 2021"


def test_an_array_passes_to_a_subprogram(session):
    assert value(session, NUM + "  PROCEDURE p(x IN t) IS BEGIN"
                                " DBMS_OUTPUT.PUT_LINE(x.COUNT); END;\n"
                                "BEGIN a(1):=1; a(2):=2; p(a); END;") == "2"


# ---------------------------------------------------------------------------
# FORALL driven by a collection
#
# 1..COUNT only works on a dense array. An associative array is normally
# sparse, and a hole in that range is a subscript that does not exist, so
# INDICES OF is the form that actually fits the type.
# ---------------------------------------------------------------------------

def rows_after(session, fill, clause):
    """How many rows the FORALL inserted, and the range of values."""
    out = session.run(
        "SET SERVEROUTPUT ON\n"
        "DECLARE TYPE a IS TABLE OF NUMBER INDEX BY BINARY_INTEGER; x a;\n"
        "BEGIN %s FORALL i IN %s INSERT INTO t VALUES (x(i));\n"
        "  DBMS_OUTPUT.PUT_LINE((SELECT COUNT(*) || ':' ||"
        " NVL(TO_CHAR(MIN(n), 'FM99999'), '-') || '-' ||"
        " NVL(TO_CHAR(MAX(n), 'FM99999'), '-')"
        " FROM t));\n  ROLLBACK;\nEND;\n/\n" % (fill, clause))
    return out[-1].strip()


@pytest.fixture
def target(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE t (n NUMBER);\n")
    return session


def test_indices_of_walks_a_sparse_array(target):
    """1 and 9 are present; 2..8 are not, and are not visited."""
    assert rows_after(target, "x(1):=11; x(9):=19;", "INDICES OF x") == "2:11-19"


def test_the_range_form_still_works(target):
    assert rows_after(target, "x(1):=11; x(2):=12;", "1..2") == "2:11-12"


def test_indices_of_can_be_narrowed_with_between(target):
    """Only subscripts the array has *and* that fall in the range."""
    assert rows_after(target, "x(1):=11; x(5):=15; x(9):=19;",
                      "INDICES OF x BETWEEN 2 AND 8") == "1:15-15"


def test_between_matching_no_subscript_runs_nothing(target):
    assert rows_after(target, "x(1):=11; x(9):=19;",
                      "INDICES OF x BETWEEN 3 AND 4") == "0:---"


def test_values_of_uses_one_array_as_the_subscripts_of_another(target):
    out = target.run(
        "SET SERVEROUTPUT ON\n"
        "DECLARE TYPE k IS TABLE OF PLS_INTEGER INDEX BY BINARY_INTEGER; idx k;\n"
        "  TYPE a IS TABLE OF NUMBER INDEX BY BINARY_INTEGER; x a;\n"
        "BEGIN x(1):=11; x(2):=12; x(3):=13; idx(1):=1; idx(2):=3;\n"
        "  FORALL i IN VALUES OF idx INSERT INTO t VALUES (x(i));\n"
        "  DBMS_OUTPUT.PUT_LINE((SELECT COUNT(*) || ':' ||"
        " TO_CHAR(MIN(n), 'FM99999') || '-' || TO_CHAR(MAX(n), 'FM99999')"
        " FROM t));\n  ROLLBACK;\nEND;\n/\n")
    assert out[-1].strip() == "2:11-13"      # x(1) and x(3), not x(2)


def test_indices_of_a_string_keyed_array(target):
    """The loop index is the key, so it is a string here, not a number."""
    out = target.run(
        "SET SERVEROUTPUT ON\n"
        "DECLARE TYPE a IS TABLE OF NUMBER INDEX BY VARCHAR2(9); x a;\n"
        "BEGIN x('b') := 2; x('a') := 1;\n"
        "  FORALL i IN INDICES OF x INSERT INTO t VALUES (x(i));\n"
        "  DBMS_OUTPUT.PUT_LINE((SELECT COUNT(*) || ':' ||"
        " TO_CHAR(MIN(n), 'FM99999') FROM t));\n"
        "  ROLLBACK;\nEND;\n/\n")
    assert out[-1].strip() == "2:1"
