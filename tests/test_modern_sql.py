"""PIVOT / UNPIVOT, FETCH ... WITH TIES / PERCENT, the ALL set operators, FROM (VALUES
...), and set operators after a CONNECT BY row generator (sqlingpl.modern_sql,
sqlingpl.connect_by). The Oracle-recorded probes are in tests/oracle_diff/modern.*."""
import pytest

from sqlingpl import Interpreter
from sqlingpl import modern_sql


@pytest.fixture
def interp():
    i = Interpreter(capture_output=True)
    yield i
    i.close()


def rows(interp, sql):
    return [tuple(int(v) if hasattr(v, "as_integer_ratio") and not isinstance(v, float) else v for v in r)
            for r in interp.query(sql)[1]]


SALES = ("SELECT 'x' g, 'a' d, 1 v FROM dual UNION ALL SELECT 'x', 'b', 2 FROM dual"
         " UNION ALL SELECT 'y', 'a', 3 FROM dual")


def test_pivot_groups_by_the_columns_it_does_not_name(interp):
    assert rows(interp, "SELECT * FROM (%s) PIVOT (SUM(v) FOR d IN ('a' AS a, 'b' AS b)) ORDER BY g" % SALES) == [
        ("x", 1, 2), ("y", 3, None)]


def test_pivot_with_two_aggregates_names_each_column(interp):
    columns, data = interp.query(
        "SELECT * FROM (%s) PIVOT (SUM(v) AS s, COUNT(*) AS n FOR d IN ('a' AS a, 'b' AS b)) p ORDER BY g" % SALES)
    assert [c.upper() for c in columns] == ["G", "A_S", "A_N", "B_S", "B_N"]
    assert [int(x) if x is not None else None for x in data[1][1:]] == [3, 1, None, 0]


def test_pivot_a_table_with_an_alias_and_a_where(interp):
    interp.run_source("CREATE TABLE emp (deptno NUMBER, job VARCHAR2(9), sal NUMBER);\n"
                      "INSERT INTO emp VALUES (10, 'CLERK', 100);\nINSERT INTO emp VALUES (10, 'BOSS', 900);\n"
                      "INSERT INTO emp VALUES (20, 'CLERK', 200);\n")
    got = rows(interp, "SELECT p.job, p.d10 FROM (SELECT job, deptno, sal FROM emp) PIVOT (SUM(sal) FOR deptno"
                       " IN (10 AS d10, 20 AS d20)) p WHERE p.d20 IS NOT NULL")
    assert got == [("CLERK", 100)]


def test_unpivot_leaves_out_nulls_unless_told(interp):
    source = "(SELECT 1 id, 5 q1, NULL q2 FROM dual)"
    assert rows(interp, "SELECT * FROM %s UNPIVOT (amt FOR qtr IN (q1, q2))" % source) == [(1, "Q1", 5)]
    assert rows(interp, "SELECT * FROM %s UNPIVOT INCLUDE NULLS (amt FOR qtr IN (q1 AS 'first', q2 AS 'second'))"
                        " ORDER BY qtr" % source) == [(1, "first", 5), (1, "second", None)]


NUMBERS = "(SELECT level n FROM dual CONNECT BY level <= 10)"


def test_fetch_with_ties_and_percent(interp):
    ties = "(SELECT 1 v FROM dual UNION ALL SELECT 2 FROM dual UNION ALL SELECT 2 FROM dual UNION ALL SELECT 3 FROM dual)"
    assert rows(interp, "SELECT v FROM %s ORDER BY v FETCH FIRST 2 ROWS WITH TIES" % ties) == [(1,), (2,), (2,)]
    assert rows(interp, "SELECT n FROM %s ORDER BY n FETCH FIRST 25 PERCENT ROWS ONLY" % NUMBERS) == [(1,), (2,), (3,)]
    assert rows(interp, "SELECT n FROM %s ORDER BY n DESC OFFSET 1 ROWS FETCH NEXT 20 PERCENT ROWS ONLY"
                % NUMBERS) == [(9,), (8,)]


def test_fetch_with_ties_orders_by_a_column_it_does_not_select(interp):
    interp.run_source("CREATE TABLE t (name VARCHAR2(5), score NUMBER);\n"
                      "INSERT INTO t VALUES ('a', 3);\nINSERT INTO t VALUES ('b', 1);\nINSERT INTO t VALUES ('c', 1);\n")
    assert sorted(rows(interp, "SELECT name FROM t ORDER BY score FETCH FIRST 1 ROW WITH TIES")) == [("b",), ("c",)]


def test_the_all_set_operators_pair_duplicates_off(interp):
    left = "SELECT x FROM (SELECT 1 x FROM dual UNION ALL SELECT 1 FROM dual UNION ALL SELECT 2 FROM dual)"
    assert rows(interp, left + " MINUS ALL SELECT 1 FROM dual ORDER BY 1") == [(1,), (2,)]
    assert rows(interp, left + " EXCEPT ALL SELECT 1 FROM dual ORDER BY 1") == [(1,), (2,)]
    # left to right: one 1 in common, then one more
    assert rows(interp, left + " INTERSECT ALL SELECT 1 FROM dual UNION ALL SELECT 1 FROM dual") == [(1,), (1,)]


def test_a_set_operator_after_a_row_generator(interp):
    """The CONNECT BY rewrite took the next branch into its condition."""
    assert rows(interp, "SELECT level FROM dual CONNECT BY level <= 3 EXCEPT SELECT 2 FROM dual ORDER BY 1") == [(1,), (3,)]
    assert rows(interp, "SELECT level FROM dual CONNECT BY level <= 5 MINUS SELECT level FROM dual"
                        " CONNECT BY level <= 2 INTERSECT SELECT 4 FROM dual") == [(4,)]


def test_values_as_a_table(interp):
    assert rows(interp, "SELECT * FROM (VALUES (1, 'a'), (2, 'b')) t (n, s) ORDER BY n") == [(1, "a"), (2, "b")]


def test_postgres_reads_a_chain_of_set_operators_left_to_right():
    """Postgres gives INTERSECT the higher precedence; Oracle reads left to right."""
    sql = "SELECT 1 FROM t UNION SELECT 2 FROM u INTERSECT SELECT 3 FROM v ORDER BY 1"
    out = modern_sql.rewrite_set_operators(sql, "postgres", lambda q: ["x"])
    assert out == "((SELECT 1 FROM t) UNION (SELECT 2 FROM u)) INTERSECT (SELECT 3 FROM v) ORDER BY 1"
    assert modern_sql.rewrite_set_operators("SELECT 1 FROM t MINUS ALL SELECT 2 FROM u", "postgres",
                                            lambda q: None) == "SELECT 1 FROM t EXCEPT ALL SELECT 2 FROM u"
    plain = "SELECT 1 FROM t UNION SELECT 2 FROM u"
    assert modern_sql.rewrite_set_operators(plain, "postgres", lambda q: None) == plain


def test_a_query_whose_columns_cannot_be_told_is_left_as_written():
    sql = "SELECT * FROM (SELECT 1 a FROM dual) PIVOT (SUM(a) FOR a IN (1))"
    assert modern_sql.rewrite_pivot(sql, lambda q: None) == sql


# -- functions and aggregates ------------------------------------------------------

FOUR = "(SELECT level n FROM dual CONNECT BY level <= 4)"


def number(v):
    return None if v is None else round(float(v), 6)


def test_the_statistical_aggregates(interp):
    got = interp.query("SELECT STDDEV(n), STDDEV_POP(n), STDDEV_SAMP(n), VARIANCE(n), VAR_POP(n), MEDIAN(n),"
                       " STATS_MODE(n), CORR(n, n), COVAR_SAMP(n, n) FROM " + FOUR)[1][0]
    assert [number(v) for v in got] == [1.290994, 1.118034, 1.290994, 1.666667, 1.25, 2.5, 1, 1, 1.666667]
    # one row: STDDEV and VARIANCE say 0, the _SAMP forms NULL -- as Oracle's
    one = interp.query("SELECT STDDEV(n), STDDEV_SAMP(n), VARIANCE(n), VAR_SAMP(n) FROM (SELECT 5 n FROM dual)")[1][0]
    assert [number(v) for v in one] == [0, None, 0, None]


def test_an_aggregate_as_a_window_function(interp):
    got = interp.query("SELECT n, ROUND(STDDEV(n) OVER (ORDER BY n ROWS BETWEEN 1 PRECEDING AND CURRENT ROW), 4),"
                       " MEDIAN(n) OVER () FROM %s ORDER BY n" % FOUR)[1]
    assert [(int(a), number(b), number(c)) for a, b, c in got] == [
        (1, 0, 2.5), (2, 0.7071, 2.5), (3, 0.7071, 2.5), (4, 0.7071, 2.5)]


def test_percentiles_within_group(interp):
    got = interp.query("SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY n), PERCENTILE_DISC(0.5) WITHIN GROUP"
                       " (ORDER BY n), PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY n DESC) FROM " + FOUR)[1][0]
    assert [number(v) for v in got] == [2.5, 2, 3.25]


def test_skewness_and_kurtosis_as_oracle_26ai(interp):
    got = interp.query("SELECT ROUND(SKEWNESS_POP(n), 6), ROUND(KURTOSIS_POP(n), 6) FROM"
                       " (SELECT level * level n FROM dual CONNECT BY level <= 5)")[1][0]
    assert [number(v) for v in got] == [0.469299, -1.160585]


def test_bit_and_boolean_aggregates_and_any_value(interp):
    got = interp.query("SELECT BIT_AND_AGG(n), BIT_OR_AGG(n), BIT_XOR_AGG(n), ANY_VALUE(n), APPROX_COUNT_DISTINCT(n)"
                       " FROM (SELECT 6 n FROM dual UNION ALL SELECT 3 FROM dual)")[1][0]
    assert [int(v) for v in got] == [2, 7, 5, 6, 2]


def test_hashes_uuid_and_hex(interp):
    got = interp.query("SELECT RAWTOHEX(STANDARD_HASH('abc', 'SHA256')), RAWTOHEX(STANDARD_HASH('abc')),"
                       " RAWTOHEX(STANDARD_HASH('abc', 'MD5')), LENGTH(RAWTOHEX(UUID())), RAWTOHEX(HEXTORAW('a1'))"
                       " FROM dual")[1][0]
    assert got[0].startswith("BA7816BF") and got[1].startswith("A9993E36") and got[2] == "900150983CD24FB0D6963F7D28E17F72"
    assert int(got[3]) == 32 and got[4] == "A1"


def test_floor_and_ceil_of_a_date(interp):
    got = interp.query("SELECT FLOOR(DATE '2026-10-19', 'MM'), CEIL(DATE '2026-10-19', 'MM'),"
                       " CEIL(DATE '2026-10-01', 'MM'), CEIL(DATE '2026-10-19', 'Q') FROM dual")[1][0]
    assert [str(v)[:10] for v in got] == ["2026-10-01", "2026-11-01", "2026-10-01", "2027-01-01"]


def test_listagg_distinct_and_on_overflow(interp):
    source = "(SELECT 'b' x FROM dual UNION ALL SELECT 'a' FROM dual UNION ALL SELECT 'b' FROM dual)"
    assert interp.query("SELECT LISTAGG(DISTINCT x, ',') WITHIN GROUP (ORDER BY x DESC) FROM " + source)[1] == [("b,a",)]
    assert interp.query("SELECT LISTAGG(x, ',' ON OVERFLOW TRUNCATE '...' WITH COUNT) WITHIN GROUP (ORDER BY x)"
                        " FROM " + source)[1] == [("a,b,b",)]


def test_to_boolean(interp):
    got = interp.query("SELECT CASE WHEN TO_BOOLEAN('yes') THEN 'y' ELSE 'n' END,"
                       " CASE WHEN TO_BOOLEAN('false') THEN 'y' ELSE 'n' END FROM dual")[1][0]
    assert got == ("y", "n")


# -- LATERAL / APPLY, DELETE ... FROM, RETURNING OLD / NEW, INVISIBLE, IF NOT EXISTS --

@pytest.fixture
def shop(interp):
    interp.run_source("CREATE TABLE cust (id NUMBER, nm VARCHAR2(5));\n"
                      "CREATE TABLE ord (id NUMBER, cust_id NUMBER, amt NUMBER, placed DATE);\n"
                      "INSERT INTO cust VALUES (1, 'ann');\nINSERT INTO cust VALUES (2, 'bob');\n"
                      "INSERT INTO cust VALUES (3, 'cy');\n"
                      "INSERT INTO ord VALUES (10, 1, 5, DATE '2026-01-01');\n"
                      "INSERT INTO ord VALUES (11, 1, 7, DATE '2026-02-01');\n"
                      "INSERT INTO ord VALUES (12, 2, 9, DATE '2026-01-15');\n")
    return interp


def test_apply_the_latest_order_of_each_customer(shop):
    latest = "(SELECT amt FROM ord WHERE ord.cust_id = c.id ORDER BY placed DESC FETCH FIRST 1 ROW ONLY) o"
    assert rows(shop, "SELECT c.nm, o.amt FROM cust c CROSS APPLY %s ORDER BY c.nm" % latest) == [("ann", 7), ("bob", 9)]
    assert rows(shop, "SELECT c.nm, o.amt FROM cust c OUTER APPLY %s ORDER BY c.nm" % latest) == [
        ("ann", 7), ("bob", 9), ("cy", None)]
    assert rows(shop, "SELECT c.nm, o.amt FROM cust c, LATERAL (SELECT amt FROM ord WHERE ord.cust_id = c.id"
                      " AND amt > 5) o ORDER BY c.nm") == [("ann", 7), ("bob", 9)]


def test_lateral_columns_computed_from_the_outer_row(interp):
    numbers = "(SELECT level n FROM dual CONNECT BY level <= 2) d"
    assert rows(interp, "SELECT d.n, x.m FROM %s, LATERAL (SELECT d.n * 10 m FROM dual) x ORDER BY 1" % numbers) == [
        (1, 10), (2, 20)]
    assert rows(interp, "SELECT d.n, x.m FROM %s OUTER APPLY (SELECT 1 m FROM dual WHERE d.n = 1) x ORDER BY 1"
                % numbers) == [(1, 1), (2, None)]
    assert rows(interp, "SELECT d.n, x.m FROM %s CROSS APPLY (SELECT 1 m FROM dual WHERE d.n = 1) x" % numbers) == [
        (1, 1)]


def test_delete_from_a_join(shop):
    shop.run_source("DELETE cust c FROM ord o WHERE o.cust_id = c.id AND o.amt > 8;\n")
    assert rows(shop, "SELECT nm FROM cust ORDER BY nm") == [("ann",), ("cy",)]


def test_returning_old_and_new(interp):
    interp.run_source("CREATE TABLE t (id NUMBER, v NUMBER);\nINSERT INTO t VALUES (1, 10);\nINSERT INTO t VALUES (2, 20);\n"
                      "DECLARE o NUMBER; n NUMBER; BEGIN UPDATE t SET v = v + 5 WHERE id = 1 RETURNING OLD v, NEW v"
                      " INTO o, n; dbms_output.put_line(o || '>' || n); END;\n/\n"
                      "DECLARE TYPE nt IS TABLE OF NUMBER; os nt; ns nt; k NUMBER := 100; BEGIN UPDATE t SET v = v * 2 + k"
                      " RETURNING OLD v, NEW v BULK COLLECT INTO os, ns;"
                      " FOR j IN 1 .. os.COUNT LOOP dbms_output.put_line(os(j) || '>' || ns(j)); END LOOP; END;\n/\n")
    assert sorted(interp.take_output()[-3:]) == ["10>15", "15>130", "20>140"]


def test_invisible_columns(interp):
    interp.run_source("CREATE TABLE t (a NUMBER, b NUMBER INVISIBLE, c VARCHAR2(5));\n"
                      "INSERT INTO t VALUES (1, 'x');\nINSERT INTO t (a, b, c) VALUES (2, 3, 'y');\n")
    assert interp.query("SELECT * FROM t ORDER BY a")[0] == ["a", "c"]
    assert rows(interp, "SELECT a, b FROM t ORDER BY a") == [(1, None), (2, 3)]
    interp.run_source("DECLARE r t%ROWTYPE; BEGIN SELECT * INTO r FROM t WHERE a = 2;"
                      " dbms_output.put_line(r.a || r.c); END;\n/\n")
    assert interp.take_output()[-1] == "2y"
    interp.run_source("ALTER TABLE t MODIFY (b VISIBLE);\n")
    assert interp.query("SELECT * FROM t")[0] == ["a", "b", "c"]


def test_a_column_named_visible_is_not_the_invisible_attribute(session):
    """INVISIBLE and VISIBLE follow a column's name and type. Matched without
    that, the leading whitespace of a column definition made a column *named*
    visible look like the attribute, and it was deleted from the CREATE TABLE
    -- discovered building a schema whose columns are Oracle Forms property
    names, where Visible is a property of almost every object.
    """
    session.run("""
CREATE TABLE named_visible (id NUMBER, visible VARCHAR2(5), invisible NUMBER, width NUMBER);
CREATE TABLE really_hidden (id NUMBER, hidden VARCHAR2(5) INVISIBLE);
CREATE TABLE both (id NUMBER, visible VARCHAR2(5) INVISIBLE);
""")
    columns = lambda t: [r[0] for r in session.interp.engine.execute(
        "SELECT column_name FROM user_tab_columns WHERE table_name = '%s'"
        " ORDER BY column_id" % t, fetch=True)]
    assert columns("NAMED_VISIBLE") == ["ID", "VISIBLE", "INVISIBLE", "WIDTH"]
    assert columns("REALLY_HIDDEN") == ["ID", "HIDDEN"]
    assert columns("BOTH") == ["ID", "VISIBLE"]
    # The attribute still registers its column, including the one whose name
    # is the same word.
    hidden = {tuple(r) for r in session.interp.engine.execute(
        "SELECT table_name, column_name FROM sqlingpl_invisible", fetch=True)}
    assert ("REALLY_HIDDEN", "HIDDEN") in hidden
    assert ("BOTH", "VISIBLE") in hidden
    assert not any(t == "NAMED_VISIBLE" for t, _ in hidden)


def test_create_if_not_exists_leaves_what_is_there(interp):
    interp.run_source("CREATE SEQUENCE IF NOT EXISTS s START WITH 5;\nCREATE SEQUENCE IF NOT EXISTS s START WITH 100;\n"
                      "CREATE PROCEDURE IF NOT EXISTS p IS BEGIN dbms_output.put_line('one'); END;\n/\n"
                      "CREATE PROCEDURE IF NOT EXISTS p IS BEGIN dbms_output.put_line('two'); END;\n/\n"
                      "BEGIN p; dbms_output.put_line(s.NEXTVAL); END;\n/\n"
                      "CREATE VIEW IF NOT EXISTS v AS SELECT 1 x FROM dual;\nCREATE VIEW IF NOT EXISTS v AS SELECT 2 x FROM dual;\n")
    assert interp.take_output()[-4:-2] == ["one", "5"]
    assert rows(interp, "SELECT x FROM v") == [(1,)]


# ---------------------------------------------- nested aggregates over a group
#
# Oracle lets one aggregate take another when the query groups: the inner one
# is computed per group, the outer over the groups. No other engine here does
# -- SQLite answers "misuse of aggregate function count()" -- and the
# equivalent everywhere is the grouped query as a subquery.
#
# A chart form opens with SELECT MAX(COUNT(*)) ... GROUP BY
# d.dept_id to scale its bar chart to the busiest department. It ran on Oracle,
# which is what said the form was right and this was the gap: 406 there, and
# the statement would not run here at all.


@pytest.fixture
def dept_counts(interp):
    interp.run_source("create table d (doctor_id number, dept_id number);\n")
    interp.run_source("create table a (appt_id number, doctor_id number);\n")
    for doctor, dept in ((1, 10), (2, 10), (3, 20)):
        interp.run_source("insert into d values (%d, %d);\n" % (doctor, dept))
    for appt, doctor in enumerate((1, 1, 1, 2, 3)):
        interp.run_source("insert into a values (%d, %d);\n" % (appt, doctor))
    return interp


def test_the_outer_aggregate_runs_over_the_groups(dept_counts):
    """dept 10 has four appointments, dept 20 has one."""
    assert rows(dept_counts, "select max(count(*)) from a, d"
                             " where d.doctor_id = a.doctor_id group by d.dept_id") == [(4,)]
    assert rows(dept_counts, "select min(count(*)) from a, d"
                             " where d.doctor_id = a.doctor_id group by d.dept_id") == [(1,)]
    assert rows(dept_counts, "select sum(count(*)) from a, d"
                             " where d.doctor_id = a.doctor_id group by d.dept_id") == [(5,)]


def test_two_outer_aggregates_share_one_inner(dept_counts):
    """One lifted column, read twice: the spread between the busiest group and
    the quietest."""
    assert rows(dept_counts, "select max(count(*)) - min(count(*)) from a, d"
                             " where d.doctor_id = a.doctor_id group by d.dept_id") == [(3,)]
    sql = ("select max(count(*)) - min(count(*)) from a, d"
           " where d.doctor_id = a.doctor_id group by d.dept_id")
    assert modern_sql.rewrite_nested_aggregates(sql, "sqlite").count("sqlingpl_agg1") == 3


def test_an_ordinary_grouped_query_is_untouched():
    for sql in ("select count(*) from t group by g",
                "select max(x) from t group by g",
                "select g, count(*) from t group by g",
                "select count(*) from t"):
        assert modern_sql.rewrite_nested_aggregates(sql, "sqlite") == sql


def test_the_shapes_outside_the_safe_range_are_left_alone():
    """Rewriting these would mean something else, so they go to the database
    as written and are refused there -- which is better than a quiet change
    of meaning."""
    for sql in ("select max(count(*)) from t group by g having count(*) > 1",
                "select max(count(*)) from t group by g order by 1",
                "select distinct max(count(*)) from t group by g",
                "select max(count(*)) from t"):                 # no GROUP BY
        assert modern_sql.rewrite_nested_aggregates(sql, "sqlite") == sql


def test_oracle_is_handed_its_own_sql():
    sql = "select max(count(*)) from t group by g"
    assert modern_sql.rewrite_nested_aggregates(sql, "oracle") == sql
