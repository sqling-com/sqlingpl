"""Bind variables, in every form PL/SQL offers them."""

import pytest

from sqlingpl.errors import PlsqlError

SCHEMA = """
CREATE TABLE emp (id INTEGER PRIMARY KEY, name VARCHAR2(30), sal NUMBER);
INSERT INTO emp VALUES (1,'Alice',5000);
INSERT INTO emp VALUES (2,'Bob',4000);
"""


@pytest.fixture
def emp(session):
    session.run(SCHEMA)
    return session


# ---------------------------------------------------------------------------
# Static SQL inside PL/SQL
# ---------------------------------------------------------------------------

def test_bare_variable_is_bound(emp):
    out = emp.block("""
        SELECT name INTO v_name FROM emp WHERE id = v_id;
        DBMS_OUTPUT.PUT_LINE(v_name);
    """, "v_id NUMBER := 2;\n  v_name VARCHAR2(30);")
    assert out == ["Bob"]


def test_colon_prefixed_variable_is_bound(emp):
    out = emp.block("""
        SELECT name INTO v_name FROM emp WHERE id = :v_id;
        DBMS_OUTPUT.PUT_LINE(v_name);
    """, "v_id NUMBER := 2;\n  v_name VARCHAR2(30);")
    assert out == ["Bob"]


def test_unknown_colon_bind_is_an_error(emp):
    with pytest.raises(PlsqlError) as info:
        emp.block("SELECT name INTO v FROM emp WHERE id = :nope;",
                  "v VARCHAR2(30);")
    assert info.value.code == -1008


def test_bind_in_dml(emp):
    out = emp.block("""
        UPDATE emp SET sal = sal + v_bump WHERE id = v_id;
        DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT);
    """, "v_id NUMBER := 1;\n  v_bump NUMBER := 10;")
    assert out == ["1"]


def test_a_bound_value_is_not_interpolated_as_text(emp):
    # A bind is a parameter, so quotes in the value cannot break the statement.
    out = emp.block("""
        SELECT COUNT(*) INTO v_n FROM emp WHERE name = v_name;
        DBMS_OUTPUT.PUT_LINE(v_n);
    """, "v_name VARCHAR2(40) := ''' OR 1=1 --';\n  v_n NUMBER;")
    assert out == ["0"]


def test_cursor_parameter_is_bound(emp):
    out = emp.block("""
        FOR r IN c(1) LOOP DBMS_OUTPUT.PUT_LINE(r.name); END LOOP;
    """, "CURSOR c(p NUMBER) IS SELECT name FROM emp WHERE id = p;")
    assert out == ["Alice"]


# ---------------------------------------------------------------------------
# Dynamic SQL
# ---------------------------------------------------------------------------

def test_execute_immediate_positional_placeholder(emp):
    out = emp.block("""
        EXECUTE IMMEDIATE 'SELECT name FROM emp WHERE id = :1' INTO v USING 2;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v VARCHAR2(30);")
    assert out == ["Bob"]


def test_execute_immediate_named_placeholder_binds_by_position(emp):
    out = emp.block("""
        EXECUTE IMMEDIATE 'SELECT name FROM emp WHERE id = :the_id'
          INTO v USING 1;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v VARCHAR2(30);")
    assert out == ["Alice"]


def test_repeated_placeholder_in_dynamic_sql_consumes_two_arguments(emp):
    # In dynamic SQL -- unlike a dynamic PL/SQL block -- each occurrence takes
    # another USING value, even when the name repeats.
    out = emp.block("""
        EXECUTE IMMEDIATE
          'SELECT COUNT(*) FROM emp WHERE id >= :1 AND id <= :1'
          INTO v USING 1, 2;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v NUMBER;")
    assert out == ["2"]


def test_open_for_with_using(emp):
    out = emp.block("""
        OPEN c FOR 'SELECT name FROM emp WHERE id = :1' USING 2;
        FETCH c INTO v;
        CLOSE c;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "c SYS_REFCURSOR;\n  v VARCHAR2(30);")
    assert out == ["Bob"]


# ---------------------------------------------------------------------------
# Dynamic PL/SQL blocks
# ---------------------------------------------------------------------------

def test_dynamic_block_with_an_out_bind(session):
    out = session.block("""
        EXECUTE IMMEDIATE 'BEGIN :1 := 42; END;' USING OUT v;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v NUMBER;")
    assert out == ["42"]


def test_dynamic_block_with_in_and_out(session):
    out = session.block("""
        EXECUTE IMMEDIATE 'BEGIN :result := :input * 2; END;'
          USING OUT v_out, 21;
        DBMS_OUTPUT.PUT_LINE(v_out);
    """, "v_out NUMBER;")
    assert out == ["42"]


def test_dynamic_block_binds_by_name_not_occurrence(session):
    # A repeated placeholder in a PL/SQL block is one bind, so a single USING
    # value feeds both references.
    out = session.block("""
        EXECUTE IMMEDIATE 'BEGIN :out := :n + :n; END;' USING OUT v, 5;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v NUMBER;")
    assert out == ["10"]


def test_dynamic_block_with_a_declare_section(session):
    out = session.block("""
        EXECUTE IMMEDIATE
          'DECLARE x NUMBER := :seed; BEGIN :res := x * 10; END;'
          USING 5, OUT v;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v NUMBER;")
    assert out == ["50"]


def test_dynamic_block_in_out(session):
    out = session.block("""
        EXECUTE IMMEDIATE 'BEGIN :v := :v || ''!''; END;' USING IN OUT v;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v VARCHAR2(20) := 'hi';")
    assert out == ["hi!"]


def test_dynamic_block_can_call_a_stored_procedure(session):
    session.run("""
        CREATE OR REPLACE PROCEDURE add_one(n IN OUT NUMBER) IS
        BEGIN n := n + 1; END;
        /
    """)
    out = session.block("""
        EXECUTE IMMEDIATE 'BEGIN add_one(:x); END;' USING IN OUT v;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v NUMBER := 41;")
    assert out == ["42"]


def test_too_many_using_values_is_an_error(session):
    with pytest.raises(PlsqlError) as info:
        session.block("EXECUTE IMMEDIATE 'BEGIN NULL; END;' USING 1;")
    assert info.value.code == -1006


def test_an_exception_inside_a_dynamic_block_propagates(session):
    with pytest.raises(PlsqlError) as info:
        session.block(
            "EXECUTE IMMEDIATE 'BEGIN RAISE_APPLICATION_ERROR(-20007,''x''); END;';")
    assert info.value.code == -20007


# ---------------------------------------------------------------------------
# Dynamic DML with RETURNING -- both the external RETURNING INTO clause and
# the SQL-embedded ``RETURNING col INTO :bind`` form that pairs with OUT
# arguments in USING.
# ---------------------------------------------------------------------------

def test_dynamic_insert_with_external_returning_into(emp):
    out = emp.block("""
        EXECUTE IMMEDIATE
          'INSERT INTO emp VALUES (99,''Dan'',4000) RETURNING id'
          RETURNING INTO v;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v NUMBER;")
    assert out == ["99"]


def test_dynamic_insert_with_embedded_returning_into_bind(emp):
    out = emp.block("""
        EXECUTE IMMEDIATE
          'INSERT INTO emp VALUES (98,''Ed'',4100) RETURNING id INTO :1'
          USING OUT v;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v NUMBER;")
    assert out == ["98"]


def test_dynamic_update_with_in_params_and_embedded_out(emp):
    emp.block("""
        EXECUTE IMMEDIATE
          'UPDATE emp SET sal = :1 WHERE id = :2 RETURNING name INTO :3'
          USING 9999, 2, OUT v_name;
        DBMS_OUTPUT.PUT_LINE(v_name);
    """, "v_name VARCHAR2(30);")
    # Verify the update actually happened.
    rows = emp.run("SELECT sal FROM emp WHERE id = 2;\n")
    assert any("9999" in line for line in rows)


def test_dynamic_delete_with_external_return_into_shorthand(emp):
    """``RETURN INTO`` (without the ING) is Oracle shorthand for
    ``RETURNING INTO`` on EXECUTE IMMEDIATE."""
    out = emp.block("""
        EXECUTE IMMEDIATE 'DELETE FROM emp WHERE id = :1 RETURNING name'
          USING 1
          RETURN INTO v;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v VARCHAR2(30);")
    assert out == ["Alice"]


def test_dynamic_dml_matching_no_rows_leaves_out_binds_untouched(emp):
    """Oracle's documented behaviour: a RETURNING on a DML that matched
    no rows leaves the OUT variable at its previous value, not raising
    NO_DATA_FOUND."""
    out = emp.block("""
        v := 'before';
        EXECUTE IMMEDIATE
          'UPDATE emp SET sal = 0 WHERE id = :1 RETURNING name INTO :2'
          USING -9999, OUT v;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v VARCHAR2(30);")
    assert out == ["before"]


def test_dynamic_out_bind_count_must_match_returning_into_list(emp):
    """One OUT in USING, two ``INTO`` targets -- caught at run time
    rather than left to fail opaquely on the fetched row."""
    with pytest.raises(PlsqlError):
        emp.block("""
            EXECUTE IMMEDIATE
              'UPDATE emp SET sal = 0 WHERE id = :1 RETURNING name, sal INTO :2, :3'
              USING 1, OUT v_name;
        """, "v_name VARCHAR2(30);")


# ---------------------------------------------------------------------------
# SQL*Plus host variables
# ---------------------------------------------------------------------------

def test_variable_then_exec_then_print(session):
    out = session.run("""
        VARIABLE v_id NUMBER
        EXEC :v_id := 7
        PRINT v_id
    """)
    assert "7" in "".join(out)


def test_variable_defaults_to_varchar2(session):
    out = session.run("""
        VARIABLE v_msg
        EXEC :v_msg := 'hello'
        PRINT v_msg
    """)
    assert "hello" in "".join(out)


def test_var_is_accepted_as_an_abbreviation(session):
    out = session.run("""
        VAR n NUMBER
        EXEC :n := 3
        PRINT n
    """)
    assert "3" in "".join(out)


def test_host_variable_binds_into_top_level_sql(emp):
    out = emp.run("""
        VARIABLE the_id NUMBER
        EXEC :the_id := 2
        SELECT name FROM emp WHERE id = :the_id;
    """)
    assert "Bob" in "".join(out)


def test_a_block_can_write_a_host_variable(session):
    out = session.run("""
        VARIABLE v_out NUMBER
        BEGIN :v_out := 6 * 7; END;
        /
        PRINT v_out
    """)
    assert "42" in "".join(out)


def test_a_block_can_read_a_host_variable(session):
    out = session.run("""
        VARIABLE v_in NUMBER
        EXEC :v_in := 10
        BEGIN DBMS_OUTPUT.PUT_LINE('read ' || :v_in); END;
        /
    """)
    assert "read 10" in "".join(out)


def test_host_variable_survives_between_statements(emp):
    out = emp.run("""
        VARIABLE total NUMBER
        BEGIN SELECT SUM(sal) INTO :total FROM emp; END;
        /
        SELECT name FROM emp WHERE sal < :total;
    """)
    assert "Alice" in "".join(out)


def test_print_of_an_undeclared_variable_is_an_error(session):
    with pytest.raises(PlsqlError) as info:
        session.run("PRINT nope\n")
    assert "must be declared" in str(info.value)


def test_exec_runs_a_procedure_call(session):
    session.run("""
        CREATE OR REPLACE PROCEDURE say(t VARCHAR2) IS
        BEGIN DBMS_OUTPUT.PUT_LINE('said ' || t); END;
        /
    """)
    out = session.run("EXEC say('hi')\n")
    assert out == ["said hi"]


def test_exec_with_a_trailing_semicolon(session):
    out = session.run("""
        VARIABLE n NUMBER
        EXEC :n := 5;
        PRINT n
    """)
    assert "5" in "".join(out)


# ---------------------------------------------------------------------------
# "IF NOT EXISTS" keeps the table name in table position
# ---------------------------------------------------------------------------
#
# A name straight after TABLE is a table name and is never resolved as a
# PL/SQL variable. "CREATE TABLE IF NOT EXISTS t" puts three words in
# between, and without skipping them a variable sharing the table's name
# captured it: the statement failed with "cannot reference the components of
# PL/SQL variable 't'". That shape is not contrived -- any application that
# binds records named after its tables produces it.

def test_create_table_if_not_exists_beside_a_variable_of_that_name(session):
    session.run("""
        DECLARE
          TYPE t_rec IS RECORD (a VARCHAR2(10));
          users t_rec;
        BEGIN
          users.a := 'x';
        END;
        /
        CREATE TABLE IF NOT EXISTS users ("A" VARCHAR2(10));
    """)


def test_it_is_idempotent(session):
    """The reason for writing it that way: this gets run more than once."""
    session.run('CREATE TABLE IF NOT EXISTS twice ("A" VARCHAR2(10));')
    session.run('CREATE TABLE IF NOT EXISTS twice ("A" VARCHAR2(10));')


def test_drop_table_if_exists_too(session):
    session.run('CREATE TABLE IF NOT EXISTS gone ("A" VARCHAR2(10));')
    session.run("DROP TABLE IF EXISTS gone;")
    session.run("DROP TABLE IF EXISTS gone;")


def test_where_not_exists_is_untouched(session):
    """The skip must only apply after a table position, or a correlated
    subquery starts being read as a table name."""
    session.run('CREATE TABLE IF NOT EXISTS w ("A" VARCHAR2(10));')
    out = session.run(
        "SELECT COUNT(*) FROM w WHERE NOT EXISTS (SELECT 1 FROM w WHERE 1=0);")
    assert "0" in "".join(out)


# A schema-qualified INSERT -- INSERT INTO summit.conlabel (key, title) --
# used to escape ``_columns_in_scope`` because the regex captured only the
# head of the dotted name.  With the schema part alone, no columns in
# scope were known, so ``TITLE`` in the column list fell through to the
# bare-name resolver.  Any caller that had declared ``TITLE`` as a visible
# name (formsrt's built-in constants do -- it's the window-title property
# key) saw its value bound in place of the column name, and the engine
# received ``INSERT INTO summit.conlabel (KEY, ?) ...`` where ? had the
# value 'TITLE'.  The symptom was ``near "?": syntax error``.

def test_a_schema_qualified_insert_resolves_its_column_names(session):
    """INSERT INTO SCHEMA.TABLE (col1, col2) ... must know the table's
    column names so a bare one isn't picked up as a bind."""
    session.run(
        "CREATE USER summit IDENTIFIED BY summit;\n"
        'CREATE TABLE "SUMMIT"."CONLABEL" ("KEY" VARCHAR2(5),'
        ' "TITLE" VARCHAR2(40));\n'
        "Insert into SUMMIT.CONLABEL (KEY, TITLE) values ('20D', '20-foot');\n")
    out = session.run("SELECT title FROM summit.conlabel;")
    assert "20-foot" in "".join(out)


def test_schema_qualified_update_knows_its_columns_too(session):
    session.run(
        "CREATE USER summit IDENTIFIED BY summit;\n"
        'CREATE TABLE "SUMMIT"."T" ("K" VARCHAR2(5), "V" VARCHAR2(40));\n'
        "Insert into SUMMIT.T (K, V) values ('a', 'before');\n"
        "UPDATE SUMMIT.T SET V = 'after' WHERE K = 'a';\n")
    out = session.run("SELECT V FROM summit.t;")
    assert "after" in "".join(out)



def test_a_column_alias_named_like_a_variable_stays_an_alias(session):
    # AMENDMENTS.fmb: "u.full_name contract_mgr FROM ..." in a form with an item CONTRACT_MGR
    # bound the alias -- "u.full_name ? FROM", near "?". After an expression a name is its alias.
    session.run("""
CREATE TABLE users_t (eid NUMBER, full_name VARCHAR2(30));
CREATE TABLE contracts_t (pk NUMBER, emp_fk NUMBER, amt NUMBER);
INSERT INTO users_t VALUES (1, 'Pat');
INSERT INTO contracts_t VALUES (10, 1, 5);
INSERT INTO contracts_t VALUES (11, 2, 7);
""")
    out = session.block("""
  FOR r IN (SELECT to_char(nvl(c.amt, 0)) contract_amount, u.full_name contract_mgr, NULL amendment, c.pk
              FROM contracts_t c, users_t u WHERE u.eid (+) = c.emp_fk ORDER BY c.pk) LOOP
    DBMS_OUTPUT.PUT_LINE(r.contract_amount || '/' || NVL(r.contract_mgr, '-'));
  END LOOP;
  SELECT COUNT(*) INTO n FROM contracts_t WHERE amt < contract_amount;   -- still a variable where one can be
  DBMS_OUTPUT.PUT_LINE('n=' || n);
""", "contract_mgr VARCHAR2(30) := 'variable';\n  contract_amount NUMBER := 99;\n  n NUMBER := 0;")
    assert out == ["5/Pat", "7/-", "n=2"]


# ---------------------------------------------------------------------------
# Every table of a comma-separated FROM list is in table position
# ---------------------------------------------------------------------------
#
# Oracle's own join style is ``FROM doctors d, appointments a WHERE ...``.
# Only the first reference was read, so each table after a comma looked like
# a bare name -- and a form declares a PL/SQL record per block, which makes
# APPOINTMENTS a record in every trigger of a form with a block of that
# name. The table was taken for the record and the whole statement refused
# with "is a record, collection or cursor and cannot be used in SQL". The
# second table's alias was missing from the qualifier set for the same
# reason, so ``a.doctor_id`` was not a column reference either.

def _with_a_record_named_after_each_table(session):
    session.run("""
        CREATE TABLE doctors (doctor_id INTEGER PRIMARY KEY, last_name VARCHAR2(30));
        CREATE TABLE appointments (appt_id INTEGER PRIMARY KEY, doctor_id INTEGER);
        INSERT INTO doctors VALUES (1, 'Wilson');
        INSERT INTO appointments VALUES (10, 1);
        INSERT INTO appointments VALUES (11, 1);
    """)
    return session


def test_a_joined_table_after_the_comma_is_still_a_table(session):
    _with_a_record_named_after_each_table(session)
    out = session.run("""
        DECLARE
          TYPE row_t IS RECORD (doctor_id NUMBER);
          appointments row_t;
          doctors row_t;
          n NUMBER;
        BEGIN
          SELECT COUNT(*) INTO n
            FROM doctors d, appointments a
           WHERE a.doctor_id = d.doctor_id;
          DBMS_OUTPUT.PUT_LINE('joined ' || n);
        END;
        /
    """)
    assert "joined 2" in "".join(out)


def test_the_unaliased_spelling_too(session):
    _with_a_record_named_after_each_table(session)
    out = session.run("""
        DECLARE
          TYPE row_t IS RECORD (doctor_id NUMBER);
          appointments row_t;
          n NUMBER;
        BEGIN
          SELECT COUNT(*) INTO n
            FROM appointments, doctors
           WHERE appointments.doctor_id = doctors.doctor_id;
          DBMS_OUTPUT.PUT_LINE('joined ' || n);
        END;
        /
    """)
    assert "joined 2" in "".join(out)


def test_a_variable_in_the_where_clause_still_binds(session):
    """The rule is positional: only the name a table is written under stops
    resolving. A variable of the same name used as a value still does."""
    _with_a_record_named_after_each_table(session)
    out = session.run("""
        DECLARE
          doctors NUMBER := 1;
          n NUMBER;
        BEGIN
          SELECT COUNT(*) INTO n FROM appointments a, doctors d
           WHERE a.doctor_id = d.doctor_id AND d.doctor_id = doctors;
          DBMS_OUTPUT.PUT_LINE('bound ' || n);
        END;
        /
    """)
    assert "bound 2" in "".join(out)
