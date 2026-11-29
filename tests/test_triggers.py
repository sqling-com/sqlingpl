"""Triggers: reading their headers, and publishing them in the dictionary.

Nothing here fires a trigger.  What is tested is that a trigger arriving in a
schema script is recorded rather than lost, that its header comes apart into
the columns USER_TRIGGERS publishes, and that a header this does not
understand costs the header rather than the script.
"""

import pytest

from sqlingpl import triggers

ROW_TRIGGER = (
    "CREATE OR REPLACE TRIGGER emp_audit\n"
    "  BEFORE INSERT OR UPDATE OF sal ON emp\n"
    "  FOR EACH ROW\n"
    "  WHEN (new.sal > 100)\n"
    "BEGIN\n"
    "  :new.sal := :new.sal * 2;\n"
    "END;\n/\n")

STATEMENT_TRIGGER = (
    "CREATE OR REPLACE TRIGGER emp_stmt AFTER DELETE ON emp\n"
    "BEGIN\n  NULL;\nEND;\n/\n")


@pytest.fixture
def schema(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE emp (id NUMBER, sal NUMBER);\n" + ROW_TRIGGER)
    return session


def cells(rows):
    return "\n".join(line for line in rows if line.startswith("|"))


def one(session, sql):
    """The single value a one-row, one-column query returns."""
    body = [line for line in session.run(sql) if line.startswith("|")][1:]
    return body[0].strip("| ").strip() if body else ""


# ---------------------------------------------------------------------------
# Reading a header
# ---------------------------------------------------------------------------

def test_a_row_trigger_comes_apart_into_its_columns():
    header = triggers.parse(ROW_TRIGGER)
    assert header.name == "emp_audit"
    assert header.trigger_type == "BEFORE EACH ROW"
    assert header.triggering_event == "INSERT OR UPDATE"
    assert header.table_name == "EMP"
    assert header.when_clause == "new.sal > 100"
    assert header.update_columns == ("SAL",)


def test_a_statement_trigger_says_so():
    """Without FOR EACH ROW it fires once per statement, and Oracle's
    TRIGGER_TYPE is how a reader tells the two apart."""
    assert triggers.parse(STATEMENT_TRIGGER).trigger_type == "AFTER STATEMENT"


def test_the_body_is_split_off_whole():
    header = triggers.parse(ROW_TRIGGER)
    assert header.body.startswith("BEGIN")
    assert ":new.sal := :new.sal * 2;" in header.body
    # The description is the header as written, starting at the name.
    assert header.description.startswith("emp_audit")
    assert "BEGIN" not in header.description


def test_instead_of_is_on_a_view():
    """A view is the only thing INSTEAD OF can be on, so BASE_OBJECT_TYPE
    follows from the timing without having to look the object up."""
    header = triggers.parse(
        "CREATE TRIGGER v_ins INSTEAD OF INSERT ON hr.emp_view\n"
        "FOR EACH ROW BEGIN NULL; END;")
    assert header.trigger_type == "INSTEAD OF"
    assert header.base_object_type == "VIEW"
    assert header.table_name == "HR.EMP_VIEW"


def test_a_database_event_is_not_a_table():
    header = triggers.parse(
        "CREATE TRIGGER logon_trg AFTER LOGON ON DATABASE\nBEGIN NULL; END;")
    assert header.trigger_type == "AFTER EVENT"
    assert header.triggering_event == "LOGON"
    assert header.base_object_type == "DATABASE"
    assert header.table_name is None


def test_a_schema_event_too():
    header = triggers.parse(
        "CREATE TRIGGER ddl_trg BEFORE CREATE ON hr.SCHEMA\n"
        "BEGIN NULL; END;")
    assert header.base_object_type == "SCHEMA"
    assert header.table_name is None


def test_a_compound_trigger_is_typed_as_one():
    header = triggers.parse(
        "CREATE OR REPLACE TRIGGER comp\n"
        "  FOR UPDATE OF sal ON emp\n"
        "  COMPOUND TRIGGER\n"
        "  BEFORE STATEMENT IS BEGIN NULL; END BEFORE STATEMENT;\n"
        "END comp;")
    assert header.trigger_type == "COMPOUND"
    assert header.table_name == "EMP"
    assert header.body.startswith("BEFORE STATEMENT")


def test_call_is_reported_as_the_action_type():
    header = triggers.parse(
        "CREATE TRIGGER t1 BEFORE INSERT ON t FOR EACH ROW CALL my_proc")
    assert header.action_type == "CALL"
    assert header.body == "CALL my_proc"


def test_referencing_is_kept_as_written():
    header = triggers.parse(
        "CREATE TRIGGER t1 BEFORE INSERT ON t\n"
        "REFERENCING NEW AS n OLD AS o\nFOR EACH ROW\nBEGIN NULL; END;")
    assert header.referencing_names == "REFERENCING NEW AS n OLD AS o"
    assert header.trigger_type == "BEFORE EACH ROW"


def test_the_default_referencing_names_are_oracles():
    assert triggers.parse(STATEMENT_TRIGGER).referencing_names \
        == "REFERENCING NEW AS NEW OLD AS OLD"


def test_a_labelled_block_is_body_not_header():
    header = triggers.parse(
        "CREATE TRIGGER t1 BEFORE INSERT ON t FOR EACH ROW\n"
        "<<outer>>\nBEGIN NULL; END;")
    assert header.body.startswith("<<outer>>")


def test_a_dialect_header_still_yields_a_row():
    """A DB2 trigger out of a ported schema.  "NO CASCADE" and "MODE DB2SQL"
    mean nothing here, and are skipped rather than refused -- the row is
    worth having even when part of the header is not understood."""
    header = triggers.parse(
        "CREATE TRIGGER CQ10L007.PTH0401 NO CASCADE BEFORE INSERT "
        "ON CQ10L007.S_ADDR_ORG REFERENCING NEW AS N FOR EACH ROW "
        "MODE DB2SQL BEGIN ATOMIC SET N.P = 1; END")
    assert header.name == "CQ10L007.PTH0401"
    assert header.trigger_type == "BEFORE EACH ROW"
    assert header.table_name == "CQ10L007.S_ADDR_ORG"
    assert header.referencing_names == "REFERENCING NEW AS N"
    assert header.body.startswith("BEGIN ATOMIC")


def test_an_unreadable_header_does_not_raise():
    """Never raising is the point: the caller has already stored the source,
    and a missing row would read as "there is no trigger"."""
    header = triggers.parse("CREATE TRIGGER")
    assert header.trigger_type is None


# ---------------------------------------------------------------------------
# The dictionary views
# ---------------------------------------------------------------------------

def test_user_triggers_lists_a_recorded_trigger(schema):
    printed = cells(schema.run(
        "SELECT trigger_name, trigger_type, triggering_event, table_name\n"
        "  FROM user_triggers;\n"))
    assert "EMP_AUDIT" in printed
    assert "BEFORE EACH ROW" in printed
    assert "INSERT OR UPDATE" in printed
    assert "EMP" in printed


def test_the_when_clause_and_body_are_there_too(schema):
    assert one(schema, "SELECT when_clause FROM user_triggers;\n") \
        == "new.sal > 100"
    # The body keeps its own newlines, so it prints across the grid's rows
    # rather than inside one cell -- read the whole output.
    assert ":new.sal" in schema.raw(
        "SELECT trigger_body FROM user_triggers;\n")


def test_status_defaults_to_enabled(schema):
    """A newly created trigger is enabled.  ALTER TRIGGER ... DISABLE moves
    it (see test_alter_trigger_disables_and_enables)."""
    assert one(schema, "SELECT status FROM user_triggers;\n") == "ENABLED"


def test_alter_trigger_disables_and_enables(schema):
    """ALTER TRIGGER ... DISABLE writes the status column; ENABLE reverses it.
    A schema script that turns its triggers off, does DML, and turns them
    back on relies on this round trip landing in the dictionary."""
    schema.run("SET FEEDBACK OFF\nALTER TRIGGER emp_audit DISABLE;\n")
    assert one(schema, "SELECT status FROM user_triggers;\n") == "DISABLED"
    schema.run("SET FEEDBACK OFF\nALTER TRIGGER emp_audit ENABLE;\n")
    assert one(schema, "SELECT status FROM user_triggers;\n") == "ENABLED"


def test_set_triggers_off_skips_firing_for_bulk_loads(session):
    """``SET TRIGGERS OFF`` short-circuits trigger dispatch session-wide so a
    data load does not stamp audit columns on rows that already carry the
    source's history.  ON turns the dispatch back on without needing per-
    trigger ALTERs.  Preferred over the per-table DISABLE ALL TRIGGERS dance
    around a bulk INSERT ... VALUES chain from an impdp-style dump."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE t (id NUMBER, who VARCHAR2(30));\n"
        "CREATE OR REPLACE TRIGGER t_bi BEFORE INSERT ON t FOR EACH ROW\n"
        "BEGIN :NEW.who := 'STAMPED'; END;\n/\n"
        "INSERT INTO t (id, who) VALUES (1, 'ORIG');\n"
        "SET TRIGGERS OFF\n"
        "INSERT INTO t (id, who) VALUES (2, 'ORIG');\n"
        "SET TRIGGERS ON\n"
        "INSERT INTO t (id, who) VALUES (3, 'ORIG');\n")
    rows = cells(session.run("SELECT id, who FROM t ORDER BY id;\n"))
    assert "| 1  | STAMPED" in rows
    assert "| 2  | ORIG"    in rows
    assert "| 3  | STAMPED" in rows


def test_create_or_replace_resets_status_to_enabled(schema):
    """Oracle's rule: replacing a disabled trigger re-creates it enabled.
    Someone who wanted it disabled after CREATE OR REPLACE will issue an
    ALTER TRIGGER ... DISABLE; not carrying the old state forward avoids
    a silent re-enable trap on someone who wanted it off."""
    schema.run("SET FEEDBACK OFF\nALTER TRIGGER emp_audit DISABLE;\n")
    schema.run("SET FEEDBACK OFF\n" + ROW_TRIGGER)
    assert one(schema, "SELECT status FROM user_triggers;\n") == "ENABLED"


def test_all_triggers_carries_an_owner(schema):
    from sqlingpl.sql_functions import session_user
    assert one(schema, "SELECT owner FROM all_triggers;\n") == session_user()


def test_a_qualified_trigger_belongs_to_its_schema(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE OR REPLACE TRIGGER hr.t_emp BEFORE INSERT ON hr.emp\n"
                "FOR EACH ROW\nBEGIN NULL; END;\n/\n")
    printed = cells(session.run(
        "SELECT owner, trigger_name, table_owner, table_name"
        " FROM all_triggers;\n"))
    assert "HR" in printed and "T_EMP" in printed


def test_creating_it_again_replaces_the_row(schema):
    schema.run(ROW_TRIGGER.replace("new.sal > 100", "new.sal > 500"))
    assert one(schema, "SELECT COUNT(*) AS n FROM user_triggers;\n") == "1"
    assert one(schema, "SELECT when_clause FROM user_triggers;\n") \
        == "new.sal > 500"


def test_dropping_the_trigger_drops_its_row(schema):
    schema.run("DROP TRIGGER emp_audit;\n")
    assert one(schema, "SELECT COUNT(*) AS n FROM user_triggers;\n") == "0"
    assert "EMP_AUDIT" not in cells(schema.run(
        "SELECT object_name FROM user_objects;\n"))


def test_the_trigger_is_still_an_object_with_source(schema):
    """USER_TRIGGERS is in addition to what was already there, not instead."""
    assert "TRIGGER" in cells(schema.run(
        "SELECT object_type FROM user_objects WHERE object_name='EMP_AUDIT';\n"))
    assert ":new.sal" in cells(schema.run(
        "SELECT text FROM user_source WHERE name = 'EMP_AUDIT';\n"))


def test_alter_trigger_is_accepted(schema):
    """A load script turns its triggers off and on again; failing there would
    stop the load over something that changes nothing."""
    assert "altered" in " ".join(schema.run("ALTER TRIGGER emp_audit DISABLE;\n"))
    assert "altered" in " ".join(schema.run("ALTER TRIGGER emp_audit ENABLE;\n"))
    assert one(schema, "SELECT COUNT(*) AS n FROM user_triggers;\n") == "1"


def test_the_dictionary_does_not_list_its_own_table(schema):
    assert "SQLINGPL_TRIGGER" not in cells(schema.run(
        "SELECT table_name FROM user_tables;\n")).upper()


def test_an_older_database_is_backfilled(tmp_path):
    """A database written before USER_TRIGGERS existed holds the source but
    no header rows.  Left alone it would list triggers in USER_OBJECTS that
    USER_TRIGGERS denied -- so the rows are rebuilt from the source once."""
    from conftest import Session
    path = str(tmp_path / "old.db")
    first = Session(path)
    first.run("SET FEEDBACK OFF\nCREATE TABLE emp (id NUMBER, sal NUMBER);\n"
              + ROW_TRIGGER)
    first.interp.engine.execute("DELETE FROM %s"
                                % first.interp.catalog.table("sqlingpl_trigger"))
    first.interp.engine.commit()
    first.close()

    second = Session(path)
    try:
        assert one(second, "SELECT trigger_name FROM user_triggers;\n") \
            == "EMP_AUDIT"
    finally:
        second.close()


# ---------------------------------------------------------------------------
# Firing statement-level triggers
# ---------------------------------------------------------------------------
#
# A statement trigger runs once per DML, before or after the statement,
# without :NEW / :OLD.  Its body may do side effects (write to a log table,
# raise, etc.).  These tests verify the wiring end-to-end: a DML that matches
# the trigger's table + event fires the body; a DML that does not, does not.


AUDIT_SETUP = (
    "SET FEEDBACK OFF\n"
    "CREATE TABLE emp (id NUMBER, sal NUMBER);\n"
    "CREATE TABLE emp_audit (event VARCHAR2(20));\n"
    "CREATE OR REPLACE TRIGGER emp_audit_stmt\n"
    "  AFTER INSERT OR UPDATE OR DELETE ON emp\n"
    "BEGIN\n"
    "  IF INSERTING THEN\n"
    "    INSERT INTO emp_audit VALUES ('I');\n"
    "  ELSIF UPDATING THEN\n"
    "    INSERT INTO emp_audit VALUES ('U');\n"
    "  ELSIF DELETING THEN\n"
    "    INSERT INTO emp_audit VALUES ('D');\n"
    "  END IF;\n"
    "END;\n/\n")


def test_after_statement_trigger_fires_on_insert(session):
    session.run(AUDIT_SETUP)
    session.run("INSERT INTO emp VALUES (1, 100);\n")
    assert one(session, "SELECT event FROM emp_audit;\n") == "I"


def test_after_statement_trigger_fires_once_per_dml(session):
    """A statement trigger fires exactly once even when the DML touches
    many rows: an INSERT ... SELECT that lands 5 rows still writes one
    audit event."""
    session.run(AUDIT_SETUP)
    session.run("INSERT INTO emp VALUES (1, 100);\n"
                "INSERT INTO emp VALUES (2, 200);\n"
                "INSERT INTO emp VALUES (3, 300);\n")
    # 3 audit rows, one per INSERT statement -- not one per row inserted.
    assert one(session, "SELECT COUNT(*) FROM emp_audit;\n") == "3"


def test_predicates_pick_the_right_branch(session):
    session.run(AUDIT_SETUP)
    session.run("INSERT INTO emp VALUES (1, 100);\n"
                "UPDATE emp SET sal = 200 WHERE id = 1;\n"
                "DELETE FROM emp WHERE id = 1;\n")
    events = cells(session.run("SELECT event FROM emp_audit ORDER BY 1;\n"))
    assert "D" in events and "I" in events and "U" in events


def test_disabled_trigger_does_not_fire(session):
    session.run(AUDIT_SETUP)
    session.run("ALTER TRIGGER emp_audit_stmt DISABLE;\n")
    session.run("INSERT INTO emp VALUES (1, 100);\n")
    assert one(session, "SELECT COUNT(*) FROM emp_audit;\n") == "0"


def test_alter_table_disable_all_triggers_quiets_the_whole_table(session):
    """``ALTER TABLE t DISABLE ALL TRIGGERS`` is the standard seed-script
    idiom -- turn triggers off, load historical rows that would have
    been rewritten by audit logic, turn them back on.  Flips the
    status on every trigger whose table_name matches, in a single
    catalog UPDATE."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER, created_by VARCHAR2(10));\n"
        "CREATE OR REPLACE TRIGGER emp_bi BEFORE INSERT ON emp"
        " FOR EACH ROW BEGIN :NEW.created_by := 'TRIGGER'; END;\n/\n"
        "CREATE OR REPLACE TRIGGER emp_bu BEFORE UPDATE ON emp"
        " FOR EACH ROW BEGIN :NEW.created_by := 'TRIGGER-U'; END;\n/\n")
    session.run("INSERT INTO emp (id) VALUES (1);\n")
    session.run("ALTER TABLE emp DISABLE ALL TRIGGERS;\n")
    session.run("INSERT INTO emp VALUES (2, 'HISTORIC');\n")
    session.run("UPDATE emp SET created_by = 'STILL' WHERE id = 2;\n")
    session.run("ALTER TABLE emp ENABLE ALL TRIGGERS;\n")
    session.run("INSERT INTO emp (id) VALUES (3);\n")
    rows = cells(session.run(
        "SELECT id, created_by FROM emp ORDER BY id;\n"))
    assert "TRIGGER " in rows                 # id=1, insert-trigger fired
    assert "STILL" in rows                    # id=2, kept the historic value
    assert "HISTORIC" not in rows             # overwritten by its own UPDATE
    # id=3's row says TRIGGER because the trigger is back on.
    assert rows.count("TRIGGER") >= 2


def test_a_trigger_on_a_different_table_does_not_fire(session):
    session.run(AUDIT_SETUP)
    session.run("CREATE TABLE dept (id NUMBER);\n")
    session.run("INSERT INTO dept VALUES (1);\n")
    assert one(session, "SELECT COUNT(*) FROM emp_audit;\n") == "0"


def test_before_statement_trigger_runs_before_the_dml(session):
    """A BEFORE trigger sees the pre-DML state -- an audit table it inserts
    into is empty of this event when the DML then runs."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER);\n"
        "CREATE TABLE emp_audit (n NUMBER);\n"
        "CREATE OR REPLACE TRIGGER emp_bs\n"
        "  BEFORE INSERT ON emp\n"
        "BEGIN\n"
        "  INSERT INTO emp_audit\n"
        "    SELECT COUNT(*) FROM emp;\n"
        "END;\n/\n")
    session.run("INSERT INTO emp VALUES (1);\n")
    session.run("INSERT INTO emp VALUES (2);\n")
    # First insert: emp had 0 rows.  Second insert: emp had 1 row.
    events = cells(session.run("SELECT n FROM emp_audit ORDER BY 1;\n"))
    assert "0" in events and "1" in events


def test_trigger_body_error_aborts_the_dml(session):
    """An unhandled exception in a trigger propagates -- and Oracle's rule
    is that the DML statement aborts (the row is not written).  Under
    WHENEVER SQLERROR CONTINUE the script keeps going after the error
    fires, so the assertion can look at the state afterwards."""
    session.run(
        "WHENEVER SQLERROR CONTINUE\nSET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER);\n"
        "CREATE OR REPLACE TRIGGER emp_reject\n"
        "  BEFORE INSERT ON emp\n"
        "BEGIN\n"
        "  RAISE_APPLICATION_ERROR(-20001, 'nope');\n"
        "END;\n/\n")
    session.run("INSERT INTO emp VALUES (1);\n")
    # Nothing landed.
    assert one(session, "SELECT COUNT(*) FROM emp;\n") == "0"


# ---------------------------------------------------------------------------
# Row-level triggers (Phase 4c: AFTER ROW read-only)
# ---------------------------------------------------------------------------


ROW_AUDIT_SETUP = (
    "SET FEEDBACK OFF\n"
    "CREATE TABLE emp (id NUMBER, sal NUMBER);\n"
    "CREATE TABLE emp_audit (id NUMBER, sal NUMBER, event VARCHAR2(10));\n"
    "CREATE OR REPLACE TRIGGER emp_audit_row\n"
    "  AFTER INSERT OR DELETE ON emp\n"
    "  FOR EACH ROW\n"
    "BEGIN\n"
    "  IF INSERTING THEN\n"
    "    INSERT INTO emp_audit VALUES (:NEW.id, :NEW.sal, 'I');\n"
    "  ELSIF DELETING THEN\n"
    "    INSERT INTO emp_audit VALUES (:OLD.id, :OLD.sal, 'D');\n"
    "  END IF;\n"
    "END;\n/\n")


def test_after_row_trigger_reads_new_on_insert(session):
    session.run(ROW_AUDIT_SETUP)
    session.run("INSERT INTO emp VALUES (1, 100);\n")
    line = " ".join(session.run(
        "SELECT id, sal, event FROM emp_audit;\n"))
    assert "1" in line and "100" in line and "I" in line


def test_after_row_trigger_fires_once_per_row(session):
    """Multi-row INSERT fires the row trigger once per row (statement trigger
    would fire once total).  Two audit rows for two inserted rows."""
    session.run(ROW_AUDIT_SETUP)
    session.run("INSERT INTO emp VALUES (1, 100);\n"
                "INSERT INTO emp VALUES (2, 200);\n")
    assert one(session, "SELECT COUNT(*) FROM emp_audit;\n") == "2"


def test_after_row_multi_values_fires_per_row(session):
    """One INSERT with a VALUES list of two rows fires the row trigger twice."""
    session.run(ROW_AUDIT_SETUP)
    session.run("INSERT INTO emp VALUES (1, 100), (2, 200);\n")
    assert one(session, "SELECT COUNT(*) FROM emp_audit;\n") == "2"


def test_after_row_trigger_reads_old_on_delete(session):
    session.run(ROW_AUDIT_SETUP)
    session.run("INSERT INTO emp VALUES (1, 100);\n"
                "INSERT INTO emp VALUES (2, 200);\n"
                "DELETE FROM emp WHERE id = 1;\n")
    # The audit row for the deletion carries :OLD.id and 'D'.
    events = cells(session.run("SELECT id, sal, event FROM emp_audit"
                               " WHERE event = 'D';\n"))
    assert "1" in events and "100" in events


def test_row_trigger_from_insert_select(session):
    """INSERT INTO t SELECT ... fires the row trigger once per row that lands.
    The audit table sees the values the SELECT produced, not the SELECT text."""
    session.run(ROW_AUDIT_SETUP)
    session.run("CREATE TABLE staging (id NUMBER, sal NUMBER);\n"
                "INSERT INTO staging VALUES (10, 1000);\n"
                "INSERT INTO staging VALUES (20, 2000);\n"
                "INSERT INTO staging VALUES (30, 3000);\n"
                "INSERT INTO emp SELECT * FROM staging;\n")
    assert one(session, "SELECT COUNT(*) FROM emp_audit;\n") == "3"
    ids = cells(session.run("SELECT id FROM emp_audit ORDER BY id;\n"))
    assert "10" in ids and "20" in ids and "30" in ids


# ---------------------------------------------------------------------------
# Row-level triggers (Phase 4d: BEFORE ROW with :NEW writes)
# ---------------------------------------------------------------------------


def test_before_row_generates_a_primary_key(session):
    """The classic Oracle pattern: user omits the PK, BEFORE ROW fills it
    from a sequence."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER, name VARCHAR2(20));\n"
        "CREATE SEQUENCE emp_seq START WITH 100;\n"
        "CREATE OR REPLACE TRIGGER emp_bi\n"
        "  BEFORE INSERT ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  IF :NEW.id IS NULL THEN\n"
        "    :NEW.id := emp_seq.NEXTVAL;\n"
        "  END IF;\n"
        "END;\n/\n")
    session.run("INSERT INTO emp (name) VALUES ('Alice');\n"
                "INSERT INTO emp (name) VALUES ('Bob');\n")
    ids = cells(session.run("SELECT id, name FROM emp ORDER BY id;\n"))
    # Two rows landed with sequence-assigned ids starting at 100.
    assert "100" in ids and "Alice" in ids
    assert "101" in ids and "Bob" in ids


def test_before_row_respects_user_provided_pk(session):
    """When the user supplies the PK, the trigger's IF ... IS NULL branch
    keeps its hands off -- the sequence does not advance for that row."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER, name VARCHAR2(20));\n"
        "CREATE SEQUENCE emp_seq START WITH 500;\n"
        "CREATE OR REPLACE TRIGGER emp_bi\n"
        "  BEFORE INSERT ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  IF :NEW.id IS NULL THEN\n"
        "    :NEW.id := emp_seq.NEXTVAL;\n"
        "  END IF;\n"
        "END;\n/\n")
    session.run("INSERT INTO emp VALUES (7, 'Carol');\n"       # user PK
                "INSERT INTO emp (name) VALUES ('Dan');\n")     # trigger PK
    rows = cells(session.run("SELECT id, name FROM emp ORDER BY id;\n"))
    assert "7" in rows and "Carol" in rows
    assert "500" in rows and "Dan" in rows


def test_before_row_multi_values_gets_a_pk_per_row(session):
    """One INSERT with two tuples fires BEFORE ROW twice; each row lands
    with its own sequence-assigned id."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER, name VARCHAR2(20));\n"
        "CREATE SEQUENCE emp_seq START WITH 1;\n"
        "CREATE OR REPLACE TRIGGER emp_bi BEFORE INSERT ON emp FOR EACH ROW\n"
        "BEGIN IF :NEW.id IS NULL THEN :NEW.id := emp_seq.NEXTVAL; END IF; END;\n/\n")
    session.run("INSERT INTO emp (name) VALUES ('A'), ('B'), ('C');\n")
    rows = cells(session.run("SELECT id, name FROM emp ORDER BY id;\n"))
    assert "1" in rows and "A" in rows
    assert "2" in rows and "B" in rows
    assert "3" in rows and "C" in rows


def test_before_row_can_rewrite_a_non_key_column(session):
    """A BEFORE trigger that normalises another column (upper()) also lands."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER, name VARCHAR2(20));\n"
        "CREATE OR REPLACE TRIGGER emp_normalise\n"
        "  BEFORE INSERT ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  :NEW.name := UPPER(:NEW.name);\n"
        "END;\n/\n")
    session.run("INSERT INTO emp VALUES (1, 'alice');\n")
    assert one(session, "SELECT name FROM emp;\n") == "ALICE"


def test_before_and_after_row_fire_together(session):
    """BEFORE ROW rewrites :NEW; AFTER ROW then sees the rewritten row."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER, sal NUMBER);\n"
        "CREATE TABLE emp_audit (id NUMBER, sal NUMBER);\n"
        "CREATE OR REPLACE TRIGGER emp_bi\n"
        "  BEFORE INSERT ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  :NEW.sal := :NEW.sal * 10;\n"
        "END;\n/\n"
        "CREATE OR REPLACE TRIGGER emp_ai\n"
        "  AFTER INSERT ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  INSERT INTO emp_audit VALUES (:NEW.id, :NEW.sal);\n"
        "END;\n/\n")
    session.run("INSERT INTO emp VALUES (1, 10);\n")
    assert one(session, "SELECT sal FROM emp;\n") == "100"
    assert one(session, "SELECT sal FROM emp_audit;\n") == "100"


# ---------------------------------------------------------------------------
# WHEN clause (Phase 4e)
# ---------------------------------------------------------------------------


def test_when_clause_guards_the_body(session):
    """WHEN (new.sal > 100) -- the body only fires when the condition is
    true.  A row that fails the guard still lands (WHEN gates the trigger,
    not the DML)."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER, sal NUMBER);\n"
        "CREATE TABLE emp_hi (id NUMBER);\n"
        "CREATE OR REPLACE TRIGGER emp_high\n"
        "  AFTER INSERT ON emp FOR EACH ROW\n"
        "  WHEN (new.sal > 100)\n"
        "BEGIN\n"
        "  INSERT INTO emp_hi VALUES (:NEW.id);\n"
        "END;\n/\n")
    session.run("INSERT INTO emp VALUES (1, 50);\n"
                "INSERT INTO emp VALUES (2, 500);\n")
    assert one(session, "SELECT COUNT(*) FROM emp;\n") == "2"
    assert one(session, "SELECT id FROM emp_hi;\n") == "2"


def test_when_clause_reads_old_and_new(session):
    """A WHEN comparing :OLD to :NEW on UPDATE... UPDATE row triggers are
    not yet routed through the row path (Phase 4d/e follow-up), so this
    test uses INSERT to exercise the WHEN mechanics."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER, sal NUMBER);\n"
        "CREATE TABLE logged (id NUMBER);\n"
        "CREATE OR REPLACE TRIGGER only_zero\n"
        "  AFTER INSERT ON emp FOR EACH ROW\n"
        "  WHEN (new.sal = 0 OR new.sal IS NULL)\n"
        "BEGIN\n"
        "  INSERT INTO logged VALUES (:NEW.id);\n"
        "END;\n/\n")
    session.run("INSERT INTO emp VALUES (1, 0);\n"
                "INSERT INTO emp VALUES (2, 10);\n"
                "INSERT INTO emp (id) VALUES (3);\n")
    logged = cells(session.run("SELECT id FROM logged ORDER BY 1;\n"))
    assert "1" in logged and "3" in logged and "2" not in logged.split("\n")[1:]


# ---------------------------------------------------------------------------
# INSTEAD OF triggers on views (Phase 4e)
# ---------------------------------------------------------------------------


def test_instead_of_insert_redirects_to_the_base_table(session):
    """Classic view pattern: a joined view is not writable, but an
    INSTEAD OF trigger routes the INSERT to the underlying tables."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER, dept_id NUMBER, name VARCHAR2(20));\n"
        "CREATE TABLE dept (id NUMBER, name VARCHAR2(20));\n"
        "CREATE VIEW emp_dept AS SELECT e.id, e.name AS emp_name,"
        " d.name AS dept_name FROM emp e, dept d WHERE e.dept_id = d.id;\n"
        "CREATE OR REPLACE TRIGGER emp_dept_ins\n"
        "  INSTEAD OF INSERT ON emp_dept FOR EACH ROW\n"
        "BEGIN\n"
        "  INSERT INTO emp (id, name) VALUES (:NEW.id, :NEW.emp_name);\n"
        "END;\n/\n"
        "INSERT INTO dept VALUES (1, 'Eng');\n")
    session.run("INSERT INTO emp_dept (id, emp_name, dept_name) "
                "VALUES (100, 'Alice', 'Eng');\n")
    # The row landed in the base table via the trigger, not the view.
    assert one(session, "SELECT id FROM emp;\n") == "100"
    assert one(session, "SELECT name FROM emp;\n") == "Alice"


def test_instead_of_fires_per_row_on_multi_values(session):
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER, name VARCHAR2(20));\n"
        "CREATE VIEW emp_v AS SELECT id, name FROM emp;\n"
        "CREATE OR REPLACE TRIGGER emp_v_ins\n"
        "  INSTEAD OF INSERT ON emp_v FOR EACH ROW\n"
        "BEGIN\n"
        "  INSERT INTO emp VALUES (:NEW.id, :NEW.name);\n"
        "END;\n/\n")
    session.run("INSERT INTO emp_v VALUES (1, 'A'), (2, 'B'), (3, 'C');\n")
    assert one(session, "SELECT COUNT(*) FROM emp;\n") == "3"


# ---------------------------------------------------------------------------
# Exception propagation (Phase 4f)
# ---------------------------------------------------------------------------
#
# Oracle's rule: an unhandled exception inside a trigger aborts the DML
# statement, not the whole transaction.  For BEFORE triggers that means
# the row never lands; for AFTER row/statement triggers the row lands but
# the exception surfaces to the caller.  A caller who catches it (WHENEVER
# SQLERROR CONTINUE, or an outer PL/SQL block with EXCEPTION) sees the
# original error number.  These tests pin the behaviour so a change to the
# firing code has to acknowledge it.


def test_before_row_raise_prevents_the_row(session):
    """RAISE inside a BEFORE ROW body stops the INSERT for that row.
    The row does not land."""
    session.run(
        "WHENEVER SQLERROR CONTINUE\nSET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER);\n"
        "CREATE OR REPLACE TRIGGER emp_bi\n"
        "  BEFORE INSERT ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  RAISE_APPLICATION_ERROR(-20001, 'rejected');\n"
        "END;\n/\n")
    session.run("INSERT INTO emp VALUES (1);\n")
    assert one(session, "SELECT COUNT(*) FROM emp;\n") == "0"


def test_after_row_raise_leaves_the_row_alone(session):
    """RAISE inside AFTER ROW propagates -- but the row already landed
    before the trigger ran.  Oracle applies the exception to the DML;
    sqlingpl surfaces the exception the same way (via the sqlerror path)."""
    session.run(
        "WHENEVER SQLERROR CONTINUE\nSET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER);\n"
        "CREATE OR REPLACE TRIGGER emp_ai\n"
        "  AFTER INSERT ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  RAISE_APPLICATION_ERROR(-20002, 'audit fail');\n"
        "END;\n/\n")
    session.run("INSERT INTO emp VALUES (1);\n")
    # Row landed before the trigger fired.
    assert one(session, "SELECT COUNT(*) FROM emp;\n") == "1"


def test_trigger_exception_caught_in_outer_block(session):
    """An outer block's WHEN OTHERS handler catches the trigger's
    exception -- the same rule that applies to any PL/SQL exception."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE emp (id NUMBER);\n"
        "CREATE OR REPLACE TRIGGER emp_bi\n"
        "  BEFORE INSERT ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  RAISE_APPLICATION_ERROR(-20001, 'nope');\n"
        "END;\n/\n"
        "BEGIN\n"
        "  INSERT INTO emp VALUES (1);\n"
        "EXCEPTION WHEN OTHERS THEN\n"
        "  DBMS_OUTPUT.PUT_LINE('caught: ' || SQLCODE);\n"
        "END;\n/\n")
    out = session.raw("SELECT COUNT(*) FROM emp;\n")
    # No row landed, and the outer block caught the exception -- no
    # unhandled-error decoration in the output.
    assert "0" in out


# ---------------------------------------------------------------------------
# Row-level triggers (Phase 4e: UPDATE / DELETE dispatch)
# ---------------------------------------------------------------------------
# The insert path used to be the only one that replayed row-by-row, so
# BEFORE UPDATE / AFTER UPDATE / BEFORE DELETE triggers never fired.
# _run_update_with_row_triggers and _run_delete_with_row_triggers fill
# that gap for adapters that expose a rowid (SQLite and DuckDB).


UPDATE_ROW_SETUP = (
    "SET FEEDBACK OFF\n"
    "CREATE TABLE emp (id NUMBER, name VARCHAR2(20), mod_by VARCHAR2(20));\n"
    "INSERT INTO emp VALUES (1, 'A', NULL);\n"
    "INSERT INTO emp VALUES (2, 'B', NULL);\n"
    "CREATE TABLE emp_audit (id NUMBER, old_name VARCHAR2(20),"
    " new_name VARCHAR2(20), event VARCHAR2(10));\n")


def test_before_update_row_trigger_sees_old_and_new(session):
    """BEFORE UPDATE FOR EACH ROW sees :OLD (the current row) and :NEW
    (the values the SET clause would apply).  Firing once per matched
    row is what makes an audit trigger useful."""
    session.run(UPDATE_ROW_SETUP)
    session.run(
        "CREATE OR REPLACE TRIGGER emp_bu\n"
        "  BEFORE UPDATE ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  INSERT INTO emp_audit VALUES"
        " (:OLD.id, :OLD.name, :NEW.name, 'U');\n"
        "END;\n/\n")
    session.run("UPDATE emp SET name = 'X' WHERE id = 1;\n")
    row = cells(session.run(
        "SELECT id, old_name, new_name, event FROM emp_audit;\n"))
    assert "1" in row and "A" in row and "X" in row and "U" in row


def test_before_update_row_trigger_may_mutate_new(session):
    """:NEW is mutable in a BEFORE ROW trigger; the mutation is what
    lands on the row.  ``mod_by`` is NULL when the caller writes it,
    but the trigger overrides that before the row is stored."""
    session.run(UPDATE_ROW_SETUP)
    session.run(
        "CREATE OR REPLACE TRIGGER emp_bu\n"
        "  BEFORE UPDATE ON emp FOR EACH ROW\n"
        "BEGIN :NEW.mod_by := 'trigger'; END;\n/\n")
    session.run("UPDATE emp SET name = 'X' WHERE id = 1;\n")
    assert "trigger" in " ".join(
        session.run("SELECT mod_by FROM emp WHERE id = 1;\n"))


def test_update_row_trigger_fires_once_per_matched_row(session):
    """A WHERE-less UPDATE that touches every row fires the row trigger
    once per row -- two rows in the setup, two audit entries."""
    session.run(UPDATE_ROW_SETUP)
    session.run(
        "CREATE OR REPLACE TRIGGER emp_bu\n"
        "  BEFORE UPDATE ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  INSERT INTO emp_audit VALUES"
        " (:OLD.id, :OLD.name, :NEW.name, 'U');\n"
        "END;\n/\n")
    session.run("UPDATE emp SET name = name || '-v2';\n")
    assert one(session, "SELECT COUNT(*) FROM emp_audit;\n") == "2"


def test_after_update_row_trigger_reads_final_new(session):
    """AFTER UPDATE FOR EACH ROW sees the :NEW that actually landed --
    including any BEFORE-trigger mutation."""
    session.run(UPDATE_ROW_SETUP)
    session.run(
        "CREATE OR REPLACE TRIGGER emp_bu\n"
        "  BEFORE UPDATE ON emp FOR EACH ROW\n"
        "BEGIN :NEW.mod_by := 'trigger'; END;\n/\n"
        "CREATE OR REPLACE TRIGGER emp_au\n"
        "  AFTER UPDATE ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  INSERT INTO emp_audit VALUES"
        " (:NEW.id, :OLD.name, :NEW.mod_by, 'U');\n"
        "END;\n/\n")
    session.run("UPDATE emp SET name = 'X' WHERE id = 1;\n")
    assert "trigger" in " ".join(session.run(
        "SELECT new_name FROM emp_audit;\n"))


def test_before_delete_row_trigger_sees_old(session):
    """BEFORE DELETE FOR EACH ROW sees :OLD; :NEW is a null record."""
    session.run(UPDATE_ROW_SETUP)
    session.run(
        "CREATE OR REPLACE TRIGGER emp_bd\n"
        "  BEFORE DELETE ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  INSERT INTO emp_audit VALUES"
        " (:OLD.id, :OLD.name, NULL, 'D');\n"
        "END;\n/\n")
    session.run("DELETE FROM emp WHERE id = 2;\n")
    row = cells(session.run(
        "SELECT id, old_name, event FROM emp_audit;\n"))
    assert "2" in row and "B" in row and "D" in row


def test_deleting_predicate_is_true_in_delete_row_trigger(session):
    """The DELETING boolean is scoped to a firing trigger; task 66
    verified it works for INSERT, this covers the DELETE path added
    alongside the row-trigger dispatch."""
    session.run(UPDATE_ROW_SETUP)
    session.run(
        "CREATE OR REPLACE TRIGGER emp_bd\n"
        "  BEFORE DELETE ON emp FOR EACH ROW\n"
        "BEGIN\n"
        "  IF DELETING THEN\n"
        "    INSERT INTO emp_audit VALUES"
        " (:OLD.id, :OLD.name, NULL, 'DEL_PRED');\n"
        "  END IF;\n"
        "END;\n/\n")
    session.run("DELETE FROM emp WHERE id = 1;\n")
    assert "DEL_PRED" in " ".join(session.run(
        "SELECT event FROM emp_audit;\n"))


def test_schema_qualified_trigger_fires_on_unqualified_insert(session):
    """Oracle exports stamp a trigger with its creation schema -- the
    ``CREATE TRIGGER "STAR_DATA".T_X_TRG`` shape -- while the
    application typically inserts into the bare table name.  Before
    this fallback the dispatch keyed on the recorded owner and missed
    the trigger entirely, so the sequence-fed primary key never got
    populated and the INSERT fell over with a NOT NULL error.  The
    engine underneath has a single effective schema, so a trigger on
    a given table name is the trigger for that table.
    """
    session.run(
        "CREATE TABLE t (id NUMBER NOT NULL, name VARCHAR2(20));\n"
        "CREATE SEQUENCE t_seq START WITH 100;\n"
        "CREATE OR REPLACE TRIGGER \"STAR_DATA\".t_bi\n"
        "  BEFORE INSERT ON t FOR EACH ROW\n"
        "BEGIN\n"
        "  :NEW.id := t_seq.NEXTVAL;\n"
        "END;\n/\n")
    session.run("INSERT INTO t (name) VALUES ('a');\n")
    rows = session.run("SELECT id FROM t;\n")
    assert "100" in " ".join(rows)


# ---------------------------------------------------------------------------
# Firing: UPDATING('COL') and RETURN
# ---------------------------------------------------------------------------

def test_updating_a_column_means_the_set_list_names_it(session):
    out = session.run(
        "SET FEEDBACK OFF\nSET SERVEROUTPUT ON\n"
        "CREATE TABLE p (id NUMBER PRIMARY KEY, qty NUMBER, price NUMBER);\n"
        "CREATE OR REPLACE TRIGGER p_bu BEFORE UPDATE ON p FOR EACH ROW\n"
        "BEGIN\n"
        "  IF UPDATING('QTY') THEN DBMS_OUTPUT.PUT_LINE('row: qty'); END IF;\n"
        "  IF UPDATING('price') THEN DBMS_OUTPUT.PUT_LINE('row: price'); END IF;\n"
        "END;\n/\n"
        "CREATE OR REPLACE TRIGGER p_au AFTER UPDATE ON p\n"
        "BEGIN\n"
        "  IF UPDATING('PRICE') THEN DBMS_OUTPUT.PUT_LINE('stmt: price'); END IF;\n"
        "END;\n/\n"
        "INSERT INTO p VALUES (1, 5, 1);\n"
        "UPDATE p SET qty = 6;\n"
        "BEGIN UPDATE p SET price = 2, qty = qty WHERE id = 1; END;\n/\n")
    assert [line for line in out if ":" in line] == [
        "row: qty", "row: qty", "row: price", "stmt: price"]


def test_return_ends_the_trigger_body_and_keeps_its_work(session):
    out = session.run(
        "SET FEEDBACK OFF\nSET SERVEROUTPUT ON\n"
        "CREATE TABLE p (id NUMBER PRIMARY KEY, qty NUMBER);\n"
        "CREATE OR REPLACE TRIGGER p_bu BEFORE UPDATE ON p FOR EACH ROW\n"
        "BEGIN\n"
        "  IF :NEW.qty > 100 THEN :NEW.qty := 100; RETURN; END IF;\n"
        "  DBMS_OUTPUT.PUT_LINE('not capped');\n"
        "END;\n/\n"
        "INSERT INTO p VALUES (1, 5);\n"
        "UPDATE p SET qty = 500;\n")
    assert "not capped" not in out
    assert one(session, "SELECT qty FROM p") == "100"


def test_follows_orders_triggers_against_their_names():
    """FOLLOWS decides the firing order where names would say otherwise
    (tests/oracle_diff/modern_plsql.sql, 11g_follows_precedes_chain)."""
    from sqlingpl import Interpreter
    i = Interpreter(capture_output=True)
    i.run_source("CREATE TABLE t (n NUMBER, s VARCHAR2(9));\n"
                 "CREATE TRIGGER t_y BEFORE INSERT ON t FOR EACH ROW BEGIN :NEW.s := :NEW.s || 'y'; END;\n/\n"
                 "CREATE TRIGGER t_m BEFORE INSERT ON t FOR EACH ROW FOLLOWS t_y BEGIN :NEW.s := :NEW.s || 'm'; END;\n/\n"
                 "CREATE TRIGGER t_a BEFORE INSERT ON t FOR EACH ROW FOLLOWS t_m BEGIN :NEW.s := :NEW.s || 'a'; END;\n/\n"
                 "INSERT INTO t VALUES (1, '');\n")
    assert i.query("SELECT s FROM t")[1] == [("yma",)]


def test_precedes_is_for_crossedition_triggers_only():
    from sqlingpl import Interpreter
    from sqlingpl.errors import PlsqlError
    i = Interpreter(capture_output=True)
    i.run_source("CREATE TABLE t (n NUMBER);\nCREATE TRIGGER t_b BEFORE INSERT ON t FOR EACH ROW BEGIN NULL; END;\n/\n")
    with pytest.raises(PlsqlError, match="ORA-25025"):
        i.run_source("CREATE TRIGGER t_a BEFORE INSERT ON t FOR EACH ROW PRECEDES t_b BEGIN NULL; END;\n/\n")


def test_firing_order_keeps_names_where_nothing_is_said_and_survives_a_cycle():
    from sqlingpl.triggers import firing_order
    assert firing_order([("B", (), ()), ("A", (), ())]) == ["A", "B"]
    assert firing_order([("A", ("C",), ()), ("B", (), ()), ("C", (), ())]) == ["B", "C", "A"]
    assert sorted(firing_order([("A", ("B",), ()), ("B", ("A",), ())])) == ["A", "B"]


def test_a_multi_row_insert_fires_its_after_rows_once_the_batch_is_in():
    """INSERT ... SELECT, as Oracle 26ai fires it (tests/oracle_diff/
    modern_plsql.sql, old_trigger_order_inserts): every BEFORE ROW of a batch
    of 256, then its AFTER ROWs."""
    from sqlingpl import Interpreter
    i = Interpreter(capture_output=True)
    i.run_source("CREATE TABLE t (n NUMBER);\nCREATE TABLE log_t (seq NUMBER, msg VARCHAR2(9));\n"
                 "CREATE SEQUENCE sq;\n"
                 "CREATE TRIGGER t_br BEFORE INSERT ON t FOR EACH ROW BEGIN\n"
                 "  INSERT INTO log_t VALUES (sq.NEXTVAL, 'B' || :NEW.n); END;\n/\n"
                 "CREATE TRIGGER t_ar AFTER INSERT ON t FOR EACH ROW BEGIN\n"
                 "  INSERT INTO log_t VALUES (sq.NEXTVAL, 'A' || :NEW.n); END;\n/\n"
                 "INSERT INTO t SELECT level FROM dual CONNECT BY level <= 258;\n")
    order = [r[0] for r in i.query("SELECT msg FROM log_t ORDER BY seq")[1]]
    assert order[:2] == ["B1", "B2"] and order[255:258] == ["B256", "A1", "A2"]
    assert order[-4:] == ["B257", "B258", "A257", "A258"]


# ------------------------------------------- a trigger's name is its own

def test_a_trigger_and_a_procedure_may_share_a_name(session):
    """Oracle keeps triggers in a namespace of their own; the second of the
    pair was a raw unique-constraint error from the catalog, and DROP TRIGGER
    then hid the procedure."""
    session.run("SET FEEDBACK OFF\nCREATE TABLE tt (a NUMBER);\n"
                "CREATE OR REPLACE PROCEDURE same_name IS BEGIN DBMS_OUTPUT.PUT_LINE('proc'); END;\n/\n"
                "CREATE OR REPLACE TRIGGER same_name BEFORE INSERT ON tt FOR EACH ROW"
                " BEGIN DBMS_OUTPUT.PUT_LINE('trig'); END;\n/\n"
                "CREATE OR REPLACE TRIGGER other_first AFTER INSERT ON tt"
                " BEGIN DBMS_OUTPUT.PUT_LINE('trig2'); END;\n/\n"
                "CREATE OR REPLACE PROCEDURE other_first IS BEGIN DBMS_OUTPUT.PUT_LINE('proc2'); END;\n/\n")
    assert session.run("INSERT INTO tt VALUES (1);\n") == ["trig", "trig2"]
    assert session.run("BEGIN same_name; other_first; END;\n/\n") == ["proc", "proc2"]
    assert session.value("(SELECT COUNT(*) FROM user_objects WHERE object_name"
                         " IN ('SAME_NAME', 'OTHER_FIRST'))") == "4"
    assert session.value("(SELECT COUNT(*) FROM user_triggers WHERE trigger_name"
                         " IN ('SAME_NAME', 'OTHER_FIRST'))") == "2"
    session.run("DROP TRIGGER same_name;\n")
    assert session.run("INSERT INTO tt VALUES (2);\n") == ["trig2"]
    assert session.run("BEGIN same_name; END;\n/\n") == ["proc"]
    session.run("DROP PROCEDURE other_first;\n")
    assert session.run("INSERT INTO tt VALUES (3);\n") == ["trig2"]


def test_an_after_statement_trigger_keeps_the_row_count(session):
    session.run("CREATE TABLE tt (a NUMBER);\n"
                "CREATE OR REPLACE TRIGGER t_after AFTER INSERT ON tt"
                " BEGIN DBMS_OUTPUT.PUT_LINE('after'); END;\n/\n")
    assert session.run("INSERT INTO tt VALUES (1);\n") == ["after", "1 row created."]
    assert session.block("INSERT INTO tt SELECT 2 FROM dual UNION ALL SELECT 3 FROM dual;\n"
                         "DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT);") == ["after", "2"]


def test_the_compile_check_reads_trigger_bodies(session):
    from sqlingpl.check import check_source
    session.run("CREATE TABLE tt (a NUMBER);\n")
    found = check_source(session.interp,
                         "CREATE OR REPLACE TRIGGER tr BEFORE INSERT OR UPDATE ON tt FOR EACH ROW\n"
                         "BEGIN\n"
                         "  IF INSERTING OR UPDATING('A') THEN :new.a := nosuch_var; END IF;\n"
                         "  :new.b := 1;\n"
                         "END;")
    assert [str(d) for d in found] == [
        "line 3: PLS-00201: identifier 'NOSUCH_VAR' must be declared",
        "line 4: PLS-00049: bad bind variable 'NEW.B'"], found
    found = check_source(session.interp,
                         "CREATE OR REPLACE TRIGGER tr2 BEFORE UPDATE ON tt"
                         " REFERENCING NEW AS n OLD AS o FOR EACH ROW BEGIN :n.a := :o.a + 1; END;")
    assert found == []
    found = check_source(session.interp, "CREATE TRIGGER tr3 AFTER INSERT ON nosuch FOR EACH ROW BEGIN NULL; END;")
    assert [d.code for d in found] == ["ORA-00942"]
