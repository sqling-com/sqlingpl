"""SQL integration: bind variables, SELECT INTO, DML, cursors, transactions."""

import pytest

from sqlingpl.errors import PlsqlError

SCHEMA = """
CREATE TABLE emp (
  id   INTEGER PRIMARY KEY,
  name VARCHAR(30),
  dept INTEGER,
  sal  NUMBER
);
INSERT INTO emp VALUES (1,'Alice',10,5000);
INSERT INTO emp VALUES (2,'Bob',10,4000);
INSERT INTO emp VALUES (3,'Carol',20,6000);
"""


@pytest.fixture
def emp(session):
    session.run(SCHEMA)
    return session


# ---------------------------------------------------------------------------
# Binding
# ---------------------------------------------------------------------------

def test_bare_variable_binds_into_sql(emp):
    out = emp.block("""
        SELECT name INTO v_name FROM emp WHERE id = v_id;
        DBMS_OUTPUT.PUT_LINE(v_name);
    """, "v_id NUMBER := 2;\n  v_name VARCHAR2(30);")
    assert out == ["Bob"]


def test_colon_prefixed_bind_also_works(emp):
    out = emp.block("""
        SELECT name INTO v_name FROM emp WHERE id = :v_id;
        DBMS_OUTPUT.PUT_LINE(v_name);
    """, "v_id NUMBER := 3;\n  v_name VARCHAR2(30);")
    assert out == ["Carol"]


def test_a_column_wins_over_a_same_named_variable(emp):
    # Oracle resolves an ambiguous name inside SQL as the column.  Here "name"
    # is both a column and a variable; the column must win, so every row
    # matches its own name and the count is 3, not 0.
    out = emp.block("""
        SELECT COUNT(*) INTO v_n FROM emp WHERE name = name;
        DBMS_OUTPUT.PUT_LINE(v_n);
    """, "name VARCHAR2(30) := 'nobody';\n  v_n NUMBER;")
    assert out == ["3"]


def test_string_variable_binds_without_quoting_problems(emp):
    out = emp.block("""
        SELECT COUNT(*) INTO v_n FROM emp WHERE name = v_name;
        DBMS_OUTPUT.PUT_LINE(v_n);
    """, "v_name VARCHAR2(30) := 'O''Brien';\n  v_n NUMBER;")
    assert out == ["0"]


# ---------------------------------------------------------------------------
# SELECT INTO
# ---------------------------------------------------------------------------

def test_select_into_no_rows_raises(emp):
    with pytest.raises(PlsqlError) as info:
        emp.block("SELECT name INTO v FROM emp WHERE id = 99;", "v VARCHAR2(30);")
    assert info.value.code == 100


def test_select_into_many_rows_raises(emp):
    with pytest.raises(PlsqlError) as info:
        emp.block("SELECT name INTO v FROM emp;", "v VARCHAR2(30);")
    assert info.value.code == -1422


def test_select_into_multiple_targets(emp):
    out = emp.block("""
        SELECT name, sal INTO v_name, v_sal FROM emp WHERE id = 1;
        DBMS_OUTPUT.PUT_LINE(v_name || ' ' || v_sal);
    """, "v_name VARCHAR2(30);\n  v_sal NUMBER;")
    assert out == ["Alice 5000"]


def test_select_into_a_rowtype_record(emp):
    out = emp.block("""
        SELECT * INTO r FROM emp WHERE id = 3;
        DBMS_OUTPUT.PUT_LINE(r.id || '/' || r.name || '/' || r.dept);
    """, "r emp%ROWTYPE;")
    assert out == ["3/Carol/20"]


def test_column_count_mismatch_is_an_error(emp):
    with pytest.raises(PlsqlError):
        emp.block("SELECT id, name INTO v FROM emp WHERE id = 1;", "v NUMBER;")


def test_aggregate_into(emp):
    out = emp.block("SELECT SUM(sal) INTO v FROM emp; DBMS_OUTPUT.PUT_LINE(v);",
                    "v NUMBER;")
    assert out == ["15000"]


def test_scalar_subquery_in_an_expression(emp):
    out = emp.block(
        "DBMS_OUTPUT.PUT_LINE((SELECT name FROM emp WHERE id = 1));")
    assert out == ["Alice"]


# ---------------------------------------------------------------------------
# DML
# ---------------------------------------------------------------------------

def test_insert_and_implicit_rowcount(emp):
    out = emp.block("""
        INSERT INTO emp VALUES (4, 'Dan', 20, 3000);
        DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT);
    """)
    assert out == ["1"]


def test_update_rowcount(emp):
    out = emp.block("""
        UPDATE emp SET sal = sal + 1 WHERE dept = 10;
        DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT || ' ' ||
          CASE WHEN SQL%FOUND THEN 'found' ELSE 'none' END);
    """)
    assert out == ["2 found"]


def test_delete_that_matches_nothing(emp):
    out = emp.block("""
        DELETE FROM emp WHERE id = 99;
        DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT || ' ' ||
          CASE WHEN SQL%NOTFOUND THEN 'notfound' ELSE 'found' END);
    """)
    assert out == ["0 notfound"]


def test_dml_using_plsql_variables(emp):
    out = emp.block("""
        INSERT INTO emp VALUES (v_id, v_name, 30, 1234);
        SELECT name INTO v_check FROM emp WHERE id = v_id;
        DBMS_OUTPUT.PUT_LINE(v_check);
    """, "v_id NUMBER := 9;\n  v_name VARCHAR2(30) := 'Zoe';\n"
         "  v_check VARCHAR2(30);")
    assert out == ["Zoe"]


def test_unique_violation_becomes_dup_val_on_index(emp):
    out = emp.block("""
        BEGIN
          INSERT INTO emp VALUES (1,'Clash',10,1);
        EXCEPTION
          WHEN DUP_VAL_ON_INDEX THEN DBMS_OUTPUT.PUT_LINE('duplicate');
        END;
    """)
    assert out == ["duplicate"]


def test_returning_into(emp):
    out = emp.block("""
        UPDATE emp SET sal = 7777 WHERE id = 1 RETURNING sal INTO v;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v NUMBER;")
    assert out == ["7777"]


def test_insert_returning_into(emp):
    out = emp.block("""
        INSERT INTO emp VALUES (99, 'Dan', 10, 9000)
          RETURNING id INTO v_id;
        DBMS_OUTPUT.PUT_LINE(v_id);
    """, "v_id NUMBER;")
    assert out == ["99"]


def test_delete_returning_into(emp):
    out = emp.block("""
        DELETE FROM emp WHERE id = 1 RETURNING name INTO v_name;
        DBMS_OUTPUT.PUT_LINE(v_name);
    """, "v_name VARCHAR2(30);")
    assert out == ["Alice"]


def test_returning_multi_column_into_multi_target(emp):
    out = emp.block("""
        UPDATE emp SET sal = sal + 1 WHERE id = 2
          RETURNING name, sal INTO v_name, v_sal;
        DBMS_OUTPUT.PUT_LINE(v_name || '/' || v_sal);
    """, "v_name VARCHAR2(30); v_sal NUMBER;")
    assert out == ["Bob/4001"]


def test_update_returning_bulk_collect_into_collection(emp):
    out = emp.block("""
        UPDATE emp SET sal = sal + 100
          RETURNING id BULK COLLECT INTO v_ids;
        DBMS_OUTPUT.PUT_LINE(v_ids.COUNT);
    """, "TYPE id_tab IS TABLE OF NUMBER; v_ids id_tab;")
    assert out == ["3"]


def test_update_returning_sees_before_row_trigger_mutation(session):
    """BEFORE UPDATE ROW mutates :NEW.sal (+ 100).  RETURNING must see
    the mutated value, not the pre-trigger value from the statement."""
    out = session.run("""SET FEEDBACK OFF
CREATE TABLE t_br (id NUMBER, sal NUMBER);
CREATE TABLE t_br_log (msg VARCHAR2(200));
INSERT INTO t_br VALUES (1, 1000);
CREATE OR REPLACE TRIGGER t_br_bu BEFORE UPDATE ON t_br FOR EACH ROW
BEGIN :NEW.sal := :NEW.sal + 100; END;
/
CREATE OR REPLACE TRIGGER t_br_au AFTER UPDATE ON t_br FOR EACH ROW
BEGIN INSERT INTO t_br_log VALUES ('was ' || :OLD.sal || ' now ' || :NEW.sal); END;
/
DECLARE v_sal NUMBER;
BEGIN
  UPDATE t_br SET sal = 2000 WHERE id = 1 RETURNING sal INTO v_sal;
  DBMS_OUTPUT.PUT_LINE('sal=' || v_sal);
END;
/
SELECT sal FROM t_br;
SELECT msg FROM t_br_log;
""")
    joined = "\n".join(out)
    assert "sal=2100" in joined
    assert "2100" in joined  # stored row
    assert "was 1000 now 2100" in joined  # AFTER row trigger fired


def test_delete_returning_fires_before_and_after_row_triggers(session):
    out = session.run("""SET FEEDBACK OFF
CREATE TABLE t_dr (id NUMBER, sal NUMBER);
CREATE TABLE t_dr_log (msg VARCHAR2(200));
INSERT INTO t_dr VALUES (1, 500);
CREATE OR REPLACE TRIGGER t_dr_bd BEFORE DELETE ON t_dr FOR EACH ROW
BEGIN INSERT INTO t_dr_log VALUES ('BEFORE DEL id=' || :OLD.id); END;
/
CREATE OR REPLACE TRIGGER t_dr_ad AFTER DELETE ON t_dr FOR EACH ROW
BEGIN INSERT INTO t_dr_log VALUES ('AFTER DEL id=' || :OLD.id); END;
/
DECLARE v_sal NUMBER;
BEGIN
  DELETE FROM t_dr WHERE id = 1 RETURNING sal INTO v_sal;
  DBMS_OUTPUT.PUT_LINE('sal=' || v_sal);
END;
/
SELECT msg FROM t_dr_log ORDER BY ROWID;
""")
    joined = "\n".join(out)
    assert "sal=500" in joined
    assert "BEFORE DEL id=1" in joined
    assert "AFTER DEL id=1" in joined


def test_before_insert_trigger_writes_a_column_the_insert_omitted_and_returning_sees_it(session):
    """The common sequence-trigger idiom: a BEFORE INSERT trigger
    assigns NEXTVAL to a surrogate key, the INSERT names only the
    other columns, and RETURNING reads the key back.  Previously
    the RETURNING branch of st_dml skipped row-level triggers, so
    the trigger didn't fire and RETURNING picked up NULL."""
    out = session.run("""SET FEEDBACK OFF
CREATE TABLE t_seq_demo (x NUMBER, y VARCHAR2(20));
CREATE SEQUENCE t_seq_demo_seq START WITH 100;
CREATE OR REPLACE TRIGGER t_seq_demo_bi
BEFORE INSERT ON t_seq_demo
FOR EACH ROW
BEGIN
  :NEW.x := t_seq_demo_seq.NEXTVAL;
END;
/
DECLARE v_x NUMBER;
BEGIN
  INSERT INTO t_seq_demo (y) VALUES ('hello') RETURNING x INTO v_x;
  DBMS_OUTPUT.PUT_LINE('x=' || v_x);
END;
/
SELECT x, y FROM t_seq_demo;
""")
    joined = "\n".join(out)
    assert "x=100" in joined
    assert "100" in joined and "hello" in joined


def test_delete_returning_bulk_collect(emp):
    out = emp.block("""
        DELETE FROM emp WHERE sal >= 5500
          RETURNING name BULK COLLECT INTO v_names;
        DBMS_OUTPUT.PUT_LINE(v_names.COUNT);
        DBMS_OUTPUT.PUT_LINE(v_names(1));
    """, "TYPE name_tab IS TABLE OF VARCHAR2(30); v_names name_tab;")
    assert out == ["1", "Carol"]


# ---------------------------------------------------------------------------
# Cursors
# ---------------------------------------------------------------------------

def test_explicit_cursor_lifecycle(emp):
    out = emp.block("""
        OPEN c;
        LOOP
          FETCH c INTO v_name;
          EXIT WHEN c%NOTFOUND;
          DBMS_OUTPUT.PUT_LINE(c%ROWCOUNT || ':' || v_name);
        END LOOP;
        CLOSE c;
    """, "CURSOR c IS SELECT name FROM emp ORDER BY id;\n  v_name VARCHAR2(30);")
    assert out == ["1:Alice", "2:Bob", "3:Carol"]


def test_cursor_attributes_before_first_fetch_are_null(emp):
    out = emp.block("""
        OPEN c;
        IF c%FOUND IS NULL THEN DBMS_OUTPUT.PUT_LINE('found is null'); END IF;
        IF c%NOTFOUND IS NULL THEN DBMS_OUTPUT.PUT_LINE('notfound is null'); END IF;
        DBMS_OUTPUT.PUT_LINE('rowcount ' || c%ROWCOUNT);
        CLOSE c;
    """, "CURSOR c IS SELECT name FROM emp;")
    assert out == ["found is null", "notfound is null", "rowcount 0"]


def test_isopen(emp):
    out = emp.block("""
        IF NOT c%ISOPEN THEN DBMS_OUTPUT.PUT_LINE('closed'); END IF;
        OPEN c;
        IF c%ISOPEN THEN DBMS_OUTPUT.PUT_LINE('open'); END IF;
        CLOSE c;
    """, "CURSOR c IS SELECT name FROM emp;")
    assert out == ["closed", "open"]


def test_reopening_an_open_cursor_raises(emp):
    with pytest.raises(PlsqlError) as info:
        emp.block("OPEN c; OPEN c;", "CURSOR c IS SELECT name FROM emp;")
    assert info.value.code == -6511


def test_attribute_on_a_closed_cursor_raises(emp):
    with pytest.raises(PlsqlError) as info:
        emp.block("DBMS_OUTPUT.PUT_LINE(c%ROWCOUNT);",
                  "CURSOR c IS SELECT name FROM emp;")
    assert info.value.code == -1001


def test_parameterised_cursor(emp):
    out = emp.block("""
        FOR r IN c(20) LOOP DBMS_OUTPUT.PUT_LINE(r.name); END LOOP;
    """, "CURSOR c(p NUMBER) IS SELECT name FROM emp WHERE dept = p;")
    assert out == ["Carol"]


def test_cursor_for_loop_over_inline_query(emp):
    out = emp.block("""
        FOR r IN (SELECT name FROM emp WHERE dept = 10 ORDER BY id) LOOP
          DBMS_OUTPUT.PUT_LINE(r.name);
        END LOOP;
    """)
    assert out == ["Alice", "Bob"]


def test_cursor_for_loop_closes_on_early_exit(emp):
    out = emp.block("""
        FOR r IN c LOOP
          DBMS_OUTPUT.PUT_LINE(r.name);
          EXIT;
        END LOOP;
        IF NOT c%ISOPEN THEN DBMS_OUTPUT.PUT_LINE('cursor closed'); END IF;
    """, "CURSOR c IS SELECT name FROM emp ORDER BY id;")
    assert out == ["Alice", "cursor closed"]


def test_ref_cursor(emp):
    out = emp.block("""
        OPEN c FOR SELECT name FROM emp WHERE dept = 10 ORDER BY id;
        LOOP
          FETCH c INTO v;
          EXIT WHEN c%NOTFOUND;
          DBMS_OUTPUT.PUT_LINE(v);
        END LOOP;
        CLOSE c;
    """, "TYPE rc IS REF CURSOR;\n  c rc;\n  v VARCHAR2(30);")
    assert out == ["Alice", "Bob"]


def test_ref_cursor_from_dynamic_text(emp):
    out = emp.block("""
        OPEN c FOR 'SELECT name FROM emp WHERE id = 1';
        FETCH c INTO v;
        DBMS_OUTPUT.PUT_LINE(v);
        CLOSE c;
    """, "c SYS_REFCURSOR;\n  v VARCHAR2(30);")
    assert out == ["Alice"]


def test_bulk_collect(emp):
    out = emp.block("""
        SELECT name BULK COLLECT INTO t FROM emp ORDER BY id;
        DBMS_OUTPUT.PUT_LINE(t.COUNT || ' ' || t(1) || ' ' || t(3));
    """, "TYPE tt IS TABLE OF VARCHAR2(30);\n  t tt;")
    assert out == ["3 Alice Carol"]


def test_fetch_bulk_collect_with_limit(emp):
    out = emp.block("""
        OPEN c;
        FETCH c BULK COLLECT INTO t LIMIT 2;
        DBMS_OUTPUT.PUT_LINE(t.COUNT);
        CLOSE c;
    """, "CURSOR c IS SELECT name FROM emp ORDER BY id;\n"
         "  TYPE tt IS TABLE OF VARCHAR2(30);\n  t tt;")
    assert out == ["2"]


# ---------------------------------------------------------------------------
# FOR UPDATE / FOR UPDATE OF
# ---------------------------------------------------------------------------
# Oracle locking hints that neither engine underneath supports.  Stripped
# off the tail so the SELECT runs plain -- the following UPDATE still sits
# inside the same transaction, which is what the lock was buying.

def test_select_for_update_runs_as_a_plain_query(emp):
    out = emp.run("SELECT id, name FROM emp WHERE id = 1 FOR UPDATE;\n")
    assert any("Alice" in line for line in out)


def test_select_for_update_of_column_list(emp):
    out = emp.run("SELECT name, sal FROM emp FOR UPDATE OF sal;\n")
    assert any("Alice" in line for line in out) and any("Bob" in line for line in out)


def test_select_for_update_of_qualified_column(emp):
    out = emp.run("SELECT id FROM emp FOR UPDATE OF emp.sal NOWAIT;\n")
    assert any("| 1" in line for line in out)


def test_select_for_update_skip_locked(emp):
    out = emp.run("SELECT id FROM emp FOR UPDATE OF sal SKIP LOCKED;\n")
    assert any("| 1" in line for line in out)


def test_select_for_update_wait_n(emp):
    out = emp.run("SELECT id FROM emp FOR UPDATE OF sal WAIT 5;\n")
    assert any("| 1" in line for line in out)


def test_cursor_for_loop_over_for_update(emp):
    """A cursor FOR loop over ``SELECT ... FOR UPDATE OF`` is the shape the
    clause was written for -- the loop body updates the row the cursor is
    parked on.  The stripped FOR UPDATE must not break the fetch path."""
    out = emp.block("""
        FOR r IN (SELECT id, sal FROM emp FOR UPDATE OF sal) LOOP
          UPDATE emp SET sal = sal + 100 WHERE id = r.id;
        END LOOP;
    """)
    rows = emp.run("SELECT id, sal FROM emp ORDER BY id;\n")
    # All three rows got the +100 bump (5000/4000/6000 -> 5100/4100/6100).
    assert any("5100" in line for line in rows)
    assert any("4100" in line for line in rows)
    assert any("6100" in line for line in rows)


def test_explicit_cursor_declaration_with_for_update(emp):
    out = emp.block("""
        FOR r IN (SELECT id, name FROM emp FOR UPDATE OF name NOWAIT) LOOP
          DBMS_OUTPUT.PUT_LINE(r.id || ':' || r.name);
        END LOOP;
    """)
    assert out == ["1:Alice", "2:Bob", "3:Carol"]


def test_a_literal_containing_for_update_is_not_stripped(emp):
    out = emp.run("SELECT 'FOR UPDATE OF x' AS lit FROM emp WHERE id = 1;\n")
    assert any("FOR UPDATE OF x" in line for line in out)


# ---------------------------------------------------------------------------
# WHERE CURRENT OF <cursor>
# ---------------------------------------------------------------------------
# The companion to FOR UPDATE: an UPDATE or DELETE naming the row the
# cursor is parked on.  Rewritten here to a rowid predicate (SQLite / DuckDB
# expose a row identifier; Postgres doesn't, and CURRENT OF declines there).

def test_update_where_current_of_explicit_cursor(emp):
    emp.run("""
        DECLARE
          CURSOR c IS SELECT id, sal FROM emp FOR UPDATE OF sal;
          v_id emp.id%TYPE; v_sal emp.sal%TYPE;
        BEGIN
          OPEN c;
          LOOP
            FETCH c INTO v_id, v_sal;
            EXIT WHEN c%NOTFOUND;
            IF v_id = 2 THEN
              UPDATE emp SET sal = sal + 500 WHERE CURRENT OF c;
            END IF;
          END LOOP;
          CLOSE c;
        END;
        /
    """)
    rows = emp.run("SELECT id, sal FROM emp WHERE id = 2;\n")
    assert any("4500" in line for line in rows)


def test_delete_where_current_of_cursor_for_loop(emp):
    out = emp.run("""
        DECLARE
          CURSOR c IS SELECT id FROM emp FOR UPDATE;
        BEGIN
          FOR r IN c LOOP
            IF r.id = 3 THEN
              DELETE FROM emp WHERE CURRENT OF c;
            END IF;
          END LOOP;
        END;
        /
        SELECT COUNT(*) FROM emp WHERE id = 3;
    """)
    assert any("| 0" in line for line in out)


def test_current_of_a_cursor_without_for_update_errors(emp):
    """CURRENT OF needs a rowid; a plain SELECT didn't capture one."""
    with pytest.raises(PlsqlError):
        emp.run("""
            DECLARE
              CURSOR c IS SELECT id FROM emp;
              v_id emp.id%TYPE;
            BEGIN
              OPEN c;
              FETCH c INTO v_id;
              UPDATE emp SET sal = 0 WHERE CURRENT OF c;
            END;
            /
        """)


def test_current_of_before_any_fetch_errors(emp):
    with pytest.raises(PlsqlError):
        emp.run("""
            DECLARE
              CURSOR c IS SELECT id FROM emp FOR UPDATE;
            BEGIN
              OPEN c;
              UPDATE emp SET sal = 0 WHERE CURRENT OF c;
            END;
            /
        """)


def test_current_of_on_multi_table_cursor_errors(emp):
    """Oracle allows FOR UPDATE on a joined cursor but CURRENT OF then
    needs an OF-column list to pick which table to update.  We decline
    the whole shape rather than guess."""
    emp.run("CREATE TABLE dept (id NUMBER PRIMARY KEY, name VARCHAR2(20));\n"
            "INSERT INTO dept VALUES (10, 'ten');\n"
            "INSERT INTO dept VALUES (20, 'twenty');\nCOMMIT;\n")
    with pytest.raises(PlsqlError):
        emp.run("""
            DECLARE
              CURSOR c IS SELECT e.id, d.id d_id
                          FROM emp e, dept d
                          WHERE e.dept = d.id FOR UPDATE;
            BEGIN
              FOR r IN c LOOP
                UPDATE emp SET sal = 0 WHERE CURRENT OF c;
                EXIT;
              END LOOP;
            END;
            /
        """)


def test_current_of_in_a_literal_is_left_alone(emp):
    """A string containing CURRENT OF is data, not syntax."""
    out = emp.run("SELECT 'WHERE CURRENT OF c' AS lit FROM emp WHERE id = 1;\n")
    assert any("WHERE CURRENT OF c" in line for line in out)


# ---------------------------------------------------------------------------
# ANSI / Oracle typed-datetime literals
# ---------------------------------------------------------------------------
# ``DATE '2024-01-15'`` and ``TIMESTAMP '2024-01-15 10:30:00'``.  Postgres and
# DuckDB parse these natively; SQLite reads the keyword as a column name
# ("no such column: DATE") and errors.  The keyword is stripped on SQLite
# so the ISO string on its own reaches the engine -- our date UDFs on
# SQLite accept an ISO string as the date it names.

def test_date_literal_in_a_passthrough_select(session):
    out = session.run("SELECT DATE '2024-01-15' AS d FROM dual;\n")
    assert any("2024-01-15" in line for line in out)


def test_timestamp_literal_in_a_passthrough_select(session):
    out = session.run(
        "SELECT TIMESTAMP '2024-03-05 10:30:00' AS t FROM dual;\n")
    assert any("2024-03-05 10:30:00" in line for line in out)


def test_date_literal_in_an_insert_and_comparison(session):
    session.run("CREATE TABLE t_lit (d DATE);\n"
                "INSERT INTO t_lit VALUES (DATE '2024-01-15');\n"
                "INSERT INTO t_lit VALUES (DATE '2024-03-05');\n"
                "COMMIT;\n")
    out = session.run("SELECT d FROM t_lit WHERE d < DATE '2024-02-01';\n")
    assert any("2024-01-15" in line for line in out)
    assert not any("2024-03-05" in line for line in out)


def test_date_literal_in_a_plsql_block(session):
    out = session.run("""
        DECLARE
          v_d DATE := DATE '2024-01-15';
        BEGIN
          DBMS_OUTPUT.PUT_LINE(TO_CHAR(v_d, 'YYYY-MM-DD'));
        END;
        /
    """)
    assert out == ["2024-01-15"]


def test_the_keyword_in_a_literal_is_left_alone(session):
    """``'DATE ''x'''`` is a quoted string whose content happens to say
    DATE 'x' -- stripping the keyword there would corrupt the data."""
    out = session.run("SELECT 'DATE ''x''' AS s FROM dual;\n")
    assert any("DATE 'x'" in line for line in out)


def test_a_column_called_date_is_not_a_literal(session):
    """A bare DATE as a column reference, with no quoted string behind
    it, is not a typed-literal and must survive."""
    session.run("CREATE TABLE t_dc (date_col VARCHAR2(20));\n"
                "INSERT INTO t_dc VALUES ('still here');\nCOMMIT;\n")
    out = session.run("SELECT date_col FROM t_dc;\n")
    assert any("still here" in line for line in out)


# ---------------------------------------------------------------------------
# Dynamic SQL
# ---------------------------------------------------------------------------

def test_execute_immediate_ddl(session):
    out = session.block("""
        EXECUTE IMMEDIATE 'CREATE TABLE dyn (a INTEGER)';
        EXECUTE IMMEDIATE 'INSERT INTO dyn VALUES (7)';
        EXECUTE IMMEDIATE 'SELECT a FROM dyn' INTO v;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v NUMBER;")
    assert out == ["7"]


def test_execute_immediate_using(emp):
    out = emp.block("""
        EXECUTE IMMEDIATE 'SELECT name FROM emp WHERE id = :1' INTO v USING 2;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v VARCHAR2(30);")
    assert out == ["Bob"]


def test_execute_immediate_no_rows_raises(emp):
    with pytest.raises(PlsqlError) as info:
        emp.block("EXECUTE IMMEDIATE 'SELECT name FROM emp WHERE id = 99' INTO v;",
                  "v VARCHAR2(30);")
    assert info.value.code == 100


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------

def test_rollback_undoes_work(db_file):
    from conftest import Session
    s = Session(db_file)
    try:
        s.run(SCHEMA)
        s.run("COMMIT;\n")
        out = s.block("""
            DELETE FROM emp;
            ROLLBACK;
            SELECT COUNT(*) INTO v FROM emp;
            DBMS_OUTPUT.PUT_LINE(v);
        """, "v NUMBER;")
        assert out == ["3"]
    finally:
        s.close()


def test_savepoint(db_file):
    from conftest import ENGINE, Session
    if ENGINE == "duckdb":
        pytest.skip("DuckDB has no SAVEPOINT; sqlingpl reports that explicitly")
    s = Session(db_file)
    try:
        s.run(SCHEMA)
        s.run("COMMIT;\n")
        out = s.block("""
            DELETE FROM emp WHERE id = 1;
            SAVEPOINT after_one;
            DELETE FROM emp WHERE id = 2;
            ROLLBACK TO after_one;
            SELECT COUNT(*) INTO v FROM emp;
            DBMS_OUTPUT.PUT_LINE(v);
        """, "v NUMBER;")
        assert out == ["2"]
    finally:
        s.close()


def test_savepoint_on_duckdb_reports_the_limitation(db_file):
    from conftest import ENGINE, Session
    if ENGINE != "duckdb":
        pytest.skip("SQLite supports savepoints")
    s = Session(db_file)
    try:
        s.run(SCHEMA)
        with pytest.raises(PlsqlError) as info:
            s.block("SAVEPOINT x;")
        assert "not supported by the DuckDB engine" in str(info.value)
    finally:
        s.close()


# ---------------------------------------------------------------------------
# Record fields referenced inside SQL
# ---------------------------------------------------------------------------

def test_record_field_binds_into_sql(emp):
    out = emp.block("""
        FOR r IN (SELECT id, sal FROM emp ORDER BY id) LOOP
          UPDATE emp SET sal = r.sal + 1 WHERE id = r.id;
        END LOOP;
        SELECT SUM(sal) INTO v FROM emp;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v NUMBER;")
    assert out == ["15003"]


def test_rowtype_record_field_binds_into_sql(emp):
    out = emp.block("""
        SELECT * INTO r FROM emp WHERE id = 1;
        SELECT COUNT(*) INTO v FROM emp WHERE dept = r.dept;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "r emp%ROWTYPE;\n  v NUMBER;")
    assert out == ["2"]


def test_a_table_alias_wins_over_a_same_named_record(emp):
    # "e" is both a PL/SQL record and the table alias.  Inside SQL the alias
    # must win, so this counts every row rather than binding the record.
    out = emp.block("""
        SELECT * INTO e FROM emp WHERE id = 1;
        SELECT COUNT(*) INTO v FROM emp e WHERE e.id = e.id;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "e emp%ROWTYPE;\n  v NUMBER;")
    assert out == ["3"]


def test_unknown_record_field_in_sql_is_left_to_the_database(emp):
    # "r.nope" is not a field, so it stays in the SQL and the database reports
    # it -- rather than sqlingpl silently binding NULL.
    with pytest.raises(PlsqlError):
        emp.block("""
            SELECT * INTO r FROM emp WHERE id = 1;
            SELECT COUNT(*) INTO v FROM emp WHERE dept = r.nope;
        """, "r emp%ROWTYPE;\n  v NUMBER;")


def test_whole_record_in_sql_is_rejected_with_an_explanation(emp):
    with pytest.raises(PlsqlError) as info:
        emp.block("""
            SELECT * INTO r FROM emp WHERE id = 1;
            SELECT COUNT(*) INTO v FROM emp WHERE dept = r;
        """, "r emp%ROWTYPE;\n  v NUMBER;")
    assert "record, collection or cursor" in str(info.value)


def test_calling_a_plsql_function_from_sql_is_reported(emp):
    # Oracle allows this; sqlingpl does not, and says so rather than failing
    # with an opaque driver message.
    with pytest.raises(PlsqlError) as info:
        emp.block("""
            SELECT dbl(sal) INTO v FROM emp WHERE id = 1;
        """, "v NUMBER;\n"
             "  FUNCTION dbl(n NUMBER) RETURN NUMBER IS BEGIN RETURN n*2; END;")
    assert "dbl" in str(info.value).lower()


# ---------------------------------------------------------------------------
# Characters PL/SQL has no use for, but engine SQL does
# ---------------------------------------------------------------------------

def test_brackets_and_braces_reach_the_engine():
    """SQL is passed through as raw text, so the lexer must not stop it.

    DuckDB's list literals and subscripts ([1,2,3], x[1]) and its struct
    literals ({'a': 1}) are valid SQL that PL/SQL itself never writes; before
    these characters were lexable they failed here rather than at the engine.
    """
    from sqlingpl.lexer import tokenize
    for source in ("SELECT [1,2,3] AS l;",
                   "SELECT {'a': 1} AS s;",
                   "SELECT x[1] FROM t;",
                   "SELECT a # b FROM t;"):
        kinds = [t.kind for t in tokenize(source)]
        assert "OP" in kinds, source          # lexes rather than raising


# ---------------------------------------------------------------------------
# Oracle column types in DDL
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("declared", [
    "VARCHAR2(30)", "VARCHAR2(30 CHAR)", "VARCHAR2(30 BYTE)",
    "CHAR(5 CHAR)", "CHAR(5 BYTE)", "NVARCHAR2(8 CHAR)", "VARCHAR(12 BYTE)",
    "NUMBER(10,2)", "NUMBER(10)",
])
def test_oracle_column_types_are_accepted_in_ddl(session, declared):
    """The CHAR/BYTE qualifier is Oracle syntax neither engine parses."""
    session.run("SET FEEDBACK OFF\nCREATE TABLE t (c %s);\n" % declared)
    session.run("INSERT INTO t VALUES (1);\n")
    assert session.run("SELECT COUNT(*) AS n FROM t;\n")


def test_the_qualifier_is_dropped_without_leaving_a_gap(session):
    """DuckDB normalises VARCHAR2(30) to VARCHAR, so check what is absent."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (a VARCHAR2(30 CHAR), b CHAR(5 BYTE));\n")
    described = "\n".join(session.run("DESCRIBE t"))
    assert " a " in described and " b " in described
    assert "BYTE" not in described
    assert "(30 )" not in described and "(5 )" not in described


def test_alter_table_accepts_the_qualifier_too(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE t (a NUMBER);\n"
                "ALTER TABLE t ADD b VARCHAR2(20 CHAR);\n")
    described = "\n".join(session.run("DESCRIBE t"))
    assert " b " in described
    assert " CHAR)" not in described and "BYTE" not in described


def test_a_type_rewrite_does_not_reach_inside_a_string(session):
    """A DEFAULT that looks like a type declaration is data, not code."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (a VARCHAR2(9) DEFAULT 'x',\n"
                "                b VARCHAR2(20) DEFAULT 'CHAR(5 BYTE)',\n"
                "                c VARCHAR2(20) DEFAULT 'NUMBER(10,2)');\n")
    session.run("INSERT INTO t (a) VALUES ('x');\n")
    out = session.run("SELECT b, c FROM t;\n")
    text = "\n".join(out)
    assert "CHAR(5 BYTE)" in text
    assert "NUMBER(10,2)" in text


# ---------------------------------------------------------------------------
# Oracle date arithmetic: "+ n" means n days
# ---------------------------------------------------------------------------

DATED = ("SET FEEDBACK OFF\n"
         "CREATE TABLE t (id NUMBER, d DATE, note VARCHAR2(40));\n"
         "INSERT INTO t VALUES (100, TO_DATE('2024-01-15','YYYY-MM-DD'),"
         " 'd + 10 in a literal');\n")


def day(session, expression):
    rows = session.run("SELECT TO_CHAR(%s,'YYYY-MM-DD') AS got FROM t;\n"
                       % expression)
    return [line for line in rows if line.startswith("|")][-1].strip("| ")


def test_sysdate_plus_ten_is_ten_days(session):
    """SQLite coerced the date to a number and added 10 to the *year*;
    DuckDB refused to add an INTEGER to a TIMESTAMP at all."""
    session.run(DATED)
    today = day(session, "SYSDATE")
    plus = day(session, "SYSDATE + 10")
    import datetime
    expected = (datetime.date.fromisoformat(today)
                + datetime.timedelta(days=10)).isoformat()
    assert plus == expected


def test_current_date_is_a_date_and_a_time(session):
    """Oracle's CURRENT_DATE is SYSDATE in the session time zone, and an
    Oracle DATE carries a time.  Neither engine gives that by itself: SQLite
    has CURRENT_DATE as a keyword literal, so a function of that name cannot
    even be called, and DuckDB's is a pure date -- under which
    "WHERE created > CURRENT_DATE" would quietly mean "since midnight"
    instead of "since now"."""
    session.run(DATED)
    rows = session.run("SELECT TO_CHAR(CURRENT_DATE,'HH24:MI:SS') AS t"
                       " FROM t;\n")
    printed = [line for line in rows if line.startswith("|")][-1].strip("| ")
    assert printed != "00:00:00"
    assert day(session, "CURRENT_DATE") == day(session, "SYSDATE")


def test_current_date_does_arithmetic_like_a_date(session):
    session.run(DATED)
    import datetime
    expected = (datetime.date.fromisoformat(day(session, "CURRENT_DATE"))
                + datetime.timedelta(days=1)).isoformat()
    assert day(session, "CURRENT_DATE + 1") == expected


def test_a_pseudo_column_name_may_still_be_an_alias(session):
    """"AS current_date" names a column; rewriting it would put a function
    call where the alias goes, and the statement would not parse."""
    session.run(DATED)
    rows = session.run("SELECT id AS current_date, id AS sysdate FROM t;\n")
    header = [line for line in rows if line.startswith("|")][0]
    assert "current_date" in header and "sysdate" in header


def test_a_pseudo_column_inside_a_literal_is_left_alone(session):
    session.run(DATED)
    rows = session.run("SELECT 'CURRENT_DATE' AS t FROM t;\n")
    assert "CURRENT_DATE" in \
        [line for line in rows if line.startswith("|")][-1]


def test_trunc_of_a_date_is_midnight(session):
    """"Today at midnight" is the commonest Oracle date idiom there is.
    DuckDB's own TRUNC is numeric and rejects a date outright; it now has an
    overload taking a timestamp, chosen by type."""
    session.run(DATED)
    rows = session.run("SELECT TO_CHAR(TRUNC(SYSDATE),'HH24:MI:SS') AS t"
                       " FROM t;\n")
    assert [line for line in rows if line.startswith("|")][-1].strip("| ") \
        == "00:00:00"
    assert day(session, "TRUNC(SYSDATE)") == day(session, "SYSDATE")


def test_trunc_of_a_date_column(session):
    session.run(DATED)
    assert day(session, "TRUNC(d)") == "2024-01-15"


def test_trunc_to_a_unit(session):
    session.run(DATED)
    assert day(session, "TRUNC(d, 'MM')") == "2024-01-01"
    assert day(session, "TRUNC(d, 'YYYY')") == "2024-01-01"
    assert day(session, "TRUNC(TO_DATE('2024-06-20','YYYY-MM-DD'), 'MM')") \
        == "2024-06-01"


def test_trunc_still_does_numbers(session):
    """The date form must not cost the numeric one -- on DuckDB they are two
    functions of the same name, told apart by the type they are given."""
    session.run(DATED)
    rows = session.run("SELECT TRUNC(3.777) AS a, TRUNC(3.777, 2) AS b,"
                       " TRUNC(-3.7) AS c FROM t;\n")
    printed = [line for line in rows if line.startswith("|")][-1]
    assert "3" in printed and "3.77" in printed and "-3" in printed


def test_round_of_a_date_to_a_unit(session):
    session.run(DATED)
    assert day(session, "ROUND(d, 'MM')") == "2024-01-01"
    assert day(session, "ROUND(TO_DATE('2024-06-20','YYYY-MM-DD'), 'MM')") \
        == "2024-07-01"


def test_round_still_does_numbers(session):
    session.run(DATED)
    rows = session.run("SELECT ROUND(3.14159) AS a, ROUND(3.14159, 2) AS b,"
                       " ROUND(1234, -2) AS c FROM t;\n")
    printed = [line for line in rows if line.startswith("|")][-1]
    assert "3" in printed and "3.14" in printed and "1200" in printed


def test_round_of_a_bare_date(session):
    """SQLite's own ROUND is numeric and read the date as text, returning its
    leading digits as a number -- so this came back as nonsense rather than
    as an error.  Ours is registered in its place, as TRUNC already was."""
    session.run(DATED)
    assert day(session, "ROUND(TO_DATE('2024-01-15 20:00:00',"
                        "'YYYY-MM-DD HH24:MI:SS'))") == "2024-01-16"
    assert day(session, "ROUND(TO_DATE('2024-01-15 10:00:00',"
                        "'YYYY-MM-DD HH24:MI:SS'))") == "2024-01-15"
    assert day(session, "ROUND(d)") == "2024-01-15"


def test_round_goes_half_away_from_zero(session):
    """Oracle's rule, and not Python's: left to round(), ROUND(2.5) would be
    2 and ROUND(-2.5) would be -2, which no report footing to a total
    expects."""
    session.run(DATED)
    rows = session.run("SELECT ROUND(2.5) AS a, ROUND(-2.5) AS b,"
                       " ROUND(1.5) AS c, ROUND(2.4) AS e FROM t;\n")
    printed = [line for line in rows if line.startswith("|")][-1]
    cells = [c.strip() for c in printed.strip("| ").split("|")]
    assert cells[:4] == ["3", "-3", "2", "2"]


def test_default_sysdate_is_ordinary_oracle_ddl(session):
    """SQLite takes a function as a column default only in brackets, so the
    substitution has to supply them -- without which the CREATE TABLE fails
    on a clause every Oracle schema has."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE c (id NUMBER, created DATE DEFAULT SYSDATE);\n"
                "INSERT INTO c (id) VALUES (1);\n")
    rows = session.run("SELECT TO_CHAR(created,'YYYY-MM-DD') AS d FROM c;\n")
    import datetime
    assert datetime.date.today().isoformat() in \
        [line for line in rows if line.startswith("|")][-1]


def test_a_date_column_adds_days(session):
    session.run(DATED)
    assert day(session, "d + 10") == "2024-01-25"


def test_a_date_column_subtracts_days(session):
    session.run(DATED)
    assert day(session, "d - 30") == "2023-12-16"


def test_a_fractional_day_is_a_fraction_of_a_day(session):
    session.run(DATED)
    rows = session.run("SELECT TO_CHAR(d + 0.5,'YYYY-MM-DD HH24:MI') AS got"
                       " FROM t;\n")
    assert "2024-01-15 12:00" in "\n".join(rows)


def test_the_offset_may_come_from_a_plsql_variable(session):
    """The offset arrives as a bind, which the rewrite has to recognise."""
    session.run(DATED)
    out = session.run("DECLARE v_days NUMBER := 7; v_out DATE;\n"
                      "BEGIN SELECT d + v_days INTO v_out FROM t;\n"
                      "  DBMS_OUTPUT.PUT_LINE(TO_CHAR(v_out,'YYYY-MM-DD'));\n"
                      "END;\n/\n")
    assert out == ["2024-01-22"]


def test_date_arithmetic_works_in_a_where_clause(session):
    session.run(DATED)
    rows = session.run("SELECT COUNT(*) AS n FROM t"
                       " WHERE d + 10 > TO_DATE('2024-01-20','YYYY-MM-DD');\n")
    assert "1" in "\n".join(rows)


def test_a_numeric_column_is_left_alone(session):
    """Only columns declared date-like are rewritten."""
    session.run(DATED)
    rows = session.run("SELECT id + 10 AS n FROM t;\n")
    assert "110" in "\n".join(rows)


def test_a_string_that_looks_like_date_arithmetic_is_left_alone(session):
    session.run(DATED)
    rows = session.run("SELECT note FROM t;\n")
    assert "d + 10 in a literal" in "\n".join(rows)


# ---------------------------------------------------------------------------
# ROWID
# ---------------------------------------------------------------------------

ROWID_SCHEMA = ("SET FEEDBACK OFF\n"
                "CREATE TABLE emp (id INTEGER, name VARCHAR2(20));\n"
                "INSERT INTO emp VALUES (1,'Alice');\n"
                "INSERT INTO emp VALUES (2,'Bob');\n"
                "INSERT INTO emp VALUES (3,'Carol');\n"
                "COMMIT;\n")


def rowids(session):
    """{id: rowid} as the database currently reports them."""
    rows = session.run("SELECT id, ROWID AS rid FROM emp ORDER BY id;\n")
    body = [line for line in rows if line.startswith("|")][1:]
    pairs = [[cell.strip() for cell in line.strip("|").split("|")]
             for line in body]
    return {int(identifier): rid for identifier, rid in pairs}


def test_rowid_is_readable_on_either_engine(session):
    session.run(ROWID_SCHEMA)
    assert sorted(rowids(session)) == [1, 2, 3]


def test_rowid_identifies_a_row_within_a_session(session):
    session.run(ROWID_SCHEMA)
    out = session.run("SELECT name FROM emp"
                      " WHERE ROWID = (SELECT ROWID FROM emp WHERE id = 2);\n")
    assert "Bob" in "\n".join(out)


def test_rowid_survives_an_update(session):
    session.run(ROWID_SCHEMA)
    before = rowids(session)
    session.run("UPDATE emp SET name = 'Robert' WHERE id = 2;\nCOMMIT;\n")
    assert rowids(session) == before


def test_rowid_is_stable_across_a_delete_and_a_reconnect(tmp_path):
    """SQLite's ROWID is durable, which is what makes it usable as row identity.

    Forms remembers a ROWID between locking a row and writing it back, so a
    value that silently comes to mean a different row is worse than one that
    fails: the update lands on the wrong record with no diagnostic.  DuckDB
    renumbers after a delete leaves a gap, which is why it is excluded here.
    """
    from conftest import ENGINE, Session
    if ENGINE == "duckdb":
        pytest.skip("DuckDB's ROWID is a storage position, not an identity; "
                    "see the engine differences in README.md")
    path = str(tmp_path / "rowid.db")
    first = Session(path)
    first.run(ROWID_SCHEMA)
    kept = rowids(first)
    first.run("DELETE FROM emp WHERE id = 1;\nCOMMIT;\n")
    first.close()

    second = Session(path)
    try:
        after = rowids(second)
        assert after[2] == kept[2] and after[3] == kept[3]
        second.run("INSERT INTO emp VALUES (4,'Dave');\nCOMMIT;\n")
        assert rowids(second)[2] == kept[2]      # the insert moved nothing
    finally:
        second.close()


# ---------------------------------------------------------------------------
# LISTAGG and ROWNUM
# ---------------------------------------------------------------------------

STAFF = ("SET FEEDBACK OFF\n"
         "CREATE TABLE emp (id INTEGER, deptno INTEGER,"
         " name VARCHAR2(20), sal NUMBER);\n"
         "INSERT INTO emp VALUES (1,10,'Alice',5000);\n"
         "INSERT INTO emp VALUES (2,10,'Bob',3000);\n"
         "INSERT INTO emp VALUES (3,20,'Carol',7000);\n"
         "INSERT INTO emp VALUES (4,20,'Dan',1000);\nCOMMIT;\n")


def body(session, sql):
    """The data rows of a grid, each as a list of cells."""
    rows = [line for line in session.run(sql) if line.startswith("|")][1:]
    return [[cell.strip() for cell in line.strip("|").split("|")]
            for line in rows]


def test_listagg_joins_a_group(session):
    session.run(STAFF)
    got = body(session, "SELECT deptno, LISTAGG(name, ', ')"
                        " WITHIN GROUP (ORDER BY name) AS staff"
                        " FROM emp GROUP BY deptno ORDER BY deptno;\n")
    assert got == [["10", "Alice, Bob"], ["20", "Carol, Dan"]]


def test_listagg_orders_by_what_it_is_told(session):
    session.run(STAFF)
    got = body(session, "SELECT LISTAGG(name, ',')"
                        " WITHIN GROUP (ORDER BY sal DESC) AS s FROM emp;\n")
    assert got == [["Carol,Alice,Bob,Dan"]]


def test_listagg_with_one_argument_joins_with_nothing(session):
    session.run(STAFF)
    got = body(session, "SELECT LISTAGG(name) WITHIN GROUP (ORDER BY id) AS s"
                        " FROM emp WHERE deptno = 10;\n")
    assert got == [["AliceBob"]]


def test_rownum_limits_the_rows(session):
    session.run(STAFF)
    assert len(body(session, "SELECT name FROM emp WHERE ROWNUM <= 2;\n")) == 2


def test_rownum_less_than_is_one_fewer(session):
    """ROWNUM < 3 is two rows, not three."""
    session.run(STAFF)
    assert len(body(session, "SELECT name FROM emp WHERE ROWNUM < 3;\n")) == 2


def test_rownum_alongside_another_predicate(session):
    session.run(STAFF)
    got = body(session, "SELECT name FROM emp"
                        " WHERE deptno = 20 AND ROWNUM < 2;\n")
    assert got == [["Carol"]]


def test_rownum_as_a_column_numbers_the_rows(session):
    session.run(STAFF)
    got = body(session, "SELECT ROWNUM AS rn, name FROM emp;\n")
    assert [row[0] for row in got] == ["1", "2", "3", "4"]


def test_the_top_n_idiom(session):
    """SELECT ... FROM (ordered subquery) WHERE ROWNUM <= n -- how Oracle
    code asks for the top few, and the one shape that must be right."""
    session.run(STAFF)
    got = body(session, "SELECT name, sal FROM"
                        " (SELECT name, sal FROM emp ORDER BY sal DESC)"
                        " WHERE ROWNUM <= 2;\n")
    assert [row[0] for row in got] == ["Carol", "Alice"]


def test_a_query_without_rownum_is_untouched(session):
    session.run(STAFF)
    assert len(body(session, "SELECT name FROM emp;\n")) == 4


def test_an_existing_limit_is_not_overridden(session):
    session.run(STAFF)
    got = body(session, "SELECT name FROM emp WHERE ROWNUM <= 3 LIMIT 1;\n")
    assert len(got) == 1
