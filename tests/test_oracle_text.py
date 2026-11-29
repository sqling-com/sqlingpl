"""Oracle Text: CONTAINS / SCORE, the CONTEXT index DDL and CTX_DDL (oracle_text.py)."""
import os

import pytest

from sqlingpl import oracle_text
from sqlingpl.interpreter import Interpreter

DOCS = """
CREATE TABLE docs (id NUMBER, body VARCHAR2(400));
INSERT INTO docs VALUES (1, 'Oracle Forms migration: forms, forms and more forms.');
INSERT INTO docs VALUES (2, 'The PL/SQL engine runs Oracle PL/SQL on SQLite.');
INSERT INTO docs VALUES (3, 'Oracle Reports, formerly SQL*ReportWriter, forming reports.');
INSERT INTO docs VALUES (4, 'Web Toolkit pages: htp.p and owa_util, with forms on the web.');
"""

# query -> the ids it finds, on every backend
ROWS = {
    "forms": [1, 4],
    "FORMS": [1, 4],
    "oracle AND forms": [1],
    "oracle & forms": [1],
    "forms OR engine": [1, 2, 4],
    "oracle NOT forms": [2, 3],
    "oracle ~ reports": [1, 2],
    "pl/sql": [2],
    "PL/SQL engine": [2],
    "form%": [1, 3, 4],
    "forms , reports": [1, 3, 4],
    "(forms | reports) & oracle": [1, 3],
    "{htp.p}": [4],
}


def ids(interp, query):
    rows = interp.query("SELECT id FROM docs WHERE CONTAINS(body, ?) > 0 ORDER BY id", [query])[1]
    return [int(r[0]) for r in rows]


def check_backend(interp):
    interp.run_source(DOCS)
    interp.run_source("CREATE INDEX docs_ctx ON docs(body) INDEXTYPE IS CTXSYS.CONTEXT "
                      "PARAMETERS ('sync (on commit)');")
    interp.run_source("BEGIN CTX_DDL.SYNC_INDEX('docs_ctx'); END;\n/")
    for query, expected in ROWS.items():
        assert ids(interp, query) == expected, query
    # SCORE(n) is the score of CONTAINS(..., n); more occurrences rank higher.
    rows = interp.query("SELECT id, SCORE(1) FROM docs WHERE CONTAINS(body, 'forms', 1) > 0 "
                        "ORDER BY SCORE(1) DESC")[1]
    assert [int(r[0]) for r in rows] == [1, 4] and rows[0][1] > rows[1][1] > 0
    interp.run_source("DROP INDEX docs_ctx;")


def test_sqlite():
    check_backend(Interpreter(":memory:", capture_output=True))


def test_duckdb(tmp_path):
    pytest.importorskip("duckdb")
    check_backend(Interpreter(database=str(tmp_path / "t.duckdb"), db_engine="duckdb",
                              capture_output=True))


def _postgres():
    try:
        import psycopg
    except ImportError:
        return None
    for dsn in filter(None, [os.environ.get("SQLINGPL_PG_URL"), "dbname=sqlingpl_test"]):
        try:
            psycopg.connect(dsn, connect_timeout=2).close()
            return dsn
        except Exception:
            continue
    return None


@pytest.mark.skipif(_postgres() is None, reason="No PostgreSQL reachable")
def test_postgres():
    interp = Interpreter(database=_postgres(), db_engine="postgres", capture_output=True)
    try:
        interp.run_source("DROP TABLE IF EXISTS docs;")
        check_backend(interp)
    finally:
        interp.run_source("DROP TABLE IF EXISTS docs;")


@pytest.mark.parametrize("query, document, matches", [
    ("$form", "she was forming a plan", True),          # stem
    ("$form", "the formerly famous", False),
    ("?oracel", "Oracle Forms", True),                  # fuzzy
    ("!repurts", "the reports", True),                  # soundex
    ("fo_ms", "forms", True),                           # one-character wildcard
    ("%sql", "PL/SQL and T-SQL", True),
    ("NEAR((oracle, sqlite), 5)", "Oracle PL/SQL on SQLite", True),
    ("NEAR((oracle, sqlite), 2)", "Oracle PL/SQL on SQLite", False),
    ("NEAR((sqlite, oracle), 5, TRUE)", "Oracle PL/SQL on SQLite", False),   # order
    ("oracle ; sqlite", "Oracle PL/SQL on SQLite", True),
    ("forms = reports", "only reports here", True),
    ("forms MINUS web", "forms on the web web", False),  # score falls to 0
    ("ABOUT(web toolkit)", "a toolkit", True),
])
def test_operators(query, document, matches):
    assert (oracle_text.contains(document, query) > 0) == matches


@pytest.mark.parametrize("query, says", [
    ("forms AND", "ends where a term"),
    ("(forms", "expected )"),
    ("a WITHIN title", "WITHIN (sections) is not supported"),
    ("forms*2", "weights"),
    ("SYN(car)", "thesaurus"),
    ("", "empty"),
])
def test_queries_oracle_would_refuse(query, says):
    with pytest.raises(oracle_text.TextQueryError) as info:
        oracle_text.parse(query)
    assert "DRG-50901" in str(info.value) and says in str(info.value)


def test_a_bad_literal_query_is_refused_when_the_statement_is_prepared():
    interp = Interpreter(":memory:", capture_output=True)
    interp.run_source(DOCS)
    with pytest.raises(Exception) as info:
        interp.query("SELECT id FROM docs WHERE CONTAINS(body, 'forms AND') > 0")
    assert "DRG-50901" in str(info.value)


def test_the_rewrite_leaves_strings_and_other_names_alone():
    sql = ("SELECT 'CONTAINS(x, y)', t.contains(1), SCORE(2), json_contains FROM t "
           "WHERE CONTAINS(body, 'a', 2) > 0 -- CONTAINS(c, 'q')")
    out = oracle_text.rewrite_contains(sql)
    assert "'CONTAINS(x, y)'" in out and "t.contains(1)" in out and "-- CONTAINS(c, 'q')" in out
    assert "SQLINGPL_CONTAINS(body, 'a') > 0" in out
    assert out.count("SQLINGPL_CONTAINS(body, 'a')") == 2       # SCORE(2) is the same call
    assert oracle_text.rewrite_contains("SELECT SCORE(1) FROM t") == "SELECT SCORE(1) FROM t"


def test_plsql_variables_and_null_text():
    interp = Interpreter(":memory:", capture_output=True)
    interp.run_source(DOCS + "INSERT INTO docs VALUES (5, NULL);")
    interp.run_source("""CREATE TABLE hits (id NUMBER);
DECLARE v_q VARCHAR2(30) := 'toolkit'; BEGIN INSERT INTO hits SELECT id FROM docs WHERE CONTAINS(body, v_q) > 0; END;
/""")
    assert interp.query("SELECT id FROM hits")[1] == [(4,)]
