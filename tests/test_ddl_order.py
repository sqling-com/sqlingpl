"""Columns and out-of-line constraints, in the order SQLite insists on.

Oracle takes them in any order and hand-written DDL interleaves them -- a
column, the constraint that belongs to it, the next column. SQLite's grammar
stops at the first column that follows a constraint, and takes the rest of the
script with it. Oracle allows the interleaving and so does DuckDB, so there is
no engine on the other side of this trade.

What the reordering must not do is move a *column*. A column can carry a
named constraint of its own, so "the lines starting with CONSTRAINT" is the
wrong rule; misreading one would change the shape of the table while the
statement still ran.
"""

import pytest

from sqlingpl.errors import PlsqlError
from sqlingpl import ddl_order


INTERLEAVED = """CREATE TABLE contacts (
  Name VARCHAR2(40),
  WorkPhone VARCHAR2(10) NOT NULL,
  CONSTRAINT wtel_length CHECK (LENGTH(WorkPhone) = 10),
  HomePhone VARCHAR2(10) NOT NULL,
  CONSTRAINT htel_length CHECK (LENGTH(HomePhone) = 10)
);
"""


def columns_of(session, table):
    rows = [line for line in session.run(
        "SELECT column_name FROM user_tab_columns"
        " WHERE table_name = '%s' ORDER BY column_id;\n" % table)
        if line.startswith("|")][1:]
    return [line.split("|")[1].strip() for line in rows]


# ----------------------------------------------------------- the statement

def test_a_column_after_a_constraint_runs(session):
    """The reported case, which used to be a syntax error at HomePhone."""
    session.run("SET FEEDBACK OFF\n" + INTERLEAVED)
    assert columns_of(session, "CONTACTS") == ["NAME", "WORKPHONE", "HOMEPHONE"]


def test_the_columns_keep_their_order(session):
    """Constraint order carries no meaning; column order does."""
    session.run("SET FEEDBACK OFF\nCREATE TABLE ordered (\n"
                "  c NUMBER,\n  CONSTRAINT o_ck CHECK (c > 0),\n"
                "  a NUMBER,\n  b NUMBER\n);\n")
    assert columns_of(session, "ORDERED") == ["C", "A", "B"]


def test_a_moved_check_still_enforces(session):
    session.run("SET FEEDBACK OFF\n" + INTERLEAVED)
    session.run("INSERT INTO contacts VALUES ('A','0123456789','9876543210');\n")
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO contacts VALUES ('B','123','9876543210');\n")


def test_the_second_moved_check_enforces_too(session):
    """Both constraints move, and both still belong to the column they name."""
    session.run("SET FEEDBACK OFF\n" + INTERLEAVED)
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO contacts VALUES ('C','0123456789','55');\n")


def test_an_inline_not_null_survives_the_move(session):
    session.run("SET FEEDBACK OFF\n" + INTERLEAVED)
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO contacts VALUES ('D',NULL,'9876543210');\n")


def test_a_primary_key_in_the_middle(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE pk_mid (\n"
                "  id NUMBER,\n  CONSTRAINT pk_mid_pk PRIMARY KEY (id),\n"
                "  name VARCHAR2(20)\n);\n")
    session.run("INSERT INTO pk_mid VALUES (1, 'x');\n")
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO pk_mid VALUES (1, 'y');\n")


def test_a_foreign_key_in_the_middle(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE parent (id NUMBER PRIMARY KEY);\n"
                "CREATE TABLE child (\n"
                "  id NUMBER,\n"
                "  CONSTRAINT child_fk FOREIGN KEY (id) REFERENCES parent (id),\n"
                "  note VARCHAR2(20)\n);\n")
    assert columns_of(session, "CHILD") == ["ID", "NOTE"]


def test_a_column_carrying_a_named_constraint_stays_put(session):
    """`id NUMBER CONSTRAINT t_pk PRIMARY KEY` is a column. Read as a table
    constraint it would be moved to the end, and the table would come out
    with its columns in a different order than it was written with."""
    session.run("SET FEEDBACK OFF\nCREATE TABLE inline_c (\n"
                "  id NUMBER CONSTRAINT inline_pk PRIMARY KEY,\n"
                "  CONSTRAINT inline_ck CHECK (id > 0),\n"
                "  name VARCHAR2(20) CONSTRAINT inline_nn NOT NULL\n);\n")
    assert columns_of(session, "INLINE_C") == ["ID", "NAME"]


def test_a_check_with_commas_of_its_own(session):
    """`CHECK (x IN (1, 2, 3))` is one piece, not three."""
    session.run("SET FEEDBACK OFF\nCREATE TABLE commas (\n"
                "  kind NUMBER,\n"
                "  CONSTRAINT commas_ck CHECK (kind IN (1, 2, 3)),\n"
                "  amount NUMBER(10,2)\n);\n")
    assert columns_of(session, "COMMAS") == ["KIND", "AMOUNT"]
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO commas VALUES (9, 1);\n")


def test_three_tables_in_one_script(session):
    """The script this came from: each table interleaved, and a foreign key
    across them. The point is that one bad statement no longer takes the
    rest with it."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE a (\n  id NUMBER,\n"
                "  CONSTRAINT a_pk PRIMARY KEY (id),\n  label VARCHAR2(10)\n);\n"
                "CREATE TABLE b (\n  id NUMBER,\n"
                "  CONSTRAINT b_ck CHECK (id > 0),\n  a_id NUMBER,\n"
                "  CONSTRAINT b_fk FOREIGN KEY (a_id) REFERENCES a (id)\n);\n"
                "CREATE TABLE c (\n  id NUMBER,\n"
                "  CONSTRAINT c_pk PRIMARY KEY (id),\n  note VARCHAR2(10)\n);\n")
    assert columns_of(session, "A") == ["ID", "LABEL"]
    assert columns_of(session, "B") == ["ID", "A_ID"]
    assert columns_of(session, "C") == ["ID", "NOTE"]


# --------------------------------------------------- what is left untouched

def test_a_body_already_in_order_is_not_rewritten():
    sql = ("CREATE TABLE t (id NUMBER, name VARCHAR2(9),"
           " CONSTRAINT t_pk PRIMARY KEY (id))")
    assert ddl_order.reorder(sql) == sql


def test_a_body_with_no_constraints_is_not_rewritten():
    sql = "CREATE TABLE t (a NUMBER(10,2), b VARCHAR2(9))"
    assert ddl_order.reorder(sql) == sql


def test_a_body_of_nothing_but_constraints_is_not_rewritten():
    sql = "CREATE TABLE t (CONSTRAINT a CHECK (1 = 1), CONSTRAINT b CHECK (2 = 2))"
    assert ddl_order.reorder(sql) == sql


def test_create_table_as_select_is_not_touched():
    sql = "CREATE TABLE t AS SELECT a, b FROM other"
    assert ddl_order.reorder(sql) == sql


def test_a_statement_that_is_not_a_create_table_is_not_touched():
    for sql in ("SELECT a, b FROM t WHERE x = 1",
                "INSERT INTO t (a, b) VALUES (1, 2)",
                "UPDATE t SET a = 1, b = 2"):
        assert ddl_order.reorder(sql) == sql


def test_a_comma_in_a_literal_does_not_split_a_piece():
    sql = ("CREATE TABLE t (a VARCHAR2(9) DEFAULT 'x,y',"
           " CONSTRAINT t_ck CHECK (a <> 'p,q'), b NUMBER)")
    out = ddl_order.reorder(sql)
    assert "'x,y'" in out and "'p,q'" in out
    assert out.index("b NUMBER") < out.index("CONSTRAINT t_ck")


def test_the_reorder_is_idempotent():
    once = ddl_order.reorder(
        "CREATE TABLE t (a NUMBER, CONSTRAINT t_ck CHECK (a > 0), b NUMBER)")
    assert ddl_order.reorder(once) == once
