"""Positions and widths that DuckDB's string functions refused (2026-12-21).

SUBSTR(c, (LENGTH(c)-4)+1, 7): the overflow rewrite took a bare bracket for a
number context and cast the 4 to HUGEINT; DuckDB has no SUBSTR(VARCHAR, HUGEINT,
...).  A bare bracket now goes by what holds it.

LPAD / RPAD: DuckDB's take a string, an INTEGER width and a pad, nothing else.
Oracle's width is any number (LENGTH(c)+2 is a BIGINT, 2.7 a DECIMAL), the pad
defaults to ' ', the string may be a number or a date, and a width of 0 is NULL.
"""
import pytest

from sqlingpl import Interpreter
from sqlingpl.sql_engine import rewrite_pad_for_duckdb

SETUP = ("CREATE TABLE s_t (c VARCHAR2(20), n NUMBER, i NUMBER(5), d DATE);\n"
         "INSERT INTO s_t VALUES ('ABCDEFGH', 12.5, 42, DATE '2026-01-02');\n")

CASES = [
    ("substr(c, (length(c)-4)+1, 7)", "EFGH"),
    ("substr(c, (length(c)-4+1), 7)", "EFGH"),
    ("substr(c, length(c)-4+1, 7)", "EFGH"),
    ("lpad(c, length(c)+2, '*')", "**ABCDEFGH"),
    ("lpad('ab', 5) || '|'", "   ab|"),
    ("rpad('ab', 5) || '|'", "ab   |"),
    ("lpad('ab', 2.7, '*')", "ab"),
    ("lpad('abcdef', 3)", "abc"),
    ("nvl(lpad('ab', 0, '*'), 'NULL')", "NULL"),
    ("lpad(123, 6, '0')", "000123"),
    ("lpad(n, 6, '0')", "0012.5"),
    ("lpad(i, 6, '0')", "000042"),
    ("rpad(d, 12, '*')", "2026-01-02**"),
    ("lpad(rpad(c, 10, '-'), 12, 'lpad(')", "lpABCDEFGH--"),
]


@pytest.fixture(scope="module", params=["sqlite", "duckdb"])
def interp(request):
    i = Interpreter(db_engine=request.param, capture_output=True)
    i.run_source(SETUP)
    return i


@pytest.mark.parametrize("expression, expected", CASES)
def test_same_answer_on_both_engines(interp, expression, expected):
    assert interp.query("SELECT %s FROM s_t" % expression)[1] == [(expected,)]


def test_overflow_is_still_caught_inside_brackets():
    i = Interpreter(db_engine="duckdb", capture_output=True)
    assert i.query("SELECT ((3000000000 * 3000000000) + 1) FROM dual")[1][0][0] == 9000000000000000001


def test_a_literal_that_looks_like_a_call_is_left_alone():
    assert rewrite_pad_for_duckdb("SELECT 'lpad(x, 1)' FROM dual") == "SELECT 'lpad(x, 1)' FROM dual"


TREE = ("SELECT LPAD(' ', 4 - LEVEL) || RPAD('*', 2 * LEVEL - 1, '*') FROM dual "
        "CONNECT BY LEVEL <= 3")


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_a_christmas_tree(engine):
    """LEVEL is a NUMBER, so 4 - LEVEL is too: the width every engine's own LPAD refused
    or rounded somewhere (Postgres: "function lpad(unknown, numeric) does not exist")."""
    i = Interpreter(db_engine=engine, capture_output=True)
    assert [r[0] for r in i.query(TREE)[1]] == ["   *", "  ***", " *****"]


def _pg_url():
    import os
    try:
        import psycopg
    except ImportError:
        return None
    for url in (os.environ.get("SQLINGPL_PG_URL"), "postgresql:///sqlingpl_test"):
        if url:
            try:
                psycopg.connect(url, connect_timeout=2).close()
                return url
            except Exception:
                pass
    return None


PG = _pg_url()


@pytest.mark.skipif(PG is None, reason="No PostgreSQL reachable")
def test_a_christmas_tree_on_postgres():
    i = Interpreter(database=PG, db_engine="postgres", capture_output=True)
    assert [r[0] for r in i.query(TREE)[1]] == ["   *", "  ***", " *****"]
    assert i.query("SELECT LPAD('ab', 2.7, '*'), LPAD(123, 6, '0'), RPAD(12.5, 6, '0') FROM dual")[1] \
        == [("ab", "000123", "12.500")]
    assert i.query("SELECT NVL(LPAD('ab', 0.5, '*'), 'NULL') FROM dual")[1] == [("NULL",)]


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
@pytest.mark.parametrize("sql, rows", [
    # a comment between the two words: "syntax error at or near BY"
    ("SELECT LPAD('*', LEVEL, '*') FROM dual CONNECT /* tree */ BY LEVEL < 4", 3),
    ("SELECT LPAD('*', LEVEL, '*') FROM dual CONNECT -- c\n BY LEVEL < 4", 3),
    # START WITH with no PRIOR, either order: still the row generator (Oracle 26ai: 3, 3, 0, 2)
    ("SELECT LPAD('*', LEVEL, '*') FROM dual CONNECT BY LEVEL < 4 START WITH 1 = 1", 3),
    ("SELECT LPAD('*', LEVEL, '*') FROM dual START WITH 1 = 1 CONNECT BY LEVEL < 4", 3),
    ("SELECT LPAD('*', LEVEL, '*') FROM dual CONNECT BY LEVEL < 4 START WITH 1 = 0", 0),
    ("SELECT LEVEL FROM dual WHERE LEVEL > 1 START WITH 1 = 1 CONNECT BY LEVEL < 4", 2),
])
def test_connect_by_written_other_ways(engine, sql, rows):
    i = Interpreter(db_engine=engine, capture_output=True)
    assert len(i.query(sql)[1]) == rows


def test_a_tree_drawn_in_a_cursor_for_loop_on_duckdb():
    """A cursor FOR loop's query goes through prepare(), not execute(): LPAD's width
    was never rewritten there and DuckDB refused lpad(VARCHAR, HUGEINT)."""
    i = Interpreter(db_engine="duckdb", capture_output=True)
    i.run_source("SET SERVEROUTPUT ON\nBEGIN\n  FOR r IN (SELECT LPAD(' ', 4 - LEVEL) || RPAD('*', 2 * LEVEL - 1, '*') t "
                 "FROM dual CONNECT BY LEVEL < 4) LOOP\n    DBMS_OUTPUT.PUT_LINE(r.t);\n  END LOOP;\nEND;\n/\n")
    assert i.take_output() == ["   *", "  ***", " *****"]


XMAS = """WITH params AS (
    SELECT 10 AS h FROM DUAL
)
SELECT LPAD('*', h, ' ') AS christmas_tree FROM params
UNION ALL
SELECT
    LPAD(' ', h - LEVEL, ' ') ||
    REGEXP_REPLACE(
        RPAD('^', 2 * LEVEL - 1, '^'),
        '(\\^{3})',
        CASE MOD(LEVEL, 2) WHEN 0 THEN '^o^' ELSE '^+^' END
    )
FROM params
CONNECT BY LEVEL <= h - 1
UNION ALL
SELECT LPAD('|||', h + 1, ' ') FROM params CONNECT BY LEVEL <= 2"""

# what Oracle 26ai draws for it (2026-12-26)
XMAS_ORACLE = ["         *", "         ^", "        ^o^", "       ^+^^^", "      ^o^^o^^",
               "     ^+^^+^^+^", "    ^o^^o^^o^^^", "   ^+^^+^^+^^+^^", "  ^o^^o^^o^^o^^o^",
               " ^+^^+^^+^^+^^+^^^", "        |||", "        |||"]


def _tree_engines():
    yield pytest.param({"db_engine": "sqlite"}, id="sqlite")
    yield pytest.param({"db_engine": "duckdb"}, id="duckdb")
    yield pytest.param({"database": PG, "db_engine": "postgres"}, id="postgres",
                       marks=pytest.mark.skipif(PG is None, reason="No PostgreSQL reachable"))


@pytest.mark.parametrize("opts", list(_tree_engines()))
def test_the_christmas_tree_over_a_with_query(opts):
    """CONNECT BY over a WITH query, not DUAL, was left as written ("syntax error at
    or near BY"), and REGEXP_REPLACE replaced only the first ^^^ on Postgres and DuckDB."""
    i = Interpreter(capture_output=True, **opts)
    assert [r[0].rstrip() for r in i.query(XMAS)[1]] == [line.rstrip() for line in XMAS_ORACLE]


@pytest.mark.parametrize("opts", list(_tree_engines()))
@pytest.mark.parametrize("call, expected", [
    ("REGEXP_REPLACE('a1b2c3', '[0-9]', '#')", "a#b#c#"),        # every match, as Oracle
    ("REGEXP_REPLACE('a1b2c3', '[0-9]', '#', 1, 2)", "a1b#c3"),
    ("REGEXP_REPLACE('a1b2c3', '[0-9]', '#', 4)", "a1b#c#"),
    ("REGEXP_REPLACE('a1b2c3', '[0-9]')", "abc"),
    ("REGEXP_REPLACE('a1b2c3', '[0-9]', NULL)", "abc"),
    ("REGEXP_REPLACE('Aa', 'a', 'x', 1, 0, 'i')", "xx"),
])
def test_regexp_replace_forms(opts, call, expected):
    i = Interpreter(capture_output=True, **opts)
    assert i.query("SELECT %s FROM dual" % call)[1] == [(expected,)]


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_connect_by_level_over_a_table_connects_every_row_to_every_row(engine):
    i = Interpreter(db_engine=engine, capture_output=True)
    i.run_source("CREATE TABLE two (n NUMBER);\nINSERT INTO two VALUES (1);\nINSERT INTO two VALUES (2);\n")
    assert i.query("SELECT COUNT(*) FROM two CONNECT BY LEVEL <= 2")[1] == [(6,)]       # 2 + 2*2
    assert i.query("SELECT MAX(LEVEL) FROM two t CONNECT BY LEVEL <= 3 AND t.n = 1")[1] == [(3,)]
