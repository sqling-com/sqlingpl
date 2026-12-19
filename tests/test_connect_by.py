"""Oracle hierarchical SELECT (``CONNECT BY``) lowered to WITH RECURSIVE.

The suite covers the Phase 1 shapes: SELECT over a single table with
``START WITH``, ``CONNECT BY [PRIOR]``, ``LEVEL``,
``SYS_CONNECT_BY_PATH``, ``CONNECT_BY_ROOT`` and ``ORDER SIBLINGS BY``.
Every case runs on SQLite, DuckDB, and Postgres via the shared
fixture; the rewritten CTE is portable across all three.
"""

from __future__ import annotations

import io
import os
import re
import pytest

from sqlingpl.interpreter import Interpreter


_ENGINES = ["sqlite", "duckdb"]
_DSN = os.environ.get("SQLINGPL_POSTGRES_DSN")
if _DSN:
    try:
        import psycopg  # noqa: F401
        _ENGINES.append("postgres")
    except ImportError:
        pass


@pytest.fixture(params=_ENGINES)
def interp(request):
    stream = io.StringIO()
    engine = request.param
    kwargs = {"stream": stream, "db_engine": engine}
    if engine == "postgres":
        kwargs["database"] = _DSN
        import psycopg
        with psycopg.connect(
                _DSN if "=" in _DSN or "://" in _DSN else "dbname=%s" % _DSN,
                autocommit=True) as c:
            for t in ("emp_rows", "bom_rows", "folder_rows", "node_rows",
                      "dept_rows", "emp_dept_rows"):
                try:
                    c.execute("DROP TABLE IF EXISTS %s CASCADE" % t)
                except Exception:
                    pass
    else:
        kwargs["database"] = ":memory:"
    db = Interpreter(**kwargs)
    yield db, stream, engine
    try:
        db.close()
    except Exception:
        pass


def _rows(db, sql):
    rewritten, params = db.engine.prepare(sql, lambda _name: (False, None))
    result = db.engine.execute(rewritten, params=params, fetch=True)
    return [tuple(_normal(v) for v in row) for row in result.rows]


def _normal(v):
    from decimal import Decimal
    if isinstance(v, Decimal):
        if v == v.to_integral_value():
            return int(v)
        return float(v)
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float, str)) or v is None:
        return v
    return str(v)


def _make_emp(db):
    db.run_source("""
        CREATE TABLE emp_rows (empno NUMBER, name VARCHAR2(20), mgr NUMBER);
        INSERT INTO emp_rows VALUES (1, 'King',  NULL);
        INSERT INTO emp_rows VALUES (2, 'Clark', 1);
        INSERT INTO emp_rows VALUES (3, 'Blake', 1);
        INSERT INTO emp_rows VALUES (4, 'Jones', 1);
        INSERT INTO emp_rows VALUES (5, 'Scott', 4);
        INSERT INTO emp_rows VALUES (6, 'Smith', 5);
        INSERT INTO emp_rows VALUES (7, 'Allen', 3);
    """)


# ---------------------------------------------------------------------------
# The core walk
# ---------------------------------------------------------------------------

def test_connect_by_walks_the_tree_with_level(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT LEVEL, name
          FROM emp_rows
         START WITH mgr IS NULL
         CONNECT BY PRIOR empno = mgr
         ORDER SIBLINGS BY name
    """)
    assert rows == [(1, 'King'),
                    (2, 'Blake'), (3, 'Allen'),
                    (2, 'Clark'),
                    (2, 'Jones'), (3, 'Scott'), (4, 'Smith')]


def test_connect_by_with_from_alias(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT LEVEL, e.name
          FROM emp_rows e
         START WITH e.mgr IS NULL
         CONNECT BY PRIOR e.empno = e.mgr
         ORDER SIBLINGS BY e.name
    """)
    assert rows[0] == (1, 'King')
    assert len(rows) == 7


def test_connect_by_root_names_the_ancestor(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT LEVEL, name, CONNECT_BY_ROOT name AS boss
          FROM emp_rows
         START WITH name = 'Jones'
         CONNECT BY PRIOR empno = mgr
         ORDER SIBLINGS BY name
    """)
    # The sub-tree rooted at Jones: Jones -> Scott -> Smith.
    assert rows == [(1, 'Jones', 'Jones'),
                    (2, 'Scott', 'Jones'),
                    (3, 'Smith', 'Jones')]


def test_sys_connect_by_path_builds_breadcrumb(interp):
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT LEVEL, name, SYS_CONNECT_BY_PATH(name, '/') AS path
          FROM emp_rows
         START WITH mgr IS NULL
         CONNECT BY PRIOR empno = mgr
         ORDER SIBLINGS BY name
    """)
    paths = {name: path for _lvl, name, path in rows}
    assert paths["King"] == "/King"
    assert paths["Clark"] == "/King/Clark"
    assert paths["Scott"] == "/King/Jones/Scott"
    assert paths["Smith"] == "/King/Jones/Scott/Smith"


def test_two_sys_connect_by_paths_in_same_query(interp):
    """A query may reference SYS_CONNECT_BY_PATH twice with
    different arguments -- each gets its own carry-forward column.
    """
    db, _s, _engine = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT name,
               SYS_CONNECT_BY_PATH(name, '/')  AS name_path,
               SYS_CONNECT_BY_PATH(empno, '.') AS id_path
          FROM emp_rows
         START WITH mgr IS NULL
         CONNECT BY PRIOR empno = mgr
         ORDER SIBLINGS BY name
    """)
    smith = next(r for r in rows if r[0] == "Smith")
    assert smith[1] == "/King/Jones/Scott/Smith"
    # DuckDB writes a number as text in its own way -- ".0" for a NUMBER,
    # which it holds as a DOUBLE ("1.000" when it was a DECIMAL); Oracle and
    # the other engines produce ".1.4.5.6".  Compare after normalising the
    # DuckDB form so the shape -- separator + path of ids -- is what's asserted.
    normalised = re.sub(r"\.0+(?=\.|$)", "", smith[2])
    assert normalised == ".1.4.5.6"


def test_where_filters_the_walk_result(interp):
    """A WHERE clause co-exists with START WITH -- Oracle applies
    it to the walk's output, not to the anchor pool.  Phase 2
    moves it to the outer SELECT so a predicate on LEVEL or on
    any walk-derived column resolves correctly."""
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT LEVEL, name
          FROM emp_rows
         WHERE empno <> 7
         START WITH mgr IS NULL
         CONNECT BY PRIOR empno = mgr
         ORDER SIBLINGS BY name
    """)
    names = {r[1] for r in rows}
    assert "Allen" not in names             # empno=7 filtered out
    assert names == {"King", "Blake", "Clark",
                     "Jones", "Scott", "Smith"}


def test_connect_by_from_a_non_root(interp):
    """START WITH on a mid-tree node -- the walk descends only."""
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT LEVEL, name
          FROM emp_rows
         START WITH name = 'Scott'
         CONNECT BY PRIOR empno = mgr
         ORDER SIBLINGS BY name
    """)
    assert [r[1] for r in rows] == ["Scott", "Smith"]
    assert [r[0] for r in rows] == [1, 2]


# ---------------------------------------------------------------------------
# BOM-style parts explosion
# ---------------------------------------------------------------------------

def test_connect_by_bill_of_materials(interp):
    db, _s, _e = interp
    db.run_source("""
        CREATE TABLE bom_rows (part VARCHAR2(10), parent VARCHAR2(10),
                               qty NUMBER);
        INSERT INTO bom_rows VALUES ('bike',   NULL,     1);
        INSERT INTO bom_rows VALUES ('frame',  'bike',   1);
        INSERT INTO bom_rows VALUES ('wheel',  'bike',   2);
        INSERT INTO bom_rows VALUES ('spoke',  'wheel', 32);
        INSERT INTO bom_rows VALUES ('tire',   'wheel',  1);
    """)
    rows = _rows(db, """
        SELECT LEVEL, part, qty, SYS_CONNECT_BY_PATH(part, '/') AS path
          FROM bom_rows
         START WITH parent IS NULL
         CONNECT BY PRIOR part = parent
         ORDER SIBLINGS BY part
    """)
    assert rows == [
        (1, 'bike',  1, '/bike'),
        (2, 'frame', 1, '/bike/frame'),
        (2, 'wheel', 2, '/bike/wheel'),
        (3, 'spoke', 32, '/bike/wheel/spoke'),
        (3, 'tire',  1, '/bike/wheel/tire'),
    ]


# ---------------------------------------------------------------------------
# Folder tree with a path accumulator used in the predicate
# ---------------------------------------------------------------------------

def test_connect_by_folder_depth_filter(interp):
    """Walk a folder tree, then outer-WHERE on the carried LEVEL to
    cap depth.  Phase 1 doesn't push the outer WHERE back into the
    walk, so the full tree is produced and the outer SELECT prunes."""
    db, _s, _e = interp
    db.run_source("""
        CREATE TABLE folder_rows (id NUMBER, name VARCHAR2(20),
                                   parent NUMBER);
        INSERT INTO folder_rows VALUES (1, 'root',    NULL);
        INSERT INTO folder_rows VALUES (2, 'docs',    1);
        INSERT INTO folder_rows VALUES (3, 'src',     1);
        INSERT INTO folder_rows VALUES (4, 'readme',  2);
        INSERT INTO folder_rows VALUES (5, 'guide',   2);
        INSERT INTO folder_rows VALUES (6, 'main.py', 3);
    """)
    rows = _rows(db, """
        SELECT * FROM (
          SELECT LEVEL AS depth, name
            FROM folder_rows
           START WITH parent IS NULL
           CONNECT BY PRIOR id = parent
           ORDER SIBLINGS BY name
        ) t
        WHERE depth <= 2
    """)
    names = {r[1] for r in rows}
    assert names == {"root", "docs", "src"}


# ---------------------------------------------------------------------------
# Idempotence + non-recursive SELECTs
# ---------------------------------------------------------------------------

def test_plain_select_is_untouched(interp):
    """A SELECT with no CONNECT BY must survive the rewriter
    unchanged -- the detector short-circuits early."""
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, "SELECT COUNT(*) FROM emp_rows")
    assert rows == [(7,)]


# ---------------------------------------------------------------------------
# Phase 2: CONNECT_BY_ISLEAF
# ---------------------------------------------------------------------------

def test_connect_by_isleaf_marks_leaf_rows(interp):
    """A row is a leaf when no walk row descends from it.  The
    outer-SELECT ``NOT EXISTS`` lookup against the walk gives the
    answer per row."""
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT name, CONNECT_BY_ISLEAF AS leaf
          FROM emp_rows
         START WITH mgr IS NULL
         CONNECT BY PRIOR empno = mgr
         ORDER SIBLINGS BY name
    """)
    leaves = {name for name, leaf in rows if leaf == 1}
    # Allen, Blake-under-wait-Blake-has-Allen...
    # King (1) -> Blake (3) -> Allen (7)       Allen is a leaf.
    #           -> Clark (2)                   Clark is a leaf.
    #           -> Jones (4) -> Scott (5) -> Smith (6)  Smith is a leaf.
    assert leaves == {"Allen", "Clark", "Smith"}


def test_connect_by_isleaf_in_where_clause(interp):
    """CONNECT_BY_ISLEAF can filter in the outer WHERE too; a
    "show only the leaves" query is a common Oracle idiom."""
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT name
          FROM emp_rows
         WHERE CONNECT_BY_ISLEAF = 1
         START WITH mgr IS NULL
         CONNECT BY PRIOR empno = mgr
         ORDER SIBLINGS BY name
    """)
    assert {name for (name,) in rows} == {"Allen", "Clark", "Smith"}


# ---------------------------------------------------------------------------
# Phase 2: NOCYCLE + CONNECT_BY_ISCYCLE
# ---------------------------------------------------------------------------

def test_nocycle_prevents_runaway_walk(interp):
    """A cycle in the data (A -> B -> C -> A) would normally
    recurse forever; ``NOCYCLE`` cuts the step before the repeat."""
    db, _s, _e = interp
    db.run_source("""
        CREATE TABLE node_rows (id NUMBER, next_id NUMBER, name VARCHAR2(10));
        INSERT INTO node_rows VALUES (1, 2, 'A');
        INSERT INTO node_rows VALUES (2, 3, 'B');
        INSERT INTO node_rows VALUES (3, 1, 'C');
    """)
    rows = _rows(db, """
        SELECT name, LEVEL
          FROM node_rows
         START WITH id = 1
         CONNECT BY NOCYCLE PRIOR next_id = id
    """)
    names = [r[0] for r in rows]
    assert names == ["A", "B", "C"]


def test_connect_by_iscycle_flags_the_closing_row(interp):
    """``CONNECT_BY_ISCYCLE`` reads 1 on the row whose child would
    have revisited an already-walked node."""
    db, _s, _e = interp
    db.run_source("""
        CREATE TABLE node_rows (id NUMBER, next_id NUMBER, name VARCHAR2(10));
        INSERT INTO node_rows VALUES (1, 2, 'A');
        INSERT INTO node_rows VALUES (2, 3, 'B');
        INSERT INTO node_rows VALUES (3, 1, 'C');
    """)
    rows = _rows(db, """
        SELECT name, CONNECT_BY_ISCYCLE AS cyc
          FROM node_rows
         START WITH id = 1
         CONNECT BY NOCYCLE PRIOR next_id = id
    """)
    # C would have led back to A -- it's the cycle-closing row.
    cycle_rows = [r[0] for r in rows if r[1] == 1]
    assert cycle_rows == ["C"]


# ---------------------------------------------------------------------------
# Phase 2: outer WHERE on walk-derived columns
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Phase 3: multi-table FROM
# ---------------------------------------------------------------------------

def _make_dept(db):
    db.run_source("""
        CREATE TABLE dept_rows (deptno NUMBER, dname VARCHAR2(20));
        INSERT INTO dept_rows VALUES (10, 'Accounting');
        INSERT INTO dept_rows VALUES (20, 'Research');
    """)


def test_connect_by_joined_to_a_lookup_table(interp):
    """``FROM emp e, dept d WHERE e.deptno = d.deptno`` with a
    CONNECT BY on emp -- the walk takes emp, dept joins per row."""
    db, _s, _e = interp
    _make_emp(db)
    _make_dept(db)
    # Give the employees a deptno so the join finds something.
    db.run_source("""
        UPDATE emp_rows SET mgr = NULL, empno = 1 WHERE name = 'King';
        UPDATE emp_rows SET mgr = 1 WHERE name IN ('Clark','Blake','Jones');
    """)
    # Add deptno column via a parallel table on the fly.
    db.run_source("""
        CREATE TABLE emp_dept_rows (empno NUMBER, deptno NUMBER);
        INSERT INTO emp_dept_rows VALUES (1, 10);
        INSERT INTO emp_dept_rows VALUES (2, 10);
        INSERT INTO emp_dept_rows VALUES (3, 20);
        INSERT INTO emp_dept_rows VALUES (4, 20);
    """)
    rows = _rows(db, """
        SELECT e.name, d.dname, LEVEL
          FROM emp_rows e, emp_dept_rows ed, dept_rows d
         WHERE e.empno = ed.empno AND ed.deptno = d.deptno
         START WITH e.mgr IS NULL
         CONNECT BY PRIOR e.empno = e.mgr
         ORDER SIBLINGS BY e.name
    """)
    # King (1) at dept 10, then Blake/Clark/Jones under him.
    names = {name: (dname, lvl) for name, dname, lvl in rows}
    assert names.get("King") == ("Accounting", 1)
    assert names.get("Clark") == ("Accounting", 2)
    assert names.get("Jones") == ("Research", 2)


def test_connect_by_multi_table_with_second_table_in_select_list_only(interp):
    """A simpler shape -- the join predicate IS the only use of the
    second table; the SELECT list reads its columns too."""
    db, _s, _e = interp
    _make_emp(db)
    _make_dept(db)
    # Pretend every employee is in dept 10.
    rows = _rows(db, """
        SELECT e.name, d.dname
          FROM emp_rows e, dept_rows d
         WHERE d.deptno = 10
         START WITH e.mgr IS NULL
         CONNECT BY PRIOR e.empno = e.mgr
    """)
    # Every walk row is paired with dept 10 (Accounting).
    assert all(dname == "Accounting" for _n, dname in rows)
    names = {r[0] for r in rows}
    assert names == {"King", "Blake", "Clark", "Jones",
                     "Allen", "Scott", "Smith"}


def test_where_on_level_filters_the_walk_output(interp):
    """``WHERE LEVEL <= 2`` applies after the walk, keeping only
    the first two levels."""
    db, _s, _e = interp
    _make_emp(db)
    rows = _rows(db, """
        SELECT LEVEL, name
          FROM emp_rows
         WHERE LEVEL <= 2
         START WITH mgr IS NULL
         CONNECT BY PRIOR empno = mgr
         ORDER SIBLINGS BY name
    """)
    assert {r[1] for r in rows} == {"King", "Blake", "Clark", "Jones"}
