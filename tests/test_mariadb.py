"""MariaDB backend: the text rewrites, and live round trips.

The rewrite tests need no server.  The live ones are skipped unless a
MariaDB answers at ``SQLINGPL_MARIADB_URL`` (default
``mariadb://sqling:sqling@127.0.0.1:3306``, the local Docker container).
Each run works in a database of its own, ``sqlingpl_t_<random>``, and
drops it -- and its catalog database -- on the way out.
"""
from __future__ import annotations

import io
import os
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from sqlingpl import mariadb
from sqlingpl.mariadb import (oracle_type, parse_target, restore_labels,
                              rewrite_calls, rewrite_sequences, rewrite_types,
                              split_update_returning, to_mariadb)


# ---------------------------------------------------------------------------
# Rewrites (no server)
# ---------------------------------------------------------------------------

def test_missing_functions_point_at_sqlingpl_sys():
    assert rewrite_calls("SELECT INITCAP(name) FROM t") == \
        "SELECT sqlingpl_sys.initcap(name) FROM t"
    assert rewrite_calls("SELECT TRANSLATE(a, 'ab', 'xy') FROM t") == \
        "SELECT sqlingpl_sys.translate(a, 'ab', 'xy') FROM t"


def test_short_argument_lists_are_padded_to_the_stored_signature():
    assert rewrite_calls("INSTR(s, 'b', 2)") == "sqlingpl_sys.instr(s, 'b', 2, 1)"
    assert rewrite_calls("TO_CHAR(n)") == "sqlingpl_sys.to_char(n, NULL)"
    assert rewrite_calls("REGEXP_LIKE(s, '^a')") == \
        "sqlingpl_sys.regexp_like(s, '^a', NULL)"


def test_native_arities_are_left_alone():
    # Two-argument INSTR and REGEXP_SUBSTR are MariaDB's own.
    assert rewrite_calls("INSTR(s, 'b')") == "INSTR(s, 'b')"
    assert rewrite_calls("REGEXP_SUBSTR(s, '[0-9]+')") == "REGEXP_SUBSTR(s, '[0-9]+')"


def test_calls_nest_and_quoted_text_is_untouched():
    assert rewrite_calls("INITCAP(TRANSLATE(a, 'x', 'y'))") == \
        "sqlingpl_sys.initcap(sqlingpl_sys.translate(a, 'x', 'y'))"
    assert rewrite_calls("SELECT 'INITCAP(x)' FROM dual") == \
        "SELECT 'INITCAP(x)' FROM dual"


def test_qualified_and_longer_names_are_not_calls_to_rewrite():
    assert rewrite_calls("pkg.initcap(x)") == "pkg.initcap(x)"
    assert rewrite_calls("my_initcap(x)") == "my_initcap(x)"


def test_sys_context_carries_the_callers_database():
    # DATABASE() inside a stored function names the function's database.
    assert rewrite_calls("SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA')") == \
        "sqlingpl_sys.sys_context('USERENV', 'CURRENT_SCHEMA', DATABASE())"


def test_trunc_of_a_number_becomes_truncate():
    assert rewrite_calls("TRUNC(sal, 1)") == "TRUNCATE(sal, 1)"
    assert rewrite_calls("TRUNC(12.7)") == "TRUNCATE(12.7, 0)"
    # A format string means a date: MariaDB's own TRUNC.
    assert rewrite_calls("TRUNC(hired, 'MM')") == "TRUNC(hired, 'MM')"
    assert rewrite_calls("TRUNC(SYSDATE)") == "TRUNC(SYSDATE)"
    # Either kind: the stored function looks at the value.
    assert rewrite_calls("TRUNC(x)") == "sqlingpl_sys.trunc_any(x, NULL)"
    assert rewrite_calls("TRUNC((SYSDATE - d) / 365)") == \
        "sqlingpl_sys.trunc_any((SYSDATE - d) / 365, NULL)"


def test_string_agg_becomes_group_concat():
    assert rewrite_calls("string_agg(name, ',' ORDER BY name)") == \
        "GROUP_CONCAT(name ORDER BY name SEPARATOR ',')"


def test_labels_are_put_back_as_written():
    rewritten = []
    rewrite_calls("SELECT INITCAP(TRANSLATE(a, 'x', 'y')) FROM t", rewritten)
    label = "sqlingpl_sys.initcap(sqlingpl_sys.translate(a, 'x', 'y'))"
    assert restore_labels([label, "b"], rewritten) == \
        ["INITCAP(TRANSLATE(a, 'x', 'y'))", "b"]


def test_ddl_types_oracle_mode_refuses():
    sql = rewrite_types("CREATE TABLE t (a NUMBER, b NUMBER(10,2), c NVARCHAR2(20), "
                        "d NCLOB, e BINARY_DOUBLE, f TIMESTAMP(3) WITH TIME ZONE, "
                        "g TIMESTAMP, h LONG RAW, i FLOAT(126))")
    assert "a DECIMAL(65,30)" in sql
    assert "b NUMBER(10,2)" in sql            # Oracle mode takes this one
    assert "c VARCHAR(20)" in sql
    assert "d LONGTEXT" in sql
    assert "e DOUBLE" in sql
    assert "f DATETIME(3)" in sql
    assert "g DATETIME(6)" in sql
    assert "h LONGBLOB" in sql
    assert "i DOUBLE" in sql


def test_types_outside_ddl_only_in_casts():
    assert rewrite_types("SELECT number FROM t") == "SELECT number FROM t"
    assert rewrite_types("SELECT CAST(x AS NUMBER) FROM t") == \
        "SELECT CAST(x AS DECIMAL(65,30)) FROM t"
    assert rewrite_types("SELECT TIMESTAMP '2024-01-01 00:00:00' FROM dual") == \
        "SELECT TIMESTAMP '2024-01-01 00:00:00' FROM dual"


def test_bare_varchar_gets_a_length_that_fits_a_key():
    sql = rewrite_types("CREATE TABLE IF NOT EXISTS s.t (owner VARCHAR NOT NULL, "
                        "name VARCHAR NOT NULL, text VARCHAR, "
                        "PRIMARY KEY (owner, name))")
    assert "owner VARCHAR(120) NOT NULL" in sql
    assert "name VARCHAR(120) NOT NULL" in sql
    assert "text LONGTEXT" in sql
    assert "id VARCHAR(120) PRIMARY KEY" in rewrite_types(
        "CREATE TABLE t (id VARCHAR PRIMARY KEY, v TEXT)")


def test_sequence_spelling():
    assert rewrite_sequences(
        "CREATE SEQUENCE s START WITH 1 INCREMENT BY 1 NO CYCLE") == \
        "CREATE SEQUENCE s START WITH 1 INCREMENT BY 1 NOCYCLE"
    assert rewrite_sequences(
        "CREATE SEQUENCE s MAXVALUE 9999999999999999999999999999 NOORDER") == \
        "CREATE SEQUENCE s NOMAXVALUE"
    assert rewrite_sequences("INSERT INTO t VALUES ((nextval('emp_seq')))") == \
        "INSERT INTO t VALUES ((NEXTVAL(emp_seq)))"
    assert rewrite_sequences("SELECT (currval('hr.s')) FROM dual") == \
        "SELECT (LASTVAL(hr.s)) FROM dual"


def test_null_safe_equals_for_decode():
    assert to_mariadb("CASE WHEN (a) IS NOT DISTINCT FROM (1) THEN 2 END") == \
        "CASE WHEN (a) <=> (1) THEN 2 END"


def test_json_shorthand():
    assert to_mariadb("SELECT item->>'$.sku' FROM o") == \
        "SELECT JSON_VALUE(item, '$.sku') FROM o"
    assert to_mariadb("SELECT o.item->'$.tags' FROM o") == \
        "SELECT JSON_QUERY(o.item, '$.tags') FROM o"


def test_update_returning_is_taken_apart():
    parts = split_update_returning(
        "UPDATE emp e SET sal = sal * 2 WHERE e.id = ? AND name <> 'x' "
        "RETURNING sal, name")
    assert parts == ("emp", "e", "UPDATE emp e SET sal = sal * 2 WHERE "
                     "e.id = ? AND name <> 'x'", "e.id = ? AND name <> 'x'",
                     "sal, name")
    assert split_update_returning("UPDATE t SET a = 'RETURNING'") is None
    assert split_update_returning("DELETE FROM t RETURNING *") is None


def test_connection_targets():
    url = parse_target("mariadb://ann:p%40ss@db.example:3307/app")
    assert (url["host"], url["port"], url["user"], url["password"],
            url["database"]) == ("db.example", 3307, "ann", "p@ss", "app")
    pairs = parse_target("host=h user=u password=p dbname=d port=3310")
    assert (pairs["host"], pairs["user"], pairs["database"], pairs["port"]) == \
        ("h", "u", "d", 3310)
    assert parse_target("app")["database"] == "app"


def test_oracle_type_names_for_describe():
    assert oracle_type("varchar(26)") == "VARCHAR2(26)"
    assert oracle_type("decimal(65,30)") == "NUMBER"
    assert oracle_type("decimal(4,0)") == "NUMBER(4)"
    assert oracle_type("decimal(10,2)") == "NUMBER(10,2)"
    assert oracle_type("datetime") == "DATE"
    assert oracle_type("datetime(6)") == "TIMESTAMP(6)"
    assert oracle_type("longtext") == "CLOB"
    assert oracle_type("varbinary(16)") == "RAW(16)"
    assert oracle_type("int(11)") == "INTEGER"


def test_adapter_is_registered():
    from sqlingpl import adapters
    assert isinstance(adapters.for_name("mariadb"), mariadb.MariaDbAdapter)
    assert isinstance(adapters.for_name("mysql"), mariadb.MariaDbAdapter)


# ---------------------------------------------------------------------------
# Live
# ---------------------------------------------------------------------------

SERVER = os.environ.get("SQLINGPL_MARIADB_URL",
                        "mariadb://sqling:sqling@127.0.0.1:3306")


def _reachable():
    try:
        import pymysql
    except ImportError:
        return False
    target = parse_target(SERVER)
    target.pop("database")
    try:
        pymysql.connect(connect_timeout=2, **target).close()
        return True
    except Exception:
        return False


live = pytest.mark.skipif(
    not _reachable(),
    reason="no MariaDB at SQLINGPL_MARIADB_URL (default the local container)")


def _url(database):
    return SERVER.rstrip("/") + "/" + database


def _drop(database):
    import pymysql
    target = parse_target(SERVER)
    target.pop("database")
    connection = pymysql.connect(autocommit=True, **target)
    try:
        cursor = connection.cursor()
        for name in (database, mariadb.catalog_for(database)):
            cursor.execute("DROP DATABASE IF EXISTS `%s`" % name)
    finally:
        connection.close()


@pytest.fixture
def database():
    name = "sqlingpl_t_" + uuid.uuid4().hex[:8]
    yield name
    _drop(name)


@pytest.fixture
def engine(database):
    from sqlingpl.sql_engine import SqlEngine
    eng = SqlEngine(database=_url(database), engine="mariadb")
    assert eng.adapter.install_failures == []
    yield eng
    eng.close(commit=False)


def _session(database):
    from sqlingpl.interpreter import Interpreter
    stream = io.StringIO()
    return Interpreter(database=_url(database), db_engine="mariadb",
                       stream=stream), stream


@live
def test_describe_names_the_server(engine):
    label, _, notes = engine.describe()
    assert label.startswith("MariaDB")
    assert notes == []          # lower_case_table_names=1 on the container


@live
def test_oracle_ddl_and_values_round_trip(engine):
    engine.execute("CREATE TABLE emp (empno NUMBER(4) PRIMARY KEY, "
                   "ename VARCHAR2(10 CHAR), sal NUMBER, hired DATE)")
    engine.execute("INSERT INTO EMP VALUES (1, 'KING', 5000.5, "
                   "TO_DATE('2020-01-15 10:30', 'YYYY-MM-DD HH24:MI'))")
    engine.commit()
    row = engine.execute("SELECT empno, ename, sal, hired FROM emp",
                         fetch=True).rows[0]
    assert row[0] == Decimal(1) and row[1] == "KING"
    assert str(row[2]) == "5000.5"            # no thirty padding zeros
    assert row[3].hour == 10 and row[3].minute == 30   # DATE keeps its time


@live
def test_functions_answer_as_oracle_does(engine):
    engine.execute("CREATE TABLE t (n NUMBER, d DATE, s VARCHAR2(20))")
    engine.execute("INSERT INTO t VALUES (5000.5, "
                   "TO_DATE('2020-01-15', 'YYYY-MM-DD'), 'hello world')")
    result = engine.execute(
        "SELECT TRUNC(n), TRUNC(n, -2), TO_CHAR(n, 'FM99,990.00'), "
        "TO_CHAR(n, '99999.9'), TO_CHAR(d, 'DD-MON-YYYY'), TO_CHAR(d), "
        "INITCAP(s), TRANSLATE(s, 'lo', 'LO'), INSTR(s, 'o', 1, 2), "
        "INSTR(s, 'o', -1), NEXT_DAY(d, 'MON'), BITAND(6, 3), "
        "REGEXP_COUNT(s, 'o'), REGEXP_SUBSTR(s, '[a-z]+', 1, 2) FROM t",
        fetch=True)
    assert result.columns[0] == "TRUNC(n)"
    assert result.rows[0][:10] == (
        Decimal(5000), Decimal(5000), "5,000.50", "  5000.5", "15-JAN-2020",
        "2020-01-15", "Hello World", "heLLO wOrLd", Decimal(8), Decimal(8))
    assert result.rows[0][10].day == 20           # the Monday after
    assert result.rows[0][11:] == (Decimal(2), Decimal(2), "world")
    schema = engine.execute(
        "SELECT SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') FROM dual",
        fetch=True).rows[0][0]
    assert schema == engine.adapter.catalog[len("sqlingpl_sys_"):].upper()


@live
def test_driver_errors_become_oracle_conditions(engine):
    from sqlingpl import errors
    engine.execute("CREATE TABLE t (id NUMBER(4) PRIMARY KEY, s VARCHAR2(3))")
    engine.execute("INSERT INTO t VALUES (1, 'a')")
    with pytest.raises(errors.PlsqlError) as dup:
        engine.execute("INSERT INTO t VALUES (1, 'b')")
    assert dup.value.code == -1
    with pytest.raises(errors.PlsqlError) as missing:
        engine.execute("SELECT * FROM no_such_table")
    assert missing.value.code == -942
    with pytest.raises(errors.PlsqlError) as long_value:
        engine.execute("INSERT INTO t VALUES (2, 'abcd')")
    assert long_value.value.code == -12899


@live
def test_update_counts_matched_rows(engine):
    # SQL%ROWCOUNT is rows matched, not rows whose value changed.
    engine.execute("CREATE TABLE t (id NUMBER(4) PRIMARY KEY, v NUMBER(4))")
    engine.execute("INSERT INTO t VALUES (1, 10)")
    engine.execute("UPDATE t SET v = 10 WHERE id = 1")
    assert engine.rowcount == 1


@live
def test_pl_sql_script(database):
    interp, stream = _session(database)
    try:
        interp.run_source("""
SET SERVEROUTPUT ON
CREATE TABLE dept (deptno NUMBER(2) PRIMARY KEY, dname VARCHAR2(14),
                   created DATE DEFAULT SYSDATE);
CREATE SEQUENCE dept_seq START WITH 10 INCREMENT BY 10;
CREATE TABLE item (id NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY PRIMARY KEY,
                   label VARCHAR2(20));
DECLARE
  v_name dept.dname%TYPE;
  v_n    NUMBER;
  v_d    DATE;
BEGIN
  INSERT INTO dept (deptno, dname) VALUES (dept_seq.NEXTVAL, 'ACCOUNTING');
  INSERT INTO dept (deptno, dname) VALUES (dept_seq.NEXTVAL, 'RESEARCH');
  SELECT dept_seq.CURRVAL INTO v_n FROM dual;
  DBMS_OUTPUT.PUT_LINE('currval=' || v_n);
  UPDATE dept SET dname = LOWER(dname) WHERE deptno = 20
  RETURNING dname INTO v_name;
  DBMS_OUTPUT.PUT_LINE('returned=' || v_name || ' rows=' || SQL%ROWCOUNT);
  SELECT created + 7 INTO v_d FROM dept WHERE deptno = 10;
  DBMS_OUTPUT.PUT_LINE('week=' || ROUND(v_d - SYSDATE));
  BEGIN
    INSERT INTO dept (deptno, dname) VALUES (10, 'DUP');
  EXCEPTION WHEN DUP_VAL_ON_INDEX THEN DBMS_OUTPUT.PUT_LINE('dup caught');
  END;
  BEGIN
    SELECT dname INTO v_name FROM dept WHERE deptno = 99;
  EXCEPTION WHEN NO_DATA_FOUND THEN DBMS_OUTPUT.PUT_LINE('ndf caught');
  END;
  INSERT INTO item (label) VALUES ('pen');
  INSERT INTO item (id, label) VALUES (NULL, 'ink');
  SELECT LISTAGG(id || ':' || label, ',') WITHIN GROUP (ORDER BY id)
    INTO v_name FROM item;
  DBMS_OUTPUT.PUT_LINE('items=' || v_name);
  SELECT DECODE(COUNT(*), 2, 'two', 'other') INTO v_name FROM dept;
  DBMS_OUTPUT.PUT_LINE('decode=' || v_name);
  COMMIT;
END;
/
""")
    finally:
        interp.close()
    out = stream.getvalue()
    for expected in ("currval=20", "returned=research rows=1", "week=7",
                     "dup caught", "ndf caught", "items=1:pen,2:ink",
                     "decode=two"):
        assert expected in out, out


@live
def test_rollback_undoes_uncommitted_dml(database):
    interp, stream = _session(database)
    try:
        interp.run_source("""
CREATE TABLE t (id NUMBER(4));
INSERT INTO t VALUES (1);
COMMIT;
INSERT INTO t VALUES (2);
ROLLBACK;
""")
        rows = interp.engine.execute("SELECT COUNT(*) FROM t", fetch=True).rows
    finally:
        interp.close()
    assert rows[0][0] == 1


@live
def test_each_database_keeps_its_own_programs(database):
    other = database + "_b"
    first, _ = _session(database)
    try:
        first.run_source("CREATE OR REPLACE FUNCTION only_here RETURN NUMBER IS "
                         "BEGIN RETURN 1; END;\n/\n")
    finally:
        first.close()
    second, stream = _session(other)
    try:
        second.run_source("SET SERVEROUTPUT ON\nBEGIN\n"
                          "  DBMS_OUTPUT.PUT_LINE('n=' || only_here);\n"
                          "EXCEPTION WHEN OTHERS THEN\n"
                          "  DBMS_OUTPUT.PUT_LINE('not here');\nEND;\n/\n")
    finally:
        second.close()
        _drop(other)
    assert "not here" in stream.getvalue()


EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@live
@pytest.mark.parametrize("name, defines", [
    ("01_tour.sql", {}),
    ("02_database.sql", {}),
    ("05_payroll.sql", {}),
    ("06_report.sql", {"1": "20"}),
    ("08_classic_report.sql", {}),
])
def test_examples_print_what_they_print_on_sqlite(database, name, defines):
    from sqlingpl.interpreter import Interpreter

    def run(interp, stream):
        interp.script_dir = str(EXAMPLES)
        for key, value in defines.items():
            interp.substitutor.define(key, value)
        try:
            interp.run_source((EXAMPLES / name).read_text(),
                              source_name=str(EXAMPLES / name))
        finally:
            interp.close()
        return stream.getvalue()

    sqlite_stream = io.StringIO()
    expected = run(Interpreter(stream=sqlite_stream), sqlite_stream)
    actual = run(*_session(database))
    assert actual == expected


# ---------------------------------------------------------------------------
# PL/SQL functions called from SQL (sqlingpl.native.mariadb)
# ---------------------------------------------------------------------------

def test_labels_are_renamed_off_reserved_words():
    from sqlingpl.native.mariadb import _rename_labels
    assert _rename_labels("<<outer>> FOR i IN 1..2 LOOP EXIT outer WHEN i = 1; "
                          "END LOOP outer;") == \
        "<<sqlingpl_outer>> FOR i IN 1..2 LOOP EXIT sqlingpl_outer WHEN i = 1; " \
        "END LOOP sqlingpl_outer;"


_FUNCTIONS = """
SET SERVEROUTPUT ON
CREATE TABLE emp (id NUMBER(4) PRIMARY KEY, name VARCHAR2(20), sal NUMBER(10,2),
                  hired DATE);
INSERT INTO emp VALUES (1, 'alice', 5000, TO_DATE('2020-01-15', 'YYYY-MM-DD'));
INSERT INTO emp VALUES (2, 'bob', 3000, TO_DATE('2022-06-01', 'YYYY-MM-DD'));
COMMIT;
CREATE OR REPLACE FUNCTION dbl(p NUMBER) RETURN NUMBER IS BEGIN RETURN p * 2; END;
/
CREATE OR REPLACE FUNCTION emp_name(p_id NUMBER) RETURN VARCHAR2 IS
  v emp.name%TYPE;
BEGIN
  SELECT INITCAP(name) INTO v FROM emp WHERE id = p_id;
  RETURN v;
EXCEPTION WHEN NO_DATA_FOUND THEN RETURN 'nobody';
END;
/
CREATE OR REPLACE FUNCTION whole_days(d DATE) RETURN NUMBER IS
BEGIN
  RETURN TRUNC(TO_DATE('2026-01-15', 'YYYY-MM-DD') - d);
END;
/
CREATE OR REPLACE FUNCTION safe_ratio(a NUMBER, b NUMBER) RETURN NUMBER IS
BEGIN
  RETURN a / b;
EXCEPTION WHEN ZERO_DIVIDE THEN RETURN -1;
END;
/
CREATE OR REPLACE FUNCTION total_over(p_min NUMBER) RETURN NUMBER IS
  t NUMBER := 0;
  CURSOR c IS SELECT sal FROM emp WHERE sal > p_min;
BEGIN
  <<outer>>
  FOR r IN c LOOP
    t := t + r.sal;
  END LOOP outer;
  RETURN t;
END;
/
CREATE OR REPLACE FUNCTION must_exist(p_id NUMBER) RETURN NUMBER IS
  n NUMBER;
BEGIN
  SELECT COUNT(*) INTO n FROM emp WHERE id = p_id;
  IF n = 0 THEN
    RAISE_APPLICATION_ERROR(-20404, 'no employee ' || p_id);
  END IF;
  RETURN p_id;
END;
/
CREATE OR REPLACE FUNCTION shadow(name VARCHAR2) RETURN NUMBER IS
  n NUMBER;
BEGIN
  SELECT COUNT(*) INTO n FROM emp WHERE name = name;
  RETURN n;
END;
/
"""


@live
def test_sql_calls_the_database_copy(database):
    interp, stream = _session(database)
    try:
        interp.run_source(_FUNCTIONS)
        rows = interp.engine.execute(
            "SELECT id, dbl(sal), emp_name(id), emp_name(99), whole_days(hired), "
            "safe_ratio(sal, 0), total_over(1000) FROM emp ORDER BY id",
            fetch=True).rows
        names = interp.engine.execute(
            "SELECT name FROM emp WHERE dbl(sal) > 8000", fetch=True).rows
        with pytest.raises(Exception) as raised:
            interp.engine.execute("SELECT must_exist(7) FROM dual", fetch=True)
        refused = dict(interp.native_functions)
    finally:
        interp.close()
    assert rows == [
        (Decimal(1), Decimal(10000), "Alice", "nobody", Decimal(2192), Decimal(-1),
         Decimal(8000)),
        (Decimal(2), Decimal(6000), "Bob", "nobody", Decimal(1324), Decimal(-1),
         Decimal(8000)),
    ]
    assert names == [("alice",)]
    assert getattr(raised.value, "code", None) == -20404
    assert "no employee 7" in str(raised.value)      # not 7.000000...
    for name in ("DBL", "EMP_NAME", "WHOLE_DAYS", "SAFE_RATIO", "TOTAL_OVER",
                 "MUST_EXIST"):
        assert refused[name] is None, (name, refused[name])
    # Oracle reads the column, MariaDB would read the variable: no copy.
    assert "both a variable and a column" in refused["SHADOW"]


# ---------------------------------------------------------------------------
# Triggers
# ---------------------------------------------------------------------------

def test_numbers_joined_into_text_go_through_to_char():
    from sqlingpl.mariadb import wrap_number_concat
    numbers = {"SAL", "E.SAL"}
    assert wrap_number_concat("SELECT CONCAT('x', sal, name) FROM emp",
                              lambda a: a.upper() in numbers) == \
        "SELECT CONCAT('x',TO_CHAR(sal), name) FROM emp"
    assert wrap_number_concat("SELECT CONCAT('a', CONCAT(e.sal, 'b')) FROM emp e",
                              lambda a: a.upper() in numbers) == \
        "SELECT CONCAT('a', CONCAT(TO_CHAR(e.sal), 'b')) FROM emp e"


def test_a_key_column_moved_by_update_is_read_back_where_it_went():
    from sqlingpl.mariadb import set_assignments
    assert set_assignments("UPDATE t SET a = ?, line_no = line_no + ? WHERE id = ?") \
        == {"a": ("?", 0, 1), "line_no": ("line_no + ?", 1, 1)}


_TRIGGERS = """
SET SERVEROUTPUT ON
CREATE TABLE ord (ord_id NUMBER(6), line_no NUMBER(3), qty NUMBER(5), status VARCHAR2(10),
                  changed_by VARCHAR2(30), PRIMARY KEY (ord_id, line_no));
CREATE TABLE hist (msg VARCHAR2(200));
CREATE OR REPLACE TRIGGER ord_biu BEFORE INSERT OR UPDATE ON ord FOR EACH ROW
BEGIN
  :NEW.changed_by := 'TRG';
  IF INSERTING THEN :NEW.status := NVL(:NEW.status, 'NEW'); END IF;
  IF UPDATING AND :NEW.qty < 0 THEN
    RAISE_APPLICATION_ERROR(-20001, 'qty cannot go negative');
  END IF;
END;
/
CREATE OR REPLACE TRIGGER ord_au AFTER UPDATE ON ord FOR EACH ROW
WHEN (NEW.qty > 5)
BEGIN
  INSERT INTO hist VALUES ('upd ' || :OLD.ord_id || '/' || :OLD.line_no || ' -> '
                           || :NEW.line_no || ' qty ' || :OLD.qty || '->' || :NEW.qty);
END;
/
CREATE OR REPLACE TRIGGER ord_bd BEFORE DELETE ON ord FOR EACH ROW
BEGIN
  INSERT INTO hist VALUES ('del ' || :OLD.ord_id || '/' || :OLD.line_no);
END;
/
CREATE OR REPLACE TRIGGER ord_stmt AFTER UPDATE ON ord
BEGIN
  INSERT INTO hist VALUES ('statement');
END;
/
INSERT INTO ord (ord_id, line_no, qty) VALUES (1, 1, 5);
INSERT INTO ord (ord_id, line_no, qty) VALUES (1, 2, 7);
UPDATE ord SET qty = qty + 1 WHERE ord_id = 1;
UPDATE ord SET line_no = 3 WHERE ord_id = 1 AND line_no = 2;
BEGIN
  UPDATE ord SET qty = -1 WHERE ord_id = 1 AND line_no = 1;
EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE('blocked: ' || SQLERRM);
END;
/
ALTER TRIGGER ord_bd DISABLE;
DELETE FROM ord WHERE line_no = 1;
ALTER TRIGGER ord_bd ENABLE;
DELETE FROM ord WHERE line_no = 3;
COMMIT;
"""

_EXPECTED_HISTORY = ["upd 1/1 -> 1 qty 5->6", "upd 1/2 -> 2 qty 7->8", "statement",
                     "upd 1/2 -> 3 qty 8->8", "statement", "del 1/3"]


@live
def test_triggers_fire_as_on_sqlite(database):
    from sqlingpl.interpreter import Interpreter
    runs = {}
    for engine_name in ("sqlite", "mariadb"):
        if engine_name == "sqlite":
            stream = io.StringIO()
            interp = Interpreter(stream=stream)
        else:
            interp, stream = _session(database)
        try:
            interp.run_source(_TRIGGERS)
            history = [r[0] for r in interp.engine.execute(
                "SELECT msg FROM hist", fetch=True).rows]
            rows = interp.engine.execute(
                "SELECT ord_id, line_no, qty, status, changed_by FROM ord",
                fetch=True).rows
            native = dict(interp.native_triggers)
        finally:
            interp.close()
        runs[engine_name] = (history, rows, stream.getvalue(), native)
    for history, rows, out, _native in runs.values():
        assert history == _EXPECTED_HISTORY
        assert rows == [] 
        assert "blocked: ORA-20001: qty cannot go negative" in out
    native = runs["mariadb"][3]
    for name in ("ORD_BIU", "ORD_AU", "ORD_BD"):
        assert native[name] is None, (name, native[name])
    assert "statement-level" in native["ORD_STMT"]


@live
def test_native_triggers_fire_for_other_clients(database):
    import pymysql
    interp, _ = _session(database)
    try:
        interp.run_source(_TRIGGERS)
    finally:
        interp.close()
    target = parse_target(_url(database))
    connection = pymysql.connect(autocommit=True, **target)
    try:
        cursor = connection.cursor()
        cursor.execute("SET SESSION sql_mode = 'ORACLE'")
        cursor.execute("INSERT INTO ord (ord_id, line_no, qty) VALUES (9, 1, 1)")
        cursor.execute("SELECT status, changed_by FROM ord WHERE ord_id = 9")
        assert cursor.fetchall() == (("NEW", "TRG"),)
        cursor.execute("DELETE FROM ord WHERE ord_id = 9")
        cursor.execute("SELECT msg FROM hist WHERE msg LIKE '%9/%'")
        assert cursor.fetchall() == (("del 9/1",),)
    finally:
        connection.close()


@live
def test_row_triggers_without_a_native_copy_are_keyed_on_the_primary_key(database):
    # DBMS_OUTPUT in the body keeps this one in the engine, which replays the
    # UPDATE row by row -- by primary key, MariaDB having no ROWID; a table
    # without one by the row's values, one row at a time (LIMIT 1).
    interp, stream = _session(database)
    try:
        interp.run_source("""
CREATE TABLE k (a NUMBER(4), b NUMBER(4), v NUMBER(4), PRIMARY KEY (a, b));
CREATE TABLE nokey (v NUMBER(4));
CREATE OR REPLACE TRIGGER k_bu BEFORE UPDATE ON k FOR EACH ROW
BEGIN
  :NEW.v := :NEW.v * 10;
  DBMS_OUTPUT.PUT_LINE('k');
END;
/
CREATE OR REPLACE TRIGGER nokey_bu BEFORE UPDATE ON nokey FOR EACH ROW
BEGIN
  :NEW.v := 0;
  DBMS_OUTPUT.PUT_LINE('nokey');
END;
/
INSERT INTO k VALUES (1, 1, 1);
INSERT INTO k VALUES (1, 2, 2);
UPDATE k SET v = v + 1;
INSERT INTO nokey VALUES (5);
UPDATE nokey SET v = 6;
""")
        rows = interp.engine.execute("SELECT a, b, v FROM k ORDER BY b", fetch=True).rows
        keyless = interp.engine.execute("SELECT v FROM nokey", fetch=True).rows
        native = dict(interp.native_triggers)
    finally:
        interp.close()
    assert "DBMS_OUTPUT" in native["K_BU"]
    assert rows == [(Decimal(1), Decimal(1), Decimal(20)), (Decimal(1), Decimal(2), Decimal(30))]
    assert keyless == [(Decimal(0),)]
    assert "did not fire" not in stream.getvalue()


_CURRENT_OF = """
CREATE TABLE emp (id NUMBER(4) PRIMARY KEY, sal NUMBER(8,2), grade VARCHAR2(5));
CREATE TABLE line (ord NUMBER(4), ln NUMBER(3), qty NUMBER(4), PRIMARY KEY (ord, ln));
INSERT INTO emp VALUES (1, 1000, NULL);
INSERT INTO emp VALUES (2, 3000, NULL);
INSERT INTO emp VALUES (3, 5000, NULL);
INSERT INTO line VALUES (1, 1, 5);
INSERT INTO line VALUES (1, 2, 50);
DECLARE
  CURSOR c IS SELECT id, sal FROM emp ORDER BY id FOR UPDATE;
  CURSOR l IS SELECT qty FROM line FOR UPDATE OF qty;
  v_id NUMBER; v_sal NUMBER; v_q NUMBER;
BEGIN
  OPEN c;
  LOOP
    FETCH c INTO v_id, v_sal;
    EXIT WHEN c%NOTFOUND;
    IF v_sal < 4000 THEN
      UPDATE emp SET sal = sal + 100 WHERE CURRENT OF c;
    ELSE
      DELETE FROM emp WHERE CURRENT OF c;
    END IF;
  END LOOP;
  CLOSE c;
  FOR r IN c LOOP
    UPDATE emp SET grade = CASE WHEN r.sal > 2000 THEN 'HIGH' ELSE 'LOW' END
     WHERE CURRENT OF c;
  END LOOP;
  OPEN l;
  LOOP
    FETCH l INTO v_q;
    EXIT WHEN l%NOTFOUND;
    IF v_q > 10 THEN UPDATE line SET qty = 10 WHERE CURRENT OF l; END IF;
  END LOOP;
  CLOSE l;
  COMMIT;
END;
/
"""


@live
def test_where_current_of_names_the_row_by_its_primary_key(database):
    interp, _ = _session(database)
    try:
        interp.run_source(_CURRENT_OF)
        emp = interp.engine.execute("SELECT id, sal, grade FROM emp ORDER BY id",
                                    fetch=True).rows
        line = interp.engine.execute("SELECT ord, ln, qty FROM line ORDER BY ln",
                                     fetch=True).rows
    finally:
        interp.close()
    assert emp == [(Decimal(1), Decimal(1100), "LOW"), (Decimal(2), Decimal(3100), "HIGH")]
    assert line == [(Decimal(1), Decimal(1), Decimal(5)), (Decimal(1), Decimal(2), Decimal(10))]


@live
def test_updating_a_column_and_return_in_engine_fired_triggers(database):
    interp, stream = _session(database)
    try:
        interp.run_source(
            "SET SERVEROUTPUT ON\n"
            "CREATE TABLE p (id NUMBER(4) PRIMARY KEY, qty NUMBER(5), price NUMBER(8,2));\n"
            "CREATE OR REPLACE TRIGGER p_bu BEFORE UPDATE ON p FOR EACH ROW\n"
            "BEGIN\n"
            "  IF UPDATING('QTY') THEN DBMS_OUTPUT.PUT_LINE('qty set'); END IF;\n"
            "  IF :NEW.qty > 100 THEN :NEW.qty := 100; RETURN; END IF;\n"
            "  DBMS_OUTPUT.PUT_LINE('not capped');\n"
            "END;\n/\n"
            "INSERT INTO p VALUES (1, 5, 1);\n"
            "UPDATE p SET price = 2;\n"
            "UPDATE p SET qty = 500;\n")
        qty = interp.engine.execute("SELECT qty FROM p", fetch=True).rows[0][0]
    finally:
        interp.close()
    out = stream.getvalue()
    assert out.count("qty set") == 1 and out.count("not capped") == 1
    assert qty == Decimal(100)


# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------

_PACKAGE = """
CREATE TABLE emp (id NUMBER(4) PRIMARY KEY, name VARCHAR2(20), sal NUMBER(10,2));
INSERT INTO emp VALUES (1, 'alice', 5000);
INSERT INTO emp VALUES (2, 'bob', 3000);
COMMIT;
CREATE OR REPLACE PACKAGE pay AS
  c_bonus CONSTANT NUMBER := 0.1;
  g_calls NUMBER := 0;
  FUNCTION bonus(p_sal NUMBER) RETURN NUMBER;
  FUNCTION label(p_id NUMBER) RETURN VARCHAR2;
  FUNCTION counted RETURN NUMBER;
  FUNCTION over(p NUMBER) RETURN NUMBER;
  FUNCTION over(p VARCHAR2) RETURN NUMBER;
  FUNCTION uses_counted RETURN NUMBER;
END pay;
/
CREATE OR REPLACE PACKAGE BODY pay AS
  FUNCTION bonus(p_sal NUMBER) RETURN NUMBER IS
  BEGIN
    RETURN round_it(p_sal * c_bonus);
  END;
  FUNCTION label(p_id NUMBER) RETURN VARCHAR2 IS
    v emp.name%TYPE;
  BEGIN
    SELECT INITCAP(name) INTO v FROM emp WHERE id = p_id;
    RETURN v || ' (' || pay.bonus(1000) || ')';
  EXCEPTION WHEN NO_DATA_FOUND THEN RETURN NULL;
  END;
  FUNCTION counted RETURN NUMBER IS
  BEGIN
    g_calls := g_calls + 1;
    RETURN g_calls;
  END;
  FUNCTION over(p NUMBER) RETURN NUMBER IS BEGIN RETURN 1; END;
  FUNCTION over(p VARCHAR2) RETURN NUMBER IS BEGIN RETURN 2; END;
  FUNCTION uses_counted RETURN NUMBER IS BEGIN RETURN counted() + 1; END;
  FUNCTION round_it(p NUMBER) RETURN NUMBER IS BEGIN RETURN ROUND(p, 0); END;
END pay;
/
"""


@live
def test_package_functions_are_a_mariadb_package(database):
    interp, stream = _session(database)
    try:
        interp.run_source(_PACKAGE)
        rows = interp.engine.execute(
            "SELECT id, pay.bonus(sal), pay.label(id), pay.label(99) FROM emp ORDER BY id",
            fetch=True).rows
        members = dict(interp.native_packages["PAY"])
        kinds = interp.engine.execute(
            "SELECT routine_type FROM information_schema.routines "
            "WHERE routine_schema = DATABASE() AND routine_name = 'pay' ORDER BY 1",
            fetch=True).rows
    finally:
        interp.close()
    assert rows == [(Decimal(1), Decimal(500), "Alice (100)", None),
                    (Decimal(2), Decimal(300), "Bob (100)", None)]
    assert kinds == [("PACKAGE",), ("PACKAGE BODY",)]
    assert members["BONUS"] is None and members["LABEL"] is None
    assert members["ROUND_IT"] is None              # private, in the body only
    assert "package variable G_CALLS" in members["COUNTED"]
    assert "overloaded" in members["OVER"]
    # Calls a sibling with no copy: would fail when run, so has none either.
    assert "COUNTED" in members["USES_COUNTED"]


# ---------------------------------------------------------------------------
# Data dictionary
# ---------------------------------------------------------------------------

def test_dictionary_names_are_qualified_with_the_catalog():
    from sqlingpl.mariadb import qualify_names
    names = {"USER_TABLES", "ALL_OBJECTS", "USER_TAB_COLUMNS"}
    assert qualify_names("SELECT * FROM emp e, user_tables t, (SELECT 1 FROM all_objects) s "
                         "JOIN user_tab_columns c ON 1 = 1", names, "cat") == \
        "SELECT * FROM emp e, cat.user_tables t, (SELECT 1 FROM cat.all_objects) s " \
        "JOIN cat.user_tab_columns c ON 1 = 1"
    assert qualify_names("SELECT 'FROM user_tables' FROM dual", names, "cat") == \
        "SELECT 'FROM user_tables' FROM dual"
    assert qualify_names("SELECT * FROM x.user_tables", names, "cat") == \
        "SELECT * FROM x.user_tables"


_DICTIONARY = """
CREATE TABLE dept (deptno NUMBER(2) PRIMARY KEY, dname VARCHAR2(14) NOT NULL);
CREATE TABLE emp (empno NUMBER(4) PRIMARY KEY, ename VARCHAR2(10), sal NUMBER(7,2),
                  comm NUMBER, hiredate DATE, deptno NUMBER(2) REFERENCES dept (deptno),
                  CONSTRAINT emp_name_uk UNIQUE (ename));
CREATE INDEX emp_dept_ix ON emp (deptno);
CREATE VIEW emp_v AS SELECT empno, ename FROM emp;
CREATE SEQUENCE emp_seq START WITH 100 INCREMENT BY 5;
COMMENT ON TABLE emp IS 'Employees';
CREATE OR REPLACE FUNCTION f1(p NUMBER) RETURN NUMBER IS
BEGIN
  RETURN p + 1;
END;
/
CREATE OR REPLACE FUNCTION table_count RETURN NUMBER IS
  n NUMBER;
BEGIN
  SELECT COUNT(*) INTO n FROM user_tables;
  RETURN n;
END;
/
"""


@live
def test_dictionary_views_answer_as_oracle_does(database):
    interp, _ = _session(database)
    try:
        interp.run_source(_DICTIONARY)

        def rows(sql):
            return interp.engine.execute(sql, fetch=True).rows
        tables = rows("SELECT table_name FROM user_tables ORDER BY table_name")
        columns = rows("SELECT column_name, data_type, data_length, data_precision, "
                       "data_scale, nullable FROM user_tab_columns "
                       "WHERE table_name = 'EMP' ORDER BY column_id")
        constraints = rows("SELECT constraint_type FROM user_constraints "
                           "WHERE table_name = 'EMP' ORDER BY 1")
        fk = rows("SELECT r_constraint_name FROM user_constraints "
                  "WHERE table_name = 'EMP' AND constraint_type = 'R'")
        index = rows("SELECT i.uniqueness, c.column_name FROM user_indexes i "
                     "JOIN user_ind_columns c ON c.index_name = i.index_name "
                     "WHERE i.index_name = 'EMP_DEPT_IX'")
        sequences = rows("SELECT sequence_name, increment_by FROM user_sequences")
        objects = rows("SELECT object_name, object_type FROM user_objects "
                       "ORDER BY object_type, object_name")
        source = rows("SELECT line, text FROM user_source WHERE name = 'F1' ORDER BY line")
        comment = rows("SELECT comments FROM user_tab_comments WHERE table_name = 'EMP'")
        # A database copy of a function reads the dictionary too.
        counted = rows("SELECT table_count() FROM dual")
    finally:
        interp.close()
    assert tables == [("DEPT",), ("EMP",)]
    assert columns == [
        ("EMPNO", "NUMBER", Decimal(22), Decimal(4), Decimal(0), "N"),
        ("ENAME", "VARCHAR2", Decimal(10), None, None, "Y"),
        ("SAL", "NUMBER", Decimal(22), Decimal(7), Decimal(2), "Y"),
        ("COMM", "NUMBER", Decimal(22), None, None, "Y"),
        ("HIREDATE", "DATE", Decimal(7), None, None, "Y"),
        ("DEPTNO", "NUMBER", Decimal(22), Decimal(2), Decimal(0), "Y"),
    ]
    assert constraints == [("P",), ("R",), ("U",)]
    assert fk == [("PRIMARY",)]
    assert index == [("NONUNIQUE", "DEPTNO")]
    assert sequences == [("EMP_SEQ", Decimal(5))]
    assert objects == [("F1", "FUNCTION"), ("TABLE_COUNT", "FUNCTION"),
                       ("DEPT_PK", "INDEX"), ("EMP_DEPT_IX", "INDEX"), ("EMP_NAME_UK", "INDEX"),
                       ("EMP_PK", "INDEX"), ("EMP_SEQ", "SEQUENCE"), ("DEPT", "TABLE"),
                       ("EMP", "TABLE"), ("EMP_V", "VIEW")]
    assert source[0] == (Decimal(1), "CREATE OR REPLACE FUNCTION f1(p NUMBER) RETURN NUMBER IS")
    assert source[2] == (Decimal(3), "  RETURN p + 1;")
    assert comment == [("Employees",)]
    assert counted == [(Decimal(2),)]


@live
def test_another_database_on_the_server_is_not_this_sessions(database):
    """Two databases on one server -- two formsrt workspaces -- each with a
    table and a trigger of the same names.  ALL_TABLES lists only this
    session's, and disabling the trigger here leaves the other's alone."""
    other = database + "_o"
    script = """
CREATE TABLE ord (id NUMBER(4) PRIMARY KEY);
CREATE TABLE hist (msg VARCHAR2(40));
CREATE TABLE only_in_%s (id NUMBER(4));
CREATE OR REPLACE TRIGGER ord_bd BEFORE DELETE ON ord FOR EACH ROW
BEGIN
  INSERT INTO hist VALUES ('del');
END;
/
"""
    first, _ = _session(other)
    try:
        first.run_source(script % "other")
    finally:
        first.close()
    interp, _ = _session(database)
    try:
        interp.run_source(script % "this")
        tables = {r[0] for r in interp.engine.execute(
            "SELECT table_name FROM all_tables", fetch=True).rows}
        interp.run_source("ALTER TRIGGER ord_bd DISABLE;\nALTER TRIGGER ord_bd ENABLE;\n"
                          "INSERT INTO ord VALUES (1);\nDELETE FROM ord;\nCOMMIT;\n")
        here = interp.engine.execute("SELECT COUNT(*) FROM hist", fetch=True).rows[0][0]
        there = interp.engine.execute(
            "SELECT COUNT(*) FROM information_schema.triggers "
            "WHERE trigger_schema = ? AND trigger_name = 'ord_bd'", [other],
            fetch=True).rows[0][0]
    finally:
        interp.close()
        _drop(other)
    assert "ONLY_IN_THIS" in tables and "ONLY_IN_OTHER" not in tables
    assert here == 1                 # re-enabled here, so it fired
    assert there == 1                # and the other database still has its own



def test_mariadbs_own_statements_keep_their_words():
    from sqlingpl.mariadb import quote_reserved
    for sql in ("SHOW DATABASES", "SET SESSION sql_mode = 'ORACLE'", "USE `x`",
                "SAVEPOINT s1", "RELEASE SAVEPOINT s1"):
        assert quote_reserved(sql) == sql


def test_dual_is_the_real_table_only_where_a_statement_needs_one():
    """MariaDB's unquoted DUAL is "no table": its columns, a * or an alias need
    the one-row DUAL the engine made; an expression keeps MariaDB's own."""
    q = mariadb.qualify_dual
    assert q("SELECT 1 FROM dual", "sqlingpl_sys") == "SELECT 1 FROM dual"
    assert q("SELECT SYSDATE FROM dual WHERE 1 = 1", "sys") == "SELECT SYSDATE FROM dual WHERE 1 = 1"
    assert q("SELECT * FROM dual", "sys") == "SELECT * FROM sys.dual"
    assert q("SELECT dummy FROM DUAL", "sys") == "SELECT dummy FROM sys.dual"
    assert q("SELECT d.x FROM dual d", "sys") == "SELECT d.x FROM sys.dual d"
    assert q("SELECT 'select * from dual' FROM dual", "sys") == "SELECT 'select * from dual' FROM dual"
    assert q("SELECT * FROM hr.dual", "sys") == "SELECT * FROM hr.dual"


# --------------------------------------------- an export's keys and triggers

@live
def test_an_exported_schemas_keys_and_triggers(database):
    """A dump's own order and trigger habits, all of which MariaDB took
    differently: CREATE UNIQUE INDEX t_pk then ADD CONSTRAINT t_pk PRIMARY KEY
    (MariaDB kept both indexes); SELECT seq.NEXTVAL INTO :NEW.id (no NEW after
    INTO there); FOR r IN (SELECT ...) (the brackets were dropped); :OLD read
    in the INSERT branch of an INSERT OR UPDATE trigger, :NEW in a BEFORE
    DELETE one (Oracle reads NULLs; MariaDB refused the trigger); RTRIM with a
    set; and a column the INSERT leaves out keeps its DEFAULT."""
    interp, stream = _session(database)
    try:
        interp.run_source(
            "SET SERVEROUTPUT ON\nSET FEEDBACK OFF\n"
            "CREATE SEQUENCE kt_seq;\n"
            "CREATE TABLE kt (id NUMBER NOT NULL, flag VARCHAR2(1) DEFAULT 'N' NOT NULL,"
            " zip VARCHAR2(10), n NUMBER);\n"
            "CREATE TABLE kt_ref (k VARCHAR2(5), d VARCHAR2(20));\n"
            "INSERT INTO kt_ref VALUES ('a', 'from ref');\n"
            "CREATE TABLE kt_log (id NUMBER, what VARCHAR2(20));\n"
            "CREATE UNIQUE INDEX kt_pk ON kt (id);\n"
            "ALTER TABLE kt ADD (CONSTRAINT kt_pk PRIMARY KEY (id));\n"
            "CREATE OR REPLACE TRIGGER kt_biu BEFORE INSERT OR UPDATE ON kt FOR EACH ROW\n"
            "BEGIN\n"
            "  IF INSERTING THEN SELECT kt_seq.NEXTVAL INTO :new.id FROM dual;\n"
            "  ELSE IF :new.n < :old.n THEN :new.flag := 'D'; END IF; END IF;\n"
            "  :new.zip := RTRIM(:new.zip, '-x');\n"
            "  FOR r IN (SELECT d FROM kt_ref WHERE k = :new.zip) LOOP :new.flag := 'R'; END LOOP;\n"
            "END;\n/\n"
            "CREATE OR REPLACE TRIGGER kt_bd BEFORE DELETE ON kt FOR EACH ROW\n"
            "BEGIN INSERT INTO kt_log VALUES (:new.id, 'deleted'); END;\n/\n"
            "INSERT INTO kt (zip, n) VALUES ('32301-', 5);\n"
            "INSERT INTO kt (zip, n) VALUES ('a-x', 5);\n"
            "UPDATE kt SET n = 1 WHERE id = 1;\n"
            "DELETE FROM kt WHERE id = 2;\n"
            "BEGIN\n"
            "  FOR r IN (SELECT id, flag, zip FROM kt ORDER BY id) LOOP\n"
            "    DBMS_OUTPUT.PUT_LINE(r.id || ' ' || r.flag || ' ' || r.zip);\n"
            "  END LOOP;\n"
            "  FOR r IN (SELECT COALESCE(TO_CHAR(id), 'null') i, what FROM kt_log) LOOP\n"
            "    DBMS_OUTPUT.PUT_LINE(r.i || ' ' || r.what);\n"
            "  END LOOP;\n"
            "  FOR r IN (SELECT COUNT(*) c FROM user_indexes WHERE table_name = 'KT') LOOP\n"
            "    DBMS_OUTPUT.PUT_LINE('indexes ' || r.c);\n"
            "  END LOOP;\n"
            "END;\n/\n")
        out = stream.getvalue()
    finally:
        interp.close()
    assert "fires only" not in out, out
    lines = [l for l in out.splitlines() if l and not l.startswith(("Sequence", "Table", "TRIGGER", "Index"))]
    assert lines == ["1 D 32301", "null deleted", "indexes 1"], out


@live
def test_timestamp_as_a_name_a_literal_and_to_date_with_no_format(database):
    """PLAN_TABLE has a column named TIMESTAMP (it became DATETIME(6), a syntax
    error); DEFAULT TIMESTAMP '2000-01-01 ...' is a literal (rewritten to the type,
    the quote out of the rewrite's sight); TO_DATE(x) takes no format in Oracle
    (MariaDB's TO_DATE wants two arguments)."""
    interp, stream = _session(database)
    try:
        interp.run_source(
            "SET FEEDBACK OFF\n"
            "CREATE TABLE tslit (d DATE DEFAULT TIMESTAMP '2000-01-01 00:00:00', timestamp DATE, t2 TIMESTAMP);\n"
            "INSERT INTO tslit (timestamp) VALUES (SYSDATE);\n"
            "SELECT TO_CHAR(d, 'YYYY-MM-DD') d, TO_CHAR(TO_DATE('2020-03-04'), 'YYYY-MM-DD') e,"
            " COALESCE(TO_CHAR(TO_DATE(NULL)), 'null') f FROM tslit;\n")
        out = stream.getvalue()
    finally:
        interp.close()
    assert "ERROR" not in out, out
    assert "2000-01-01" in out and "2020-03-04" in out and "null" in out, out


@live
def test_a_data_pump_style_row(database):
    """TIMESTAMP(9) (MariaDB stops at six digits), TO_TIMESTAMP and
    TO_TIMESTAMP_TZ (none here), N'...', 1.25f and an interval literal, as an
    export writes them."""
    interp, stream = _session(database)
    try:
        interp.run_source(
            "SET FEEDBACK OFF\n"
            'CREATE TABLE "DP" (\n  "TS" TIMESTAMP(9),\n  "TSTZ" TIMESTAMP(3) WITH TIME ZONE,\n'
            '  "NV" NVARCHAR2(10),\n  "BF" BINARY_FLOAT,\n  "IYM" INTERVAL YEAR(4) TO MONTH\n);\n'
            "INSERT INTO \"DP\" VALUES (TO_TIMESTAMP('2024-02-29 13:14:15.123456789','YYYY-MM-DD HH24:MI:SS.FF'),"
            " TO_TIMESTAMP_TZ('2024-02-29 13:14:15.123 -05:00','YYYY-MM-DD HH24:MI:SS.FF TZH:TZM'),"
            " N'Ωmega', 1.25f, INTERVAL '12-3' YEAR(9) TO MONTH);\n"
            "SELECT TO_CHAR(ts, 'YYYY-MM-DD HH24:MI:SS') ts, TO_CHAR(tstz, 'HH24:MI:SS') tz, nv, bf, iym FROM dp;\n")
        out = stream.getvalue()
    finally:
        interp.close()
    assert "ERROR" not in out and "ORA-" not in out, out
    for want in ("2024-02-29 13:14:15", "13:14:15", "Ωmega", "1.25", "12-3"):
        assert want in out, (want, out)


@live
def test_global_temporary_table_rows_are_private_to_each_session(database):
    # MariaDB refuses CREATE TEMPORARY TABLE t LIKE t; the copy is made from
    # the table's own SHOW CREATE TABLE instead.
    from sqlingpl.interpreter import Interpreter
    def open_session():
        return Interpreter(database=_url(database), db_engine="mariadb", capture_output=True)
    def count(s):
        return int(s.query("SELECT COUNT(*) FROM gtt")[1][0][0])
    a = open_session()
    a.run_source("CREATE GLOBAL TEMPORARY TABLE gtt (id NUMBER) ON COMMIT PRESERVE ROWS;\n"
                 "INSERT INTO gtt VALUES (1);\nCOMMIT;")
    b = open_session()
    assert count(b) == 0
    b.run_source("INSERT INTO gtt VALUES (2);\nCOMMIT;")
    b.close()
    assert count(a) == 1
    a.close()


@live
def test_every_dictionary_view_is_built(database):
    # The catalog's context table had a column named PACKAGE, reserved in
    # MariaDB's Oracle mode: its CREATE failed, setup stopped there, and no
    # dictionary view was made at all -- and a view that fails is skipped in
    # silence, so count them.
    import pymysql
    from sqlingpl import dictionary
    from sqlingpl.interpreter import Interpreter
    interp = Interpreter(database=_url(database), db_engine="mariadb", capture_output=True)
    try:
        wanted = dictionary.definitions("mariadb", interp.engine.system, interp.engine.schema_map)
        target = parse_target(SERVER)
        target.pop("database")
        connection = pymysql.connect(autocommit=True, **target)
        try:
            cursor = connection.cursor()
            cursor.execute("SELECT lower(table_name) FROM information_schema.views "
                           "WHERE table_schema = %s", (mariadb.catalog_for(database),))
            built = {row[0] for row in cursor.fetchall()}
        finally:
            connection.close()
        assert sorted(n for n in wanted if n.lower() not in built) == []
        interp.run_source("CREATE CONTEXT app_ctx USING app_pkg;")
        assert interp.query('SELECT namespace, "package" FROM all_context')[1] == [("APP_CTX", "APP_PKG")]
    finally:
        interp.close()


@live
def test_object_columns_named_the_oracle_way(database):
    from sqlingpl.interpreter import Interpreter
    s = Interpreter(database=_url(database), db_engine="mariadb", capture_output=True)
    try:
        s.run_source("""CREATE OR REPLACE TYPE addr_t AS OBJECT (street VARCHAR2(30), city VARCHAR2(20));
/
CREATE TABLE people (id NUMBER, home addr_t);
INSERT INTO people VALUES (1, addr_t('Elm', 'Miami'));
UPDATE people p SET p.home.city = 'Tampa';""")
        assert [tuple(r) for r in s.query("SELECT p.home.city FROM people p")[1]] == [("Tampa",)]
        home = s.query("SELECT p.home FROM people p")[1][0][0]
        assert (home.type_name, dict(home)) == ("ADDR_T", {"STREET": "Elm", "CITY": "Tampa"})
    finally:
        s.close()


@live
def test_user_synonyms_lists_synonyms(database):
    from sqlingpl.interpreter import Interpreter
    s = Interpreter(database=_url(database), db_engine="mariadb", capture_output=True)
    try:
        s.run_source("CREATE TABLE emp (id NUMBER);\nCREATE SYNONYM e FOR emp;\n"
                     "CREATE PUBLIC SYNONYM pe FOR emp;")
        assert [tuple(r) for r in s.query("SELECT synonym_name, table_name FROM user_synonyms")[1]] == [("E", "EMP")]
        assert [r[0] for r in s.query("SELECT owner FROM all_synonyms WHERE synonym_name = 'PE'")[1]] == ["PUBLIC"]
        s.run_source("DROP SYNONYM e;")
        assert s.query("SELECT COUNT(*) FROM user_synonyms")[1][0][0] == 0
    finally:
        s.close()



@live
def test_months_between_and_dd_mon_rr_dates(database):
    from sqlingpl.interpreter import Interpreter
    s = Interpreter(database=_url(database), db_engine="mariadb", capture_output=True)
    try:
        row = s.query("SELECT MONTHS_BETWEEN('28-feb-07', '30-nov-06'), ADD_MONTHS('30-nov-06', 3), "
                      "LAST_DAY('15-feb-07'), MONTHS_BETWEEN('15-jun-99', '15-jan-99'), "
                      "'keep 28-feb-07' FROM dual")[1][0]
        assert Decimal(str(row[0])) == 3
        assert str(row[1])[:10] == "2007-02-28" and str(row[2])[:10] == "2007-02-28"
        assert Decimal(str(row[3])) == 5 and row[4] == "keep 28-feb-07"
    finally:
        s.close()


# A function that calls itself (2026-12-20): MariaDB refuses a recursive stored
# function (1424) but lets a procedure recurse, so the body is written as NAME$rec
# with an OUT result and NAME calls it.  A call Oracle might not evaluate -- in a
# CASE, after AND / OR -- cannot be moved ahead of its statement, and is refused.
_RECURSIVE = """
CREATE OR REPLACE FUNCTION fact(n NUMBER) RETURN NUMBER IS
BEGIN IF n <= 1 THEN RETURN 1; END IF; RETURN n * fact(n - 1); END;
/
CREATE OR REPLACE FUNCTION fib(n NUMBER) RETURN NUMBER IS
BEGIN IF n < 2 THEN RETURN n; ELSE RETURN fib(n - 1) + fib(n - 2); END IF; END;
/
CREATE OR REPLACE FUNCTION rev(s VARCHAR2) RETURN VARCHAR2 IS
BEGIN IF s IS NULL OR LENGTH(s) <= 1 THEN RETURN s; END IF; RETURN rev(SUBSTR(s, 2)) || SUBSTR(s, 1, 1); END;
/
CREATE OR REPLACE FUNCTION in_case(n NUMBER) RETURN NUMBER IS
BEGIN RETURN CASE WHEN n <= 1 THEN 1 ELSE n * in_case(n - 1) END; END;
/
"""


@live
def test_a_function_that_calls_itself_runs_in_sql(database):
    interp, stream = _session(database)
    try:
        interp.run_source(_RECURSIVE)
        assert interp.native_functions["FACT"] is None
        assert interp.native_functions["REV"] is None
        assert "might not evaluate" in interp.native_functions["IN_CASE"]
        rows = interp.query("SELECT fact(5), fact(20), fib(10), rev('abcdef') FROM dual")[1]
        assert rows == [(120, 2432902008176640000, 55, "fedcba")]
        per_row = interp.query("SELECT n, fact(n) FROM (SELECT 3 n FROM dual UNION ALL "
                               "SELECT 6 FROM dual) ORDER BY n")[1]
        assert per_row == [(3, 6), (6, 720)]
    finally:
        interp.close()


@live
def test_a_recursive_function_works_for_other_clients(database):
    import pymysql
    interp, _ = _session(database)
    try:
        interp.run_source(_RECURSIVE)
    finally:
        interp.close()
    connection = pymysql.connect(autocommit=True, **parse_target(_url(database)))
    try:
        cursor = connection.cursor()
        cursor.execute("SET SESSION sql_mode = 'ORACLE'")
        cursor.execute("SELECT fact(6)")                # recursion turned on by fact itself
        assert int(cursor.fetchone()[0]) == 720
    finally:
        connection.close()


@live
def test_an_identity_with_options_is_made(database):
    """An identity column with options (START WITH, MAXVALUE ...) became a CREATE SEQUENCE
    in front of the CREATE TABLE that was not split off, and the server refused the pair."""
    interp, _ = _session(database)
    try:
        interp.run_source('CREATE TABLE t ("PK" NUMBER(10,0) GENERATED BY DEFAULT AS IDENTITY '
                          'MINVALUE 1 MAXVALUE %s INCREMENT BY 10 START WITH 100, '
                          '"NOTE" VARCHAR2(50));\n' % ("9" * 28))
        interp.run_source("INSERT INTO t (note) VALUES ('a');\nINSERT INTO t (note) VALUES ('b');\n")
        assert [r[0] for r in interp.query("SELECT pk FROM t ORDER BY pk")[1]] == [100, 110]
    finally:
        interp.close()


@live
def test_lpad_width_is_truncated_and_spaces_survive(database):
    """LPAD(' ', 10 - LEVEL): Oracle truncates a fractional width where MariaDB's own
    LPAD rounds, and an all-space result is a value -- NULLIF(x, '') took nine spaces
    for '' (MariaDB pads when it compares) and the Christmas tree lost its indent."""
    interp, _stream = _session(database)
    rows = interp.query("SELECT LPAD(' ', 4 - LEVEL) || RPAD('*', 2 * LEVEL - 1, '*') FROM dual "
                        "CONNECT BY LEVEL <= 3")[1]
    assert [r[0] for r in rows] == ["   *", "  ***", " *****"]
    assert interp.query("SELECT LPAD('ab', 2.7, '*'), LPAD(123, 6, '0') FROM dual")[1] == [("ab", "000123")]
    assert interp.query("SELECT NVL(LPAD('ab', 0, '*'), 'NULL') FROM dual")[1] == [("NULL",)]
