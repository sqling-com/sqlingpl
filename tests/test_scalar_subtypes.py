"""The integer subtypes and BOOLEAN.

PLS_INTEGER and BINARY_INTEGER are the same 32-bit type; SIMPLE_INTEGER is
that type with the overflow checking removed, which is the only reason to
choose it, so it wraps where the others raise. BOOLEAN is three-valued and
never implicitly numeric.
"""

import pytest


def value(session, body):
    out = session.run("SET SERVEROUTPUT ON\nDECLARE\n%s\n/\n" % body)
    return out[-1].strip() if out else ""


def code_of(session, body):
    """The SQLCODE a block raises, caught by an *enclosing* handler.

    It has to be enclosing: an exception raised in a declaration section is
    not catchable by that block's own EXCEPTION part -- the declarations are
    not inside its BEGIN -- so it propagates outwards. That is Oracle's rule
    and it is exactly where the out-of-range assignments here fail.
    """
    out = session.run("SET SERVEROUTPUT ON\nBEGIN\n  DECLARE\n%s\n"
                      "EXCEPTION WHEN OTHERS THEN"
                      " DBMS_OUTPUT.PUT_LINE(SQLCODE);\nEND;\n/\n" % body)
    return out[-1].strip() if out else ""


# ---------------------------------------------------------------------------
# Range
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["PLS_INTEGER", "BINARY_INTEGER"])
def test_the_32_bit_range_is_the_limit(session, name):
    assert value(session, "  v %s := 2147483647;\nBEGIN"
                          " DBMS_OUTPUT.PUT_LINE(v); END;" % name) == "2147483647"
    assert value(session, "  v %s := -2147483648;\nBEGIN"
                          " DBMS_OUTPUT.PUT_LINE(v); END;" % name) == "-2147483648"


@pytest.mark.parametrize("name", ["PLS_INTEGER", "BINARY_INTEGER"])
@pytest.mark.parametrize("literal", ["2147483648", "-2147483649"])
def test_out_of_range_is_a_value_error(session, name, literal):
    assert code_of(session, "  v %s := %s;\n  BEGIN NULL; END;"
                            % (name, literal)) == "-6502"


# ---------------------------------------------------------------------------
# Assignment rounds, it does not truncate, and ties go away from zero
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("literal,expected", [
    ("1.4", "1"), ("1.5", "2"), ("2.5", "3"), ("-1.5", "-2"), ("-2.5", "-3"),
])
def test_assignment_rounds_half_away_from_zero(session, literal, expected):
    assert value(session, "  v PLS_INTEGER := %s;\nBEGIN"
                          " DBMS_OUTPUT.PUT_LINE(v); END;" % literal) == expected


def test_a_division_assigned_to_an_integer_rounds(session):
    assert value(session, "  v PLS_INTEGER;\nBEGIN v := 7/2;"
                          " DBMS_OUTPUT.PUT_LINE(v); END;") == "4"


# ---------------------------------------------------------------------------
# SIMPLE_INTEGER wraps
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("start,step,expected", [
    ("2147483647", "+ 1", "-2147483648"),
    ("-2147483648", "- 1", "2147483647"),
    ("2147483647", "+ 3", "-2147483646"),
    ("5", "* 2", "10"),
])
def test_simple_integer_wraps_instead_of_raising(session, start, step, expected):
    assert value(session, "  v SIMPLE_INTEGER := %s;\nBEGIN v := v %s;"
                          " DBMS_OUTPUT.PUT_LINE(v); END;"
                          % (start, step)) == expected


def test_pls_integer_still_raises_where_simple_integer_wraps(session):
    assert code_of(session, "  v PLS_INTEGER := 2147483647;\n  BEGIN v := v + 1; END;") == "-6502"


@pytest.mark.parametrize("name,literal", [
    ("NATURAL", "-1"), ("POSITIVE", "0"), ("SIGNTYPE", "2"),
])
def test_the_constrained_subtypes_reject_what_they_exclude(session, name, literal):
    assert code_of(session, "  v %s := %s;\n  BEGIN NULL; END;"
                            % (name, literal)) == "-6502"


# ---------------------------------------------------------------------------
# BOOLEAN: three-valued, and not a number
# ---------------------------------------------------------------------------

def tri(session, expression):
    """TRUE / FALSE / NULL, told apart by which branch runs."""
    return value(session, "  b BOOLEAN;\nBEGIN b := %s;"
                          " IF b THEN DBMS_OUTPUT.PUT_LINE('TRUE');"
                          " ELSIF NOT b THEN DBMS_OUTPUT.PUT_LINE('FALSE');"
                          " ELSE DBMS_OUTPUT.PUT_LINE('NULL'); END IF; END;"
                          % expression)


@pytest.mark.parametrize("expression,expected", [
    ("TRUE AND NULL", "NULL"),
    ("FALSE AND NULL", "FALSE"),      # FALSE decides it; the NULL cannot rescue it
    ("NULL AND FALSE", "FALSE"),
    ("TRUE OR NULL", "TRUE"),         # TRUE decides it the same way
    ("NULL OR TRUE", "TRUE"),
    ("FALSE OR NULL", "NULL"),
    ("NOT NULL", "NULL"),
    ("(1 = 1)", "TRUE"),
    ("(1 = NULL)", "NULL"),           # a comparison with NULL is unknown
])
def test_three_valued_logic(session, expression, expected):
    assert tri(session, expression) == expected


def test_an_uninitialised_boolean_is_null(session):
    assert value(session, "  b BOOLEAN;\nBEGIN IF b IS NULL THEN"
                          " DBMS_OUTPUT.PUT_LINE('NULL'); END IF; END;") == "NULL"


@pytest.mark.parametrize("expression", ["FALSE AND boom", "TRUE OR boom"])
def test_the_operators_short_circuit(session, expression):
    """The right-hand side is not evaluated once the left has decided."""
    assert value(session,
                 "  FUNCTION boom RETURN BOOLEAN IS BEGIN"
                 " RAISE_APPLICATION_ERROR(-20001, 'evaluated'); END;\n"
                 "BEGIN IF %s THEN NULL; END IF;"
                 " DBMS_OUTPUT.PUT_LINE('skipped'); END;" % expression) == "skipped"


def test_boolean_is_not_implicitly_numeric(session):
    assert code_of(session, "  n NUMBER;\n  BEGIN n := TRUE + 1; END;") == "-6502"
