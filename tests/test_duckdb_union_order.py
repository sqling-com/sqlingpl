"""An aggregate over a bracketed UNION ALL takes the rows in branch order on DuckDB
(2026-12-20).  DuckDB ran the branches in parallel, so JSON_OBJECTAGG over
(SELECT 'a' ... UNION ALL SELECT 'b' ...) gave {"a":1,"b":2} one run and
{"b":2,"a":1} the next; Oracle reads the branches in order.
"""
from sqlingpl import Interpreter
from sqlingpl.modern_sql import rewrite_union_order

QUERY = ("SELECT JSON_OBJECTAGG(KEY k VALUE v) FROM (SELECT 'a' k, 1 v FROM dual UNION ALL "
         "SELECT 'b', 2 FROM dual UNION ALL SELECT 'c', 3 FROM dual)")


def test_the_same_answer_every_time():
    answers = {Interpreter(db_engine="duckdb", capture_output=True).query(QUERY)[1][0][0]
               for _ in range(12)}
    assert answers == {'{"a":1,"b":2,"c":3}'}


def test_a_recursive_with_and_a_plain_union_are_left_alone():
    recursive = "WITH RECURSIVE f(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM f WHERE n < 3) SELECT * FROM f"
    assert rewrite_union_order(recursive) == recursive
    top = "SELECT 1 FROM dual UNION ALL SELECT 2 FROM dual"
    assert rewrite_union_order(top) == top
    ordered = "SELECT * FROM (SELECT 1 v FROM dual UNION ALL SELECT 2 FROM dual ORDER BY v DESC)"
    assert rewrite_union_order(ordered) == ordered
    distinct = "SELECT * FROM (SELECT 1 v FROM dual UNION SELECT 2 FROM dual)"
    assert rewrite_union_order(distinct) == distinct


def test_a_union_under_a_with_that_is_not_recursive_is_ordered():
    i = Interpreter(db_engine="duckdb", capture_output=True)
    q = ("WITH u AS (SELECT 'x' k FROM dual UNION ALL SELECT 'y' FROM dual UNION ALL SELECT 'z' FROM dual) "
         "SELECT LISTAGG(k, ',') FROM u")
    assert {i.query(q)[1][0][0] for _ in range(10)} == {"x,y,z"}
