"""Updatable views: INSERT / UPDATE / DELETE route to the base table.

Oracle treats a view that is a flat projection off a single table as
"key-preserved" and silently routes writes through it.  SQLite and
Postgres refuse the write unless an INSTEAD OF trigger carries it,
so sqlingpl rewrites the statement onto the base before it lands.
"""

import pytest

from sqlingpl import PlsqlError


def cells(rows):
    return "\n".join(line for line in rows if line.startswith("|"))


# ------------------------------------------------------------- insert

def test_insert_into_a_simple_view_lands_in_the_base(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id NUMBER, name VARCHAR2(10));\n"
                "CREATE VIEW v AS SELECT id, name FROM t;\n"
                "INSERT INTO v VALUES (1, 'alice');\n"
                "INSERT INTO v (id, name) VALUES (2, 'bob');\n")
    assert "| 2" in cells(session.run("SELECT COUNT(*) FROM t;\n"))


def test_virtual_null_column_in_view_is_dropped_from_the_insert(session):
    """``null AS city`` has no base column; an INSERT may list it as
    long as the value supplied is NULL, which Oracle silently drops."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id NUMBER, name VARCHAR2(10));\n"
                "CREATE VIEW v (id, name, city) AS\n"
                "  SELECT id, name, NULL FROM t;\n"
                "INSERT INTO v (id, name, city) VALUES (1, 'alice', NULL);\n")
    assert "alice" in cells(session.run("SELECT * FROM t;\n"))


def test_virtual_column_rejects_non_null_insert(session):
    """A value for a NULL-mapped column has nowhere to land -- the view
    has no column there to carry it."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id NUMBER, name VARCHAR2(10));\n"
                "CREATE VIEW v (id, name, city) AS\n"
                "  SELECT id, name, NULL FROM t;\n")
    with pytest.raises(PlsqlError) as caught:
        session.run("INSERT INTO v (id, name, city) VALUES (1, 'a', 'NYC');\n")
    assert caught.value.code == -1733


# ------------------------------------------------------------- update

def test_update_through_a_view_rewrites_to_the_base(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id NUMBER, name VARCHAR2(10));\n"
                "INSERT INTO t VALUES (1, 'alice');\n"
                "INSERT INTO t VALUES (2, 'bob');\n"
                "CREATE VIEW v AS SELECT id, name FROM t;\n"
                "UPDATE v SET name = 'ALICE' WHERE id = 1;\n")
    assert "ALICE" in cells(session.run(
        "SELECT name FROM t WHERE id = 1;\n"))


def test_views_where_clause_narrows_an_update(session):
    """A view with WHERE id > 1 may be UPDATE'd, but the WHERE on it
    AND-combines with the view's filter -- a row with id=1 cannot be
    reached through the view even if the UPDATE's own predicate matches."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id NUMBER, name VARCHAR2(10));\n"
                "INSERT INTO t VALUES (1, 'first');\n"
                "INSERT INTO t VALUES (2, 'second');\n"
                "CREATE VIEW v AS SELECT id, name FROM t WHERE id > 1;\n"
                "UPDATE v SET name = 'TOUCHED';\n")
    text = cells(session.run("SELECT id, name FROM t ORDER BY id;\n"))
    assert "first" in text                            # id=1 untouched
    assert "TOUCHED" in text                          # id=2 updated


# ------------------------------------------------------------- delete

def test_delete_from_a_view_hits_the_base_table(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (id NUMBER);\n"
                "INSERT INTO t VALUES (1);\n"
                "INSERT INTO t VALUES (2);\n"
                "CREATE VIEW v AS SELECT id FROM t;\n"
                "DELETE FROM v WHERE id = 1;\n")
    assert "| 1" in cells(session.run("SELECT COUNT(*) FROM t;\n"))


# -------------------------------------------- views that are not simple

def test_an_aggregate_view_is_still_read_only(session):
    """GROUP BY makes a view non-updatable in Oracle too."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (dept VARCHAR2(5), amt NUMBER);\n"
                "INSERT INTO t VALUES ('A', 10);\n"
                "CREATE VIEW v AS\n"
                "  SELECT dept, SUM(amt) AS total FROM t GROUP BY dept;\n")
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO v VALUES ('A', 5);\n")


def test_a_two_table_view_is_still_read_only(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t1 (id NUMBER, name VARCHAR2(10));\n"
                "CREATE TABLE t2 (id NUMBER, note VARCHAR2(10));\n"
                "CREATE VIEW v AS\n"
                "  SELECT t1.id, t1.name, t2.note FROM t1 JOIN t2 ON t1.id = t2.id;\n")
    with pytest.raises(PlsqlError):
        session.run("INSERT INTO v (id, name, note) VALUES (1, 'a', 'b');\n")


# ---------------------------------------- the shape from an Oracle export

def test_oracle_export_shape_with_quoted_names_and_force(session):
    """The pattern that prompted this work: a FORCE view projecting most
    columns straight through plus some ``NULL AS alias`` virtuals, the
    exported INSERTs then listing every view column with NULL values
    for the virtuals -- which Oracle silently drops.
    """
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE student (student_id NUMBER, first_name VARCHAR2(25),\n"
        "   last_name VARCHAR2(25), employer VARCHAR2(50));\n"
        'CREATE OR REPLACE FORCE VIEW "V_STUDENT"\n'
        '  ("STUDENT_ID","FIRST_NAME","LAST_NAME","CITY","STATE","EMPLOYER") AS\n'
        "  SELECT student.student_id AS student_id,\n"
        "         student.first_name AS first_name,\n"
        "         student.last_name AS last_name,\n"
        "         null AS city,\n"
        "         null AS state,\n"
        "         student.employer AS employer\n"
        "    FROM student student;\n"
        "Insert into V_STUDENT (STUDENT_ID, FIRST_NAME, LAST_NAME, CITY, STATE,"
        " EMPLOYER) VALUES (217, 'Jeffrey', 'Citron', null, null, 'ACME');\n")
    text = cells(session.run(
        "SELECT student_id, first_name, employer FROM student;\n"))
    assert "Jeffrey" in text and "ACME" in text
