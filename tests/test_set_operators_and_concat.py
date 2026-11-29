"""Oracle query shapes from a LEDGER schema export that SQLite refused.

``MINUS`` (Oracle's EXCEPT), a bracketed query after a set operator, and
``a || b`` in GROUP BY / ORDER BY -- where the concat rewrite took ``BY``
for its left operand and wrote ``GROUP CONCAT(BY a, b)``.
"""
from conftest import Session
from sqlingpl.sql_engine import (rewrite_minus, rewrite_parenthesized_set_operand,
                                 rewrite_string_concat)


def test_concat_in_group_by_and_order_by():
    assert rewrite_string_concat(
        "select a || b k from t group by a || b order by a || b") == \
        "select CONCAT(a, b) k from t group by CONCAT(a, b) order by CONCAT(a, b)"


def test_minus_becomes_except_but_not_in_strings():
    assert rewrite_minus("select a from t minus select b from u") == \
        "select a from t EXCEPT select b from u"
    assert rewrite_minus("select 'x minus select' from dual") == \
        "select 'x minus select' from dual"
    assert rewrite_minus("select a - minus_col from t") == \
        "select a - minus_col from t"


def test_bracketed_set_operand_becomes_a_subquery():
    assert rewrite_parenthesized_set_operand(
        "select a from t except (select b from u union select c from v)") == \
        "select a from t except SELECT * FROM (select b from u union select c from v)"
    # A bracket that is not a query is left alone.
    assert rewrite_parenthesized_set_operand(
        "select a from t where a in (1, 2) union select 3 from dual") == \
        "select a from t where a in (1, 2) union select 3 from dual"


def test_the_ledger_view_shapes_run():
    s = Session()
    try:
        s.run("CREATE TABLE t (a NUMBER, b NUMBER);\n"
              "INSERT INTO t VALUES (1, 2);\nINSERT INTO t VALUES (3, 4);\n"
              "INSERT INTO t VALUES (5, 6);\n")
        out = s.run("SELECT a FROM t MINUS (SELECT b FROM t UNION SELECT 3 FROM dual)"
                    " ORDER BY a;\n")
        text = "\n".join(out)
        assert "| 1 " in text and "| 5 " in text and "| 3 " not in text, out
        out = s.run("SELECT a || b AS k, count(*) AS n FROM t GROUP BY a || b"
                    " ORDER BY a || b;\n")
        assert "| 12 " in "\n".join(out), out
    finally:
        s.close()


def test_bracketed_left_operand():
    assert rewrite_parenthesized_set_operand(
        "create view v as (select a from t) union all (select b from u)") == \
        "create view v as SELECT * FROM (select a from t) union all SELECT * FROM (select b from u)"
    # IN (subquery) followed by UNION is a predicate, not an operand.
    assert rewrite_parenthesized_set_operand(
        "select a from t where a in (select b from u) union select 1 from dual") == \
        "select a from t where a in (select b from u) union select 1 from dual"
    # A lone bracketed view body is fine as it is.
    assert rewrite_parenthesized_set_operand(
        "create view v as (select a from t)") == "create view v as (select a from t)"


def test_modify_checks_the_named_schemas_table():
    # STOCKS.LU_RECIPIENTS loaded first; LEDGER.LU_RECIPIENTS has other columns.
    s = Session()
    try:
        out = s.run('CREATE TABLE "STOCKS"."LU_RECIPIENTS" ("PK" NUMBER, "DESCRIPTION" VARCHAR2(250));\n'
                    'CREATE TABLE "LEDGER"."LU_RECIPIENTS" ("RECIPIENTS_ID" VARCHAR2(2));\n'
                    'ALTER TABLE "STOCKS"."LU_RECIPIENTS" MODIFY ("PK" NOT NULL ENABLE);\n'
                    'ALTER TABLE "LEDGER"."LU_RECIPIENTS" MODIFY ("RECIPIENTS_ID" NOT NULL ENABLE);\n')
        assert not any("ERROR" in line or "invalid identifier" in line for line in out), out
    finally:
        s.close()


def test_a_doubly_bracketed_operand():
    """``MINUS ((SELECT ...))``: the bracket after the operator holds a query
    only through another bracket."""
    s = Session()
    try:
        s.run("CREATE TABLE t (a NUMBER);\nINSERT INTO t VALUES (1);\nINSERT INTO t VALUES (2);\n")
        out = s.run("SELECT * FROM ((SELECT a FROM t) UNION (SELECT 3 FROM dual))"
                    " MINUS ((SELECT 2 FROM dual)) ORDER BY 1;\n")
        text = "\n".join(out)
        assert "| 1 " in text and "| 3 " in text and "| 2 " not in text, out
        out = s.run("SELECT COUNT(*) AS n FROM (((SELECT a FROM t) UNION ALL (SELECT a FROM t)));\n")
        assert "| 4 " in "\n".join(out), out
    finally:
        s.close()


def test_a_statement_that_starts_with_a_bracket():
    """SQL*Plus runs ``(SELECT ...) UNION (SELECT ...);`` as the query it is."""
    s = Session()
    try:
        s.run("CREATE TABLE t (a NUMBER);\nINSERT INTO t VALUES (1);\n")
        text = "\n".join(s.run("(SELECT a FROM t) UNION (SELECT 5 FROM dual);\n"))
        assert "| 1 " in text and "| 5 " in text and "ERROR" not in text, text
        text = "\n".join(s.run("((SELECT a FROM t)) MINUS (SELECT 9 FROM dual) ORDER BY 1;\n"))
        assert "| 1 " in text and "1 row selected" in text, text
    finally:
        s.close()


def test_set_operators_in_a_cursor():
    """FOR r IN (SELECT ... MINUS SELECT ...) reached SQLite as MINUS."""
    s = Session()
    try:
        s.run("CREATE TABLE t (a NUMBER);\nINSERT INTO t VALUES (1);\nINSERT INTO t VALUES (2);\n")
        out = s.block("FOR r IN (SELECT a FROM t MINUS SELECT 2 FROM dual) LOOP DBMS_OUTPUT.PUT_LINE(r.a); END LOOP;\n"
                      "FOR r IN (SELECT a FROM t MINUS (SELECT 1 FROM dual)) LOOP"
                      " DBMS_OUTPUT.PUT_LINE(r.a); END LOOP;")
        assert out == ["1", "2"], out
    finally:
        s.close()
