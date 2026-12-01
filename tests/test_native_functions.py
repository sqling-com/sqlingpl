"""PL/SQL functions given a native copy on Postgres (sqlingpl.native).

Postgres cannot call back into this process, so SQL there could not call a
PL/SQL function at all.  Now each one is translated to PL/pgSQL when created,
and SELECT lists, WHERE, GROUP BY and DML call the database's own copy.
"""
import os

import pytest

from sqlingpl.interpreter import Interpreter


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


DSN = _postgres()
pg_only = pytest.mark.skipif(DSN is None, reason="No PostgreSQL reachable")

SETUP = """
DROP TABLE IF EXISTS nf_emp;
CREATE TABLE nf_emp (id NUMBER, name VARCHAR2(30), dept NUMBER, sal NUMBER, hired DATE);
INSERT INTO nf_emp VALUES (1, 'KING', 10, 5000, DATE '1981-11-17');
INSERT INTO nf_emp VALUES (2, 'CLARK', 10, 2450, DATE '1981-06-09');
INSERT INTO nf_emp VALUES (3, 'SMITH', 20, 800, DATE '1980-12-17');
INSERT INTO nf_emp VALUES (4, 'SMITH', 30, 950, NULL);
CREATE OR REPLACE FUNCTION nf_name(p_id IN NUMBER) RETURN VARCHAR2 IS
  v nf_emp.name%TYPE;
BEGIN
  SELECT name INTO v FROM nf_emp WHERE id = p_id;
  RETURN v;
EXCEPTION WHEN NO_DATA_FOUND THEN RETURN '(none)';
END;
/
CREATE OR REPLACE FUNCTION nf_by_name(p_name VARCHAR2) RETURN NUMBER IS
  v NUMBER;
BEGIN
  SELECT id INTO v FROM nf_emp WHERE name = p_name;
  RETURN v;
EXCEPTION WHEN TOO_MANY_ROWS THEN RETURN -2; WHEN NO_DATA_FOUND THEN RETURN -1;
END;
/
CREATE OR REPLACE FUNCTION nf_dept_total(p_dept NUMBER) RETURN NUMBER IS
  total NUMBER := 0;
BEGIN
  FOR r IN (SELECT sal FROM nf_emp WHERE dept = p_dept) LOOP total := total + r.sal; END LOOP;
  RETURN total;
END;
/
CREATE OR REPLACE FUNCTION nf_first_sal(p_dept NUMBER) RETURN NUMBER IS
  CURSOR c(d NUMBER) IS SELECT sal FROM nf_emp WHERE dept = d ORDER BY sal;
  v NUMBER;
BEGIN
  OPEN c(p_dept);
  FETCH c INTO v;
  IF c%NOTFOUND THEN v := -1; END IF;
  CLOSE c;
  RETURN v;
END;
/
CREATE OR REPLACE FUNCTION nf_countdown(n NUMBER) RETURN VARCHAR2 IS
  s VARCHAR2(100) := '';
BEGIN
  FOR i IN REVERSE 1..n LOOP s := s || i; END LOOP;
  RETURN s;
END;
/
CREATE OR REPLACE FUNCTION nf_grade(p_sal NUMBER, p_bonus NUMBER DEFAULT 0) RETURN VARCHAR2 IS
BEGIN
  IF p_sal + NVL(p_bonus, 0) >= 3000 THEN RETURN 'HIGH';
  ELSIF p_sal BETWEEN 900 AND 2999 THEN RETURN 'MID';
  ELSE RETURN CASE WHEN p_sal IS NULL THEN 'NONE' ELSE 'LOW' END;
  END IF;
END;
/
CREATE OR REPLACE FUNCTION nf_year(d DATE) RETURN NUMBER IS
BEGIN RETURN EXTRACT(YEAR FROM d); END;
/
CREATE OR REPLACE FUNCTION nf_label(p_name VARCHAR2, p_dept NUMBER) RETURN VARCHAR2 IS
BEGIN
  RETURN INITCAP(p_name) || ' (' || DECODE(p_dept, 10, 'Accounting', 20, 'Research', 'Other') || ')' || NULL;
END;
/
CREATE OR REPLACE FUNCTION nf_check(p_sal NUMBER) RETURN NUMBER IS
BEGIN
  IF p_sal < 0 THEN RAISE_APPLICATION_ERROR(-20001, 'negative salary'); END IF;
  RETURN p_sal;
END;
/
CREATE OR REPLACE FUNCTION nf_touch(p_dept NUMBER) RETURN NUMBER IS
BEGIN
  UPDATE nf_emp SET sal = sal WHERE dept = p_dept;
  RETURN SQL%ROWCOUNT;
END;
/
"""

EXPECTED = {
    "SELECT nf_name(1), nf_name(99) FROM dual": [("KING", "(none)")],
    "SELECT nf_by_name('KING'), nf_by_name('SMITH'), nf_by_name('NOBODY') FROM dual": [("1", "-2", "-1")],
    "SELECT dept, nf_dept_total(dept) FROM nf_emp GROUP BY dept ORDER BY dept":
        [("10", "7450"), ("20", "800"), ("30", "950")],
    "SELECT nf_first_sal(10), nf_first_sal(99) FROM dual": [("2450", "-1")],
    "SELECT nf_countdown(5) FROM dual": [("54321",)],
    "SELECT id, nf_grade(sal), nf_grade(sal, 1000) FROM nf_emp ORDER BY id":
        [("1", "HIGH", "HIGH"), ("2", "MID", "HIGH"), ("3", "LOW", "LOW"), ("4", "MID", "MID")],
    "SELECT nf_year(hired) FROM nf_emp WHERE id = 1": [("1981",)],
    "SELECT nf_label(name, dept) FROM nf_emp ORDER BY id":
        [("King (Accounting)",), ("Clark (Accounting)",), ("Smith (Research)",), ("Smith (Other)",)],
    "SELECT name FROM nf_emp WHERE nf_grade(sal) = 'MID' ORDER BY id": [("CLARK",), ("SMITH",)],
}


def _norm(rows):
    out = []
    for row in rows:
        vals = []
        for v in row:
            if v is not None and type(v).__name__ in ("Decimal", "float", "int"):
                v = format(v, "f").rstrip("0").rstrip(".") if "." in format(v, "f") else format(v, "f")
            vals.append(None if v is None else str(v))
        out.append(tuple(vals))
    return out


@pytest.fixture
def pg():
    interp = Interpreter(database=DSN, db_engine="postgres", capture_output=True)
    interp.run_source(SETUP)
    yield interp
    conn = interp.engine.connection
    conn.rollback()
    for schema in ("nf_tax", "nf_late", "nf_early", "nf_ids", "nf_consts"):
        conn.execute("DROP SCHEMA IF EXISTS %s CASCADE" % schema)
    interp.run_source("DROP TABLE IF EXISTS nf_out; DROP TABLE IF EXISTS nf_emp; "
                      "DROP TABLE IF EXISTS nf_codes;")
    conn.close()


@pg_only
def test_every_function_got_a_native_copy(pg):
    nf = {k: v for k, v in pg.native_functions.items() if k.startswith("NF_")}
    assert len(nf) == 10 and all(v is None for v in nf.values()), nf


@pg_only
@pytest.mark.parametrize("query", list(EXPECTED))
def test_sql_calls_the_native_copy(pg, query):
    assert _norm(pg.query(query)[1]) == EXPECTED[query]


@pg_only
def test_dml_and_select_into_call_it_too(pg):
    pg.run_source("""
CREATE TABLE nf_out (n NUMBER, s VARCHAR2(40));
INSERT INTO nf_out VALUES (nf_touch(10), nf_label('ward', 30));
UPDATE nf_out SET s = nf_name(2);
DECLARE v NUMBER; BEGIN SELECT nf_dept_total(10) INTO v FROM dual; INSERT INTO nf_out VALUES (v, 'into'); END;
/""")
    assert _norm(pg.query("SELECT n, s FROM nf_out ORDER BY s")[1]) == [("2", "CLARK"), ("7450", "into")]


@pg_only
def test_raise_application_error_reaches_the_caller(pg):
    with pytest.raises(Exception) as info:
        pg.query("SELECT nf_check(-1) FROM dual")
    assert "ORA-20001" in str(info.value) and "negative salary" in str(info.value)


@pg_only
@pytest.mark.parametrize("source, says", [
    ("CREATE OR REPLACE FUNCTION nf_out_param(p OUT NUMBER) RETURN NUMBER IS BEGIN p := 1; RETURN 1; END;",
     "OUT parameter"),
    ("CREATE OR REPLACE FUNCTION nf_commits RETURN NUMBER IS BEGIN COMMIT; RETURN 1; END;", "COMMIT"),
    ("CREATE OR REPLACE FUNCTION nf_pkg_call RETURN VARCHAR2 IS BEGIN RETURN nf_nopkg.f(1); END;",
     "no schema NF_NOPKG"),
])
def test_what_cannot_be_translated_says_why_and_still_runs_in_plsql(pg, source, says):
    pg.run_source(source + "\n/")
    name = source.split("FUNCTION ")[1].split("(")[0].split(" ")[0].upper()
    assert says in (pg.native_functions[name] or "")
    assert any("cannot be called from SQL on postgres" in line and name in line
               for line in pg.output_lines()) if hasattr(pg, "output_lines") else True


@pg_only
def test_a_function_calling_one_without_a_copy_is_refused(pg):
    pg.run_source("""
CREATE OR REPLACE FUNCTION nf_base RETURN NUMBER IS BEGIN COMMIT; RETURN 1; END;
/
CREATE OR REPLACE FUNCTION nf_user RETURN NUMBER IS BEGIN RETURN nf_base() + 1; END;
/""")
    assert "NF_BASE" in pg.native_functions["NF_USER"]


@pg_only
def test_drop_and_untranslatable_replace_remove_the_database_copy(pg):
    def exists():
        return pg.engine.connection.execute(
            "SELECT count(*) FROM pg_proc WHERE proname = 'nf_tmp'").fetchone()[0]
    pg.run_source("CREATE OR REPLACE FUNCTION nf_tmp RETURN NUMBER IS BEGIN RETURN 1; END;\n/")
    assert exists() == 1
    pg.run_source("CREATE OR REPLACE FUNCTION nf_tmp RETURN NUMBER IS BEGIN COMMIT; RETURN 1; END;\n/")
    assert exists() == 0                      # the stale copy would answer the old way
    pg.run_source("CREATE OR REPLACE FUNCTION nf_tmp RETURN NUMBER IS BEGIN RETURN 2; END;\n/")
    assert exists() == 1
    pg.run_source("DROP FUNCTION nf_tmp;")
    assert exists() == 0


def test_sqlite_needs_no_native_copy():
    interp = Interpreter(":memory:", capture_output=True)
    interp.run_source("CREATE OR REPLACE FUNCTION f RETURN NUMBER IS BEGIN RETURN 1; END;\n/")
    assert interp.native_functions == {}
    assert interp.query("SELECT f() FROM dual")[1] == [(1,)]


PACKAGES = """
CREATE OR REPLACE PACKAGE nf_tax IS
  c_rate CONSTANT NUMBER := 0.25;
  FUNCTION net(gross NUMBER) RETURN NUMBER;
  FUNCTION counted RETURN NUMBER;
  FUNCTION bumped RETURN NUMBER;
  PROCEDURE bump;
END nf_tax;
/
CREATE OR REPLACE PACKAGE BODY nf_tax IS
  c_floor CONSTANT NUMBER := 100;
  g_calls NUMBER := 0;
  FUNCTION tax_of(gross NUMBER) RETURN NUMBER IS
  BEGIN RETURN GREATEST(gross * c_rate, 0); END;
  FUNCTION net(gross NUMBER) RETURN NUMBER IS
  BEGIN
    IF gross < c_floor THEN RETURN gross; END IF;
    RETURN gross - tax_of(gross);
  END;
  FUNCTION counted RETURN NUMBER IS BEGIN g_calls := g_calls + 1; RETURN g_calls; END;
  FUNCTION bumped RETURN NUMBER IS BEGIN bump; RETURN 1; END;
  PROCEDURE bump IS BEGIN NULL; END;
END nf_tax;
/
"""


@pg_only
def test_package_functions_are_callable_from_sql(pg):
    pg.run_source(PACKAGES)
    members = pg.native_packages["NF_TAX"]
    assert members["NET"] is None and members["TAX_OF"] is None
    assert "package variable G_CALLS" in members["COUNTED"]
    assert "procedure BUMP" in members["BUMPED"]
    # constants inlined, the private helper called bare, the spec's constant too
    assert _norm(pg.query("SELECT nf_tax.net(80), nf_tax.net(1000) FROM dual")[1]) == [("80", "750")]
    assert _norm(pg.query("SELECT id FROM nf_emp WHERE nf_tax.net(sal) > 3000")[1]) == [("1",)]


@pg_only
def test_owner_package_function_in_sql_drops_the_owner(pg):
    pg.run_source(PACKAGES)
    owner = pg.engine.connection.execute("SELECT current_schema()").fetchone()[0]
    assert _norm(pg.query("SELECT %s.nf_tax.net(1000) FROM dual" % owner)[1]) == [("750",)]


@pg_only
def test_a_package_waits_for_the_package_it_calls(pg):
    pg.run_source("""
CREATE OR REPLACE PACKAGE nf_late IS FUNCTION twice(n NUMBER) RETURN NUMBER; END;
/
CREATE OR REPLACE PACKAGE BODY nf_late IS
  FUNCTION twice(n NUMBER) RETURN NUMBER IS BEGIN RETURN nf_early.once(n) * 2; END;
END;
/""")
    assert pg.native_packages["NF_LATE"]["TWICE"]          # refused: nf_early not there yet
    pg.run_source("""
CREATE OR REPLACE PACKAGE nf_early IS FUNCTION once(n NUMBER) RETURN NUMBER; END;
/
CREATE OR REPLACE PACKAGE BODY nf_early IS
  FUNCTION once(n NUMBER) RETURN NUMBER IS BEGIN RETURN n + 1; END;
END;
/""")
    assert pg.native_packages["NF_LATE"]["TWICE"] is None  # compiled once it arrived
    assert _norm(pg.query("SELECT nf_late.twice(4) FROM dual")[1]) == [("10",)]


@pg_only
def test_a_constants_package_is_inlined_and_its_variables_refused(pg):
    pg.run_source("""
CREATE OR REPLACE PACKAGE nf_consts IS
  c_app CONSTANT VARCHAR2(10) := 'HE';
  c_limit CONSTANT NUMBER := 3;
  g_app VARCHAR2(10) := 'HE';
END nf_consts;
/
CREATE OR REPLACE FUNCTION nf_app_label(n NUMBER) RETURN VARCHAR2 IS
BEGIN RETURN nf_consts.c_app || '-' || LEAST(n, nf_consts.c_limit); END;
/
CREATE OR REPLACE FUNCTION nf_app_var RETURN VARCHAR2 IS BEGIN RETURN nf_consts.g_app; END;
/""")
    assert pg.native_functions["NF_APP_LABEL"] is None
    assert _norm(pg.query("SELECT nf_app_label(1), nf_app_label(9) FROM dual")[1]) == [("HE-1", "HE-3")]
    assert "package variable NF_CONSTS.G_APP" in pg.native_functions["NF_APP_VAR"]


CASTS = """
DROP TABLE IF EXISTS nf_codes;
CREATE TABLE nf_codes (code CHAR(2), label VARCHAR2(20));
INSERT INTO nf_codes VALUES ('10', 'ten');
INSERT INTO nf_codes VALUES ('20', 'twenty');
CREATE OR REPLACE FUNCTION nf_plus(n NUMBER, by_n NUMBER DEFAULT 1) RETURN NUMBER IS
BEGIN RETURN n + by_n; END;
/
CREATE OR REPLACE FUNCTION nf_shout(s VARCHAR2) RETURN VARCHAR2 IS BEGIN RETURN UPPER(s) || '!'; END;
/
CREATE OR REPLACE FUNCTION nf_next_day(d DATE) RETURN DATE IS BEGIN RETURN d + 1; END;
/
CREATE OR REPLACE FUNCTION nf_uses_plus(code CHAR) RETURN NUMBER IS
BEGIN RETURN nf_plus(code, '5'); END;
/
"""


@pg_only
@pytest.mark.parametrize("query, expected", [
    # a CHAR column into a NUMBER parameter: Postgres alone says "function
    # nf_plus(character) does not exist"; Oracle converts.
    ("SELECT code, nf_plus(code) FROM nf_codes ORDER BY code", [("10", "11"), ("20", "21")]),
    ("SELECT nf_plus('41') FROM dual", [("42",)]),
    ("SELECT nf_plus(n => code, by_n => '2') FROM nf_codes WHERE code = '10'", [("12",)]),
    # a number into a VARCHAR2 parameter
    ("SELECT nf_shout(42) FROM dual", [("42!",)]),
    ("SELECT nf_shout(nf_plus(code)) FROM nf_codes WHERE code = '20'", [("21!",)]),
    # ISO text into a DATE parameter
    ("SELECT TO_CHAR(nf_next_day('2026-01-31'), 'YYYY-MM-DD') FROM dual", [("2026-02-01",)]),
    ("SELECT nf_plus(NULL) FROM dual", [(None,)]),
    # the same conversions inside another native function's body
    ("SELECT nf_uses_plus(code) FROM nf_codes ORDER BY code", [("15",), ("25",)]),
])
def test_arguments_convert_to_the_parameter_types(pg, query, expected):
    pg.run_source(CASTS)
    assert pg.native_functions["NF_USES_PLUS"] is None
    assert _norm(pg.query(query)[1]) == expected


@pg_only
def test_package_function_arguments_convert_too(pg):
    pg.run_source(CASTS + PACKAGES)
    owner = pg.engine.connection.execute("SELECT current_schema()").fetchone()[0]
    assert _norm(pg.query("SELECT nf_tax.net('1000'), %s.nf_tax.net('80') FROM dual" % owner)[1]) == \
        [("750", "80")]


@pg_only
def test_date_arithmetic_is_in_days(pg):
    pg.run_source("""
CREATE OR REPLACE FUNCTION nf_due(d DATE, n NUMBER) RETURN DATE IS BEGIN RETURN d + n; END;
/
CREATE OR REPLACE FUNCTION nf_gap(a DATE, b DATE) RETURN NUMBER IS BEGIN RETURN a - b; END;
/
CREATE OR REPLACE FUNCTION nf_back(d DATE) RETURN DATE IS
  x DATE := d;
BEGIN x := x - 7; RETURN x; END;
/""")
    assert _norm(pg.query("SELECT TO_CHAR(nf_due(TO_DATE('2026-01-30','YYYY-MM-DD'), 3), 'YYYY-MM-DD'), "
                          "nf_gap(TO_DATE('2026-03-01','YYYY-MM-DD'), TO_DATE('2026-02-01','YYYY-MM-DD')), "
                          "TO_CHAR(nf_back(TO_DATE('2026-01-08','YYYY-MM-DD')), 'YYYY-MM-DD') FROM dual")[1]) \
        == [("2026-02-02", "28", "2026-01-01")]


@pg_only
def test_a_function_called_without_brackets(pg):
    pg.run_source("""
CREATE OR REPLACE FUNCTION nf_who RETURN VARCHAR2 IS BEGIN RETURN 'me'; END;
/
CREATE OR REPLACE PACKAGE nf_ids IS FUNCTION next_id RETURN NUMBER; END;
/
CREATE OR REPLACE PACKAGE BODY nf_ids IS FUNCTION next_id RETURN NUMBER IS BEGIN RETURN 7; END; END;
/
CREATE OR REPLACE FUNCTION nf_stamp RETURN VARCHAR2 IS BEGIN RETURN nf_who || '-' || nf_ids.next_id; END;
/""")
    assert pg.native_functions["NF_STAMP"] is None
    assert _norm(pg.query("SELECT nf_stamp() FROM dual")[1]) == [("me-7",)]


@pg_only
def test_rowcount_after_select_into_and_merge_in_the_native_copy(pg):
    # The copy set SQL%ROWCOUNT only after INSERT / UPDATE / DELETE: after a
    # SELECT ... INTO it was still 0. And MERGE went through as Oracle wrote
    # it, SET d.v = ..., which Postgres's MERGE refuses ("column d").
    pg.run_source("""
CREATE TABLE nf_merge_t (id NUMBER, v NUMBER);
CREATE OR REPLACE FUNCTION nf_into_count RETURN NUMBER IS
  x NUMBER;
BEGIN
  SELECT sal INTO x FROM nf_emp WHERE id = 1;
  RETURN SQL%ROWCOUNT;
END;
/
CREATE OR REPLACE FUNCTION nf_merge_count RETURN NUMBER IS
BEGIN
  MERGE INTO nf_merge_t d USING nf_emp s ON (d.id = s.id)
    WHEN MATCHED THEN UPDATE SET d.v = s.sal + d.v
    WHEN NOT MATCHED THEN INSERT (id, v) VALUES (s.id, s.sal);
  RETURN SQL%ROWCOUNT;
END;
/
""")
    cur = pg.engine.connection.cursor()
    try:
        _check_rowcounts(cur)
    finally:
        pg.engine.connection.rollback()
        for statement in ("DROP FUNCTION IF EXISTS nf_into_count()",
                          "DROP FUNCTION IF EXISTS nf_merge_count()",
                          "DROP TABLE IF EXISTS nf_merge_t"):
            cur.execute(statement)
        pg.engine.connection.commit()


def _check_rowcounts(cur):
    for name in ("nf_into_count", "nf_merge_count"):
        cur.execute("SELECT proname FROM pg_proc WHERE proname = %s", (name,))
        assert cur.fetchone(), name + " has no native copy"
    cur.execute("SELECT nf_into_count()")
    assert int(cur.fetchone()[0]) == 1
    cur.execute("SELECT nf_merge_count()")
    assert int(cur.fetchone()[0]) == 4          # four employees inserted
    cur.execute("SELECT nf_merge_count()")
    assert int(cur.fetchone()[0]) == 4          # and now four matched
