"""PL/SQL names inside static SQL, from a corpus of 2000s application code.

Each was a wrong rewrite: a column alias spelled like a variable became a
bind (``SELECT d AS v ... INTO v`` -> ``AS ?``), ``rec.inner.field`` was
refused, ``INSERT INTO t alias`` reached the engine as written -- and in the
compile check, ``pkg.f(...)`` was bound as if it were ``pkg.var``.
"""
import pytest

from sqlingpl import PlsqlError
from sqlingpl.check import check_source


@pytest.fixture
def acts(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE acts (id NUMBER, descr VARCHAR2(10));\n"
                "INSERT INTO acts VALUES (1, 'one');\n")
    return session


def test_an_alias_spelled_like_a_variable(acts):
    acts.run("CREATE OR REPLACE FUNCTION act_desc(aid NUMBER) RETURN VARCHAR2 IS\n"
             "  descx VARCHAR2(10);\n"
             "  CURSOR c IS SELECT descr AS descx FROM acts WHERE id = aid;\n"
             "BEGIN OPEN c; FETCH c INTO descx; CLOSE c; RETURN descx; END;\n/\n")
    assert acts.value("act_desc(1)") == "one"


def test_insert_into_a_table_with_an_alias(acts):
    acts.run("INSERT INTO acts p (p.id, descr) VALUES (2, 'two');\n"
             "INSERT INTO acts q VALUES (3, 'three');\n"
             "INSERT INTO acts r (SELECT 4, 'four' FROM dual);\n"
             "INSERT INTO acts s (id, descr) SELECT 5, 'five' FROM dual;\n"
             "BEGIN INSERT INTO acts t (t.id, t.descr) VALUES (6, 'six'); END;\n/\n")
    assert acts.value("(SELECT COUNT(*) FROM acts)") == "6"


def test_a_field_of_a_record_in_a_record(acts):
    out = acts.block(
        "r.i.x := 'one';\n"
        "SELECT COUNT(*) INTO n FROM acts WHERE descr = r.i.x;\n"
        "INSERT INTO acts VALUES (2, r.i.x);\n"
        "DBMS_OUTPUT.PUT_LINE(n);",
        "TYPE inner_t IS RECORD (x VARCHAR2(10));\n"
        "TYPE outer_t IS RECORD (i inner_t, y NUMBER);\n"
        "r outer_t; n NUMBER;")
    assert out == ["1"]
    assert acts.value("(SELECT COUNT(*) FROM acts WHERE descr = 'one')") == "2"


def test_a_reference_to_a_column_with_no_key(session):
    """SQLite takes REFERENCES to a column with no primary or unique key, then
    refuses every write to the child: Oracle's ORA-02270 says what is wrong."""
    session.run("CREATE TABLE par (id NUMBER);\nCREATE TABLE chi (pid NUMBER REFERENCES par (id));\n")
    with pytest.raises(PlsqlError) as caught:
        session.run("INSERT INTO chi VALUES (1);\n")
    assert caught.value.code == -2270


def test_a_labelled_anonymous_block(session):
    out = session.run("<<lbl>> DECLARE v VARCHAR2(5) := 'A';\n"
                      "BEGIN DBMS_OUTPUT.PUT_LINE(lbl.v); END;\n/\n")
    assert out == ["A"]


# -------------------------------------------------------------- the check

def test_the_check_calls_a_package_function_in_sql(acts):
    acts.run("CREATE OR REPLACE PACKAGE mutil AS FUNCTION up(s VARCHAR2) RETURN VARCHAR2;"
             " v VARCHAR2(5) := 'one'; END;\n/\n"
             "CREATE OR REPLACE PACKAGE BODY mutil AS FUNCTION up(s VARCHAR2) RETURN VARCHAR2 IS"
             " BEGIN RETURN UPPER(s); END; END;\n/\n")
    found = check_source(acts.interp,
                         "DECLARE n NUMBER; BEGIN\n"
                         "SELECT COUNT(*) INTO n FROM acts GROUP BY mutil.up(descr);\n"
                         "SELECT COUNT(*) INTO n FROM acts WHERE descr = mutil.v;\n"
                         "END;")
    assert [str(d) for d in found] == []


def test_the_check_knows_qualified_parameters_and_labels(acts):
    acts.run("CREATE OR REPLACE PROCEDURE qualp(descr VARCHAR2) IS n NUMBER;\n"
             "BEGIN SELECT COUNT(*) INTO n FROM acts WHERE acts.descr = qualp.descr; END;\n/\n")
    _kind, source = acts.interp.catalog.load_any("QUALP")
    assert [str(d) for d in check_source(acts.interp, source)] == []
    found = check_source(acts.interp, "<<lbl>> DECLARE d VARCHAR2(5); n NUMBER;\n"
                                      "BEGIN SELECT COUNT(*) INTO n FROM acts WHERE descr = lbl.d; END;")
    assert [str(d) for d in found] == []


def test_the_insert_column_list_holds_columns_only(session):
    """A name in the column list is a column even when the table lacks it and
    a variable has that name: ORA-00904 then, not a bind and a syntax error."""
    session.run("CREATE TABLE recon (a NUMBER, b NUMBER);\n")
    out = session.block(
        "INSERT INTO recon (a, b) VALUES (a, c);\n"
        "BEGIN INSERT INTO recon (a, c) VALUES (a, c);\n"
        "EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE(SQLCODE); END;",
        "a NUMBER := 1; c NUMBER := 2;")
    assert out == ["-904"]
    assert session.value("(SELECT b FROM recon)") == "2"
