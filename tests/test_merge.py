"""MERGE, which is decomposed into the UPDATE and INSERT it stands for.

DuckDB has a MERGE and SQLite has none, but even DuckDB's differs from
Oracle's in four places -- a qualified column on the left of SET, the WHERE
that filters a clause, the DELETE sub-clause, and the ON condition's
parentheses -- so both engines take the same decomposition rather than one
being trusted to be close enough.  These run against whichever engine the
suite is pointed at, so they pin both.
"""

import pytest

from sqlingpl.errors import PlsqlError

SCHEMA = ("SET FEEDBACK OFF\n"
          "CREATE TABLE tgt (id NUMBER, name VARCHAR2(10), n NUMBER);\n"
          "CREATE TABLE src (id NUMBER, name VARCHAR2(10), n NUMBER);\n"
          "INSERT INTO tgt VALUES (1, 'old', 10);\n"
          "INSERT INTO tgt VALUES (2, 'keep', 20);\n"
          "INSERT INTO src VALUES (1, 'new', 11);\n"
          "INSERT INTO src VALUES (3, 'add', 33);\nCOMMIT;\n")


@pytest.fixture
def merged(session):
    session.run(SCHEMA)
    return session


def contents(session):
    """Every row of tgt as 'id:name:n', in id order.

    The columns are selected apart and joined here rather than concatenated
    in SQL: DuckDB types NUMBER as DECIMAL(18,10), so ``id || ':'`` would
    render 1 as 1.0000000000 and the expectations would stop matching on one
    engine for a reason that has nothing to do with MERGE.
    """
    rows = [line for line in
            session.run("SELECT id, name, n FROM tgt ORDER BY id;\n")
            if line.startswith("|")][1:]
    return [":".join(cell.strip() for cell in line.strip("| ").split("|"))
            for line in rows]


# ---------------------------------------------------------------------------
# The shapes Oracle writes
# ---------------------------------------------------------------------------

def test_update_and_insert_together(merged):
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN MATCHED THEN UPDATE SET t.name = s.name\n"
               "  WHEN NOT MATCHED THEN INSERT (id, name, n)"
               " VALUES (s.id, s.name, s.n);\n")
    assert contents(merged) == ["1:new:10", "2:keep:20", "3:add:33"]


def test_update_alone_inserts_nothing(merged):
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN MATCHED THEN UPDATE SET t.name = s.name, t.n = s.n;\n")
    assert contents(merged) == ["1:new:11", "2:keep:20"]


def test_insert_alone_updates_nothing(merged):
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN NOT MATCHED THEN INSERT (id, name, n)"
               " VALUES (s.id, s.name, s.n);\n")
    assert contents(merged) == ["1:old:10", "2:keep:20", "3:add:33"]


def test_the_clauses_may_come_in_either_order(merged):
    """Oracle takes NOT MATCHED first; the meaning does not change."""
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN NOT MATCHED THEN INSERT (id, name, n)"
               " VALUES (s.id, s.name, s.n)\n"
               "  WHEN MATCHED THEN UPDATE SET t.name = s.name;\n")
    assert contents(merged) == ["1:new:10", "2:keep:20", "3:add:33"]


def test_aliases_are_optional(merged):
    merged.run("MERGE INTO tgt USING src ON (tgt.id = src.id)\n"
               "  WHEN MATCHED THEN UPDATE SET name = src.name;\n")
    assert contents(merged) == ["1:new:10", "2:keep:20"]


def test_the_on_condition_need_not_be_bracketed(merged):
    """Oracle brackets it; plenty of hand-written SQL does not."""
    merged.run("MERGE INTO tgt t USING src s ON t.id = s.id\n"
               "  WHEN MATCHED THEN UPDATE SET t.name = s.name;\n")
    assert contents(merged) == ["1:new:10", "2:keep:20"]


def test_the_source_may_be_a_subquery(merged):
    merged.run("MERGE INTO tgt t"
               " USING (SELECT id, UPPER(name) AS name FROM src) s"
               " ON (t.id = s.id)\n"
               "  WHEN MATCHED THEN UPDATE SET t.name = s.name;\n")
    assert contents(merged) == ["1:NEW:10", "2:keep:20"]


def test_an_insert_without_a_column_list(merged):
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN NOT MATCHED THEN INSERT VALUES (s.id, s.name, s.n);\n")
    assert contents(merged) == ["1:old:10", "2:keep:20", "3:add:33"]


def test_the_set_column_may_be_unqualified(merged):
    """Both spellings are Oracle; only the qualified one needs rewriting."""
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN MATCHED THEN UPDATE SET name = s.name;\n")
    assert contents(merged) == ["1:new:10", "2:keep:20"]


# ---------------------------------------------------------------------------
# Filters on a clause
# ---------------------------------------------------------------------------

def test_a_where_on_the_update_clause(merged):
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN MATCHED THEN UPDATE SET t.name = s.name"
               " WHERE s.n > 100;\n")
    assert contents(merged) == ["1:old:10", "2:keep:20"]


def test_a_where_on_the_insert_clause(merged):
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN NOT MATCHED THEN INSERT (id, name, n)"
               " VALUES (s.id, s.name, s.n) WHERE s.n > 100;\n")
    assert contents(merged) == ["1:old:10", "2:keep:20"]


def test_an_and_on_the_when_is_taken_too(merged):
    """Not Oracle's spelling, but it is standard SQL and DuckDB's."""
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN MATCHED AND s.n > 100 THEN UPDATE SET t.name = s.name;\n")
    assert contents(merged) == ["1:old:10", "2:keep:20"]


# ---------------------------------------------------------------------------
# Parsing hazards
# ---------------------------------------------------------------------------

def test_a_case_expression_is_not_a_clause_boundary(merged):
    """A CASE's WHEN sits at bracket depth 0, exactly like a clause's."""
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN MATCHED THEN UPDATE SET t.name ="
               " CASE WHEN s.n > 10 THEN 'big'"
               " WHEN s.n > 5 THEN 'mid' ELSE 'small' END;\n")
    assert contents(merged) == ["1:big:10", "2:keep:20"]


def test_a_string_is_not_read_as_syntax(merged):
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN MATCHED THEN UPDATE SET t.name = 'WHEN';\n")
    assert contents(merged) == ["1:WHEN:10", "2:keep:20"]


def test_the_rowcount_counts_both_halves(merged):
    """Oracle reports every row a MERGE touched, updated and inserted."""
    out = merged.run(
        "SET FEEDBACK ON\n"
        "MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
        "  WHEN MATCHED THEN UPDATE SET t.name = s.name\n"
        "  WHEN NOT MATCHED THEN INSERT (id, name, n)"
        " VALUES (s.id, s.name, s.n);\n")
    assert any("2 rows merged" in line for line in out), out


def test_sql_rowcount_sees_it_from_plsql(merged):
    out = merged.run("SET SERVEROUTPUT ON\n"
                     "BEGIN\n"
                     "  MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
                     "    WHEN MATCHED THEN UPDATE SET t.name = s.name;\n"
                     "  DBMS_OUTPUT.PUT_LINE('merged ' || SQL%ROWCOUNT);\n"
                     "END;\n/\n")
    assert "merged 1" in out


def test_a_plsql_variable_binds_into_the_source(merged):
    """The bind sits in the subquery, which both halves of the plan reuse."""
    merged.run("DECLARE\n"
               "  v_min NUMBER := 30;\n"
               "BEGIN\n"
               "  MERGE INTO tgt t"
               " USING (SELECT id, name FROM src WHERE n >= v_min) s"
               " ON (t.id = s.id)\n"
               "    WHEN MATCHED THEN UPDATE SET t.name = s.name\n"
               "    WHEN NOT MATCHED THEN INSERT (id, name, n)"
               " VALUES (s.id, s.name, 0);\n"
               "END;\n/\n")
    assert contents(merged) == ["1:old:10", "2:keep:20", "3:add:0"]


def test_a_merge_rolls_back_whole(merged):
    merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id)\n"
               "  WHEN MATCHED THEN UPDATE SET t.name = s.name\n"
               "  WHEN NOT MATCHED THEN INSERT (id, name, n)"
               " VALUES (s.id, s.name, s.n);\n"
               "ROLLBACK;\n")
    assert contents(merged) == ["1:old:10", "2:keep:20"]


# ---------------------------------------------------------------------------
# Refused rather than guessed at
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("clause,code", [
    # Oracle's DELETE sub-clause: its rows are the ones this MERGE updated,
    # which no ordering of a separate DELETE reproduces once an INSERT shares
    # the statement.
    ("WHEN MATCHED THEN UPDATE SET t.n = s.n DELETE WHERE t.n > 100", 905),
    ("WHEN NOT MATCHED BY SOURCE THEN DELETE", 905),
    ("WHEN MATCHED THEN UPDATE SET t.n = 1"
     " WHEN MATCHED THEN UPDATE SET t.n = 2", 30926),
])
def test_what_is_not_translated_is_refused(merged, clause, code):
    with pytest.raises(PlsqlError) as raised:
        merged.run("MERGE INTO tgt t USING src s ON (t.id = s.id) %s;\n"
                   % clause)
    assert raised.value.code == -code


@pytest.mark.parametrize("statement", [
    "MERGE INTO tgt t USING src s WHEN MATCHED THEN UPDATE SET t.n = 1",
    "MERGE INTO tgt t USING src s ON (t.id = s.id)",
    "MERGE INTO tgt t USING src s ON (t.id = s.id)"
    " WHEN NOT MATCHED THEN INSERT (id) ",
])
def test_a_malformed_merge_is_an_error_not_a_crash(merged, statement):
    with pytest.raises(PlsqlError):
        merged.run(statement + ";\n")
