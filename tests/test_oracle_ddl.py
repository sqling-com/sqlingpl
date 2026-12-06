"""Oracle DDL with no counterpart in SQLite or DuckDB.

Three kinds, and the difference between them matters more than the list:

* statements that cannot change what a later one means -- privileges,
  tablespaces, optimiser statistics -- are accepted and reported as skipped,
  so a migration script runs instead of stopping on line 1;
* statements that *do* change what later statements mean -- a synonym, a user
  -- are implemented, because ignoring one breaks the statements that follow;
* statements that would silently lose something are still refused.
"""

import pytest

from sqlingpl.errors import PlsqlError

SCHEMA = ("SET FEEDBACK OFF\n"
          "CREATE TABLE hr.employees (id INTEGER, name VARCHAR2(20));\n"
          "INSERT INTO hr.employees VALUES (1,'Ada');\n"
          "CREATE TABLE local_t (id INTEGER, name VARCHAR2(20));\n"
          "INSERT INTO local_t VALUES (2,'Bob');\nCOMMIT;\n")


@pytest.fixture
def schema(session):
    session.run(SCHEMA)
    return session


def cells(rows):
    return "\n".join(line for line in rows if line.startswith("|"))


# ---------------------------------------------------------------------------
# Accepted, and said so
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("statement,kind", [
    ("CREATE TABLESPACE users DATAFILE 'x.dbf';", "CREATE TABLESPACE"),
    ("ANALYZE TABLE hr.employees COMPUTE STATISTICS;", "ANALYZE"),
    ("AUDIT SELECT ON hr.employees;", "AUDIT"),
])
def test_statements_with_nothing_to_do_are_accepted(schema, statement, kind):
    schema.run("SET FEEDBACK ON\n")
    assert any(kind + " ignored." in line for line in schema.run(statement))


def test_grant_and_role_statements_are_recorded_not_ignored(schema):
    """CREATE ROLE / GRANT used to be in the ignore bucket. They now parse
    into real nodes and populate DBA_ROLES / DBA_ROLE_PRIVS so a script
    that gates a block on a role sees the answer it declared."""
    schema.run("SET FEEDBACK ON\n")
    out = schema.run(
        "CREATE ROLE clerk;\n"
        "GRANT clerk TO scott;\n")
    assert any("Role CLERK created." in line for line in out)
    assert any("Grant succeeded" in line for line in out)


def test_alter_session_applies_nls_date_format_and_names_what_it_does_not(schema):
    """NLS_DATE_FORMAT is the session's default date display (see
    test_nls_date_format); the other NLS settings are not applied, and saying
    so beats dropping them silently."""
    schema.run("SET FEEDBACK ON\n")
    out = "\n".join(schema.run(
        "ALTER SESSION SET NLS_DATE_FORMAT = 'DD-MON-RR';\n"))
    assert "Session altered." in out
    out = "\n".join(schema.run(
        "ALTER SESSION SET NLS_LANGUAGE = 'FRENCH';\n"))
    assert "ALTER SESSION ignored." in out
    assert "NLS" in out


def test_set_role_is_accepted(schema):
    schema.run("SET ROLE ALL\n")


# ---------------------------------------------------------------------------
# Implemented, because later statements depend on them
# ---------------------------------------------------------------------------

def test_a_synonym_is_a_second_name_for_a_table(schema):
    """Ignoring this would break every later reference to EMP."""
    schema.run("CREATE SYNONYM emp FOR hr.employees;\n")
    assert "Ada" in cells(schema.run("SELECT name FROM emp;\n"))


def test_a_synonym_for_a_table_in_the_default_schema(schema):
    schema.run("CREATE SYNONYM lt FOR local_t;\n")
    assert "Bob" in cells(schema.run("SELECT name FROM lt;\n"))


def test_a_synonym_for_a_table_not_there_yet_waits_for_it(schema):
    """Oracle makes a synonym whatever it names; here it waits for the script
    to create the table, and is said to be still waiting if it never does."""
    out = schema.run("CREATE SYNONYM later_t FOR later_target;\n"
                     "CREATE TABLE later_target (n NUMBER);\nINSERT INTO later_target VALUES (7);\n")
    assert any("LATER_T waits" in line for line in out)
    assert "7" in cells(schema.run("SELECT n FROM later_t;\n"))
    out = schema.run("CREATE SYNONYM bad FOR nosuch;\n")
    assert any("still waiting" in line for line in out)


def test_or_replace_synonym(schema):
    schema.run("CREATE SYNONYM emp FOR hr.employees;\n"
               "CREATE OR REPLACE SYNONYM emp FOR local_t;\n")
    assert "Bob" in cells(schema.run("SELECT name FROM emp;\n"))


def test_public_synonym_is_accepted(schema):
    schema.run("CREATE PUBLIC SYNONYM emp FOR hr.employees;\n")
    assert "Ada" in cells(schema.run("SELECT name FROM emp;\n"))


def test_create_user_makes_a_schema(session):
    """In Oracle a user is a schema, so the schema has to appear."""
    session.run("SET FEEDBACK OFF\nCREATE USER scott IDENTIFIED BY tiger;\n"
                "CREATE TABLE scott.t (x INTEGER);\n"
                "INSERT INTO scott.t VALUES (1);\n")
    assert "SCOTT" in cells(session.run(
        "SELECT owner, table_name FROM all_tables WHERE owner = 'SCOTT';\n"))


def test_create_user_reports_once(session):
    out = session.run("CREATE USER scott IDENTIFIED BY tiger;\n")
    assert out == ["User SCOTT created."]


def test_alter_user_is_ignored_and_drop_user_is_honoured(session):
    """ALTER USER is a security statement -- quotas, tablespace defaults,
    passwords -- none of which sqlingpl can act on, so it stays as accept-
    and-flag. DROP USER used to sit in the same bucket, and does not any
    more: users are now recorded in the catalog, so DROP has to actually
    remove them or ALL_USERS goes out of step with the running state. Left
    together because both were once ignored and only one still is."""
    session.run("SET FEEDBACK ON\n")
    session.run("CREATE USER scott IDENTIFIED BY tiger;\n")
    assert any("ALTER USER ignored." in line
               for line in session.run("ALTER USER scott QUOTA 0 ON users;\n"))
    assert any("User SCOTT dropped." in line
               for line in session.run("DROP USER scott;\n"))


# ---------------------------------------------------------------------------
# Still refused
# ---------------------------------------------------------------------------

def test_a_database_link_is_recorded_rather_than_refused(schema):
    """This used to be refused, on the grounds that later code says
    ``emp@remote`` and pretending would fail confusingly there. It no longer
    does: a reference through a link is read as the local table, so the link
    can be taken -- and is kept, where USER_DB_LINKS reports it. The detail is
    in test_db_links.py; this is the statement no longer stopping a script.
    """
    schema.run("CREATE DATABASE LINK remote CONNECT TO a"
               " IDENTIFIED BY b USING 'x';\n")
    assert [row[0] for row in schema.interp.catalog.links()] == ["REMOTE"]


def test_a_constraint_that_cannot_be_added_is_recorded(schema):
    """Neither engine can add a constraint to a table that already exists.

    Refusing would stop an Oracle export, which declares every key that way;
    ignoring would leave a schema that looks as though it has none.  So it is
    kept where the dictionary can still report it, marked DISABLED -- Oracle's
    own word for a constraint that is declared but not enforced.
    """
    schema.run("CREATE TABLE dept (id NUMBER PRIMARY KEY);\n"
               "ALTER TABLE local_t ADD CONSTRAINT fk_local"
               " FOREIGN KEY (id) REFERENCES dept (id);\n")
    out = cells(schema.run("SELECT constraint_name, status, references_what"
                           " FROM user_constraints"
                           " WHERE constraint_name = 'FK_LOCAL';\n"))
    assert "FK_LOCAL" in out and "DISABLED" in out
    assert "DEPT" in out


def test_fk_add_on_sqlite_never_hits_the_driver(schema):
    """SQLite can't add a FOREIGN KEY to an existing table at all, so the
    ``ALTER TABLE ... ADD CONSTRAINT ... FOREIGN KEY`` form is reserved
    for CREATE TABLE only.  Attempting the ALTER anyway writes a
    (noisy) failed row to the SQL log; Oracle exports produce one of
    those per FK in the dump, which was clogging Dan's SQL-what-the-
    form-sent panel.  Skip the driver round-trip entirely for the FK
    case; the catalog still records the constraint."""
    sent = []
    original = schema.interp.engine.trace_hook
    def spy(sql, params, rows, error):
        sent.append((sql, error))
        if original: original(sql, params, rows, error)
    schema.interp.engine.trace_hook = spy
    try:
        schema.run("CREATE TABLE dept (id NUMBER PRIMARY KEY);\n"
                   "ALTER TABLE local_t ADD CONSTRAINT fk_local"
                   " FOREIGN KEY (id) REFERENCES dept (id);\n")
    finally:
        schema.interp.engine.trace_hook = original
    # No ``ALTER TABLE ... FOREIGN KEY`` ever reached the driver.
    assert not any("FOREIGN KEY" in sql.upper() for sql, _ in sent), \
        "FK ALTER was sent to the driver; it should have been skipped on SQLite"
    # But the catalog still names it, so USER_CONSTRAINTS reports FK_LOCAL.
    out = cells(schema.run("SELECT constraint_name FROM user_constraints"
                           " WHERE constraint_name = 'FK_LOCAL';\n"))
    assert "FK_LOCAL" in out


# ---------------------------------------------------------------------------
# Keys added by ALTER TABLE
# ---------------------------------------------------------------------------

KEYED = ("SET FEEDBACK OFF\n"
         "CREATE TABLE dept (id NUMBER NOT NULL, code VARCHAR2(4));\n")


def test_a_unique_key_becomes_a_unique_index_and_is_enforced(session):
    """Neither engine adds a UNIQUE constraint to an existing table, but both
    create a unique index on one -- and that enforces the same rule.  Which
    keeps a duplicate from passing here and failing only on real Oracle."""
    session.run(KEYED + "ALTER TABLE dept ADD CONSTRAINT dept_uk UNIQUE (code);\n")
    session.run("INSERT INTO dept VALUES (1, 'A');\n")
    with pytest.raises(PlsqlError) as raised:
        session.run("INSERT INTO dept VALUES (2, 'A');\n")
    assert raised.value.code == -1                       # ORA-00001


def test_a_primary_key_too(session):
    session.run(KEYED + "ALTER TABLE dept ADD CONSTRAINT dept_pk"
                        " PRIMARY KEY (id);\n")
    session.run("INSERT INTO dept VALUES (1, 'A');\n")
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO dept VALUES (1, 'B');\n")


def test_an_enforced_key_reads_as_enabled(session):
    session.run(KEYED + "ALTER TABLE dept ADD CONSTRAINT dept_uk UNIQUE (code);\n")
    out = cells(session.run(
        "SELECT constraint_name, constraint_type, status FROM user_constraints"
        " WHERE constraint_name = 'DEPT_UK';\n"))
    assert "DEPT_UK" in out and "| U " in out and "ENABLED" in out


def test_the_index_is_named_after_the_constraint_as_in_oracle(session):
    session.run(KEYED + "ALTER TABLE dept ADD CONSTRAINT dept_uk UNIQUE (code);\n")
    assert "DEPT_UK" in cells(session.run(
        "SELECT index_name FROM user_indexes;\n"))


def test_add_constraint_with_using_index_storage_clauses_and_slash(session):
    """Designer-exported DDL closes ADD CONSTRAINT ... USING INDEX with
    a bare ``/`` after the storage clauses (no inner ``;``).  The
    parser must stop at the TERM too; otherwise it keeps consuming and
    swallows the next CREATE TRIGGER whole, surfacing as
    ``unexpected 'end'`` miles later in the file."""
    out = session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE r_business_area (id_business_area NUMBER);\n"
        "CREATE SEQUENCE r_business_area_seq;\n"
        "ALTER TABLE r_business_area\n"
        " ADD CONSTRAINT r_business_area_pk PRIMARY KEY (id_business_area)\n"
        " USING INDEX\n"
        "  PCTFREE    10\n"
        "  INITRANS   2\n"
        "  MAXTRANS   255\n"
        "/\n"
        "CREATE OR REPLACE TRIGGER r_business_area_pk_trg\n"
        "BEFORE INSERT ON r_business_area\n"
        "REFERENCING NEW AS NEW OLD AS OLD\n"
        "FOR EACH ROW\n"
        "begin\n"
        "  select r_business_area_seq.nextval"
        "    into :new.id_business_area from dual;\n"
        "end;\n/\n")
    assert not any("unexpected" in line for line in out)


def test_slash_terminator_ends_statement_even_inside_unbalanced_parens(session):
    """A SQL*Plus ``/`` on its own line ends the statement regardless of
    bracket depth.  Designer DDL in the wild (Dan's star.ddl) had a
    CREATE INDEX whose closing ``)`` was lost: ``( id_application /``.
    The parser used to keep scanning for the missing close, swallowing
    hundreds of lines of later statements and surfacing the real
    problem as a confusing error far downstream.  Now the TERM ends
    the statement and the engine reports the malformed CREATE on its
    own line."""
    with pytest.raises(PlsqlError) as raised:
        session.run(
            "SET FEEDBACK OFF\n"
            "CREATE TABLE t_task (id_application NUMBER);\n"
            "CREATE INDEX t_task_application_x\n"
            " ON t_task\n"
            "  ( id_application\n"
            "/\n"
            "CREATE TABLE following_statement_untouched (id NUMBER);\n")
    # The error must name the malformed CREATE INDEX itself, not a
    # downstream statement swallowed because the parser kept scanning.
    message = str(raised.value).lower()
    assert "following_statement_untouched" not in message


def test_add_constraint_also_registers_its_backing_index(session):
    """On Postgres, ``ALTER TABLE ... ADD CONSTRAINT pk PRIMARY KEY (c)``
    succeeds on the first try and the backend auto-creates a unique
    index named after the constraint.  Oracle exports almost always
    emit a matching ``CREATE UNIQUE INDEX pk ON t (c)`` right after
    (Designer and the imp/exp dumps both do), and without the
    constraint path recording what it just did, that second statement
    collides on the shared name.  Record the shape on success so the
    repeat is absorbed as a known duplicate instead of failing with
    'relation already exists'."""
    # Can't run the Postgres-only path here, but we can prove the
    # registration happens by inspecting the known-indexes map after a
    # succeeding ADD CONSTRAINT.  On SQLite the native ADD doesn't
    # work, so a bare table whose ADD PK goes through enforce_as_index
    # records the same way via the existing synthetic path; use that.
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE t (id NUMBER);\n"
        "ALTER TABLE t ADD CONSTRAINT t_pk PRIMARY KEY (id);\n")
    # The duplicate CREATE UNIQUE INDEX must now be absorbed.
    out = session.run(
        "CREATE UNIQUE INDEX t_pk ON t (id);\n")
    assert not any("already exists" in line for line in out)


def test_a_matching_explicit_backing_index_is_absorbed(session):
    """Oracle exports (and hand-translated scripts) often follow an
    ``ADD CONSTRAINT x_pk PRIMARY KEY (c) USING INDEX ...`` with a
    matching ``CREATE UNIQUE INDEX x_pk ON t (c)``.  The second is
    redundant: enforce_as_index already made that index to back the
    key, and SQLite would raise ``index already exists``.  Treat the
    duplicate as a no-op so the migration script keeps running."""
    out = session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE r_business_area (id_business_area NUMBER);\n"
        "ALTER TABLE r_business_area"
        "  ADD CONSTRAINT r_business_area_pk"
        "  PRIMARY KEY (id_business_area);\n"
        "CREATE UNIQUE INDEX r_business_area_pk"
        "  ON r_business_area (id_business_area);\n"
        "INSERT INTO r_business_area VALUES (1);\n")
    assert not any("already exists" in line for line in out)
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO r_business_area VALUES (1);\n")


def test_a_differently_shaped_explicit_index_is_not_absorbed(session):
    """The dedup must only fire when the explicit CREATE UNIQUE INDEX
    is a redeclaration of the auto-created backing index.  A second
    index of the same name on different columns is a real conflict."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE t (a NUMBER, b NUMBER);\n"
        "ALTER TABLE t ADD CONSTRAINT t_pk PRIMARY KEY (a);\n")
    with pytest.raises(PlsqlError):
        session.run("CREATE UNIQUE INDEX t_pk ON t (b);\n")


def test_a_composite_key_works(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (a NUMBER NOT NULL, b NUMBER NOT NULL);\n"
                "ALTER TABLE t ADD CONSTRAINT t_pk PRIMARY KEY (a, b);\n"
                "INSERT INTO t VALUES (1, 1);\nINSERT INTO t VALUES (1, 2);\n")
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO t VALUES (1, 1);\n")


def test_duplicate_rows_refuse_the_key_rather_than_recording_it(session):
    """Oracle raises ORA-02437 rather than declaring a key its data breaks.
    Recording it DISABLED would leave the schema claiming a key that is not
    true of the rows already in the table."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE emp (id NUMBER NOT NULL);\n"
                "INSERT INTO emp VALUES (1);\nINSERT INTO emp VALUES (1);\n")
    with pytest.raises(PlsqlError) as raised:
        session.run("ALTER TABLE emp ADD CONSTRAINT emp_pk PRIMARY KEY (id);\n")
    assert raised.value.code == -2437
    assert "0" in cells(session.run(
        "SELECT COUNT(*) AS n FROM user_constraints"
        " WHERE constraint_name = 'EMP_PK';\n"))


def test_a_primary_key_on_a_nullable_column_says_what_it_cannot_do(session):
    """Oracle's PRIMARY KEY is UNIQUE and NOT NULL; a unique index is only
    the first half.  DuckDB will add the second to an existing column and
    SQLite will not, so on SQLite the gap is said out loud."""
    from conftest import ENGINE
    out = session.run("SET FEEDBACK OFF\n"
                      "CREATE TABLE t (id NUMBER);\n"
                      "ALTER TABLE t ADD CONSTRAINT t_pk PRIMARY KEY (id);\n")
    said = any("can still be null" in line for line in out)
    if ENGINE == "duckdb":
        assert not said                          # it added NOT NULL for real
    else:
        assert said
    # Either way the uniqueness is in force.
    session.run("INSERT INTO t VALUES (1);\n")
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO t VALUES (1);\n")


def test_dropping_the_constraint_drops_the_rule_with_it(session):
    """Otherwise the index outlives the constraint that declared it, and an
    insert fails for a key the dictionary says is gone."""
    session.run(KEYED + "ALTER TABLE dept ADD CONSTRAINT dept_uk UNIQUE (code);\n"
                        "INSERT INTO dept VALUES (1, 'A');\n"
                        "ALTER TABLE dept DROP CONSTRAINT dept_uk;\n")
    session.run("INSERT INTO dept VALUES (2, 'A');\n")
    assert "| 2" in cells(session.run("SELECT COUNT(*) AS n FROM dept;\n"))
    assert "| 0" in cells(session.run(
        "SELECT COUNT(*) AS n FROM user_constraints"
        " WHERE constraint_name = 'DEPT_UK';\n"))


def test_dropping_one_that_was_never_there_is_a_warning(session):
    # A DROP that fails is treated as a warning, not a script-stopping
    # error (installer scripts commonly open with a DROP for the
    # first-time-vs-reinstall case).  Applies to ALTER TABLE DROP
    # CONSTRAINT the same as any other DROP.  ``IF EXISTS`` still
    # runs the same way; the warning path just makes it optional.
    session.run(KEYED)
    lines = session.run("ALTER TABLE dept DROP CONSTRAINT no_such;\n")
    assert any("WARNING" in line for line in lines), lines
    session.run("ALTER TABLE dept DROP CONSTRAINT IF EXISTS no_such;\n")


def test_a_key_on_a_schema_qualified_table(session):
    """The engines disagree about which name carries the schema: SQLite puts
    it on the index and refuses a qualified table there, DuckDB the reverse."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE hr.dept (id NUMBER NOT NULL, code VARCHAR2(4));\n"
                "ALTER TABLE hr.dept ADD CONSTRAINT dept_uk UNIQUE (code);\n"
                "INSERT INTO hr.dept VALUES (1, 'A');\nCOMMIT;\n")
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO hr.dept VALUES (2, 'A');\n")
    session.run("ALTER TABLE hr.dept DROP CONSTRAINT dept_uk;\n")
    session.run("INSERT INTO hr.dept VALUES (2, 'A');\n")
    assert "| 2" in cells(session.run(
        "SELECT COUNT(*) AS n FROM hr.dept;\n"))


def test_a_recorded_foreign_key_still_reads_as_disabled(schema):
    """Only uniqueness can be bought with an index; a foreign key cannot, so
    it stays recorded -- and the two must not be reported the same way."""
    schema.run("CREATE TABLE dept2 (id NUMBER PRIMARY KEY);\n"
               "ALTER TABLE local_t ADD CONSTRAINT fk2"
               " FOREIGN KEY (id) REFERENCES dept2 (id);\n")
    out = cells(schema.run("SELECT constraint_name, status FROM user_constraints"
                           " WHERE constraint_name = 'FK2';\n"))
    assert "DISABLED" in out


# ---------------------------------------------------------------------------
# Storage clauses
# ---------------------------------------------------------------------------

EXPORT = """CREATE TABLE emp (
  "EMPNO"    NUMBER(4,0) NOT NULL ENABLE,
  "ENAME"    VARCHAR2(10 BYTE),
  "SAL"      NUMBER(7,2) DEFAULT 0 NOT NULL ENABLE
) PCTFREE 10 PCTUSED 40 INITRANS 1 MAXTRANS 255
  NOCOMPRESS LOGGING
  TABLESPACE "USERS"
  STORAGE (INITIAL 65536 NEXT 1048576 MINEXTENTS 1 MAXEXTENTS 2147483645
           PCTINCREASE 0 FREELISTS 1 FREELIST GROUPS 1 BUFFER_POOL DEFAULT);
"""


def test_a_table_exported_from_oracle_runs_as_written(session):
    """Storage clauses say where the rows sit, which is the one thing a
    different engine is entitled to decide for itself."""
    session.run("SET FEEDBACK OFF\n" + EXPORT)
    session.run("INSERT INTO emp VALUES (7369,'SMITH',800);\nCOMMIT;\n")
    assert "SMITH" in cells(session.run("SELECT ename FROM emp;\n"))


def test_the_definition_survives_the_stripping(session):
    """NOT NULL, the default and the types must all still be there."""
    session.run("SET FEEDBACK OFF\n" + EXPORT)
    described = "\n".join(session.run("DESCRIBE emp"))
    assert "EMPNO" in described and "NOT NULL" in described
    assert "DEFAULT 0" in described


def test_an_index_with_storage_clauses(session):
    session.run("SET FEEDBACK OFF\n" + EXPORT)
    session.run('CREATE INDEX emp_ename ON emp ("ENAME") PCTFREE 10'
                ' INITRANS 2 TABLESPACE "INDX" STORAGE (INITIAL 65536);\n')
    assert "EMP_ENAME" in cells(session.run(
        "SELECT index_name FROM user_indexes;\n"))


@pytest.mark.parametrize("clause", [
    'TABLESPACE users', 'PCTFREE 10', 'STORAGE (INITIAL 64K)', 'NOLOGGING',
    'PARALLEL 4', 'NOCOMPRESS', 'CACHE', 'SEGMENT CREATION IMMEDIATE',
    'ORGANIZATION HEAP', 'ENABLE ROW MOVEMENT', 'ROWDEPENDENCIES',
])
def test_each_storage_clause_is_accepted(session, clause):
    session.run("SET FEEDBACK OFF\nCREATE TABLE t (id NUMBER) %s;\n" % clause)
    session.run("INSERT INTO t VALUES (1);\n")


def test_a_literal_that_mentions_a_storage_word_is_untouched(session):
    """The words are stripped from the statement, not from the data."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (note VARCHAR2(40)"
                " DEFAULT 'TABLESPACE users') TABLESPACE users;\n"
                "INSERT INTO t (note) VALUES ('PCTFREE 10');\n")
    assert "PCTFREE 10" in cells(session.run("SELECT note FROM t;\n"))


def test_a_column_named_after_a_storage_word_survives(session):
    """CACHE and PARALLEL are perfectly good column names."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (cache NUMBER, parallel NUMBER);\n"
                "INSERT INTO t VALUES (1, 2);\n")
    assert "| 1" in cells(session.run("SELECT cache FROM t;\n"))


def test_a_lob_storage_block_is_stripped(session):
    """``LOB (col) STORE AS BASICFILE (...)`` is the physical layout for a
    BLOB column -- where its bytes live, how they chunk, whether they
    inline for short values.  No engine here does any of that the same
    way, and the clause has TABLESPACE and STORAGE(...) inside it that
    the per-pattern pass cannot reach because it only sees top-level
    text.  Taken as a whole it goes away quietly.
    """
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id NUMBER, body BLOB)\n"
                "  LOB (body) STORE AS BASICFILE (\n"
                "    TABLESPACE users ENABLE STORAGE IN ROW CHUNK 8192\n"
                "    NOCACHE LOGGING\n"
                "    STORAGE(INITIAL 65536 NEXT 1048576));\n"
                "INSERT INTO t (id) VALUES (1);\n")
    assert "| 1" in cells(session.run("SELECT id FROM t;\n"))


def test_a_securefile_lob_storage_block_is_stripped(session):
    """SECUREFILE is the 11g successor to BASICFILE; same shape."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id NUMBER, c CLOB)\n"
                "  LOB (c) STORE AS SECUREFILE lob_seg (\n"
                "    TABLESPACE users CHUNK 8192\n"
                "    NOCACHE NOLOGGING);\n"
                "INSERT INTO t VALUES (2, 'hello');\n")
    assert "| 2" in cells(session.run("SELECT id FROM t;\n"))


def test_a_constraint_is_not_mistaken_for_storage(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id NUMBER, CONSTRAINT pk PRIMARY KEY (id))"
                " TABLESPACE users;\n")
    assert "PK" in cells(session.run(
        "SELECT constraint_name FROM user_constraints;\n")).upper()


def test_a_constraint_the_engine_accepts_is_really_applied(schema):
    """DuckDB takes a primary key; the engine is always given first refusal."""
    from conftest import ENGINE
    if ENGINE != "duckdb":
        pytest.skip("SQLite cannot add any constraint after the fact")
    schema.run("ALTER TABLE local_t ADD CONSTRAINT pk_local"
               " PRIMARY KEY (id);\n")
    out = cells(schema.run("SELECT constraint_name, status"
                           " FROM user_constraints"
                           " WHERE table_name = 'LOCAL_T'"
                           "   AND constraint_type = 'P';\n"))
    assert "ENABLED" in out


def test_a_foreign_key_records_what_it_points_at(schema):
    """Forms builds master-detail from exactly this."""
    schema.run("CREATE TABLE dept (id NUMBER PRIMARY KEY);\n"
               "ALTER TABLE local_t ADD CONSTRAINT fk_d"
               " FOREIGN KEY (id) REFERENCES dept (id);\n")
    out = cells(schema.run("SELECT columns, references_what"
                           " FROM user_constraints"
                           " WHERE constraint_name = 'FK_D';\n"))
    assert "ID" in out and "DEPT" in out


def test_all_constraints_names_the_owner(schema):
    schema.run("CREATE TABLE dept (id NUMBER PRIMARY KEY);\n"
               "ALTER TABLE local_t ADD CONSTRAINT fk_d"
               " FOREIGN KEY (id) REFERENCES dept (id);\n")
    out = cells(schema.run("SELECT owner, constraint_name"
                           " FROM all_constraints"
                           " WHERE constraint_name = 'FK_D';\n"))
    assert "FK_D" in out


def test_partitioning_is_stripped(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE sales (id NUMBER, sold DATE)\n"
                "  TABLESPACE users\n"
                "  PARTITION BY RANGE (sold)\n"
                "  (PARTITION p1 VALUES LESS THAN"
                " (TO_DATE('2024-01-01','YYYY-MM-DD')) TABLESPACE u1,\n"
                "   PARTITION p2 VALUES LESS THAN (MAXVALUE) TABLESPACE u2);\n"
                "INSERT INTO sales VALUES (1, SYSDATE);\n")
    assert "| 1" in cells(session.run("SELECT COUNT(*) AS n FROM sales;\n"))


def test_hash_partitioning_is_stripped(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id NUMBER) PARTITION BY HASH (id)"
                " PARTITIONS 8;\n"
                "INSERT INTO t VALUES (1);\n")
    assert "| 1" in cells(session.run("SELECT COUNT(*) AS n FROM t;\n"))


def test_subpartitioning_is_stripped(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id NUMBER, r NUMBER)\n"
                "  PARTITION BY RANGE (id) SUBPARTITION BY HASH (r)"
                " SUBPARTITIONS 4\n"
                "  (PARTITION p1 VALUES LESS THAN (100));\n"
                "INSERT INTO t VALUES (1, 2);\n")
    assert "| 1" in cells(session.run("SELECT COUNT(*) AS n FROM t;\n"))


# ---------------------------------------------------------------------------
# A whole schema, as a modelling tool emits it
# ---------------------------------------------------------------------------

def test_an_oracle_data_modeler_schema_runs_clean(tmp_path):
    """The HR sample as SQL Developer Data Modeler writes it: storage
    clauses, CHAR (2 BYTE), constraints added after the fact, a view with
    WITH READ ONLY, sequences with Oracle's 28-nine maximum, and triggers."""
    import os
    from conftest import Session
    script = os.path.join(os.path.dirname(__file__), "data", "hr_schema.sql")
    session = Session(str(tmp_path / "hr.db"))
    try:
        session.interp.script_dir = os.path.dirname(script)
        out = session.run("@%s\n" % script)
    finally:
        session.close()
    bad = [line for line in out if line.startswith(("ORA-", "PLS-"))]
    assert bad == []


def test_the_schema_is_usable_afterwards(tmp_path):
    import os
    from conftest import Session
    script = os.path.join(os.path.dirname(__file__), "data", "hr_schema.sql")
    session = Session(str(tmp_path / "hr.db"))
    try:
        session.interp.script_dir = os.path.dirname(script)
        session.run("@%s\n" % script)
        session.run("SET FEEDBACK OFF\n")
        tables = cells(session.run("SELECT COUNT(*) AS n FROM user_tables;\n"))
        assert "| 7" in tables
        # The view, the procedures and the trigger all survived.
        objects = cells(session.run(
            "SELECT object_type, COUNT(*) AS n FROM user_objects"
            " GROUP BY object_type ORDER BY 1;\n"))
        for kind in ("PROCEDURE", "TABLE", "TRIGGER", "VIEW"):
            assert kind in objects
        # And the data is there to be used.
        session.run("INSERT INTO REGIONS VALUES (1,'Europe');\n"
                    "INSERT INTO COUNTRIES VALUES ('UK','United Kingdom',1);\n"
                    "COMMIT;\n")
        assert "United Kingdom" in cells(session.run(
            "SELECT country_name FROM countries;\n"))
    finally:
        session.close()


def test_an_oracle_view_with_read_only(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE t (id NUMBER);\n"
                "CREATE OR REPLACE VIEW v AS SELECT id FROM t WITH READ ONLY;\n"
                "CREATE OR REPLACE VIEW v AS SELECT id FROM t WITH READ ONLY;\n")
    assert "V" in cells(session.run("SELECT view_name FROM user_views;\n"))


def test_a_trigger_is_kept_and_recorded(session):
    """The CREATE reports acceptance and the dictionary knows the object."""
    session.run("SET FEEDBACK OFF\nCREATE TABLE emp (id NUMBER);\n")
    out = session.run(
        "CREATE OR REPLACE TRIGGER secure_employees\n"
        "  BEFORE INSERT OR UPDATE OR DELETE ON EMPLOYEES\n"
        "  FOR EACH ROW\nBEGIN\n  NULL;\nEND secure_employees;\n/\n")
    assert any("recorded" in line.lower() for line in out)
    listed = cells(session.run("SELECT object_name, object_type"
                               " FROM user_objects"
                               " WHERE object_type = 'TRIGGER';\n"))
    assert "SECURE_EMPLOYEES" in listed


def test_a_trigger_keeps_its_source(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE emp (id NUMBER);\n"
                "CREATE OR REPLACE TRIGGER t1 BEFORE INSERT ON EMPLOYEES\n"
                "FOR EACH ROW\nBEGIN\n  NULL;\nEND;\n/\n")
    text = cells(session.run("SELECT text FROM user_source"
                             " WHERE name = 'T1' ORDER BY line;\n"))
    assert "TRIGGER" in text.upper()


def test_a_sequence_limit_beyond_the_engines_range(session):
    """Oracle's NOMAXVALUE is 10^28, past any 64-bit column."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE SEQUENCE s INCREMENT BY 1"
                " MAXVALUE 9999999999999999999999999999 MINVALUE 1 NOCACHE;\n")
    assert "| 1" in cells(session.run("SELECT s.NEXTVAL AS n FROM dual;\n"))


# ---------------------------------------------------------------------------
# Every object type the Data Modeler can emit
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("statement", [
    "CREATE CLUSTER c9 (id NUMBER) SIZE 512;",
    "CREATE CONTEXT ctx USING pkg;",
    "CREATE DATABASE testdb;",
    "CREATE DIMENSION d1 LEVEL l1 IS local_t.id;",
    "CREATE DISKGROUP dg NORMAL REDUNDANCY DISK '/dev/x';",
    "CREATE ROLLBACK SEGMENT rb TABLESPACE users;",
    "DROP DATABASE testdb;",
    "DROP TABLESPACE ts;",
])
def test_the_remaining_object_types_are_accepted(schema, statement):
    """A schema script should not stop on a statement with nothing to do."""
    schema.run(statement + "\n")


def test_a_materialized_view_is_made_as_a_view(schema):
    """Ignoring it would break every later reference; a view gives the same
    rows and cannot go stale."""
    schema.run("CREATE MATERIALIZED VIEW mv REFRESH COMPLETE ON DEMAND"
               " AS SELECT id, name FROM local_t;\n")
    assert "Bob" in cells(schema.run("SELECT name FROM mv;\n"))


def test_a_materialized_view_appears_as_a_view(schema):
    schema.run("CREATE MATERIALIZED VIEW mv AS SELECT id FROM local_t;\n")
    assert "MV" in cells(schema.run("SELECT view_name FROM user_views;\n"))


@pytest.mark.parametrize("definition", [
    "CREATE OR REPLACE TYPE addr AS OBJECT (street VARCHAR2(40));",
    "CREATE OR REPLACE TYPE nlist AS TABLE OF NUMBER;",
    "CREATE OR REPLACE TYPE v5 AS VARRAY(5) OF NUMBER;",
])
def test_a_schema_level_type_is_kept(schema, definition):
    out = schema.run(definition + "\n/\n")
    assert any("recorded" in line for line in out)


def test_a_kept_type_is_visible(schema):
    schema.run("CREATE OR REPLACE TYPE addr AS OBJECT"
               " (street VARCHAR2(40));\n/\n")
    listed = cells(schema.run("SELECT object_name, object_type"
                              " FROM user_objects"
                              " WHERE object_type = 'TYPE';\n"))
    assert "ADDR" in listed


def test_a_directory_is_what_utl_file_opens_through(schema, tmp_path):
    """Oracle names a directory object, not a path."""
    folder = tmp_path / "out"
    folder.mkdir()
    schema.run("CREATE DIRECTORY dmp AS '%s';\n" % folder)
    schema.run("DECLARE f UTL_FILE.FILE_TYPE;\n"
               "BEGIN f := UTL_FILE.FOPEN('DMP','x.txt','W');\n"
               "  UTL_FILE.PUT_LINE(f, 'through the alias');\n"
               "  UTL_FILE.FCLOSE(f);\nEND;\n/\n")
    assert (folder / "x.txt").read_text().strip() == "through the alias"


def test_an_unknown_directory_is_still_treated_as_a_path(schema, tmp_path):
    """How this worked before directories existed."""
    schema.run("DECLARE f UTL_FILE.FILE_TYPE;\n"
               "BEGIN f := UTL_FILE.FOPEN('%s','y.txt','W');\n"
               "  UTL_FILE.PUT_LINE(f, 'by path');\n"
               "  UTL_FILE.FCLOSE(f);\nEND;\n/\n" % tmp_path)
    assert (tmp_path / "y.txt").read_text().strip() == "by path"


def test_a_database_link_is_not_swept_up_with_create_database(schema):
    """Both are accepted, and they are not the same thing.

    CREATE DATABASE is ignored outright -- there is nothing to remember about
    it. A link is remembered, so it must not fall into the ignore path on its
    way past: doing so is how a DROP left the link on record for ever.
    """
    schema.run("CREATE DATABASE testdb;\n")
    assert schema.interp.catalog.links() == []       # nothing recorded by that

    schema.run("CREATE DATABASE LINK remote CONNECT TO a"
               " IDENTIFIED BY b USING 'x';\n")
    assert [row[0] for row in schema.interp.catalog.links()] == ["REMOTE"]
    schema.run("DROP DATABASE LINK remote;\n")
    assert schema.interp.catalog.links() == []


# ---------------------------------------------------------------------------
# Global temporary tables
# ---------------------------------------------------------------------------

GTT = ("CREATE GLOBAL TEMPORARY TABLE taxable_emp\n"
       "        (empno number(5),\n"
       "          ename varchar2(20),\n"
       "          sal   number(10,2),\n"
       "          tax   number(10,2))\n"
       "      ON COMMIT DELETE ROWS;\n")


def test_a_global_temporary_table_is_created(session):
    session.run("SET FEEDBACK OFF\n" + GTT)
    described = "\n".join(session.run("DESCRIBE taxable_emp"))
    for column in ("EMPNO", "ENAME", "SAL", "TAX"):
        assert column in described.upper()


def test_on_commit_delete_rows_empties_it_at_the_commit(session):
    """Oracle discards the rows as part of the commit; code that reuses the
    table in one session would otherwise see the previous batch."""
    session.run("SET FEEDBACK OFF\n" + GTT)
    session.run("INSERT INTO taxable_emp VALUES (1,'Alice',5000,500);\n")
    assert "| 1" in cells(session.run(
        "SELECT COUNT(*) AS n FROM taxable_emp;\n"))
    session.run("COMMIT;\n")
    assert "| 0" in cells(session.run(
        "SELECT COUNT(*) AS n FROM taxable_emp;\n"))


def test_on_commit_preserve_rows_keeps_them(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE GLOBAL TEMPORARY TABLE keep (x NUMBER)"
                " ON COMMIT PRESERVE ROWS;\n"
                "INSERT INTO keep VALUES (1);\nCOMMIT;\n")
    assert "| 1" in cells(session.run("SELECT COUNT(*) AS n FROM keep;\n"))


def test_the_definition_outlives_the_session_but_the_rows_do_not(tmp_path):
    """Oracle keeps the shape in the dictionary and the data in the session."""
    from conftest import Session
    path = str(tmp_path / "gtt.db")
    first = Session(path)
    first.run("SET FEEDBACK OFF\n"
              "CREATE GLOBAL TEMPORARY TABLE keep (x NUMBER)"
              " ON COMMIT PRESERVE ROWS;\n"
              "INSERT INTO keep VALUES (1);\nCOMMIT;\n")
    first.close()

    second = Session(path)
    try:
        assert "KEEP" in cells(second.run(
            "SELECT table_name FROM user_tables;\n"))
        assert "| 0" in cells(second.run(
            "SELECT COUNT(*) AS n FROM keep;\n"))
    finally:
        second.close()


def test_a_type_with_precision_survives_the_column_list(session):
    """The body is taken between one pair of brackets, not stripped of every
    bracket at each end -- which would eat the ")" of "number(10,2)"."""
    session.run("SET FEEDBACK OFF\n" + GTT)
    session.run("INSERT INTO taxable_emp VALUES (1,'Alice',5000.55,500.05);\n")
    assert "5000.55" in cells(session.run(
        "SELECT sal FROM taxable_emp;\n"))


# ---------------------------------------------------------------------------
# ALTER TABLE ... ADD (columns)
# ---------------------------------------------------------------------------
# Oracle brackets the column list and allows several at once; SQLite and DuckDB
# both take one column per statement. That is syntax, so it is rewritten. What
# is *not* rewritten is MODIFY: SQLite has no ALTER COLUMN at all, and the only
# way to change a column's type is to rebuild the table -- which would drop its
# indexes, so doing it silently would lose something.

def columns_of(session, table):
    return cells(session.run("SELECT column_name FROM user_tab_columns"
                             " WHERE table_name = '%s';\n" % table.upper()))


def test_one_bracketed_column_is_added(schema):
    schema.run("ALTER TABLE local_t ADD (started DATE);")
    assert "STARTED" in columns_of(schema, "local_t")


def test_several_columns_in_one_statement(schema):
    schema.run("ALTER TABLE local_t ADD (a NUMBER, b VARCHAR2(10));")
    names = columns_of(schema, "local_t")
    assert "A" in names and "B" in names


def test_a_precision_comma_is_not_a_column_break(schema):
    """NUMBER(5,2) holds a comma that has nothing to do with the list."""
    schema.run("ALTER TABLE local_t ADD (rate NUMBER(5,2), seen DATE);")
    names = columns_of(schema, "local_t")
    assert "RATE" in names and "SEEN" in names


def test_the_unbracketed_form_still_works(schema):
    schema.run("ALTER TABLE local_t ADD plain DATE;")
    assert "PLAIN" in columns_of(schema, "local_t")


def test_a_qualified_table_name_survives(schema):
    """Checked by selecting the column: USER_TAB_COLUMNS covers the default
    schema, and hr.employees lives in an attached one."""
    schema.run("ALTER TABLE hr.employees ADD (hired DATE);")
    assert "Ada" in cells(schema.run("SELECT name, hired FROM hr.employees;\n"))


def test_a_constraint_is_not_mistaken_for_a_column():
    """ADD (CONSTRAINT ...) is a constraint add, not a column list.

    The Oracle-only paren wrapper is unwrapped so the underlying
    engine (which doesn't accept the brackets) can run the constraint
    on its own.  What must not happen is a rewrite into
    ``ADD COLUMN CONSTRAINT ...``.
    """
    from sqlingpl.sql_engine import expand_alter_add
    statement = "ALTER TABLE t ADD (CONSTRAINT pk PRIMARY KEY (id))"
    assert expand_alter_add(statement) == [
        "ALTER TABLE t ADD CONSTRAINT pk PRIMARY KEY (id)"]


def test_modify_is_left_alone():
    """No ALTER COLUMN underneath: there is nothing to rewrite it to."""
    from sqlingpl.sql_engine import expand_alter_add
    statement = "ALTER TABLE t MODIFY (id VARCHAR2(20))"
    assert expand_alter_add(statement) == [statement]


def test_other_statements_pass_through():
    from sqlingpl.sql_engine import expand_alter_add
    for statement in ("SELECT 1 FROM dual", "CREATE TABLE t (a NUMBER)",
                      "ALTER TABLE t DROP COLUMN a"):
        assert expand_alter_add(statement) == [statement]


# ---------------------------------------------------------------------------
# DROP TABLE ... CASCADE CONSTRAINTS
# ---------------------------------------------------------------------------
# CASCADE CONSTRAINTS drops the foreign keys pointing at the table; PURGE skips
# the recycle bin. Neither engine here has either notion -- dropping a table
# takes its constraints with it, and there is no recycle bin -- so the words are
# removed rather than refused. What was asked for is what happens.

def test_cascade_constraints_is_accepted(schema):
    schema.run("DROP TABLE local_t CASCADE CONSTRAINTS;")
    assert "LOCAL_T" not in cells(
        schema.run("SELECT table_name FROM user_tables;\n"))


def test_it_is_not_case_sensitive(schema):
    schema.run("DROP TABLE local_t cascade constraints;")
    assert "LOCAL_T" not in cells(
        schema.run("SELECT table_name FROM user_tables;\n"))


def test_purge_is_accepted_too(schema):
    schema.run("DROP TABLE local_t PURGE;")
    assert "LOCAL_T" not in cells(
        schema.run("SELECT table_name FROM user_tables;\n"))


def test_both_together(schema):
    schema.run("DROP TABLE local_t CASCADE CONSTRAINTS PURGE;")
    assert "LOCAL_T" not in cells(
        schema.run("SELECT table_name FROM user_tables;\n"))


def test_it_composes_with_if_exists(schema):
    schema.run("DROP TABLE IF EXISTS local_t CASCADE CONSTRAINTS;")
    schema.run("DROP TABLE IF EXISTS local_t CASCADE CONSTRAINTS;")   # twice
    assert "LOCAL_T" not in cells(
        schema.run("SELECT table_name FROM user_tables;\n"))


def test_if_exists_does_not_silence_a_foreign_key_failure(session):
    """IF EXISTS is meant to silence "the object isn't there" -- a
    convenience so scripts that open with a DROP for the reinstall
    case don't fail on the first run.  It is not a licence to
    silently walk past a real failure.  A DROP that would raise
    because another table's foreign key still points at this one is
    a real failure -- the table stayed put, and pretending otherwise
    would leave the caller thinking the drop happened."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE parent_t (id NUMBER PRIMARY KEY);\n"
                "CREATE TABLE child_t (id NUMBER PRIMARY KEY,"
                " pid NUMBER REFERENCES parent_t (id));\n"
                "INSERT INTO parent_t VALUES (1);\n"
                "INSERT INTO child_t VALUES (10, 1);\nCOMMIT;\n")
    # SQLite needs PRAGMA foreign_keys = ON to enforce FKs; DuckDB
    # enforces them by default and rejects the pragma syntax.
    try:
        session.interp.engine.connection.execute("PRAGMA foreign_keys = ON")
    except Exception:
        pass
    with pytest.raises(PlsqlError):
        session.run("DROP TABLE IF EXISTS parent_t;\n")


def test_the_words_are_not_stripped_from_a_literal():
    """A string that happens to contain them is data, not syntax."""
    from sqlingpl.sql_engine import SqlEngine
    engine = SqlEngine(database=":memory:")
    statement = "SELECT 'DROP TABLE t CASCADE CONSTRAINTS' FROM dual"
    assert engine.strip_drop_clauses(statement) == statement


def test_a_table_named_after_the_clause_is_safe():
    from sqlingpl.sql_engine import SqlEngine
    engine = SqlEngine(database=":memory:")
    statement = "CREATE TABLE cascade_constraints (a NUMBER)"
    assert engine.strip_drop_clauses(statement) == statement


# ---------------------------------------------------------------------------
# TRUNCATE TABLE
# ---------------------------------------------------------------------------
# DuckDB has the statement and keeps it; SQLite has not, and DELETE FROM empties
# the table the same way. The trailing storage clauses go either way -- DROP
# STORAGE and REUSE STORAGE decide what becomes of the space, which is the one
# thing a different engine is entitled to decide for itself.
#
# Worth knowing that the two are not the same statement: Oracle's TRUNCATE is
# DDL, so it commits and cannot be rolled back. Here, against SQLite, it is a
# DELETE inside the caller's transaction.

def test_truncate_empties_the_table(schema):
    schema.run("TRUNCATE TABLE local_t;")
    assert "Bob" not in cells(schema.run("SELECT name FROM local_t;\n"))


def test_the_table_is_still_there_afterwards(schema):
    """The difference between TRUNCATE and DROP."""
    schema.run("TRUNCATE TABLE local_t;")
    assert "LOCAL_T" in cells(schema.run("SELECT table_name FROM user_tables;\n"))


def test_the_table_keyword_is_optional(schema):
    schema.run("TRUNCATE local_t;")
    assert "Bob" not in cells(schema.run("SELECT name FROM local_t;\n"))


def test_storage_clauses_are_accepted(schema):
    for clause in ("DROP STORAGE", "REUSE STORAGE", "CASCADE"):
        schema.run("INSERT INTO local_t VALUES (9,'Zed');\n")
        schema.run("TRUNCATE TABLE local_t %s;" % clause)
        assert "Zed" not in cells(schema.run("SELECT name FROM local_t;\n"))


def test_a_qualified_name_survives(schema):
    schema.run("TRUNCATE TABLE hr.employees;")
    assert "Ada" not in cells(schema.run("SELECT name FROM hr.employees;\n"))


def test_sqlite_gets_a_delete_and_duckdb_keeps_the_statement():
    from sqlingpl.sql_engine import SqlEngine
    lite = SqlEngine(database=":memory:", engine="sqlite")
    duck = SqlEngine(database=":memory:", engine="duckdb")
    assert lite.rewrite_truncate("TRUNCATE TABLE t DROP STORAGE") == "DELETE FROM t"
    assert duck.rewrite_truncate("TRUNCATE TABLE t DROP STORAGE") == "TRUNCATE TABLE t"


def test_the_word_in_a_literal_is_left_alone():
    from sqlingpl.sql_engine import SqlEngine
    engine = SqlEngine(database=":memory:", engine="sqlite")
    statement = "SELECT 'TRUNCATE TABLE t' FROM dual"
    assert engine.rewrite_truncate(statement) == statement


def values(session, sql):
    """The values of a one-column query, in order."""
    rows = [line for line in session.run(sql + ";\n") if line.startswith("|")][1:]
    return [line.strip("| ").strip() for line in rows]


# ---------------------------------------------------------------------------
# GENERATED ... AS IDENTITY
# ---------------------------------------------------------------------------
# SQLite numbers a column for you when it is the table's rowid, and a column is
# the rowid only when it is declared INTEGER and is the sole primary key. So the
# clause comes off and the type becomes INTEGER -- exactly INTEGER: NUMBER,
# NUMERIC and even INT all leave it NULL, which is why the type has to be
# rewritten rather than left as the module wrote it.

def test_an_identity_primary_key_gets_its_numbers(schema):
    schema.run("CREATE TABLE ident_a (id NUMBER GENERATED ALWAYS AS IDENTITY"
               " PRIMARY KEY, name VARCHAR2(30));\n")
    schema.run("INSERT INTO ident_a (name) VALUES ('Ada');\n")
    schema.run("INSERT INTO ident_a (name) VALUES ('Bob');\n")
    assert values(schema, "SELECT id FROM ident_a ORDER BY id") == ["1", "2"]


def test_by_default_is_the_same_here(schema):
    """ALWAYS and BY DEFAULT differ over whether a supplied value is allowed;
    neither engine enforces that, and both still number the column."""
    schema.run("CREATE TABLE ident_b (id NUMBER GENERATED BY DEFAULT AS"
               " IDENTITY PRIMARY KEY, name VARCHAR2(30));\n")
    schema.run("INSERT INTO ident_b (name) VALUES ('Ada');\n")
    assert values(schema, "SELECT id FROM ident_b") == ["1"]


def test_the_sequence_options_hold(schema):
    """An identity has a sequence of its own behind it, so START WITH and
    INCREMENT BY number the rows as Oracle does."""
    schema.run("CREATE TABLE ident_c (id NUMBER GENERATED ALWAYS AS IDENTITY"
               " (START WITH 100 INCREMENT BY 5) PRIMARY KEY, n VARCHAR2(5));\n")
    schema.run("INSERT INTO ident_c (n) VALUES ('x');\nINSERT INTO ident_c (n) VALUES ('y');\n")
    assert values(schema, "SELECT id FROM ident_c ORDER BY id") == ["100", "105"]


def test_an_explicit_value_does_not_move_the_numbering(schema):
    """Oracle's sequence goes on from where it was; SQLite's rowid went on
    from the highest value in the table."""
    schema.run("CREATE TABLE ident_k (id NUMBER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, n VARCHAR2(5));\n"
               "INSERT INTO ident_k (n) VALUES ('a');\nINSERT INTO ident_k VALUES (99, 'b');\n"
               "INSERT INTO ident_k (n) VALUES ('c');\n")
    assert values(schema, "SELECT id FROM ident_k ORDER BY n") == ["1", "99", "2"]


def test_generated_always_refuses_a_value(schema):
    schema.run("CREATE TABLE ident_m (id NUMBER GENERATED ALWAYS AS IDENTITY, n VARCHAR2(5));\n"
               "INSERT INTO ident_m (n) VALUES ('a');\n")
    for statement in ("INSERT INTO ident_m (id, n) VALUES (5, 'b');\n",
                      "INSERT INTO ident_m VALUES (5, 'b');\n",
                      "UPDATE ident_m SET id = 7;\n"):
        with pytest.raises(PlsqlError) as raised:
            schema.run(statement)
        assert raised.value.code in (-32795, -32796), statement


def test_by_default_on_null_numbers_an_explicit_null(schema):
    schema.run("CREATE TABLE ident_n (id NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY (START WITH 10),"
               " n VARCHAR2(5));\nINSERT INTO ident_n VALUES (NULL, 'a');\n"
               "INSERT INTO ident_n (id, n) VALUES (NULL, 'b');\n")
    assert values(schema, "SELECT id FROM ident_n ORDER BY n") == ["10", "11"]


def test_a_dropped_and_remade_table_numbers_from_the_start(schema):
    schema.run("CREATE TABLE ident_p (id NUMBER GENERATED ALWAYS AS IDENTITY, n VARCHAR2(5));\n"
               "INSERT INTO ident_p (n) VALUES ('a');\nDROP TABLE ident_p;\n"
               "CREATE TABLE ident_p (id NUMBER GENERATED ALWAYS AS IDENTITY, n VARCHAR2(5));\n"
               "INSERT INTO ident_p (n) VALUES ('b');\n")
    assert values(schema, "SELECT id FROM ident_p") == ["1"]


def test_modify_start_with_limit_value(schema):
    """What an Oracle export runs after loading rows with their ids."""
    schema.run("CREATE TABLE ident_q (id NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY, n VARCHAR2(5));\n"
               "INSERT INTO ident_q VALUES (41, 'a');\n"
               "ALTER TABLE ident_q MODIFY id GENERATED BY DEFAULT ON NULL AS IDENTITY (START WITH LIMIT VALUE);\n"
               "INSERT INTO ident_q (n) VALUES ('b');\n")
    assert values(schema, "SELECT id FROM ident_q ORDER BY id") == ["41", "42"]
    with pytest.raises(PlsqlError) as raised:
        schema.run("ALTER TABLE ident_q MODIFY n GENERATED BY DEFAULT AS IDENTITY (START WITH 1);\n")
    assert raised.value.code == -30673


def test_a_key_declared_at_the_end_of_the_table_counts(schema):
    """CONSTRAINT t_pk PRIMARY KEY (id) makes a rowid just as an inline
    PRIMARY KEY does -- and it is how most generated DDL writes it."""
    schema.run("CREATE TABLE ident_d (id NUMBER GENERATED ALWAYS AS IDENTITY,"
               " name VARCHAR2(30), CONSTRAINT ident_d_pk PRIMARY KEY (id));\n")
    schema.run("INSERT INTO ident_d (name) VALUES ('Ada');\n")
    assert values(schema, "SELECT id FROM ident_d") == ["1"]


def test_on_null_is_accepted(schema):
    schema.run("CREATE TABLE ident_e (id NUMBER GENERATED BY DEFAULT ON NULL"
               " AS IDENTITY PRIMARY KEY);\n")
    schema.run("INSERT INTO ident_e (id) VALUES (NULL);\n")
    assert values(schema, "SELECT id FROM ident_e") == ["1"]


# Refused rather than accepted: there is nothing underneath to number a column
# that is not the rowid, so the table would be created and every id would come
# out NULL -- a failure that surfaces later, as data, far from its cause.

def test_an_identity_column_that_is_not_the_key_is_numbered(schema):
    """Oracle exports declare IDENTITY on columns whose primary key comes in a
    later ALTER TABLE; the sequence numbers them all the same."""
    schema.run("CREATE TABLE ident_f (id NUMBER GENERATED ALWAYS AS"
               " IDENTITY, name VARCHAR2(30));\n")
    schema.run("INSERT INTO ident_f (name) VALUES ('a');\n")
    assert values(schema, "SELECT id FROM ident_f") == ["1"]


def test_a_composite_key_still_strips_identity(schema):
    """Two columns in the key: same story.  No rowid alias, but the
    CREATE succeeds -- the column becomes INTEGER and the caller is
    expected to supply the value."""
    schema.run("CREATE TABLE ident_g (id NUMBER GENERATED ALWAYS AS"
               " IDENTITY, n VARCHAR2(5), PRIMARY KEY (id, n));\n")
    schema.run("INSERT INTO ident_g (n) VALUES ('a');\n")
    assert values(schema, "SELECT id FROM ident_g") == ["1"]


def test_an_identity_beside_someone_elses_key_still_strips(schema):
    schema.run("CREATE TABLE ident_h (id NUMBER GENERATED ALWAYS AS"
               " IDENTITY, k NUMBER PRIMARY KEY);\n")
    schema.run("INSERT INTO ident_h (k) VALUES (100);\n")
    assert values(schema, "SELECT id FROM ident_h") == ["1"]


def test_a_table_without_identity_is_untouched():
    from sqlingpl.sql_engine import SqlEngine
    engine = SqlEngine(database=":memory:", engine="sqlite")
    statement = "CREATE TABLE plain (id NUMBER, n VARCHAR2(10))"
    assert engine.rewrite_identity(statement) == statement


# ---------------------------------------------------------------------------
# DEFAULT ON NULL
# ---------------------------------------------------------------------------
# The other place Oracle 12c puts those two words. A plain DEFAULT applies when
# the column is left out of the INSERT; ON NULL widens it to an explicit NULL
# as well, and implies NOT NULL.
#
# Neither engine here substitutes on an explicit NULL, so the words come off
# and the implied NOT NULL is written down. The invariant the clause exists for
# -- this column is never null -- still holds. An INSERT that passes NULL
# outright is where they part: Oracle stores the default, here it fails, and a
# loud failure beats a row carrying a value the module never chose.

def test_the_default_applies_when_the_column_is_omitted(schema):
    schema.run("CREATE TABLE don_a (id NUMBER PRIMARY KEY,"
               " n VARCHAR2(10) DEFAULT ON NULL 'fallback');\n")
    schema.run("INSERT INTO don_a (id) VALUES (1);\n")
    assert values(schema, "SELECT n FROM don_a") == ["fallback"]


def test_a_supplied_value_still_wins(schema):
    schema.run("CREATE TABLE don_b (id NUMBER PRIMARY KEY,"
               " n VARCHAR2(10) DEFAULT ON NULL 'fallback');\n")
    schema.run("INSERT INTO don_b (id, n) VALUES (1, 'given');\n")
    assert values(schema, "SELECT n FROM don_b") == ["given"]


def test_an_explicit_null_takes_the_default(schema):
    """Oracle's ON NULL: a NULL given outright -- or bound -- stores the
    default, and the column is never null. An UPDATE to NULL is refused
    (ORA-01407); FOR INSERT AND UPDATE (23ai) gives it the default too."""
    schema.run("CREATE TABLE don_c (id NUMBER PRIMARY KEY,"
               " n VARCHAR2(10) DEFAULT ON NULL 'fallback',"
               " u VARCHAR2(10) DEFAULT ON NULL FOR INSERT AND UPDATE 'u');\n")
    schema.run("INSERT INTO don_c (id, n, u) VALUES (1, NULL, NULL);\n"
               "DECLARE v VARCHAR2(10); BEGIN INSERT INTO don_c (id, n) VALUES (2, v); END;\n/\nCOMMIT;\n")
    assert values(schema, "SELECT n || u FROM don_c ORDER BY id") == ["fallbacku", "fallbacku"]
    with pytest.raises(PlsqlError) as raised:
        schema.run("UPDATE don_c SET n = NULL;\n")
    assert raised.value.code == -1407
    schema.run("UPDATE don_c SET u = NULL WHERE id = 1;\n")
    assert values(schema, "SELECT u FROM don_c WHERE id = 1") == ["u"]


def test_an_existing_not_null_is_not_doubled():
    from sqlingpl.sql_engine import SqlEngine
    engine = SqlEngine(database=":memory:", engine="sqlite")
    out = engine.rewrite_default_on_null(
        "CREATE TABLE t (n VARCHAR2(5) DEFAULT ON NULL 'x' NOT NULL)")
    assert out.upper().count("NOT NULL") == 1


def test_only_the_columns_that_ask_for_it_gain_not_null():
    from sqlingpl.sql_engine import SqlEngine
    engine = SqlEngine(database=":memory:", engine="sqlite")
    out = engine.rewrite_default_on_null(
        "CREATE TABLE t (a NUMBER DEFAULT ON NULL 0, b NUMBER DEFAULT 1)")
    assert "a NUMBER DEFAULT 0 NOT NULL" in out
    assert "b NUMBER DEFAULT 1" in out and "DEFAULT 1 NOT NULL" not in out


def test_a_plain_default_is_untouched():
    from sqlingpl.sql_engine import SqlEngine
    engine = SqlEngine(database=":memory:", engine="sqlite")
    statement = "CREATE TABLE t (n VARCHAR2(5) DEFAULT 'x')"
    assert engine.rewrite_default_on_null(statement) == statement


def test_it_works_beside_an_identity_column(schema):
    """The two clauses appear together in generated DDL more often than not."""
    schema.run("CREATE TABLE don_d (id NUMBER GENERATED ALWAYS AS IDENTITY"
               " PRIMARY KEY, n VARCHAR2(10) DEFAULT ON NULL 'fallback');\n")
    schema.run("INSERT INTO don_d (n) VALUES ('given');\n")
    schema.run("INSERT INTO don_d (n) VALUES (NULL);\n")
    assert values(schema, "SELECT n FROM don_d ORDER BY id") == ["given", "fallback"]


# ---------------------------------------------------------------------------
# Virtual columns
#
# SQLite has had generated columns since 3.31 and the syntax overlaps Oracle's,
# so these need no rewrite -- but the identity rewrite matches on the same
# GENERATED ALWAYS AS prefix, so the two have to be kept apart.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("spec", [
    "total NUMBER GENERATED ALWAYS AS (a + b) VIRTUAL",
    "total NUMBER GENERATED ALWAYS AS (a + b)",
    "total AS (a + b)",
    "total AS (a + b) VIRTUAL",
    "total NUMBER GENERATED ALWAYS AS (a + b) STORED",
])
def test_a_virtual_column_survives_every_oracle_spelling(schema, spec):
    from conftest import ENGINE
    if ENGINE == "duckdb" and "STORED" in spec:
        pytest.skip("DuckDB has generated columns but will not store one")
    schema.run("CREATE TABLE vc (a NUMBER, b NUMBER, %s);\n" % spec)
    schema.run("INSERT INTO vc (a, b) VALUES (2, 3);\n")
    assert values(schema, "SELECT total FROM vc") == ["5"]


def test_a_virtual_column_may_call_an_oracle_function(schema):
    """SQLite bars non-deterministic functions here, so the UDFs must declare
    themselves deterministic or every Oracle function is refused."""
    schema.run("CREATE TABLE vcf (s VARCHAR2(20),"
               " k AS (NVL(SUBSTR(s, 1, 3), '?')));\n")
    schema.run("INSERT INTO vcf (s) VALUES ('abcdef');\n")
    assert values(schema, "SELECT k FROM vcf") == ["abc"]


def test_a_clock_function_is_still_refused_in_a_virtual_column(schema):
    """The flip side: SYSDATE must keep its non-deterministic marking."""
    from conftest import ENGINE
    if ENGINE == "duckdb":
        pytest.skip("only SQLite bars a non-deterministic generated column")
    with pytest.raises(PlsqlError):
        schema.run("CREATE TABLE vcs (a NUMBER, d AS (SYSDATE));\n")


def test_an_index_may_be_built_on_an_oracle_function(schema):
    """Same determinism rule, reached by a different route."""
    schema.run("CREATE INDEX local_t_upper ON local_t (UPPER(name));\n")
    assert values(schema, "SELECT name FROM local_t WHERE UPPER(name) = 'BOB'") == ["Bob"]


def test_a_virtual_column_sits_beside_an_identity_column(schema):
    from conftest import ENGINE
    if ENGINE == "duckdb":
        pytest.skip("identity columns are the SQLite path only")
    schema.run("CREATE TABLE vci (id NUMBER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,"
               " a NUMBER, b NUMBER, total NUMBER GENERATED ALWAYS AS (a + b) VIRTUAL);\n")
    schema.run("INSERT INTO vci (a, b) VALUES (2, 3);\n")
    assert values(schema, "SELECT id || ':' || total FROM vci") == ["1:5"]


def test_an_old_export_in_name_order(session):
    """What a 2005 export of a schema did (each object its own section, in
    name order, every statement ended by a / line): a synonym the / ends, an
    index before its table, the Web Toolkit reached through synonyms, and
    constraints declared DISABLE."""
    out = session.run(
        "CREATE SYNONYM htp\n           FOR oas_public.htp\n/\n"
        "CREATE  INDEX b_idx\n ON b_table\n  ( b_col  )\n  TABLESPACE users\n/\n"
        "CREATE TABLE b_table\n (\n  b_id NUMBER NOT NULL,\n  b_col VARCHAR2(10)\n )\n/\n"
        "ALTER TABLE b_table\n ADD CONSTRAINT b_pk PRIMARY KEY (b_id)\n USING INDEX\n  TABLESPACE users\n DISABLE\n/\n"
        "CREATE OR REPLACE TRIGGER b_bi\nBEFORE INSERT\nON b_table\nFOR EACH ROW\nBegin\n"
        "  :new.b_col := upper(:new.b_col);\nEnd;\n/\n"
        "INSERT INTO b_table VALUES (1, 'x');\nINSERT INTO b_table VALUES (1, 'y');\n")
    assert "Synonym created." in out
    assert any("B_IDX waits" in line for line in out)
    assert cells(session.run("SELECT COUNT(*) AS n FROM b_table;\n")).count("2") >= 1   # B_PK is disabled
    assert "B_PK" in cells(session.run(
        "SELECT constraint_name, status FROM user_constraints WHERE table_name = 'B_TABLE';\n"))


def test_public_synonyms_and_dropping_synonyms(session):
    """CREATE PUBLIC SYNONYM t FOR owner.t beside the table (its own namespace
    in Oracle), DROP [PUBLIC] SYNONYM, and a sequence's MAXVALUE in E notation."""
    out = session.run(
        "ALTER SESSION SET CURRENT_SCHEMA = APPS;\nCREATE TABLE pub_t (n NUMBER);\n"
        "CREATE PUBLIC SYNONYM pub_t FOR apps.pub_t;\nDROP PUBLIC SYNONYM pub_t;\n"
        "CREATE PUBLIC SYNONYM pub_t FOR apps.pub_t;\n"
        "CREATE SYNONYM other_t FOR pub_t;\nDROP SYNONYM other_t;\n"
        "CREATE SEQUENCE big_seq INCREMENT BY 1 START WITH 1 MAXVALUE 1.0E28 NOCYCLE;\n")
    assert out.count("Synonym created.") == 3 and out.count("Synonym dropped.") == 2
    assert "Sequence created." in out
    with pytest.raises(PlsqlError, match="ORA-01434"):
        session.run("DROP SYNONYM other_t;\n")
    with pytest.raises(PlsqlError, match="ORA-01432"):
        session.run("DROP PUBLIC SYNONYM never_made;\n")


def test_drop_synonym_if_exists(session):
    """Oracle 23ai's DROP [PUBLIC] SYNONYM IF EXISTS: IF was read as the name,
    so even a synonym that was there gave ORA-01434. In a script and in
    EXECUTE IMMEDIATE (which sent synonym DDL to the database, knowing none)."""
    out = session.run(
        "CREATE TABLE syn_t (n NUMBER);\nINSERT INTO syn_t VALUES (7);\n"
        "CREATE SYNONYM syn_a FOR syn_t;\nCREATE PUBLIC SYNONYM syn_p FOR syn_t;\n"
        "DROP SYNONYM IF EXISTS syn_a;\nDROP SYNONYM IF EXISTS syn_a;\n"
        "DROP PUBLIC SYNONYM IF EXISTS syn_p;\nDROP PUBLIC SYNONYM IF EXISTS syn_p;\n"
        "DROP SYNONYM IF EXISTS never_made FORCE;\n")
    assert out.count("Synonym dropped.") == 5
    with pytest.raises(PlsqlError):
        session.run("SELECT n FROM syn_a;\n")          # really gone
    session.run("BEGIN\n"
                "  EXECUTE IMMEDIATE 'CREATE SYNONYM syn_d FOR syn_t';\n"
                "  EXECUTE IMMEDIATE 'DROP SYNONYM IF EXISTS syn_d';\n"
                "  EXECUTE IMMEDIATE 'DROP SYNONYM IF EXISTS syn_d';\n"
                "  EXECUTE IMMEDIATE 'DROP PUBLIC SYNONYM IF EXISTS never_made';\n"
                "END;\n/\n")
    with pytest.raises(PlsqlError, match="ORA-01434"):
        session.run("BEGIN EXECUTE IMMEDIATE 'DROP SYNONYM syn_d'; END;\n/\n")


def test_create_synonym_if_not_exists(session):
    """Oracle 23ai's CREATE [PUBLIC] SYNONYM IF NOT EXISTS: IF was read as the
    name and the statement failed to parse. One already there stays as it is;
    a table of that name is still ORA-00955, as without IF NOT EXISTS."""
    session.run("CREATE TABLE syn_one (n NUMBER);\nINSERT INTO syn_one VALUES (7);\n"
                "CREATE TABLE syn_two (n NUMBER);\nINSERT INTO syn_two VALUES (9);\n")
    out = session.run(
        "CREATE SYNONYM IF NOT EXISTS syn_x FOR syn_one;\n"
        "CREATE SYNONYM IF NOT EXISTS syn_x FOR syn_two;\n"
        "CREATE PUBLIC SYNONYM IF NOT EXISTS syn_px FOR syn_one;\n"
        "CREATE PUBLIC SYNONYM IF NOT EXISTS syn_px FOR syn_two;\n"
        "BEGIN EXECUTE IMMEDIATE 'CREATE SYNONYM IF NOT EXISTS syn_x FOR syn_two'; END;\n/\n")
    assert out.count("Synonym created.") == 4
    assert "| 7 |" in session.run("SELECT n FROM syn_x;\n")   # still syn_one
    assert "| 7 |" in session.run("SELECT n FROM syn_px;\n")
    with pytest.raises(PlsqlError, match="ORA-00955"):
        session.run("CREATE SYNONYM IF NOT EXISTS syn_two FOR syn_one;\n")
    with pytest.raises(PlsqlError, match="ORA-00955"):
        session.run("CREATE SYNONYM syn_x FOR syn_two;\n")


def test_storage_words_in_a_view_or_ctas_query_are_columns(session):
    """REVERSE, CACHE and PARALLEL are storage words after a CREATE TABLE's
    column list -- and ordinary column names in the query of a CREATE VIEW or
    CREATE TABLE ... AS, where they were stripped out (``AND reverse = '0'``
    became ``AND = '0'``)."""
    out = session.run(
        "CREATE TABLE flags (cache NUMBER, reverse VARCHAR2(1), parallel NUMBER)"
        " TABLESPACE users PCTFREE 10 NOLOGGING;\n"
        "INSERT INTO flags VALUES (1, '0', 3);\n"
        "CREATE VIEW flags_v (a, b) AS SELECT cache, parallel FROM flags WHERE reverse = '0';\n"
        "CREATE TABLE marks (mark NUMBER);\n"
        "CREATE VIEW flags_v2 AS SELECT cache FROM flags f, marks m"
        " WHERE f.cache = m.mark(+) AND reverse = '0';\n"
        "CREATE TABLE flags_copy NOLOGGING AS SELECT reverse, cache FROM flags;\n")
    assert not any("ERROR" in line for line in out), out
    assert session.value("(SELECT b FROM flags_v)") == "3"
    assert session.value("(SELECT COUNT(*) FROM flags_v2)") == "1"
    assert session.value("(SELECT reverse FROM flags_copy)") == "0"


def test_a_primary_key_takes_the_unique_index_already_there(session):
    """An export makes the index first, then the key of the same name on it:
    Oracle's key adopts the index, enforced -- it was 'recorded ... not
    enforced' here, beside a unique index enforcing it all along."""
    out = session.run("CREATE TABLE keyed (id NUMBER NOT NULL, v VARCHAR2(5));\n"
                      "CREATE UNIQUE INDEX keyed_pk ON keyed (id);\n"
                      "ALTER TABLE keyed ADD (CONSTRAINT keyed_pk PRIMARY KEY (id));\n")
    assert out[-1] == "Table altered.", out
    assert session.value("(SELECT status FROM user_constraints WHERE constraint_name = 'KEYED_PK')") == "ENABLED"
    session.run("INSERT INTO keyed VALUES (1, 'a');\n")
    with pytest.raises(PlsqlError) as caught:
        session.run("INSERT INTO keyed VALUES (1, 'b');\n")
    assert caught.value.code == -1


def test_using_index_storage_inside_the_column_list(session):
    """PRIMARY KEY (id) USING INDEX TABLESPACE t PCTFREE 10 STORAGE (...) in
    the column list: the words went, the storage after them stayed."""
    out = session.run(
        "CREATE TABLE ui (id NUMBER NOT NULL, sex VARCHAR2(1),\n"
        "  CONSTRAINT ui_sex CHECK (sex IN ('M', 'F', NULL)),\n"
        "  CONSTRAINT ui_pk PRIMARY KEY (id)\n"
        "    USING INDEX TABLESPACE idx1 PCTFREE 10 STORAGE ( INITIAL 1M ))\n"
        "  TABLESPACE data1 PCTFREE 10 STORAGE (INITIAL 1M MAXEXTENTS 128) NOCACHE;\n")
    assert out == ["Table created."], out
    # a value outside the list passes: x IN (..., NULL) is NULL, not FALSE
    session.run("INSERT INTO ui VALUES (1, 'X');\n")
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO ui VALUES (1, 'M');\n")
    # the key's index is listed, under the constraint's name
    assert session.value("(SELECT index_name FROM user_indexes WHERE table_name = 'UI')") == "UI_PK"
    assert session.value("(SELECT column_name FROM user_ind_columns WHERE index_name = 'UI_PK')") == "ID"


def test_a_semicolon_ends_a_statement_whose_brackets_do_not_balance(session):
    """SQL*Plus counts no brackets: a ; ending its line ends the statement.
    A column list missing its ")" swallowed the statements after it, and none
    of them said so."""
    with pytest.raises(PlsqlError):
        session.run("CREATE TABLE unclosed (a NUMBER,\n   TABLESPACE t1 STORAGE (INITIAL 1) NOCACHE;\n")
    out = session.run("WHENEVER SQLERROR CONTINUE\n"
                      "CREATE TABLE unclosed (a NUMBER,\n   TABLESPACE t1 STORAGE (INITIAL 1) NOCACHE;\n"
                      "CREATE TABLE after_it (b NUMBER);\n")
    assert out[-1] == "Table created.", out
    assert session.value("(SELECT COUNT(*) FROM user_tables WHERE table_name = 'AFTER_IT')") == "1"


def test_user_objects_lists_indexes_and_sequences(session):
    """Oracle's USER_OBJECTS has a row for every index and sequence too."""
    session.run("SET FEEDBACK OFF\nCREATE TABLE obj_t (id NUMBER PRIMARY KEY, v VARCHAR2(5));\n"
                "CREATE INDEX obj_t_v ON obj_t (v);\nCREATE SEQUENCE obj_seq;\n")
    for view in ("user_objects", "all_objects"):
        assert session.value("(SELECT COUNT(*) FROM %s WHERE object_type = 'INDEX'"
                             " AND object_name = 'OBJ_T_V')" % view) == "1", view
        assert session.value("(SELECT COUNT(*) FROM %s WHERE object_type = 'SEQUENCE'"
                             " AND object_name = 'OBJ_SEQ')" % view) == "1", view


def test_creating_a_table_that_exists_is_ora_00955(session):
    """SQLite's 'table T already exists' came back as ORA-06512."""
    session.run("CREATE TABLE twice (a NUMBER);\n")
    with pytest.raises(PlsqlError) as caught:
        session.run("CREATE TABLE twice (a NUMBER);\n")
    assert caught.value.code == -955


def test_columns_named_like_types(session):
    """A column's name is not its type: a TIMESTAMP, CLOB or BINARY_DOUBLE
    column keeps its name through the type rewrites, in the DDL and in the
    queries that name it; CAST(... AS CLOB) is still a type."""
    out = session.run(
        "CREATE TABLE named_like (timestamp DATE, clob VARCHAR2(5), binary_double NUMBER,"
        " blob NUMBER, d DATE DEFAULT TIMESTAMP '2000-01-01 00:00:00');\n"
        "INSERT INTO named_like (timestamp, clob, binary_double, blob) VALUES (SYSDATE, 'y', 2.5, 7);\n")
    assert not any("ERROR" in line for line in out), out
    assert session.value("(SELECT clob || ' ' || binary_double || ' ' || TO_CHAR(d, 'YYYY')"
                         " FROM named_like WHERE blob = 7)") == "y 2.5 2000"
    assert session.value("(SELECT CAST(clob AS CLOB) FROM named_like)") == "y"


def test_ddl_columns_finds_names_and_types():
    from sqlingpl import ddl_columns
    sql = ("CREATE TABLE t (timestamp DATE, n NUMBER(5) DEFAULT 0, CONSTRAINT pk PRIMARY KEY (n),"
           " t2 TIMESTAMP(3) WITH TIME ZONE)")
    got = [(sql[n[0]:n[1]], sql[t[0]:t[1]] if t else None) for n, t in ddl_columns.columns(sql)]
    assert got == [("timestamp", "DATE"), ("n", "NUMBER(5)"), ("t2", "TIMESTAMP(3) WITH TIME ZONE")]
    sql = "ALTER TABLE t MODIFY (rowid NOT NULL, c VARCHAR2(9))"
    got = [(sql[n[0]:n[1]], sql[t[0]:t[1]] if t else None) for n, t in ddl_columns.columns(sql)]
    assert got == [("rowid", None), ("c", "VARCHAR2(9)")]
    assert ddl_columns.columns("CREATE TABLE c AS SELECT timestamp FROM t") == []


def test_user_synonyms_lists_what_create_synonym_made(session):
    """USER_SYNONYMS was a view of no rows on every engine. A synonym for a
    table (made as a view), for a package (a catalog entry), across schemas
    and through a database link -- each is listed; a public one is in
    ALL_SYNONYMS under PUBLIC; DROP takes the row away."""
    session.run(
        "CREATE TABLE us_emp (id NUMBER);\nCREATE USER us_hr IDENTIFIED BY x;\n"
        "CREATE TABLE us_hr.jobs (id NUMBER);\n"
        "CREATE OR REPLACE PACKAGE us_pkg IS x NUMBER := 1; END;\n/\n"
        "CREATE SYNONYM us_e FOR us_emp;\nCREATE SYNONYM us_j FOR us_hr.jobs;\n"
        "CREATE SYNONYM us_p FOR us_pkg;\nCREATE SYNONYM us_r FOR us_emp@remote_db;\n"
        "CREATE PUBLIC SYNONYM us_pub FOR us_emp;\n")
    rows = session.interp.query(
        "SELECT synonym_name, table_owner, table_name, db_link FROM user_synonyms "
        "WHERE synonym_name LIKE 'US_%' ORDER BY 1")[1]
    me = session.interp.query("SELECT USER FROM dual")[1][0][0].upper()
    assert [tuple(r) for r in rows] == [
        ("US_E", me, "US_EMP", None), ("US_J", "US_HR", "JOBS", None),
        ("US_P", me, "US_PKG", None), ("US_R", me, "US_EMP", "REMOTE_DB")]
    assert [tuple(r) for r in session.interp.query(
        "SELECT owner, table_name FROM all_synonyms WHERE synonym_name = 'US_PUB'")[1]] == [("PUBLIC", "US_EMP")]
    session.run("DROP SYNONYM us_e;\nDROP PUBLIC SYNONYM us_pub;\n")
    assert [r[0] for r in session.interp.query(
        "SELECT synonym_name FROM all_synonyms WHERE synonym_name LIKE 'US_%' ORDER BY 1")[1]] == [
        "US_J", "US_P", "US_R"]

