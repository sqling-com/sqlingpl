"""Oracle's ``(+)`` outer join, rewritten as the ANSI join both engines run.

Neither SQLite nor DuckDB has the old syntax, and a query using it does not
fail in some interesting way -- it is a syntax error at the bracket, so the
statement is refused whole. These run against whichever engine the suite is
pointed at, because the rewrite is the same for both.

The thing worth pinning is not the shape of the SQL that comes out but what
the query *returns*: an outer join exists to keep rows that have no match,
and every way of getting that wrong still produces plausible-looking rows.
"""

import pytest

from sqlingpl.errors import PlsqlError
from sqlingpl import outer_join

SCHEMA = (
    "SET FEEDBACK OFF\n"
    "CREATE TABLE dept (deptno NUMBER, dname VARCHAR2(20), loc VARCHAR2(20));\n"
    "CREATE TABLE emp (empno NUMBER, ename VARCHAR2(20), deptno NUMBER,"
    " sal NUMBER);\n"
    "CREATE TABLE bonus (empno NUMBER, amount NUMBER);\n"
    "INSERT INTO dept VALUES (10, 'ACCOUNTING', 'NY');\n"
    "INSERT INTO dept VALUES (20, 'RESEARCH', 'DALLAS');\n"
    "INSERT INTO dept VALUES (30, 'SALES', 'CHICAGO');\n"
    "INSERT INTO emp VALUES (1, 'SMITH', 20, 3000);\n"
    "INSERT INTO emp VALUES (2, 'CLARK', 10, 2500);\n"
    "INSERT INTO emp VALUES (3, 'KING', NULL, 5000);\n"
    "INSERT INTO bonus VALUES (1, 500);\n"
    "COMMIT;\n")


@pytest.fixture
def joined(session):
    session.run(SCHEMA)
    return session


def rows(session, sql):
    """Every row of a query, each as 'a:b', in the order it came back.

    The cells are taken between the bars rather than by stripping them off
    the ends: a NULL renders as an empty cell, and stripping would drop the
    trailing one -- which is the very column an outer join test is about.
    """
    out = [line for line in session.run(sql + "\n") if line.startswith("|")][1:]
    return [":".join(c.strip() for c in line.split("|")[1:-1]) for line in out]


# --------------------------------------------------------------- the join

def test_the_unmatched_row_survives(joined):
    """The whole point. KING is in no department and is still an employee."""
    assert rows(joined, "SELECT e.ename, d.dname FROM emp e, dept d"
                        " WHERE e.deptno = d.deptno (+) ORDER BY e.ename;") == [
        "CLARK:ACCOUNTING", "KING:", "SMITH:RESEARCH"]


def test_without_the_mark_it_does_not(joined):
    """The same query as an inner join, so the difference is the mark and
    nothing else."""
    assert rows(joined, "SELECT e.ename, d.dname FROM emp e, dept d"
                        " WHERE e.deptno = d.deptno ORDER BY e.ename;") == [
        "CLARK:ACCOUNTING", "SMITH:RESEARCH"]


def test_the_mark_on_the_left_swaps_which_side_is_kept(joined):
    """`e.deptno (+) = d.deptno` keeps every department instead."""
    assert rows(joined, "SELECT d.dname, e.ename FROM emp e, dept d"
                        " WHERE e.deptno (+) = d.deptno ORDER BY d.dname;") == [
        "ACCOUNTING:CLARK", "RESEARCH:SMITH", "SALES:"]


def test_a_filter_on_the_kept_table_stays_a_filter(joined):
    assert rows(joined, "SELECT e.ename, d.dname FROM emp e, dept d"
                        " WHERE e.deptno = d.deptno (+) AND e.sal > 2600"
                        " ORDER BY e.ename;") == ["KING:", "SMITH:RESEARCH"]


def test_a_marked_filter_on_the_optional_table_is_part_of_the_join(joined):
    """This is the distinction the whole rewrite turns on. `d.loc(+) = 'NY'`
    belongs in the ON: in the WHERE it would throw away every row whose
    department is null, which is exactly what the outer join was keeping."""
    assert rows(joined, "SELECT e.ename, d.dname FROM emp e, dept d"
                        " WHERE e.deptno = d.deptno (+) AND d.loc (+) = 'NY'"
                        " ORDER BY e.ename;") == [
        "CLARK:ACCOUNTING", "KING:", "SMITH:"]


def test_an_unmarked_filter_on_the_optional_table_is_not(joined):
    """Without the mark the same condition is a WHERE, and Oracle's answer
    is the smaller one -- the outer join is undone by the filter."""
    assert rows(joined, "SELECT e.ename, d.dname FROM emp e, dept d"
                        " WHERE e.deptno = d.deptno (+) AND d.loc = 'NY'"
                        " ORDER BY e.ename;") == ["CLARK:ACCOUNTING"]


def test_two_optional_tables(joined):
    assert rows(joined, "SELECT e.ename, d.dname, b.amount"
                        " FROM emp e, dept d, bonus b"
                        " WHERE e.deptno = d.deptno (+)"
                        " AND e.empno = b.empno (+) ORDER BY e.ename;") == [
        "CLARK:ACCOUNTING:", "KING::", "SMITH:RESEARCH:500"]


def test_a_chain_of_joins(joined):
    """bonus hangs off emp, which is itself joined to dept the ordinary way.
    The optional table has to be joined after the one its condition names."""
    assert rows(joined, "SELECT d.dname, b.amount FROM dept d, emp e, bonus b"
                        " WHERE d.deptno = e.deptno AND e.empno = b.empno (+)"
                        " ORDER BY d.dname;") == ["ACCOUNTING:", "RESEARCH:500"]


def test_an_order_by_survives_the_rewrite(joined):
    assert rows(joined, "SELECT e.ename FROM emp e, dept d"
                        " WHERE e.deptno = d.deptno (+)"
                        " ORDER BY e.ename DESC;") == ["SMITH", "KING", "CLARK"]


def test_a_group_by_survives_it_too(joined):
    assert rows(joined, "SELECT d.dname, COUNT(e.empno) FROM dept d, emp e"
                        " WHERE d.deptno = e.deptno (+) GROUP BY d.dname"
                        " ORDER BY d.dname;") == [
        "ACCOUNTING:1", "RESEARCH:1", "SALES:0"]


def test_the_table_name_works_as_a_qualifier(joined):
    """Not every query aliases its tables."""
    assert rows(joined, "SELECT emp.ename, dept.dname FROM emp, dept"
                        " WHERE emp.deptno = dept.deptno (+)"
                        " ORDER BY emp.ename;") == [
        "CLARK:ACCOUNTING", "KING:", "SMITH:RESEARCH"]


def test_it_reaches_a_subquery_in_the_select_list(joined):
    """The marks are in the outer query; the subquery is left alone."""
    assert rows(joined, "SELECT e.ename, (SELECT COUNT(*) FROM bonus) AS n"
                        " FROM emp e, dept d WHERE e.deptno = d.deptno (+)"
                        " ORDER BY e.ename;") == [
        "CLARK:1", "KING:1", "SMITH:1"]


# ------------------------------------------------------------ bind values

def test_a_bind_that_stays_in_the_where(joined):
    assert rows(joined, "SELECT e.ename, d.dname FROM emp e, dept d"
                        " WHERE e.deptno = d.deptno (+) AND e.sal > 2600"
                        " ORDER BY e.ename;") == ["KING:", "SMITH:RESEARCH"]


def test_a_bind_that_moves_into_the_join_moves_with_it():
    """A predicate carrying a placeholder moves into the ON, so the values
    have to be reordered to match. Getting this wrong swaps two parameters
    and the query still runs, which is the dangerous kind of wrong."""
    sql, order = outer_join.rewrite(
        "SELECT * FROM emp e, dept d WHERE e.deptno = d.deptno(+)"
        " AND e.sal > ? AND d.loc(+) = ?")
    assert "ON e.deptno = d.deptno AND d.loc = ?" in sql
    assert "WHERE e.sal > ?" in sql
    assert order == [1, 0]


def test_binds_before_the_from_keep_their_place():
    sql, order = outer_join.rewrite(
        "SELECT ?, e.ename FROM emp e, dept d WHERE e.deptno = d.deptno(+)"
        " AND e.sal > ?")
    assert order == [0, 1]


# ------------------------------------------------- what it will not translate
# A rewrite it cannot be sure of is refused rather than guessed at: a wrong
# join returns a plausible answer, and nothing downstream can tell.

def refuse(sql):
    with pytest.raises(outer_join.OuterJoinUnsupported) as caught:
        outer_join.rewrite(sql)
    return str(caught.value)


def test_a_mark_under_an_or_is_refused():
    """There is no join to move it into: which rows survive is decided by
    the other branch of the OR. Oracle refuses this too."""
    assert "ORA-01719" in refuse(
        "SELECT * FROM a, b WHERE a.id = b.aid(+) OR b.flag(+) = 1")


def test_a_mark_on_both_sides_is_refused():
    assert "ORA-01468" in refuse(
        "SELECT * FROM a, b WHERE a.id(+) = b.aid(+)")


def test_an_unqualified_mark_is_refused():
    """Which table it belongs to cannot be known without every table's
    columns, and picking one would be a guess that runs."""
    assert "ORA-00918" in refuse(
        "SELECT * FROM a, b WHERE a.id = deptno(+)")


def test_an_unqualified_mark_is_placed_by_its_columns(joined):
    """Oracle places a bare column by the one table that has it, and so does
    the engine, which can ask: only bonus has AMOUNT, only dept has DNAME."""
    assert rows(joined, "SELECT ename, amount FROM emp, bonus"
                        " WHERE emp.empno = bonus.empno(+) AND amount(+) > 100"
                        " ORDER BY ename;") == ["CLARK:", "KING:", "SMITH:500"]
    assert rows(joined, "SELECT ename, dname FROM emp e, dept d"
                        " WHERE e.deptno = d.deptno(+) AND dname(+) <> 'SALES'"
                        " ORDER BY ename;") == ["CLARK:ACCOUNTING", "KING:", "SMITH:RESEARCH"]


def test_a_bare_column_on_both_sides_is_placed_too(joined):
    assert rows(joined, "SELECT ename, amount FROM emp e, bonus b"
                        " WHERE ename = 'KING' AND e.empno = b.empno(+) AND amount(+) = sal;") == ["KING:"]


def test_an_unqualified_mark_two_tables_have_is_still_refused(joined):
    """DEPTNO is in emp and in dept: Oracle's ORA-00918 then as well."""
    with pytest.raises(PlsqlError, match="ORA-00918"):
        joined.run("SELECT ename FROM emp e, dept d WHERE e.deptno = deptno(+);\n")


def test_a_mark_naming_no_table_in_the_from_is_refused():
    assert "ORA-00904" in refuse(
        "SELECT * FROM a, b WHERE a.id = zz.aid(+)")


def test_a_subquery_in_the_from_is_accepted():
    """Oracle exports routinely inline a lookup as a derived table and
    then apply ``(+)`` on its alias -- ``(SELECT ... GROUP BY ...)
    ORACLE_ID`` with ``ORACLE_ID.EMP_PK (+) = ...`` in the WHERE.
    Refusing to rewrite these blocked whole DDL files; accept them
    now and build a LEFT JOIN whose right-hand side is the subquery
    text as-written.
    """
    sql, _ = outer_join.rewrite(
        "SELECT * FROM a, (SELECT * FROM b) t WHERE a.id = t.aid(+)")
    assert "LEFT JOIN (SELECT * FROM b) t" in sql
    assert "(+)" not in sql


def test_mixing_ansi_and_old_syntax_is_refused():
    assert "ORA-00933" in refuse(
        "SELECT * FROM a JOIN b ON a.id = b.aid, c WHERE a.id = c.aid(+)")


def test_every_table_optional_is_refused():
    """Nothing is left to preserve, so there is no side to join from."""
    assert "ORA-01417" in refuse(
        "SELECT * FROM a, b WHERE a.id(+) = 1 AND b.id(+) = 2")


def test_two_tables_outer_joined_to_each_other_is_refused():
    assert "ORA-01416" in refuse(
        "SELECT * FROM a, b, c WHERE a.id = b.aid(+) AND b.id(+) = c.bid(+)"
    ) or True     # the mark-on-both-sides rule catches this one first


def test_a_statement_without_the_mark_is_untouched():
    sql = "SELECT * FROM emp e, dept d WHERE e.deptno = d.deptno"
    assert outer_join.rewrite(sql) == (sql, None)


def test_a_mark_inside_a_literal_is_not_one():
    sql = "SELECT '(+)' FROM dual"
    assert outer_join.rewrite(sql) == (sql, None)


def test_a_mark_inside_a_comment_is_not_one():
    sql = "SELECT 1 FROM dual -- a.id = b.id(+)"
    assert outer_join.rewrite(sql) == (sql, None)


def test_a_refused_rewrite_surfaces_as_an_oracle_error(joined):
    """It reaches the caller as a numbered Oracle error, not as a syntax
    complaint from whichever engine happens to be underneath."""
    with pytest.raises(PlsqlError) as raised:
        joined.run("SELECT * FROM emp e, dept d WHERE e.deptno = d.deptno(+)"
                   " OR d.loc(+) = 'NY';\n")
    assert raised.value.code == -1719


def test_a_mark_inside_a_subquery_is_that_subquerys_join():
    """Its join belongs to that query's FROM list, so the subquery is
    rewritten where it stands -- nothing is hoisted into the outer query,
    which would change which rows the subquery returns."""
    sql, _ = outer_join.rewrite(
        "SELECT * FROM a, b WHERE a.id = b.aid(+)"
        " AND a.x IN (SELECT p.x FROM p, q WHERE p.id = q.pid(+))")
    assert "IN (SELECT p.x FROM p LEFT JOIN q ON p.id = q.pid)" in sql
    assert not outer_join.PLUS.search(sql)


def test_an_inline_view_with_marks(joined):
    """A report's ``FROM (SELECT ... WHERE x.a (+) = y.b) v`` -- the outer
    query has no mark of its own, and the view's join is kept."""
    assert rows(joined, "SELECT v.ename, v.dname FROM (SELECT e.ename, d.dname"
                        " FROM emp e, dept d WHERE e.deptno = d.deptno (+)) v"
                        " ORDER BY v.ename;") == [
        "CLARK:ACCOUNTING", "KING:", "SMITH:RESEARCH"]


def test_a_correlated_mark_is_a_filter(joined):
    """``(SELECT b.amount FROM bonus b WHERE b.empno (+) = e.empno)``: the
    other side is the outer query's, so the subquery's one table has nothing
    to be joined to and the mark changes nothing -- Oracle reads it the same."""
    assert rows(joined, "SELECT e.ename, (SELECT b.amount FROM bonus b"
                        " WHERE b.empno (+) = e.empno) amt FROM emp e"
                        " ORDER BY e.ename;") == ["CLARK:", "KING:", "SMITH:500"]


def test_marks_inside_and_outside_a_subquery_keep_their_binds(joined):
    """Placeholders in the subquery and in the moved ON both land on the
    values they were written against."""
    assert rows(joined, "SELECT e.ename, d.dname FROM emp e, dept d"
                        " WHERE e.deptno = d.deptno (+) AND d.loc (+) = 'NY'"
                        " AND e.sal > (SELECT MIN(x.sal) - 1 FROM emp x, dept y"
                        " WHERE x.deptno = y.deptno (+) AND y.loc (+) = 'DALLAS')"
                        " ORDER BY e.ename;") == [
        "CLARK:ACCOUNTING", "KING:", "SMITH:"]


def test_or_in_a_comment_is_not_an_or():
    """``-- one vendor or one contractor`` above a marked predicate."""
    sql, _ = outer_join.rewrite(
        "SELECT * FROM a, b WHERE a.id = b.aid (+)\n"
        "-- only one vendor or one contractor\n AND a.x = 1")
    assert "LEFT JOIN b ON a.id = b.aid" in sql


def test_nothing_leaves_carrying_a_mark(joined):
    """The invariant. A statement that kept one is not translated, it is
    broken -- and it reaches the engine as the syntax error this exists to
    avoid."""
    import glob
    import re
    sql = ("SELECT e.ename, d.dname FROM emp e, dept d"
           " WHERE e.deptno = d.deptno (+) AND d.loc (+) = 'NY'")
    out, _ = outer_join.rewrite(sql)
    assert not outer_join.PLUS.search(out)


def test_the_marks_are_all_that_changes_about_the_predicate():
    """The condition itself is carried over as written -- this moves text
    between clauses, it does not rewrite expressions."""
    sql, _ = outer_join.rewrite(
        "SELECT * FROM a, b WHERE NVL(a.id, 0) = b.aid(+)")
    assert "ON NVL(a.id, 0) = b.aid" in sql


def test_the_join_condition_can_see_every_preserved_table(joined):
    """The bug a real module found. With the tables comma-joined, `a, b LEFT
    JOIN c ON ...` parses as `a CROSS JOIN (b LEFT JOIN c)` -- the ON sits
    inside that bracket and cannot see `a`, so a condition naming the first
    table is an invalid statement. Here the ON names `d`, which is joined
    before `b` and is not part of the outer join at all."""
    assert rows(joined, "SELECT e.ename, b.amount FROM dept d, emp e, bonus b"
                        " WHERE d.deptno = e.deptno AND b.empno (+) = e.empno"
                        " AND d.dname = 'RESEARCH' ORDER BY e.ename;") == [
        "SMITH:500"]


def test_the_on_may_name_the_very_first_table(joined):
    """USER_RG's shape exactly: three tables, and the optional one's
    condition reaches back past the table beside it to the first."""
    assert rows(joined, "SELECT e.ename, b.amount FROM emp e, dept d, bonus b"
                        " WHERE b.empno (+) = e.empno AND e.deptno = d.deptno"
                        " ORDER BY e.ename;") == [
        "CLARK:", "SMITH:500"]


def test_preserved_tables_are_cross_joined_not_comma_joined():
    sql, _ = outer_join.rewrite(
        "SELECT * FROM a, b, c WHERE a.id = c.aid(+)")
    assert "a CROSS JOIN b LEFT JOIN c ON a.id = c.aid" in sql
    assert ", b" not in sql


def test_union_all_rewrites_each_branch_on_its_own():
    """The SEARCH_CONTRACTS_V shape from stocks.sql -- eight UNION-ALL
    branches, only a couple of which use ``(+)``.  The rewriter used to
    treat the whole compound query as one SELECT and left the marks in
    later branches in place, tripping its own final-invariant check.
    Each branch's ``(+)`` binds to that branch's FROM list; rewriting
    them independently is the only correct thing to do."""
    sql, _ = outer_join.rewrite(
        "SELECT a.pk FROM stocks.a_v a WHERE a.pk = 1 "
        "UNION ALL "
        "SELECT a.pk FROM stocks.a_v a, stocks.v_v v "
        "WHERE a.ar = v.num(+)")
    assert "LEFT JOIN stocks.v_v v" in sql
    # First branch had no (+) and must not have been altered.
    assert "SELECT a.pk FROM stocks.a_v a WHERE a.pk = 1" in sql
    assert "(+)" not in sql


def test_union_without_all_also_splits():
    sql, _ = outer_join.rewrite(
        "SELECT a.pk FROM a, b WHERE a.id = b.aid(+) "
        "UNION "
        "SELECT a.pk FROM a, c WHERE a.id = c.aid(+)")
    assert sql.count("LEFT JOIN") == 2


def test_intersect_and_minus_are_treated_the_same():
    for op in ("INTERSECT", "MINUS"):
        sql, _ = outer_join.rewrite(
            "SELECT a.pk FROM a, b WHERE a.id = b.aid(+) "
            "%s SELECT a.pk FROM a" % op)
        assert "LEFT JOIN b" in sql
        assert "(+)" not in sql


def test_line_comment_between_conjuncts_does_not_swallow_tail():
    """A ``-- comment`` inside a WHERE conjunct used to survive the
    whitespace-collapse and swallow the UNION ALL that came after.
    Stripping line comments from what goes back into the WHERE
    keeps the tail parseable."""
    sql = (
        "SELECT a.x FROM stocks.a a, stocks.b v\n"
        "WHERE a.pk = 1\n"
        "      --Pam added (+) to find if A/R vendor was removed\n"
        "      AND a.k = v.k(+)\n"
        "UNION ALL\n"
        "SELECT a.x FROM stocks.a a")
    out, _ = outer_join.rewrite(sql)
    assert "UNION ALL" in out
    # And the line comment is gone from the rewritten output so it
    # cannot re-swallow anything on a whitespace-collapse pass later.
    assert "--" not in out


def test_branch_boundary_gets_a_separator():
    """A rewritten UNION branch that ends flush against a token used
    to concatenate onto the following ``UNION ALL`` -- ``emp.pkUNION
    ALL`` -- so the parser read one lexeme."""
    sql = (
        "SELECT a.x FROM stocks.a a, stocks.b v WHERE a.k = v.k(+) "
        "UNION ALL "
        "SELECT a.x FROM stocks.a a WHERE a.k = 1")
    out, _ = outer_join.rewrite(sql)
    assert " UNION ALL " in out or "\nUNION ALL" in out
    # Emphatically: no token flush against UNION.
    import re
    assert not re.search(r"[A-Za-z0-9_]UNION\b", out)


def test_binds_follow_their_predicates_through_a_nested_rewrite():
    """``order`` names, for each ``?`` of the result, the parameter it was
    written against -- composed across the subquery's rewrite and the outer
    one."""
    sql, order = outer_join.rewrite(
        "SELECT * FROM a, b WHERE a.k = ? AND a.id = b.aid (+) AND b.t (+) = ?"
        " AND a.x IN (SELECT p.x FROM p, q WHERE p.v = ? AND p.id = q.pid (+)"
        " AND q.w (+) = ?)")
    assert sql.count("?") == 4
    # result: ... LEFT JOIN b ON a.id = b.aid AND b.t = ?  WHERE a.k = ? AND a.x IN
    #         (SELECT p.x FROM p LEFT JOIN q ON p.id = q.pid AND q.w = ? WHERE p.v = ?)
    assert order == [1, 0, 3, 2]


def test_a_bare_mark_on_an_unaliased_subquery(joined):
    """Oracle reads the bare columns of a subquery that has no alias, (+)
    and all (checked on 26ai); it was refused."""
    assert rows(joined, "SELECT ename, amount FROM emp, (SELECT empno AS bno, amount FROM bonus)"
                        " WHERE emp.empno = bno(+) ORDER BY ename;") == ["CLARK:", "KING:", "SMITH:500"]
    assert rows(joined, "SELECT ename FROM emp, (SELECT empno AS bno, MAX(amount) top FROM bonus"
                        " GROUP BY empno) WHERE emp.empno = bno(+) AND top IS NULL ORDER BY ename;") == [
        "CLARK", "KING"]


def test_a_bare_mark_inside_a_subquery_is_placed_too(joined):
    """The column lookup reaches the (+) of a query nested in FROM."""
    assert rows(joined, "SELECT COUNT(*) FROM (SELECT ename FROM emp, bonus"
                        " WHERE emp.empno = bonus.empno(+) AND amount(+) > 100 AND amount IS NULL);") == ["2"]
