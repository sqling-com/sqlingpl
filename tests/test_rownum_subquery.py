"""ROWNUM in a subquery limits the subquery, not the statement.

PURCH.UV1 looks a user's ID up with ``(SELECT ... WHERE ... AND ROWNUM =
1)`` after a string literal.  Positions were taken piece by piece between
literals, the look-up's ROWNUM looked top-level, and the whole view
became LIMIT 1 -- one row.  A subquery's filter was otherwise left as
row_number() in a WHERE clause, which SQLite refuses.
"""
from conftest import Session
from sqlingpl.sql_engine import rewrite_rownum


def test_rewrites():
    assert rewrite_rownum("SELECT a FROM t WHERE ROWNUM <= 5") == \
        "SELECT a FROM t WHERE 1 = 1 LIMIT 5"
    assert rewrite_rownum("SELECT 'x', (SELECT b FROM u WHERE c = 'y' AND ROWNUM = 1) FROM t") \
        == "SELECT 'x', (SELECT b FROM u WHERE c = 'y' AND 1 = 1 LIMIT 1) FROM t"
    assert rewrite_rownum("SELECT a FROM t WHERE ROWNUM < 3") == \
        "SELECT a FROM t WHERE 1 = 1 LIMIT 2"


def test_a_lookup_per_row():
    s = Session()
    try:
        out = "\n".join(s.run(
            "CREATE TABLE emp (id NUMBER, name VARCHAR2(9));\n"
            "CREATE TABLE ids (emp_id NUMBER, login VARCHAR2(9));\n"
            "INSERT INTO emp VALUES (1, 'ann');\nINSERT INTO emp VALUES (2, 'bob');\n"
            "INSERT INTO ids VALUES (1, 'a1');\nINSERT INTO ids VALUES (1, 'a2');\n"
            "INSERT INTO ids VALUES (2, 'b1');\n"
            "SELECT e.name, NVL((SELECT i.login FROM ids i WHERE i.emp_id = e.id "
            "AND i.login <> 'zz' AND ROWNUM = 1), ' ') AS login FROM emp e ORDER BY e.id;\n"))
        assert "ann" in out and "bob" in out, out          # both rows, not LIMIT 1
    finally:
        s.close()


def test_a_bracketed_condition_is_not_a_subquery():
    assert rewrite_rownum("SELECT a FROM t WHERE (ROWNUM <= 1) ORDER BY a") == \
        "SELECT a FROM t WHERE (1 = 1) ORDER BY a LIMIT 1"
