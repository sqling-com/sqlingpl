"""``ALTER TABLE ... MODIFY``, which is Oracle's and neither engine's.

Every form of it used to come back as a syntax error on the word MODIFY, which
stopped the script that contained it. The one that prompted this was the
ordinary case of giving a column a default after the fact::

    ALTER TABLE orders MODIFY (created DEFAULT SYSDATE)

DuckDB says these things as ALTER COLUMN. SQLite cannot say them at all -- its
ALTER TABLE does RENAME, ADD COLUMN and DROP COLUMN and nothing else -- so the
table is rebuilt from its own stored DDL, which is SQLite's own prescribed
procedure. These tests are written against behaviour rather than against either
translation, so the same file proves both engines.
"""
import pytest

from sqlingpl import PlsqlError


@pytest.fixture
def orders(session):
    session.run(
        "CREATE TABLE orders ("
        " id NUMBER(8) PRIMARY KEY,"
        " nm VARCHAR2(30) NOT NULL,"
        " amt NUMBER(10,2) DEFAULT 0,"
        " note VARCHAR2(10),"
        " created DATE,"
        " CONSTRAINT amt_positive CHECK (amt >= 0));\n"
        "CREATE INDEX orders_nm ON orders (nm);\n"
        "INSERT INTO orders (id, nm, amt) VALUES (1, 'first', 1.5);\n"
        "INSERT INTO orders (id, nm, amt) VALUES (2, 'second', 2.5);\n")
    return session


def count(session, where="1=1"):
    return session.value("(SELECT COUNT(*) FROM orders WHERE %s)" % where)


# ------------------------------------------------------- adding a default

def test_a_default_added_afterwards_applies_to_later_rows(orders):
    """The statement this was all for."""
    orders.run("ALTER TABLE orders MODIFY (created DEFAULT SYSDATE);\n")
    orders.run("INSERT INTO orders (id, nm) VALUES (3, 'third');\n")
    assert count(orders, "id = 3 AND created IS NOT NULL") == "1"


def test_rows_already_there_keep_their_nulls(orders):
    """A default is consulted on insert. Backfilling the existing rows would be
    a data change nobody asked for."""
    orders.run("ALTER TABLE orders MODIFY (created DEFAULT SYSDATE);\n")
    assert count(orders, "created IS NULL") == "2"


def test_a_literal_default_works_too(orders):
    orders.run("ALTER TABLE orders MODIFY (note DEFAULT 'none');\n")
    orders.run("INSERT INTO orders (id, nm) VALUES (3, 'third');\n")
    assert orders.value("(SELECT note FROM orders WHERE id = 3)") == "none"


def test_default_null_removes_a_default(orders):
    """Which is what Oracle's DEFAULT NULL means."""
    orders.run("ALTER TABLE orders MODIFY (amt DEFAULT NULL);\n")
    orders.run("INSERT INTO orders (id, nm) VALUES (3, 'third');\n")
    assert count(orders, "id = 3 AND amt IS NULL") == "1"


def test_a_default_can_be_replaced(orders):
    orders.run("ALTER TABLE orders MODIFY (amt DEFAULT 99);\n")
    orders.run("INSERT INTO orders (id, nm) VALUES (3, 'third');\n")
    assert orders.value("(SELECT amt FROM orders WHERE id = 3)") == "99"


# ----------------------------------------------------------- other changes

def test_a_type_can_be_widened(orders):
    orders.run("ALTER TABLE orders MODIFY (amt NUMBER(12,4));\n")
    orders.run("INSERT INTO orders (id, nm, amt) VALUES (3, 'third', 7.25);\n")
    assert orders.value("(SELECT amt FROM orders WHERE id = 3)") == "7.25"


def test_not_null_can_be_added(orders):
    """Once the column has no nulls left in it. Adding a DEFAULT in the same
    breath does not backfill the existing rows -- Oracle does that for ADD, not
    for MODIFY -- so they are filled in first."""
    orders.run("UPDATE orders SET note = 'x';\n")
    orders.run("ALTER TABLE orders MODIFY (note VARCHAR2(10) DEFAULT 'x' NOT NULL);\n")
    with pytest.raises(PlsqlError):
        orders.run("INSERT INTO orders (id, nm, note) VALUES (3, 'third', NULL);\n")


def test_not_null_is_refused_when_the_column_holds_nulls(orders):
    """Oracle's ORA-02296, and the reason for it: the rows already there would
    break the constraint being asked for."""
    with pytest.raises(PlsqlError) as caught:
        orders.run("ALTER TABLE orders MODIFY (note NOT NULL);\n")
    assert caught.value.code == -2296 and str(caught.value).startswith("ORA-02296")


def test_not_null_can_be_dropped(orders):
    orders.run("ALTER TABLE orders MODIFY (nm NULL);\n")
    orders.run("INSERT INTO orders (id, nm) VALUES (3, NULL);\n")
    assert count(orders, "nm IS NULL") == "1"


def test_several_columns_in_one_statement(orders):
    orders.run("ALTER TABLE orders MODIFY (amt NUMBER(14,2), note DEFAULT 'set');\n")
    orders.run("INSERT INTO orders (id, nm) VALUES (3, 'third');\n")
    assert orders.value("(SELECT note FROM orders WHERE id = 3)") == "set"


def test_one_column_without_brackets(orders):
    """Oracle takes a single column either way."""
    orders.run("ALTER TABLE orders MODIFY note DEFAULT 'bare';\n")
    orders.run("INSERT INTO orders (id, nm) VALUES (3, 'third');\n")
    assert orders.value("(SELECT note FROM orders WHERE id = 3)") == "bare"


# ------------------------------------------- what the table keeps regardless

def test_the_rows_survive(orders):
    orders.run("ALTER TABLE orders MODIFY (note VARCHAR2(40));\n")
    assert count(orders) == "2"
    assert orders.value("(SELECT SUM(amt) FROM orders)") == "4"


def test_the_other_columns_keep_their_defaults(orders):
    """Rebuilding must carry over everything the statement did not mention."""
    orders.run("ALTER TABLE orders MODIFY (note VARCHAR2(40));\n")
    orders.run("INSERT INTO orders (id, nm) VALUES (3, 'third');\n")
    assert orders.value("(SELECT amt FROM orders WHERE id = 3)") == "0"


def test_a_check_constraint_is_still_enforced(orders):
    orders.run("ALTER TABLE orders MODIFY (note VARCHAR2(40));\n")
    with pytest.raises(PlsqlError):
        orders.run("INSERT INTO orders (id, nm, amt) VALUES (3, 'third', -5);\n")


def test_the_primary_key_is_still_enforced(orders):
    orders.run("ALTER TABLE orders MODIFY (note VARCHAR2(40));\n")
    with pytest.raises(PlsqlError):
        orders.run("INSERT INTO orders (id, nm) VALUES (1, 'duplicate');\n")


def test_an_index_survives(orders):
    """Dropped with the table on one engine and in the way of the ALTER on the
    other, so both have to put it back."""
    orders.run("ALTER TABLE orders MODIFY (note VARCHAR2(40));\n")
    names = orders.value(
        "(SELECT COUNT(*) FROM USER_INDEXES WHERE UPPER(INDEX_NAME) = 'ORDERS_NM')")
    assert names == "1"


# ------------------------------------------------------- what it will not do

def test_a_column_that_is_not_there_is_reported_as_such(orders):
    """Named before anything is changed, so the answer is the same on both
    engines and no table is left half-built."""
    with pytest.raises(PlsqlError) as caught:
        orders.run("ALTER TABLE orders MODIFY (nosuch NUMBER);\n")
    assert caught.value.code == 904


def test_modifying_a_constraint_is_refused_by_name(orders):
    with pytest.raises(PlsqlError) as caught:
        orders.run("ALTER TABLE orders MODIFY CONSTRAINT amt_positive ENABLE;\n")
    assert "CONSTRAINT" in str(caught.value)


def test_modifying_lob_storage_is_storage_and_accepted(orders):
    """Refused by name until 2026-12-21; an export's MODIFY LOB (col) (CACHE) stopped
    the script.  It is where the LOB's bytes live, as the CREATE's LOB clause is."""
    orders.run("ALTER TABLE orders MODIFY LOB (note) (CACHE);\n")
    orders.run("INSERT INTO orders (id, nm) VALUES (3, 'third');\n")
    assert orders.value("(SELECT nm FROM orders WHERE id = 3)") == "third"


def test_a_failed_modify_leaves_the_table_usable(orders):
    """The rebuild stages a table of its own. One left behind made every later
    MODIFY on the same table fail with "already exists" and blame its own
    CREATE for the first one's mistake."""
    with pytest.raises(PlsqlError):
        orders.run("ALTER TABLE orders MODIFY (note NOT NULL);\n")
    orders.run("ALTER TABLE orders MODIFY (note DEFAULT 'after');\n")
    orders.run("INSERT INTO orders (id, nm) VALUES (3, 'third');\n")
    assert orders.value("(SELECT note FROM orders WHERE id = 3)") == "after"
    assert count(orders) == "3"


def test_a_check_added_later_is_enforced_and_can_be_dropped():
    """SQLite cannot add a CHECK to a table that exists; the table is rebuilt
    with it.  Rows that already break it: ORA-02293, as Oracle refuses."""
    from sqlingpl import Interpreter
    i = Interpreter(capture_output=True)
    i.run_source("CREATE TABLE emp (id NUMBER, sal NUMBER);\nINSERT INTO emp VALUES (1, 10);\n"
                 "ALTER TABLE emp ADD CONSTRAINT emp_sal_ck CHECK (sal >= 0);\n")
    with pytest.raises(PlsqlError, match="ORA-02290"):
        i.run_source("INSERT INTO emp VALUES (2, -5);\n")
    with pytest.raises(PlsqlError, match="ORA-02293"):
        i.run_source("ALTER TABLE emp ADD CONSTRAINT emp_big CHECK (sal > 100);\n")
    i.run_source("ALTER TABLE emp DROP CONSTRAINT emp_sal_ck;\nINSERT INTO emp VALUES (3, -7);\n")
    assert i.query("SELECT COUNT(*) FROM emp")[1] == [(2,)]


def test_a_parent_table_can_be_modified_and_its_children_still_checked():
    from sqlingpl import Interpreter
    i = Interpreter(capture_output=True)
    i.run_source("CREATE TABLE p (id NUMBER PRIMARY KEY, name VARCHAR2(5));\n"
                 "CREATE TABLE c (pid NUMBER REFERENCES p(id));\nINSERT INTO p VALUES (1, 'a');\n"
                 "INSERT INTO c VALUES (1);\nALTER TABLE p MODIFY name VARCHAR2(30);\n")
    with pytest.raises(PlsqlError, match="ORA-02291"):
        i.run_source("INSERT INTO c VALUES (77);\n")


def test_oracle_s_other_ways_of_dropping_columns():
    from sqlingpl import Interpreter
    i = Interpreter(capture_output=True)
    i.run_source("CREATE TABLE t (a NUMBER, b NUMBER, c NUMBER, d NUMBER, e NUMBER, f NUMBER);\n"
                 "ALTER TABLE t DROP (a, b);\nALTER TABLE t SET UNUSED (c);\nALTER TABLE t SET UNUSED COLUMN f;\n"
                 "ALTER TABLE t DROP COLUMN d CASCADE CONSTRAINTS;\nALTER TABLE t DROP UNUSED COLUMNS;\n"
                 "ALTER TABLE t RENAME COLUMN e TO new_e;\n")
    assert i.query("SELECT * FROM t")[0] == ["new_e"]


# ------------------------------------- a view over a dropped table elsewhere

def test_drop_and_rename_column_with_a_broken_view_in_the_schema(session):
    """SQLite checks every view on DROP / RENAME COLUMN and refused them all
    while any view read a table that had been dropped (Oracle only marks that
    view INVALID).  The broken view comes back as it was."""
    out = session.run(
        "CREATE TABLE kept (gone_col VARCHAR2(1), a NUMBER);\n"
        "CREATE TABLE dropped_later (b NUMBER);\n"
        "CREATE VIEW reads_dropped AS SELECT b FROM dropped_later;\n"
        "CREATE VIEW reads_kept AS SELECT a FROM kept;\n"
        "DROP TABLE dropped_later;\n"
        "ALTER TABLE kept DROP COLUMN gone_col;\n"
        "ALTER TABLE kept ADD (q NUMBER);\n"
        "ALTER TABLE kept RENAME COLUMN q TO r;\n"
        "CREATE TABLE dropped_later (b NUMBER);\n"
        "INSERT INTO dropped_later VALUES (4);\n"
        "INSERT INTO kept (a, r) VALUES (1, 2);\n")
    assert not any("ERROR" in line for line in out), out
    assert session.value("(SELECT b FROM reads_dropped)") == "4"
    assert session.value("(SELECT a FROM reads_kept)") == "1"
