"""Built-in functions: strings, numbers, dates, conversion."""

import pytest

from sqlingpl.errors import PlsqlError


# ---------------------------------------------------------------------------
# Strings
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("expression,expected", [
    ("UPPER('abc')", "ABC"),
    ("LOWER('ABC')", "abc"),
    ("INITCAP('hello world')", "Hello World"),
    ("INITCAP('o''brien mc-leod')", "O'Brien Mc-Leod"),
    ("LENGTH('abcd')", "4"),
    ("LTRIM('  x  ')", "x  "),
    ("RTRIM('  x  ')", "  x"),
    ("TRIM('  x  ')", "x"),
    ("TRIM(LEADING '0' FROM '000123')", "123"),
    ("TRIM(TRAILING '0' FROM '12300')", "123"),
    ("LPAD('7', 3, '0')", "007"),
    ("RPAD('7', 3, '*')", "7**"),
    ("LPAD('abcdef', 3)", "abc"),
    ("REPLACE('banana', 'an', 'X')", "bXXa"),
    ("TRANSLATE('abcd', 'bd', 'XY')", "aXcY"),
    ("TRANSLATE('abcd', 'bd', 'X')", "aXc"),
    ("CONCAT('a', 'b')", "ab"),
    ("REVERSE('abc')", "cba"),
    ("ASCII('A')", "65"),
    ("CHR(65)", "A"),
    ("SOUNDEX('Robert')", "R163"),
])
def test_string_functions(session, expression, expected):
    assert session.value(expression) == expected


@pytest.mark.parametrize("expression,expected", [
    # Oracle's SUBSTR is 1-based; position 0 behaves like 1.
    ("SUBSTR('abcdef', 2, 3)", "bcd"),
    ("SUBSTR('abcdef', 1, 3)", "abc"),
    ("SUBSTR('abcdef', 0, 3)", "abc"),
    ("SUBSTR('abcdef', 3)", "cdef"),
    ("SUBSTR('abcdef', -2)", "ef"),
    ("SUBSTR('abcdef', -3, 2)", "de"),
])
def test_substr(session, expression, expected):
    assert session.value(expression) == expected


def test_substr_past_the_end_is_null(session):
    assert session.value("NVL(SUBSTR('abc', 9), 'null')") == "null"


def test_substr_zero_length_is_null(session):
    assert session.value("NVL(SUBSTR('abc', 1, 0), 'null')") == "null"


@pytest.mark.parametrize("expression,expected", [
    # INSTR returns 0, not -1, when there is no match.
    ("INSTR('corporate floor', 'or')", "2"),
    ("INSTR('corporate floor', 'or', 3)", "5"),
    ("INSTR('corporate floor', 'or', 1, 2)", "5"),
    ("INSTR('corporate floor', 'or', 1, 3)", "14"),
    ("INSTR('abc', 'z')", "0"),
    ("INSTR('corporate floor', 'or', -1)", "14"),
])
def test_instr(session, expression, expected):
    assert session.value(expression) == expected


def test_string_functions_propagate_null(session):
    for expression in ("UPPER(NULL)", "SUBSTR(NULL,1)", "LPAD(NULL,3)",
                       "LENGTH(NULL)", "REPLACE(NULL,'a','b')"):
        assert session.value("NVL(TO_CHAR(%s), 'null')" % expression) == "null"


def test_length_of_empty_string_is_null(session):
    assert session.value("NVL(TO_CHAR(LENGTH('')), 'null')") == "null"


# ---------------------------------------------------------------------------
# Regular expressions
# ---------------------------------------------------------------------------

def test_regexp_like(session):
    assert session.value(
        "CASE WHEN REGEXP_LIKE('abc123', '^[a-z]+[0-9]+$') THEN 'y' ELSE 'n' END") == "y"


def test_regexp_substr(session):
    assert session.value("REGEXP_SUBSTR('a1b22c333', '[0-9]+', 1, 2)") == "22"


def test_regexp_replace(session):
    assert session.value("REGEXP_REPLACE('a1b2', '[0-9]', '#')") == "a#b#"


def test_regexp_count(session):
    assert session.value("REGEXP_COUNT('a1b22c333', '[0-9]+')") == "3"


def test_posix_character_class(session):
    assert session.value("REGEXP_SUBSTR('ab12', '[[:digit:]]+')") == "12"


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("expression,expected", [
    ("ABS(-5)", "5"),
    ("CEIL(1.2)", "2"),
    ("CEIL(-1.2)", "-1"),
    ("FLOOR(1.8)", "1"),
    ("FLOOR(-1.2)", "-2"),
    ("ROUND(2.5)", "3"),
    ("ROUND(-2.5)", "-3"),
    ("ROUND(3.14159, 2)", "3.14"),
    ("ROUND(1234.5, -2)", "1200"),
    ("TRUNC(3.999)", "3"),
    ("TRUNC(3.999, 2)", "3.99"),
    ("TRUNC(-3.999)", "-3"),
    ("SIGN(-9)", "-1"),
    ("SIGN(0)", "0"),
    ("POWER(2, 10)", "1024"),
    ("SQRT(16)", "4"),
    ("GREATEST(3, 1, 4, 1, 5)", "5"),
    ("LEAST(3, 1, 4)", "1"),
    ("BITAND(12, 10)", "8"),
])
def test_numeric_functions(session, expression, expected):
    assert session.value(expression) == expected


@pytest.mark.parametrize("expression,expected", [
    # Oracle's MOD takes the sign of the dividend, unlike Python's %.
    ("MOD(11, 4)", "3"),
    ("MOD(-11, 4)", "-3"),
    ("MOD(11, -4)", "3"),
    ("MOD(11, 0)", "11"),            # Oracle returns the dividend, not an error
])
def test_mod(session, expression, expected):
    assert session.value(expression) == expected


def test_division_by_zero_raises(session):
    with pytest.raises(PlsqlError) as info:
        session.value("1 / 0")
    assert info.value.code == -1476


def test_greatest_with_null_is_null(session):
    assert session.value("NVL(TO_CHAR(GREATEST(1, NULL, 3)), 'null')") == "null"


# ---------------------------------------------------------------------------
# NULL handling
# ---------------------------------------------------------------------------

def test_nvl(session):
    assert session.value("NVL(NULL, 'd')") == "d"
    assert session.value("NVL('v', 'd')") == "v"


def test_nvl2(session):
    assert session.value("NVL2('x', 'has', 'none')") == "has"
    assert session.value("NVL2(NULL, 'has', 'none')") == "none"


def test_coalesce(session):
    assert session.value("COALESCE(NULL, NULL, 'third', 'fourth')") == "third"


def test_nullif(session):
    assert session.value("NVL(TO_CHAR(NULLIF(5, 5)), 'null')") == "null"
    assert session.value("NULLIF(5, 6)") == "5"


def test_decode(session):
    assert session.value("DECODE(2, 1, 'one', 2, 'two', 'other')") == "two"
    assert session.value("DECODE(9, 1, 'one', 'other')") == "other"


def test_decode_matches_null_to_null(session):
    # Unlike "=", DECODE treats NULL as equal to NULL.  This is why it survives
    # alongside CASE.
    assert session.value("DECODE(NULL, NULL, 'matched', 'not')") == "matched"


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

D = "TO_DATE('2024-03-05 14:30:00', 'YYYY-MM-DD HH24:MI:SS')"


@pytest.mark.parametrize("mask,expected", [
    ("YYYY-MM-DD", "2024-03-05"),
    ("DD/MM/YYYY", "05/03/2024"),
    ("HH24:MI:SS", "14:30:00"),
    ("HH:MI AM", "02:30 PM"),
    ("MON", "MAR"),
    ("Mon", "Mar"),
    ("Q", "1"),
    ("DY", "TUE"),
    ("FMDay", "Tuesday"),
    ("FMMonth DD, YYYY", "March 5, 2024"),
    ('"week "IW', "week 10"),
])
def test_to_char_date_masks(session, mask, expected):
    assert session.value("TO_CHAR(%s, '%s')" % (D, mask)) == expected


def test_default_date_format(session):
    """No mask means YYYY-MM-DD, not Oracle's NLS default DD-MON-RR."""
    assert session.value("TO_CHAR(TO_DATE('2024-03-05','YYYY-MM-DD'))") == "2024-03-05"


def test_unmasked_to_date_still_reads_oracles_default(session):
    """Code written for DD-MON-RR keeps parsing."""
    assert session.value("TO_CHAR(TO_DATE('05-MAR-24'), 'YYYY-MM-DD')") == "2024-03-05"


def test_to_date_round_trip(session):
    assert session.value(
        "TO_CHAR(TO_DATE('05-MAR-2024', 'DD-MON-YYYY'), 'YYYY-MM-DD')") == "2024-03-05"


def test_rr_year_pivot(session):
    # RR: 00-49 is 20xx, 50-99 is 19xx.
    assert session.value("TO_CHAR(TO_DATE('01-JAN-49','DD-MON-RR'),'YYYY')") == "2049"
    assert session.value("TO_CHAR(TO_DATE('01-JAN-50','DD-MON-RR'),'YYYY')") == "1950"


def test_add_months_clamps_to_month_end(session):
    assert session.value(
        "TO_CHAR(ADD_MONTHS(TO_DATE('2024-01-31','YYYY-MM-DD'), 1),'YYYY-MM-DD')"
    ) == "2024-02-29"


def test_add_months_backwards(session):
    assert session.value(
        "TO_CHAR(ADD_MONTHS(TO_DATE('2024-03-15','YYYY-MM-DD'), -2),'YYYY-MM-DD')"
    ) == "2024-01-15"


def test_last_day(session):
    assert session.value(
        "TO_CHAR(LAST_DAY(TO_DATE('2024-02-10','YYYY-MM-DD')),'YYYY-MM-DD')"
    ) == "2024-02-29"


def test_months_between(session):
    assert session.value(
        "MONTHS_BETWEEN(TO_DATE('2024-06-15','YYYY-MM-DD'),"
        "               TO_DATE('2024-03-15','YYYY-MM-DD'))") == "3"


def test_next_day(session):
    assert session.value(
        "TO_CHAR(NEXT_DAY(TO_DATE('2024-03-05','YYYY-MM-DD'),'FRIDAY'),'YYYY-MM-DD')"
    ) == "2024-03-08"


def test_trunc_date(session):
    assert session.value("TO_CHAR(TRUNC(%s, 'MM'), 'YYYY-MM-DD HH24:MI')" % D) \
        == "2024-03-01 00:00"


def test_extract(session):
    assert session.value("EXTRACT(YEAR FROM %s)" % D) == "2024"
    assert session.value("EXTRACT(MONTH FROM %s)" % D) == "3"


def test_date_plus_number_is_days(session):
    assert session.value(
        "TO_CHAR(TO_DATE('2024-03-05','YYYY-MM-DD') + 10, 'YYYY-MM-DD')"
    ) == "2024-03-15"


def test_date_minus_date_is_a_day_count(session):
    assert session.value(
        "TO_DATE('2024-03-15','YYYY-MM-DD') - TO_DATE('2024-03-05','YYYY-MM-DD')"
    ) == "10"


def test_date_literal(session):
    assert session.value("TO_CHAR(DATE '2024-03-05', 'YYYY-MM-DD')") == "2024-03-05"


# ---------------------------------------------------------------------------
# Number formatting
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("expression,expected", [
    ("TO_CHAR(1234.5, '9999.99')", " 1234.50"),
    ("TO_CHAR(1234.5, 'FM9999.99')", "1234.5"),
    ("TO_CHAR(1234.5, 'FM9999.00')", "1234.50"),
    ("TO_CHAR(7, 'FM0999')", "0007"),
    ("TO_CHAR(1234567, '999,999,999')", "   1,234,567"),
    ("TO_CHAR(7, '0999')", " 0007"),
    ("TO_CHAR(-42, 'FM9999MI')", "42-"),
    ("TO_CHAR(0.5, 'FM0.99')", "0.5"),
    ("TO_CHAR(14, 'FMRN')", "XIV"),
])
def test_to_char_number_masks(session, expression, expected):
    assert session.value(expression) == expected


@pytest.mark.parametrize("expression,expected", [
    ("TO_CHAR(1234)", "1234"),
    ("TO_CHAR(-1234)", "-1234"),
    ("TO_CHAR(0)", "0"),
    ("TO_CHAR(1234.50)", "1234.5"),
    # The leading zero is kept, which Oracle's own default conversion drops.
    # A deliberate departure: ".5" in the middle of a line of output reads as
    # punctuation. See number_to_string.
    ("TO_CHAR(0.5)", "0.5"),
    ("TO_CHAR(-0.5)", "-0.5"),
])
def test_to_char_without_a_mask_pads_nothing(session, expression, expected):
    """Oracle converts to "a VARCHAR2 value exactly long enough to hold its
    significant digits".  The blank belongs to the masked form, where it is
    the sign position; one here put a stray space in every concatenation."""
    assert session.value(expression) == expected


def test_the_masked_form_still_reserves_the_sign_position(session):
    """The two must not be confused: '9999' pads and FM removes it."""
    assert session.value("'[' || TO_CHAR(1234, '9999') || ']'") == "[ 1234]"
    assert session.value("'[' || TO_CHAR(1234, 'FM9999') || ']'") == "[1234]"
    assert session.value("'[' || TO_CHAR(1234) || ']'") == "[1234]"


def test_to_char_pads_nothing_in_sql_either(session):
    """Two implementations, one rule -- the SQL function and the PL/SQL
    builtin both go through the same format model."""
    session.run("SET FEEDBACK OFF\n")
    rows = session.run("SELECT '[' || TO_CHAR(1234) || ']' AS t FROM dual;\n")
    assert "[1234]" in [line for line in rows if line.startswith("|")][-1]


def test_to_number(session):
    assert session.value("TO_NUMBER('1234.5')") == "1234.5"
    assert session.value("TO_NUMBER('1,234.50', '9,999.99')") == "1234.5"


def test_to_number_on_garbage_raises(session):
    """In PL/SQL it is VALUE_ERROR (ORA-06502) -- checked against Oracle 23ai; SQL's
    TO_NUMBER raises INVALID_NUMBER (ORA-01722) instead."""
    with pytest.raises(PlsqlError) as info:
        session.value("TO_NUMBER('not a number')")
    assert info.value.code == -6502


def test_implicit_string_to_number(session):
    assert session.value("'10' + 5") == "15"


def test_implicit_bad_string_to_number_raises(session):
    with pytest.raises(PlsqlError) as info:
        session.block("v := 'abc' + 1;", "v NUMBER;")
    assert info.value.code == -1722


# ---------------------------------------------------------------------------
# Supplied packages
# ---------------------------------------------------------------------------

def test_dbms_output_put_and_new_line(session):
    out = session.block("""
        DBMS_OUTPUT.PUT('a');
        DBMS_OUTPUT.PUT('b');
        DBMS_OUTPUT.NEW_LINE;
        DBMS_OUTPUT.PUT_LINE('c');
    """)
    assert out == ["ab", "c"]


def test_dbms_output_of_null_is_a_blank_line(session):
    assert session.block("DBMS_OUTPUT.PUT_LINE(NULL);") == [""]


def test_dbms_output_disable(session):
    out = session.block("""
        DBMS_OUTPUT.DISABLE;
        DBMS_OUTPUT.PUT_LINE('hidden');
    """)
    assert out == []


def test_dbms_random_value_is_in_range(session):
    out = session.block("""
        v := DBMS_RANDOM.VALUE(1, 10);
        IF v >= 1 AND v <= 10 THEN DBMS_OUTPUT.PUT_LINE('in range'); END IF;
    """, "v NUMBER;")
    assert out == ["in range"]


def test_dbms_random_seed_is_reproducible(session):
    first = session.block("DBMS_RANDOM.SEED(42); "
                          "DBMS_OUTPUT.PUT_LINE(DBMS_RANDOM.VALUE);")
    second = session.block("DBMS_RANDOM.SEED(42); "
                           "DBMS_OUTPUT.PUT_LINE(DBMS_RANDOM.VALUE);")
    assert first == second


def test_calling_put_line_as_a_function_is_rejected(session):
    with pytest.raises(PlsqlError):
        session.block("v := DBMS_OUTPUT.PUT_LINE('x');", "v NUMBER;")


# ---------------------------------------------------------------------------
# Oracle functions neither engine supplies
# ---------------------------------------------------------------------------

def scalar(session, expression):
    """The value of a one-column SELECT, as text."""
    rows = session.run("SET FEEDBACK OFF\nSELECT %s AS r FROM dual;\n"
                       % expression)
    return [line for line in rows if line.startswith("|")][-1].strip("| ").strip()


@pytest.mark.parametrize("expression,expected", [
    ("CHR(65)", "A"),
    ("ASCII('A')", "65"),
    ("BITAND(12, 10)", "8"),
    ("REGEXP_INSTR('abc123', '[0-9]+')", "4"),
    ("REGEXP_INSTR('abc', '[0-9]+')", "0"),
    ("REGEXP_COUNT('a1b2c3', '[0-9]')", "3"),
    ("REMAINDER(10, 3)", "1"),
    ("NANVL(5, 0)", "5"),
    ("WIDTH_BUCKET(5, 1, 10, 2)", "1"),
    ("LENGTHB('abc')", "3"),
    ("SUBSTRB('abcdef', 2, 3)", "bcd"),
    ("VSIZE('abc')", "3"),
    ("GREATEST(1, 5, 3)", "5"),
    ("LEAST(1, 5, 3)", "1"),
])
def test_scalar_functions(session, expression, expected):
    assert scalar(session, expression) == expected


def test_remainder_rounds_half_to_even_where_mod_truncates(session):
    """REMAINDER(11,3) is -1 in Oracle; MOD(11,3) is 2."""
    assert scalar(session, "REMAINDER(11, 3)") == "-1"
    assert scalar(session, "MOD(11, 3)") == "2"


def test_next_day_finds_the_following_weekday(session):
    """Strictly after: the 19th is the Friday following Monday the 15th."""
    assert scalar(session, "TO_CHAR(NEXT_DAY(TO_DATE('2024-01-15',"
                           "'YYYY-MM-DD'), 'FRIDAY'), 'YYYY-MM-DD')") \
        == "2024-01-19"


def test_next_day_from_that_weekday_moves_a_week(session):
    assert scalar(session, "TO_CHAR(NEXT_DAY(TO_DATE('2024-01-19',"
                           "'YYYY-MM-DD'), 'FRIDAY'), 'YYYY-MM-DD')") \
        == "2024-01-26"


@pytest.mark.parametrize("date,mask,expected", [
    ("2024-01-20", "MM", "2024-02-01"),        # past the 15th, rounds up
    ("2024-01-10", "MM", "2024-01-01"),
    ("2024-08-01", "YYYY", "2025-01-01"),      # past midyear
    ("2024-03-01", "YYYY", "2024-01-01"),
])
def test_round_on_a_date(session, date, mask, expected):
    got = scalar(session, "TO_CHAR(ROUND(TO_DATE('%s','YYYY-MM-DD'),'%s'),"
                          "'YYYY-MM-DD')" % (date, mask))
    assert got == expected


def test_round_on_a_number_is_untouched(session):
    """The rewrite must tell a format model from a digit count."""
    assert scalar(session, "ROUND(3.456, 2)") == "3.46"
    assert scalar(session, "ROUND(3.456)") == "3"


def test_sys_context_reports_the_session_user(session):
    assert scalar(session, "SYS_CONTEXT('USERENV', 'SESSION_USER')") == \
        scalar(session, "USER")


def test_ora_hash_is_stable_and_bounded(session):
    first = scalar(session, "ORA_HASH('x', 100)")
    assert first == scalar(session, "ORA_HASH('x', 100)")
    assert 0 <= int(first) <= 100


def test_current_timestamp_works(session):
    """On DuckDB this reached a timezone-aware builtin that needs pytz."""
    assert len(scalar(session, "TO_CHAR(CURRENT_TIMESTAMP, 'YYYY')")) == 4
    assert len(scalar(session, "TO_CHAR(LOCALTIMESTAMP, 'YYYY')")) == 4


def test_one_argument_to_char_in_sql(session):
    """The SQL path, not only PL/SQL: what a form's WHERE clause runs."""
    out = session.run("SELECT TO_CHAR(12.50) a, TO_CHAR(100) b, "
                      "TO_CHAR(DATE '2026-01-05') c FROM dual;")
    assert "| 12.5 | 100 | 2026-01-05 |" in out


def test_to_number_on_garbage_in_sql_is_ora_01722():
    """Oracle, checked against 23ai: in a SQL statement -- a SELECT ... INTO in PL/SQL
    included -- TO_NUMBER of text that is not a number is ORA-01722 (INVALID_NUMBER); in a
    PL/SQL expression it is ORA-06502 (above).  NULL and '' still convert to NULL."""
    from sqlingpl import Interpreter
    i = Interpreter(database=":memory:", capture_output=True)
    with pytest.raises(PlsqlError) as info:
        i.engine.execute(*i.engine.prepare("SELECT TO_NUMBER('abc') FROM dual", lambda n: (False, None)), fetch=True)
    assert info.value.code == -1722
    with pytest.raises(PlsqlError) as info:
        i.run_source("DECLARE n NUMBER; BEGIN SELECT TO_NUMBER('abc') INTO n FROM dual; END;\n/")
    assert info.value.code == -1722
    i.run_source("SET SERVEROUTPUT ON\nDECLARE n NUMBER; BEGIN SELECT TO_NUMBER('abc') INTO n FROM dual;\n"
                 "EXCEPTION WHEN INVALID_NUMBER THEN DBMS_OUTPUT.PUT_LINE('caught'); END;\n/")
    assert i.take_output() == ["caught"]
    rows = i.engine.execute(*i.engine.prepare("SELECT TO_NUMBER(''), TO_NUMBER(NULL), TO_NUMBER('7') FROM dual",
                                              lambda n: (False, None)), fetch=True).rows
    assert rows[0][:2] == (None, None) and int(rows[0][2]) == 7


def test_mariadb_null_ordering_sorts_an_aggregate_alias_by_its_expression():
    # MariaDB rejects ``payroll IS NULL`` when payroll is SUM(...) AS payroll.
    from sqlingpl.sql_engine import rewrite_oracle_null_ordering
    sql = rewrite_oracle_null_ordering(
        "SELECT d.name, SUM(e.sal) AS payroll FROM emp e GROUP BY d.name ORDER BY payroll DESC, name",
        spell=False)
    assert "ORDER BY (SUM(e.sal)) IS NULL DESC, payroll DESC, (name) IS NULL, name" in sql


def test_conversion_error_forms_in_plsql_and_sql():
    """Oracle 12.2's DEFAULT ... ON CONVERSION ERROR and VALIDATE_CONVERSION, checked
    against 23ai (tests/oracle_diff/conversion.*): PL/SQL converts the default only when
    it is needed, SQL converts a literal one up front."""
    from sqlingpl import Interpreter
    i = Interpreter(database=":memory:", capture_output=True)
    i.run_source("SET SERVEROUTPUT ON\nBEGIN\n"
                 "  DBMS_OUTPUT.PUT_LINE(TO_NUMBER('abc' DEFAULT -1 ON CONVERSION ERROR));\n"
                 "  DBMS_OUTPUT.PUT_LINE(VALIDATE_CONVERSION('abc' AS NUMBER) || VALIDATE_CONVERSION('7' AS NUMBER)"
                 " || VALIDATE_CONVERSION(NULL AS DATE) || VALIDATE_CONVERSION('2024-02-30' AS DATE, 'YYYY-MM-DD'));\n"
                 "  DBMS_OUTPUT.PUT_LINE(TO_NUMBER('12' DEFAULT 'zz' ON CONVERSION ERROR));\n"
                 "  DBMS_OUTPUT.PUT_LINE(NVL(TO_CHAR(CAST('q' AS NUMBER DEFAULT NULL ON CONVERSION ERROR)), 'null'));\n"
                 "END;\n/")
    assert i.take_output() == ["-1", "0110", "12", "null"]

    def query(sql):
        return i.engine.execute(*i.engine.prepare(sql, lambda n: (False, None)), fetch=True).rows[0]
    row = query("SELECT TO_NUMBER('x1,234' DEFAULT '7' ON CONVERSION ERROR, '9,999.9'),"
                " VALIDATE_CONVERSION('1,234' AS NUMBER), VALIDATE_CONVERSION('1,234' AS NUMBER, '9,999'),"
                " TO_NUMBER(NULL DEFAULT -1 ON CONVERSION ERROR) FROM dual")
    assert (int(row[0]), row[1], row[2], row[3]) == (7, 0, 1, None)
    with pytest.raises(PlsqlError) as info:
        query("SELECT TO_NUMBER('12' DEFAULT 'zz' ON CONVERSION ERROR) FROM dual")
    assert info.value.code == -1722


def test_to_number_without_a_mask_takes_no_group_separator():
    # Oracle: TO_NUMBER('1,234') is ORA-01722 in SQL, VALUE_ERROR in PL/SQL.
    from sqlingpl import formats
    assert formats.parse_number("1,234") is formats._INVALID
    assert formats.parse_number("1,234", "9,999") == 1234
    assert formats.parse_number("NaN") is formats._INVALID
    assert formats.parse_number(" 12 ") == 12


def test_call_specifications_are_stored_reported_and_refused_when_called():
    """AS LANGUAGE JAVA / C, EXTERNAL and MLE LANGUAGE JAVASCRIPT bodies are code in another
    language: the unit is stored (a script goes on), CREATE warns, and a call fails --
    ORA-29538 for Java, as Oracle says when it has no JVM; PLS-00999 otherwise."""
    from sqlingpl import Interpreter
    i = Interpreter(database=":memory:", capture_output=True)
    i.run_source(
        "CREATE OR REPLACE FUNCTION jfn(s VARCHAR2) RETURN VARCHAR2 AS LANGUAGE JAVA NAME 'U.f(java.lang.String) return java.lang.String';\n/\n"
        "CREATE OR REPLACE PROCEDURE xproc(n NUMBER) IS EXTERNAL NAME \"c_proc\" LIBRARY mylib;\n/\n"
        "CREATE OR REPLACE FUNCTION js(a VARCHAR2) RETURN VARCHAR2 AS MLE LANGUAGE JAVASCRIPT {{\n"
        "  // it's JavaScript\n  return `hi ${a}`;\n}};\n/\n"
        "CREATE OR REPLACE PACKAGE p AS FUNCTION f RETURN NUMBER; FUNCTION g RETURN NUMBER; END;\n/\n"
        "CREATE OR REPLACE PACKAGE BODY p AS\n"
        "  FUNCTION f RETURN NUMBER AS LANGUAGE C NAME \"f\" LIBRARY lib;\n"
        "  FUNCTION g RETURN NUMBER IS BEGIN RETURN 7; END;\nEND;\n/\n")
    out = "\n".join(i.take_output())
    for name in ("JFN is a Java", "XPROC is an external C", "JS is a JavaScript", "P.F is an external C"):
        assert name in out
    assert out.count("Warning:") == 4
    i.run_source("SET SERVEROUTPUT ON\nBEGIN DBMS_OUTPUT.PUT_LINE(p.g); END;\n/")
    assert i.take_output()[-1] == "7"
    for call, code in (("DBMS_OUTPUT.PUT_LINE(jfn('x'));", -29538), ("xproc(1);", -6550),
                       ("DBMS_OUTPUT.PUT_LINE(p.f);", -6550)):
        with pytest.raises(PlsqlError) as info:
            i.run_source("BEGIN %s END;\n/" % call)
        assert info.value.code == code
