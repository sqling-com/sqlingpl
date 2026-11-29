"""Core language: expressions, control flow, types, scoping."""

import pytest

from sqlingpl.errors import PlsqlError, PlsqlSyntaxError


# ---------------------------------------------------------------------------
# Literals and expressions
# ---------------------------------------------------------------------------

def test_number_is_decimal_not_float(session):
    # The whole point of representing NUMBER as Decimal: this is .3, not
    # .30000000000000004.
    assert session.value("0.1 + 0.2") == "0.3"


def test_number_default_formatting(session):
    assert session.value("100") == "100"
    assert session.value("1.50") == "1.5"
    # The leading zero is kept, unlike Oracle's own default conversion --
    # see number_to_string for why.
    assert session.value("-0.25") == "-0.25"
    assert session.value("1/4") == "0.25"


def test_string_literal_escaping(session):
    assert session.value("'it''s here'") == "it's here"


def test_alternative_quoting(session):
    assert session.value("q'[don't {quote} me]'") == "don't {quote} me"
    assert session.value("q'{a'b}'") == "a'b"


def test_q_string_in_passthrough_sql(session):
    """A q-string in raw SQL -- the shape that didn't reach the engine
    at all before the rewriter: neither SQLite nor DuckDB knows the
    ``q'[...]'`` form, so it is converted to ``'...'`` with embedded
    apostrophes doubled on the way."""
    out = session.run("SELECT q'[don't quote me]' AS s FROM dual;\n")
    assert any("don't quote me" in line for line in out)


def test_q_string_paired_delimiters(session):
    out = session.run("SELECT q'(a ' b)' AS s FROM dual;\n")
    assert any("a ' b" in line for line in out)
    out = session.run("SELECT q'<it's>' AS s FROM dual;\n")
    assert any("it's" in line for line in out)


def test_q_string_in_a_dml(session):
    session.run("CREATE TABLE lines (txt VARCHAR2(100));\n"
                "INSERT INTO lines VALUES (q'<a 'quote'-rich value>');\n"
                "COMMIT;\n")
    out = session.run("SELECT txt FROM lines "
                      "WHERE txt = q'!a 'quote'-rich value!';\n")
    assert any("quote" in line for line in out)


def test_a_column_ending_in_q_is_not_a_q_string(session):
    """A bare ``q`` not followed by ``'`` is a plain identifier."""
    session.run("CREATE TABLE emp_q (emp_q VARCHAR2(10));\n"
                "INSERT INTO emp_q VALUES ('kept');\nCOMMIT;\n")
    out = session.run("SELECT emp_q FROM emp_q;\n")
    assert any("kept" in line for line in out)


def test_concatenation_ignores_null(session):
    assert session.value("'a' || NULL || 'b'") == "ab"


def test_arithmetic_and_precedence(session):
    assert session.value("2 + 3 * 4") == "14"
    assert session.value("(2 + 3) * 4") == "20"
    assert session.value("2 ** 3 ** 2") == "512"        # right-associative
    assert session.value("-2 ** 2") == "-4"


def test_integer_division_is_exact(session):
    assert session.value("10 / 4") == "2.5"


def test_comparison_and_between(session):
    assert session.value("CASE WHEN 5 BETWEEN 1 AND 10 THEN 'y' ELSE 'n' END") == "y"
    assert session.value("CASE WHEN 5 NOT BETWEEN 1 AND 3 THEN 'y' ELSE 'n' END") == "y"


def test_like(session):
    assert session.value("CASE WHEN 'abcdef' LIKE 'abc%' THEN 'y' END") == "y"
    assert session.value("CASE WHEN 'abc' LIKE 'a_c' THEN 'y' END") == "y"
    assert session.value("CASE WHEN 'a%c' LIKE 'a\\%c' ESCAPE '\\' THEN 'y' END") == "y"


# ---------------------------------------------------------------------------
# Three-valued logic
# ---------------------------------------------------------------------------

def test_null_equality_is_null(session):
    lines = session.block("""
        IF NULL = NULL THEN DBMS_OUTPUT.PUT_LINE('true');
        ELSIF NULL <> NULL THEN DBMS_OUTPUT.PUT_LINE('false');
        ELSE DBMS_OUTPUT.PUT_LINE('neither');
        END IF;
    """)
    assert lines == ["neither"]


def test_is_null(session):
    assert session.value("CASE WHEN NULL IS NULL THEN 'y' ELSE 'n' END") == "y"
    assert session.value("CASE WHEN 1 IS NOT NULL THEN 'y' ELSE 'n' END") == "y"


def test_not_null_is_null(session):
    lines = session.block("""
        IF NOT (NULL = 1) THEN DBMS_OUTPUT.PUT_LINE('true');
        ELSE DBMS_OUTPUT.PUT_LINE('not true');
        END IF;
    """)
    assert lines == ["not true"]


def test_and_short_circuits_on_false(session):
    # FALSE AND NULL is FALSE, not NULL.
    lines = session.block("""
        IF (1 = 2) AND (NULL = NULL) THEN DBMS_OUTPUT.PUT_LINE('t');
        ELSIF NOT ((1 = 2) AND (NULL = NULL)) THEN DBMS_OUTPUT.PUT_LINE('f');
        ELSE DBMS_OUTPUT.PUT_LINE('null');
        END IF;
    """)
    assert lines == ["f"]


def test_or_short_circuits_on_true(session):
    lines = session.block("""
        IF (1 = 1) OR (NULL = NULL) THEN DBMS_OUTPUT.PUT_LINE('t'); END IF;
    """)
    assert lines == ["t"]


def test_not_in_with_null_is_never_true(session):
    # The classic trap: x NOT IN (list containing NULL) is NULL, so the IF
    # does not fire.
    lines = session.block("""
        IF 2 NOT IN (1, NULL) THEN DBMS_OUTPUT.PUT_LINE('fired');
        ELSE DBMS_OUTPUT.PUT_LINE('did not fire');
        END IF;
    """)
    assert lines == ["did not fire"]


def test_in_still_matches(session):
    assert session.value("CASE WHEN 1 IN (1, NULL) THEN 'y' ELSE 'n' END") == "y"


# ---------------------------------------------------------------------------
# Declarations and types
# ---------------------------------------------------------------------------

def test_declaration_with_default(session):
    assert session.value("v", "v NUMBER := 42;") == "42"


def test_constant_cannot_be_assigned(session):
    with pytest.raises(PlsqlError) as info:
        session.block("c := 2;", "c CONSTANT NUMBER := 1;")
    assert "assignment target" in str(info.value)


def test_not_null_rejects_null(session):
    with pytest.raises(PlsqlError) as info:
        session.block("v := NULL;", "v NUMBER NOT NULL := 1;")
    assert info.value.code == -6502


def test_varchar2_length_is_enforced(session):
    with pytest.raises(PlsqlError) as info:
        session.block("v := 'abcdef';", "v VARCHAR2(3);")
    assert info.value.code == -6502


def test_number_scale_rounds(session):
    assert session.value("v", "v NUMBER(10,2) := 3.14159;") == "3.14"


def test_pls_integer_range(session):
    with pytest.raises(PlsqlError):
        session.block("v := 3000000000;", "v PLS_INTEGER;")


def test_boolean_type(session):
    assert session.value("CASE WHEN b THEN 'y' ELSE 'n' END", "b BOOLEAN := TRUE;") == "y"


def test_boolean_is_not_numeric(session):
    with pytest.raises(PlsqlError):
        session.block("n := b;", "b BOOLEAN := TRUE;\n  n NUMBER;")


def test_subtype(session):
    assert session.value("v", "SUBTYPE money IS NUMBER(8,2);\n  v money := 1.005;") == "1.01"


def test_type_anchoring_to_a_variable(session):
    assert session.value("b", "a VARCHAR2(5) := 'hi';\n  b a%TYPE := a || '!';") == "hi!"


def test_empty_string_is_null(session):
    lines = session.block("""
        IF '' IS NULL THEN DBMS_OUTPUT.PUT_LINE('empty is null'); END IF;
    """)
    assert lines == ["empty is null"]


# ---------------------------------------------------------------------------
# Control flow
# ---------------------------------------------------------------------------

def test_if_elsif_else(session):
    out = session.block("""
        FOR i IN 1 .. 3 LOOP
          IF i = 1 THEN DBMS_OUTPUT.PUT_LINE('one');
          ELSIF i = 2 THEN DBMS_OUTPUT.PUT_LINE('two');
          ELSE DBMS_OUTPUT.PUT_LINE('other');
          END IF;
        END LOOP;
    """)
    assert out == ["one", "two", "other"]


def test_for_loop_reverse(session):
    out = session.block("FOR i IN REVERSE 1 .. 3 LOOP "
                        "DBMS_OUTPUT.PUT_LINE(i); END LOOP;")
    assert out == ["3", "2", "1"]


def test_for_loop_index_is_read_only(session):
    with pytest.raises(PlsqlError):
        session.block("FOR i IN 1 .. 3 LOOP i := 9; END LOOP;")


def test_for_loop_index_is_scoped_to_the_loop(session):
    with pytest.raises(PlsqlError) as info:
        session.block("FOR i IN 1 .. 3 LOOP NULL; END LOOP;\n"
                      "  DBMS_OUTPUT.PUT_LINE(i);")
    assert "must be declared" in str(info.value)


def test_empty_range_does_not_execute(session):
    out = session.block("FOR i IN 3 .. 1 LOOP DBMS_OUTPUT.PUT_LINE('no'); END LOOP;")
    assert out == []


def test_while_loop(session):
    out = session.block("WHILE n < 3 LOOP n := n + 1; "
                        "DBMS_OUTPUT.PUT_LINE(n); END LOOP;", "n NUMBER := 0;")
    assert out == ["1", "2", "3"]


def test_basic_loop_with_exit_when(session):
    out = session.block("LOOP n := n + 1; EXIT WHEN n = 3; END LOOP;"
                        "DBMS_OUTPUT.PUT_LINE(n);", "n NUMBER := 0;")
    assert out == ["3"]


def test_continue(session):
    out = session.block("FOR i IN 1 .. 4 LOOP CONTINUE WHEN i = 2; "
                        "DBMS_OUTPUT.PUT_LINE(i); END LOOP;")
    assert out == ["1", "3", "4"]


def test_labelled_exit_leaves_the_outer_loop(session):
    out = session.block("""
        <<outer>>
        FOR i IN 1 .. 3 LOOP
          FOR j IN 1 .. 3 LOOP
            EXIT outer WHEN i = 2;
            DBMS_OUTPUT.PUT_LINE(i || '-' || j);
          END LOOP;
        END LOOP outer;
    """)
    assert out == ["1-1", "1-2", "1-3"]


def test_labelled_continue(session):
    out = session.block("""
        <<outer>>
        FOR i IN 1 .. 2 LOOP
          FOR j IN 1 .. 3 LOOP
            CONTINUE outer WHEN j = 2;
            DBMS_OUTPUT.PUT_LINE(i || '-' || j);
          END LOOP;
        END LOOP outer;
    """)
    assert out == ["1-1", "2-1"]


def test_case_statement(session):
    out = session.block("""
        CASE 2
          WHEN 1 THEN DBMS_OUTPUT.PUT_LINE('a');
          WHEN 2 THEN DBMS_OUTPUT.PUT_LINE('b');
        END CASE;
    """)
    assert out == ["b"]


def test_case_statement_without_match_raises(session):
    with pytest.raises(PlsqlError) as info:
        session.block("CASE 9 WHEN 1 THEN NULL; END CASE;")
    assert info.value.code == -6592          # CASE_NOT_FOUND


def test_searched_case_expression(session):
    assert session.value("CASE WHEN 1 > 2 THEN 'a' WHEN 2 > 1 THEN 'b' END") == "b"


def test_goto_forward(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE('before');
        GOTO done;
        DBMS_OUTPUT.PUT_LINE('skipped');
        <<done>>
        DBMS_OUTPUT.PUT_LINE('after');
    """)
    assert out == ["before", "after"]


def test_null_statement(session):
    assert session.block("NULL;") == []


# ---------------------------------------------------------------------------
# Nested blocks and scoping
# ---------------------------------------------------------------------------

def test_inner_declaration_shadows_outer(session):
    out = session.block("""
        DECLARE v NUMBER := 2;
        BEGIN DBMS_OUTPUT.PUT_LINE('inner ' || v); END;
        DBMS_OUTPUT.PUT_LINE('outer ' || v);
    """, "v NUMBER := 1;")
    assert out == ["inner 2", "outer 1"]


def test_inner_block_sees_outer_variables(session):
    out = session.block("BEGIN v := v + 1; END; DBMS_OUTPUT.PUT_LINE(v);",
                        "v NUMBER := 1;")
    assert out == ["2"]


def test_undeclared_identifier_is_an_error(session):
    with pytest.raises(PlsqlError) as info:
        session.block("DBMS_OUTPUT.PUT_LINE(nope);")
    assert "must be declared" in str(info.value)


# ---------------------------------------------------------------------------
# Syntax errors
# ---------------------------------------------------------------------------

def test_missing_semicolon_is_reported_with_a_line(session):
    with pytest.raises(PlsqlSyntaxError) as info:
        session.run("BEGIN\n  x := 1\n  y := 2;\nEND;\n/\n")
    assert info.value.line is not None


def test_unterminated_string(session):
    with pytest.raises(PlsqlSyntaxError):
        session.run("BEGIN x := 'abc; END;\n/\n")
