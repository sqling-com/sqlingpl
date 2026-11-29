"""Oracle's NUMBER is 38 significant digits wide.

Python's decimal module defaults to 28, and nothing here ever said otherwise,
so every result was computed to Oracle's width and then quietly rounded back
down -- which looks exactly like the arithmetic being wrong. These pin the
width, and the two builtins that need a quotient wider than the width to get
their answer right.
"""

import pytest


def value(session, expression):
    out = session.run("SET SERVEROUTPUT ON\nBEGIN DBMS_OUTPUT.PUT_LINE(%s);"
                      " END;\n/\n" % expression)
    return out[-1].strip()


@pytest.mark.parametrize("expression,expected", [
    # 38 significant digits, and the 38th is rounded rather than truncated.
    ("1/3", "0.33333333333333333333333333333333333333"),
    ("2/3", "0.66666666666666666666666666666666666667"),
    # 40 digits of product, rounded to 38 significant and written out in full
    # rather than in E notation, which is not how Oracle shows a number.
    ("12345678901234567890 * 98765432109876543210",
     "1219326311370217952237463801111263526900"),
    # Decimal, not binary: the reason NUMBER is a Decimal in the first place.
    ("0.1 + 0.2", "0.3"),
    # A whole result stays whole; normalize must not send it exponential.
    ("10 * 10", "100"),
])
def test_arithmetic_is_38_digits_wide(session, expression, expected):
    assert value(session, expression) == expected


def test_months_between_carries_the_full_fraction(session):
    """46/31 at 38 significant digits, trailing zero stripped."""
    got = value(session, "MONTHS_BETWEEN(TO_DATE('2020-03-15','YYYY-MM-DD'),"
                         " TO_DATE('2020-01-31','YYYY-MM-DD'))")
    assert got == "1.483870967741935483870967741935483871"


# ---------------------------------------------------------------------------
# MOD and REMAINDER need the whole part of a quotient. At a fixed 38 digits
# that part is not recoverable once the operands are long: MOD of a 38-digit
# number by 7 came back -987654322, which is not even in range for a
# remainder of 7.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("expression,expected", [
    ("MOD(11, 4)", "3"),
    ("MOD(-11, 4)", "-3"),            # sign follows the dividend, unlike Python
    ("MOD(11, -4)", "3"),
    ("MOD(10.5, 3)", "1.5"),
    ("MOD(5, 0)", "5"),               # Oracle returns the dividend, not an error
    ("MOD(12345678901234567890123456789012345678, 7)", "2"),
    ("REMAINDER(11, 4)", "-1"),       # rounds the quotient, so it can go negative
    ("REMAINDER(-11, 4)", "1"),
    ("REMAINDER(10, 4)", "2"),
])
def test_mod_and_remainder(session, expression, expected):
    assert value(session, expression) == expected


def test_the_global_decimal_context_is_left_alone(session):
    """We run inside other people's processes. Widening the global context
    would change their arithmetic too, so the width lives in a context of
    ours and is asked to do the sum."""
    import decimal
    before = decimal.getcontext().prec
    value(session, "1/3")
    assert decimal.getcontext().prec == before == 28


# ---------------------------------------------------------------------------
# NUMBER(*,s) -- Oracle's asterisk precision
# ---------------------------------------------------------------------------
#
# The asterisk means "the default precision", and the default is 38, which is
# also Oracle's maximum. Scripts carry it because DDL generated from the
# dictionary writes columns that way. Neither engine will parse the asterisk,
# so untranslated it reached the driver as a syntax error on the `*` and took
# the whole CREATE TABLE down with it.


def rewritten(session, sql):
    return session.interp.engine.rewrite_ddl_types(sql)


@pytest.mark.parametrize("written", [
    "NUMBER(*,2)",
    "NUMBER(*, 2)",
    "NUMBER ( * , 2 )",
    "NUMBER(*)",
    "NUMBER(*,0)",
    "NUMBER(*,-2)",                      # Oracle's negative scale
])
def test_the_asterisk_never_reaches_the_driver(session, written):
    out = rewritten(session, "CREATE TABLE t (a %s)" % written)
    assert "*" not in out
    assert "38" in out


def test_the_default_precision_is_38(session):
    """Not 10, not unbounded: Oracle's documented default."""
    assert "38,2" in rewritten(session, "CREATE TABLE t (a NUMBER(*,2))").replace(" ", "")


def test_a_written_precision_is_left_alone(session):
    """The asterisk pass must not touch a number that was spelled out."""
    out = rewritten(session, "CREATE TABLE t (a NUMBER(10,2))").replace(" ", "")
    assert "10,2" in out and "38" not in out


def test_a_table_can_be_created_with_it(session):
    session.run("CREATE TABLE star_money (id NUMBER(*), amt NUMBER(*,2));\n")
    session.run("INSERT INTO star_money VALUES (1, 7);\n")
    assert session.value("(SELECT amt FROM star_money WHERE id = 1)") == "7"


def test_it_behaves_exactly_like_a_written_precision(session):
    """Compared on one engine, so the engines' own rounding cancels out and
    what is left is whether the asterisk changed anything. It must not."""
    session.run("CREATE TABLE spelled (x NUMBER(38,2));\n"
                "CREATE TABLE starred (x NUMBER(*,2));\n"
                "INSERT INTO spelled VALUES (12.345);\n"
                "INSERT INTO starred VALUES (12.345);\n")
    assert (session.value("(SELECT x FROM starred)")
            == session.value("(SELECT x FROM spelled)"))


def test_an_added_column_can_use_it(session):
    """ALTER is rewritten by the same pass as CREATE."""
    session.run("CREATE TABLE grow (a NUMBER(5));\n")
    session.run("ALTER TABLE grow ADD (b NUMBER(*,3));\n")
    session.run("INSERT INTO grow (a, b) VALUES (1, 2.5);\n")
    assert session.value("(SELECT b FROM grow WHERE a = 1)") == "2.5"


def test_a_column_named_like_the_type_is_not_rewritten(session):
    """The pass runs on DDL text, so a string that merely looks like a type
    must be safe -- quoted text is skipped."""
    out = rewritten(session, "CREATE TABLE t (a VARCHAR2(30) DEFAULT 'NUMBER(*,2)')")
    assert "'NUMBER(*,2)'" in out
