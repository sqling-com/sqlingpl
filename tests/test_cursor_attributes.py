"""Cursor attributes: the implicit SQL cursor, explicit cursors, and FORALL."""

import pytest

from sqlingpl.errors import PlsqlError

SCHEMA = """
CREATE TABLE emp (id INTEGER, name VARCHAR2(20), sal NUMBER);
INSERT INTO emp VALUES (1,'Alice',5000);
INSERT INTO emp VALUES (2,'Bob',4000);
INSERT INTO emp VALUES (3,'Carol',6000);
"""


@pytest.fixture
def emp(session):
    session.run(SCHEMA)
    return session


def block(emp, body, declare=""):
    return emp.block(body, declare)


# ---------------------------------------------------------------------------
# The implicit SQL cursor
# ---------------------------------------------------------------------------

def test_rowcount_after_dml(emp):
    assert block(emp, "UPDATE emp SET sal = sal + 1 WHERE sal >= 5000;"
                      " DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT);") == ["2"]


def test_found_and_notfound_after_dml(emp):
    out = block(emp, """
        UPDATE emp SET sal = 1 WHERE id = 1;
        DBMS_OUTPUT.PUT_LINE(CASE WHEN SQL%FOUND THEN 'found' ELSE 'no' END);
        UPDATE emp SET sal = 1 WHERE id = 99;
        DBMS_OUTPUT.PUT_LINE(CASE WHEN SQL%NOTFOUND THEN 'none' ELSE 'some' END);
    """)
    assert out == ["found", "none"]


def test_isopen_is_always_false(emp):
    # The implicit cursor is never "open" from PL/SQL's point of view.
    assert block(emp, "UPDATE emp SET sal = 1;"
                      " DBMS_OUTPUT.PUT_LINE(CASE WHEN SQL%ISOPEN "
                      "THEN 'open' ELSE 'closed' END);") == ["closed"]


def test_rowcount_after_select_into(emp):
    assert block(emp, "SELECT name INTO v FROM emp WHERE id = 1;"
                      " DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT);",
                 "v VARCHAR2(30);") == ["1"]


def test_attributes_before_any_statement(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE('rowcount ' || SQL%ROWCOUNT);
        IF SQL%FOUND IS NULL THEN DBMS_OUTPUT.PUT_LINE('found is null'); END IF;
        IF SQL%NOTFOUND IS NULL THEN DBMS_OUTPUT.PUT_LINE('notfound is null'); END IF;
    """)
    assert out == ["rowcount 0", "found is null", "notfound is null"]


def test_an_unknown_attribute_is_reported(session):
    # It used to return 0, so a typo looked like a legitimate answer.
    with pytest.raises(PlsqlError) as info:
        session.block("DBMS_OUTPUT.PUT_LINE(SQL%NONSENSE);")
    assert "unsupported cursor attribute" in str(info.value)


def test_bulk_exceptions_is_empty_before_any_forall(session):
    assert session.block(
        "DBMS_OUTPUT.PUT_LINE(SQL%BULK_EXCEPTIONS.COUNT);") == ["0"]


# ---------------------------------------------------------------------------
# SQL%BULK_ROWCOUNT and FORALL
# ---------------------------------------------------------------------------

IDS = ("TYPE t_ids IS TABLE OF NUMBER INDEX BY PLS_INTEGER;\n  v_ids t_ids;")


def test_forall_binds_a_collection_subscript(emp):
    # The point of FORALL: v_ids(i) changes per iteration and must bind.
    out = block(emp, """
        v_ids(1) := 1; v_ids(2) := 2;
        FORALL i IN 1 .. 2
          UPDATE emp SET sal = sal + 100 WHERE id = v_ids(i);
        DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT);
    """, IDS)
    assert out == ["2"]


def test_bulk_rowcount_is_indexed_per_iteration(emp):
    out = block(emp, """
        v_ids(1) := 1; v_ids(2) := 99; v_ids(3) := 3;
        FORALL i IN 1 .. 3
          UPDATE emp SET sal = sal + 1 WHERE id = v_ids(i);
        FOR i IN 1 .. SQL%BULK_ROWCOUNT.COUNT LOOP
          DBMS_OUTPUT.PUT_LINE(i || '=' || SQL%BULK_ROWCOUNT(i));
        END LOOP;
    """, IDS)
    assert out == ["1=1", "2=0", "3=1"]


def test_rowcount_after_forall_is_the_total(emp):
    out = block(emp, """
        v_ids(1) := 1; v_ids(2) := 99; v_ids(3) := 3;
        FORALL i IN 1 .. 3
          UPDATE emp SET sal = sal + 1 WHERE id = v_ids(i);
        DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT);
    """, IDS)
    assert out == ["2"]


def test_bulk_rowcount_supports_collection_methods(emp):
    out = block(emp, """
        v_ids(1) := 1; v_ids(2) := 2;
        FORALL i IN 1 .. 2
          UPDATE emp SET sal = sal + 1 WHERE id = v_ids(i);
        DBMS_OUTPUT.PUT_LINE(SQL%BULK_ROWCOUNT.COUNT || ' ' ||
                             SQL%BULK_ROWCOUNT.FIRST || ' ' ||
                             SQL%BULK_ROWCOUNT.LAST);
    """, IDS)
    assert out == ["2 1 2"]


def test_bulk_rowcount_after_ordinary_dml_holds_one_entry(emp):
    out = block(emp, "UPDATE emp SET sal = sal + 1;"
                     " DBMS_OUTPUT.PUT_LINE(SQL%BULK_ROWCOUNT(1));")
    assert out == ["3"]


def test_forall_inserts(emp):
    out = block(emp, """
        v_ids(1) := 10; v_ids(2) := 11;
        FORALL i IN 1 .. 2
          INSERT INTO emp (id, name, sal) VALUES (v_ids(i), 'new', 1);
        SELECT COUNT(*) INTO v_n FROM emp;
        DBMS_OUTPUT.PUT_LINE(v_n);
    """, IDS + "\n  v_n NUMBER;")
    assert out == ["5"]


def test_a_sql_function_call_is_not_mistaken_for_a_subscript(emp):
    # UPPER(name) must stay a function call, not be read as a collection.
    out = block(emp, "SELECT UPPER(name) INTO v FROM emp WHERE id = 1;"
                     " DBMS_OUTPUT.PUT_LINE(v);", "v VARCHAR2(30);")
    assert out == ["ALICE"]


def test_a_collection_subscript_works_outside_forall_too(emp):
    out = block(emp, """
        v_ids(1) := 2;
        SELECT name INTO v FROM emp WHERE id = v_ids(1);
        DBMS_OUTPUT.PUT_LINE(v);
    """, IDS + "\n  v VARCHAR2(30);")
    assert out == ["Bob"]


# ---------------------------------------------------------------------------
# Explicit cursors carry the same attribute family
# ---------------------------------------------------------------------------

def test_explicit_cursor_attributes(emp):
    out = block(emp, """
        DBMS_OUTPUT.PUT_LINE(CASE WHEN c%ISOPEN THEN 'open' ELSE 'closed' END);
        OPEN c;
        DBMS_OUTPUT.PUT_LINE(CASE WHEN c%FOUND IS NULL THEN 'found null' END);
        FETCH c INTO v;
        DBMS_OUTPUT.PUT_LINE(c%ROWCOUNT || ' ' ||
                             CASE WHEN c%FOUND THEN 'found' ELSE 'no' END);
        CLOSE c;
    """, "CURSOR c IS SELECT name FROM emp ORDER BY id;\n  v VARCHAR2(30);")
    assert out == ["closed", "found null", "1 found"]


def test_an_unknown_explicit_cursor_attribute_is_reported(emp):
    with pytest.raises(PlsqlError) as info:
        block(emp, "OPEN c; DBMS_OUTPUT.PUT_LINE(c%NONSENSE); CLOSE c;",
              "CURSOR c IS SELECT name FROM emp;")
    assert "unsupported cursor attribute" in str(info.value)


# ---------------------------------------------------------------------------
# FORALL ... SAVE EXCEPTIONS
# ---------------------------------------------------------------------------

KEYED = """
CREATE TABLE k (id INTEGER PRIMARY KEY, v VARCHAR2(10));
INSERT INTO k VALUES (2, 'existing');
COMMIT;
"""

IDS_DECL = ("TYPE t_ids IS TABLE OF NUMBER INDEX BY PLS_INTEGER;\n"
            "  v_ids t_ids;")


@pytest.fixture
def keyed(session):
    session.run(KEYED)
    return session


def test_save_exceptions_continues_past_a_failure(keyed):
    # Iterations 1 and 3 succeed even though 2 and 4 collide.
    out = keyed.block("""
        v_ids(1) := 1; v_ids(2) := 2; v_ids(3) := 3; v_ids(4) := 2;
        BEGIN
          FORALL i IN 1 .. 4 SAVE EXCEPTIONS
            INSERT INTO k VALUES (v_ids(i), 'new');
        EXCEPTION
          WHEN DML_ERRORS THEN
            DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT || ' inserted, ' ||
                                 SQL%BULK_EXCEPTIONS.COUNT || ' failed');
        END;
    """, IDS_DECL)
    assert out == ["2 inserted, 2 failed"]


def test_bulk_exceptions_reports_index_and_code(keyed):
    out = keyed.block("""
        v_ids(1) := 1; v_ids(2) := 2; v_ids(3) := 3; v_ids(4) := 2;
        BEGIN
          FORALL i IN 1 .. 4 SAVE EXCEPTIONS
            INSERT INTO k VALUES (v_ids(i), 'new');
        EXCEPTION
          WHEN DML_ERRORS THEN
            FOR j IN 1 .. SQL%BULK_EXCEPTIONS.COUNT LOOP
              DBMS_OUTPUT.PUT_LINE(SQL%BULK_EXCEPTIONS(j).ERROR_INDEX || ':' ||
                                   SQL%BULK_EXCEPTIONS(j).ERROR_CODE);
            END LOOP;
        END;
    """, IDS_DECL)
    # ERROR_CODE is positive, as Oracle reports it: ORA-00001 -> 1.
    assert out == ["2:1", "4:1"]


def test_the_batch_raises_dml_errors_with_sqlcode_24381(keyed):
    out = keyed.block("""
        v_ids(1) := 2;
        BEGIN
          FORALL i IN 1 .. 1 SAVE EXCEPTIONS
            INSERT INTO k VALUES (v_ids(i), 'new');
        EXCEPTION
          WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE(SQLCODE);
        END;
    """, IDS_DECL)
    assert out == ["-24381"]


def test_sqlerrm_of_a_saved_error_code(keyed):
    out = keyed.block("""
        v_ids(1) := 2;
        BEGIN
          FORALL i IN 1 .. 1 SAVE EXCEPTIONS
            INSERT INTO k VALUES (v_ids(i), 'new');
        EXCEPTION
          WHEN DML_ERRORS THEN
            DBMS_OUTPUT.PUT_LINE(SQLERRM(-SQL%BULK_EXCEPTIONS(1).ERROR_CODE));
        END;
    """, IDS_DECL)
    assert out == ["ORA-00001: unique constraint violated"]


def test_bulk_rowcount_records_a_zero_for_a_failed_iteration(keyed):
    out = keyed.block("""
        v_ids(1) := 1; v_ids(2) := 2; v_ids(3) := 3;
        BEGIN
          FORALL i IN 1 .. 3 SAVE EXCEPTIONS
            INSERT INTO k VALUES (v_ids(i), 'new');
        EXCEPTION
          WHEN DML_ERRORS THEN
            FOR j IN 1 .. SQL%BULK_ROWCOUNT.COUNT LOOP
              DBMS_OUTPUT.PUT_LINE(j || '=' || SQL%BULK_ROWCOUNT(j));
            END LOOP;
        END;
    """, IDS_DECL)
    assert out == ["1=1", "2=0", "3=1"]


def test_a_clean_forall_raises_nothing_and_saves_no_exceptions(keyed):
    out = keyed.block("""
        v_ids(1) := 10; v_ids(2) := 11;
        FORALL i IN 1 .. 2 SAVE EXCEPTIONS
          INSERT INTO k VALUES (v_ids(i), 'new');
        DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT || ' ' || SQL%BULK_EXCEPTIONS.COUNT);
    """, IDS_DECL)
    assert out == ["2 0"]


def test_without_save_exceptions_the_first_failure_stops_the_batch(keyed):
    out = keyed.block("""
        v_ids(1) := 1; v_ids(2) := 2; v_ids(3) := 3;
        BEGIN
          FORALL i IN 1 .. 3
            INSERT INTO k VALUES (v_ids(i), 'new');
        EXCEPTION
          WHEN DUP_VAL_ON_INDEX THEN
            DBMS_OUTPUT.PUT_LINE('stopped after ' || SQL%ROWCOUNT);
        END;
    """, IDS_DECL)
    assert out == ["stopped after 1"]


def test_a_later_statement_clears_the_saved_exceptions(keyed):
    # A stale list must not look like it belongs to the new statement.
    out = keyed.block("""
        v_ids(1) := 2;
        BEGIN
          FORALL i IN 1 .. 1 SAVE EXCEPTIONS
            INSERT INTO k VALUES (v_ids(i), 'new');
        EXCEPTION
          WHEN DML_ERRORS THEN NULL;
        END;
        UPDATE k SET v = 'z' WHERE id = 2;
        DBMS_OUTPUT.PUT_LINE(SQL%BULK_EXCEPTIONS.COUNT);
    """, IDS_DECL)
    assert out == ["0"]


def test_cursor_for_loop_select_fires_the_trace_hook(session):
    """``FOR r IN (SELECT ...) LOOP`` sends its SELECT to the backend
    just like a top-level query does, so Translate and Audit have to
    see it on the trace tape.  Before this test, ``engine.open_cursor``
    bypassed the hook: the tape stayed empty for cursor FOR loops and
    the Playground reported 'nothing reached the backend' even though
    the SELECT really ran."""
    recorded = []
    session.interp.engine.trace_hook = (
        lambda sql, params, rows, err: recorded.append(sql))
    try:
        session.run(
            "DECLARE BEGIN\n"
            "  FOR r IN (SELECT 1 AS one FROM dual) LOOP NULL; END LOOP;\n"
            "END;\n/\n")
    finally:
        session.interp.engine.trace_hook = None
    emitted = [s for s in recorded
                if "SELECT 1 AS one" in s.upper().replace("  ", " ")
                or "SELECT 1 AS ONE" in s.upper()]
    assert emitted, (
        "cursor FOR loop didn't fire trace_hook; tape was %r" % recorded)


def test_a_collection_outranks_a_column_of_the_same_name(keyed):
    # "v" is both the collection and a column of k.  A column cannot be
    # subscripted in SQL, so v(i) must read as the collection.
    out = keyed.block("""
        v(1) := 100; v(2) := 101;
        FORALL i IN 1 .. 2
          INSERT INTO k VALUES (v(i), 'n');
        DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT);
    """, "TYPE t_ids IS TABLE OF NUMBER INDEX BY PLS_INTEGER;\n  v t_ids;")
    assert out == ["2"]
