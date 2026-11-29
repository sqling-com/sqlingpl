"""CREATE SEQUENCE, NEXTVAL and CURRVAL, on an engine that has them and one
that does not.

DuckDB's own sequences are used directly; SQLite's are emulated with a catalog
row and two connection functions.  Every test here runs against both, because
the whole point is that a Forms script cannot tell which it is talking to.
"""

import pytest

from conftest import Session
from sqlingpl.errors import PlsqlError


@pytest.fixture
def seq(session):
    session.run("SET FEEDBACK OFF\nCREATE SEQUENCE s START WITH 10;\n")
    return session


def one(session, sql):
    """The single value a query returns."""
    rows = [line for line in session.run(sql) if line.startswith("|")]
    return rows[-1].strip("| ").strip()


# ---------------------------------------------------------------------------
# The basics
# ---------------------------------------------------------------------------

def test_nextval_starts_at_start_with(seq):
    assert one(seq, "SELECT s.NEXTVAL AS n FROM dual;\n") == "10"


def test_nextval_advances_by_increment(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE SEQUENCE s START WITH 100 INCREMENT BY 5;\n")
    assert one(session, "SELECT s.NEXTVAL AS n FROM dual;\n") == "100"
    assert one(session, "SELECT s.NEXTVAL AS n FROM dual;\n") == "105"


def test_currval_repeats_the_last_value(seq):
    seq.run("SELECT s.NEXTVAL AS n FROM dual;\n")
    assert one(seq, "SELECT s.CURRVAL AS c FROM dual;\n") == "10"
    assert one(seq, "SELECT s.CURRVAL AS c FROM dual;\n") == "10"


def test_currval_before_nextval_is_an_error(seq):
    """Oracle's rule: CURRVAL is what *this session* last took."""
    with pytest.raises(PlsqlError) as caught:
        seq.run("SELECT s.CURRVAL AS c FROM dual;\n")
    assert caught.value.code == -8002


def test_a_missing_sequence_is_reported(session):
    with pytest.raises(PlsqlError) as caught:
        session.run("SELECT nosuch.NEXTVAL AS n FROM dual;\n")
    assert caught.value.code == -2289


# ---------------------------------------------------------------------------
# Where a sequence has to work
# ---------------------------------------------------------------------------

def test_each_row_of_a_multi_row_insert_gets_its_own_number(seq):
    """A value substituted into the text once would give them all the same."""
    seq.run("CREATE TABLE src (x INTEGER);\n")
    for x in (1, 2, 3):
        seq.run("INSERT INTO src VALUES (%d);\n" % x)
    seq.run("CREATE TABLE dst (id INTEGER, x INTEGER);\n"
            "INSERT INTO dst SELECT s.NEXTVAL, x FROM src;\n")
    rows = seq.run("SELECT id FROM dst ORDER BY id;\n")
    body = [line for line in rows if line.startswith("|")][1:]
    assert [line.strip("| ").strip() for line in body] == ["10", "11", "12"]


def test_a_sequence_can_be_a_column_default(seq):
    """CREATE TABLE is rewritten on the way through for this to work."""
    seq.run("CREATE TABLE t (id INTEGER DEFAULT s.NEXTVAL, v VARCHAR2(10));\n"
            "INSERT INTO t (v) VALUES ('a');\n"
            "INSERT INTO t (v) VALUES ('b');\n")
    rows = seq.run("SELECT id FROM t ORDER BY id;\n")
    body = [line for line in rows if line.startswith("|")][1:]
    assert [line.strip("| ").strip() for line in body] == ["10", "11"]


def test_nextval_works_as_a_plsql_expression(seq):
    """Forms assigns a generated key far more often than it selects one."""
    out = seq.run("DECLARE v NUMBER;\n"
                  "BEGIN v := s.NEXTVAL;"
                  " DBMS_OUTPUT.PUT_LINE(v); END;\n/\n")
    assert out == ["10"]


def test_currval_works_as_a_plsql_expression(seq):
    out = seq.run("DECLARE v NUMBER; w NUMBER;\n"
                  "BEGIN v := s.NEXTVAL; w := s.CURRVAL;"
                  " DBMS_OUTPUT.PUT_LINE(w); END;\n/\n")
    assert out == ["10"]


def test_a_literal_that_looks_like_a_sequence_is_left_alone(seq):
    seq.run("CREATE TABLE t (v VARCHAR2(30));\n"
            "INSERT INTO t VALUES ('s.NEXTVAL');\n")
    assert one(seq, "SELECT v FROM t;\n") == "s.NEXTVAL"


# ---------------------------------------------------------------------------
# Definition and lifetime
# ---------------------------------------------------------------------------

def test_the_option_list_is_honoured(session):
    session.run("SET FEEDBACK OFF\nCREATE SEQUENCE s START WITH 1"
                " INCREMENT BY 1 MAXVALUE 2 CYCLE;\n")
    assert one(session, "SELECT s.NEXTVAL AS n FROM dual;\n") == "1"
    assert one(session, "SELECT s.NEXTVAL AS n FROM dual;\n") == "2"
    assert one(session, "SELECT s.NEXTVAL AS n FROM dual;\n") == "1"  # cycled


def test_a_spent_nocycle_sequence_is_an_error(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE SEQUENCE s START WITH 1 MAXVALUE 2 NOCYCLE;\n")
    session.run("SELECT s.NEXTVAL AS n FROM dual;\n")
    session.run("SELECT s.NEXTVAL AS n FROM dual;\n")
    with pytest.raises(PlsqlError) as caught:
        session.run("SELECT s.NEXTVAL AS n FROM dual;\n")
    assert caught.value.code == -8004


def test_creating_one_twice_is_rejected(seq):
    with pytest.raises(PlsqlError) as caught:
        seq.run("CREATE SEQUENCE s;\n")
    assert caught.value.code == -955


def test_drop_sequence(seq):
    seq.run("DROP SEQUENCE s;\n")
    with pytest.raises(PlsqlError):
        seq.run("SELECT s.NEXTVAL AS n FROM dual;\n")


def test_dropping_a_missing_sequence_is_a_warning(session):
    # A DROP that fails is treated as a warning, not a stop-the-script
    # error, so installer scripts do not have to open with WHENEVER
    # SQLERROR CONTINUE just to survive the first-time-vs-reinstall
    # difference.  A warning line is written to the output as evidence.
    lines = session.run("DROP SEQUENCE nosuch;\n")
    assert any("WARNING" in line and "nosuch" in line.lower()
                for line in lines), lines


def test_a_sequence_survives_into_the_next_session(tmp_path):
    path = str(tmp_path / "s.db")
    first = Session(path)
    first.run("SET FEEDBACK OFF\nCREATE SEQUENCE s START WITH 10;\n")
    first.run("SELECT s.NEXTVAL AS n FROM dual;\n")
    first.close()
    second = Session(path)
    try:
        assert one(second, "SELECT s.NEXTVAL AS n FROM dual;\n") == "11"
    finally:
        second.close()


def test_a_rollback_does_not_reissue_a_number(seq):
    """Oracle's sequences are outside the transaction, and so are these:
    handing the same key to two sessions would be worse than a gap."""
    first = one(seq, "SELECT s.NEXTVAL AS n FROM dual;\n")
    seq.run("ROLLBACK;\n")
    second = one(seq, "SELECT s.NEXTVAL AS n FROM dual;\n")
    assert int(second) > int(first)


def test_user_sequences_describes_it(session):
    session.run("SET FEEDBACK OFF\nCREATE SEQUENCE s START WITH 5"
                " INCREMENT BY 2 MAXVALUE 99 CYCLE;\n")
    rows = "\n".join(session.run(
        "SELECT sequence_name, increment_by, max_value, cycle_flag"
        " FROM user_sequences;\n"))
    assert "S" in rows and "2" in rows and "99" in rows and "Y" in rows


def test_the_sequence_table_is_not_listed_as_a_user_table(seq):
    listed = "\n".join(seq.run("SELECT table_name FROM user_tables;\n")).upper()
    assert "SQLINGPL_SEQUENCE" not in listed


def test_a_sequence_keeps_its_schema(session):
    """hr.emp_seq and abc.emp_seq are two sequences, not one."""
    session.run("SET FEEDBACK OFF\n"
                "CREATE SEQUENCE hr.emp_seq START WITH 100;\n"
                "CREATE SEQUENCE abc.emp_seq START WITH 500;\n")
    assert one(session, "SELECT hr.emp_seq.NEXTVAL AS n FROM dual;\n") == "100"
    assert one(session, "SELECT abc.emp_seq.NEXTVAL AS n FROM dual;\n") == "500"


def test_a_qualified_sequence_works_in_plsql(session):
    session.run("SET FEEDBACK OFF\nCREATE SEQUENCE hr.s START WITH 7;\n")
    out = session.run("DECLARE v NUMBER;\n"
                      "BEGIN v := hr.s.NEXTVAL;"
                      " DBMS_OUTPUT.PUT_LINE(v); END;\n/\n")
    assert out == ["7"]


def test_another_schemas_sequence_is_in_all_sequences_by_owner(session):
    # Oracle's shape: SEQUENCE_OWNER and SEQUENCE_NAME apart, and only the
    # session's own sequences in USER_SEQUENCES.
    session.run("SET FEEDBACK OFF\nCREATE SEQUENCE hr.emp_seq;\nCREATE SEQUENCE my_seq;\n")
    rows = "\n".join(session.run(
        "SELECT sequence_owner || '/' || sequence_name AS s FROM all_sequences;\n"))
    assert "HR/EMP_SEQ" in rows and "HR.EMP_SEQ" not in rows, rows
    mine = "\n".join(session.run("SELECT sequence_name FROM user_sequences;\n"))
    assert "MY_SEQ" in mine and "EMP_SEQ" not in mine, mine


def test_sequence_dictionary_columns_match_oracle(session):
    session.run("SET FEEDBACK OFF\n"
                "CREATE SEQUENCE s1 START WITH 100 NOCACHE;\n"
                "CREATE SEQUENCE s2;\n")
    out = "\n".join(session.run(
        "SELECT sequence_name, cache_size, last_number, max_value\n"
        "  FROM user_sequences ORDER BY sequence_name;\n"
        "SELECT s2.NEXTVAL FROM dual;\n"
        "SELECT last_number FROM user_sequences WHERE sequence_name = 'S2';\n"))
    # NOCACHE is 0, unset is Oracle's 20; LAST_NUMBER is the next value
    # out (START WITH before first use); MAXVALUE defaults to 28 nines.
    assert "| S1            | 0          | 100" in out, out
    assert "| S2            | 20         | 1 " in out, out
    assert "9999999999999999999999999999" in out, out
    assert out.rstrip().splitlines()[-2].strip("| ").startswith("2"), out


def test_alter_sequence_restart_start_with_resets_the_counter(session):
    """The post-seed resync: dump loads with explicit IDs, then
    ``ALTER SEQUENCE s RESTART START WITH <max_id + 1>`` so the next
    NEXTVAL doesn't collide with the data.  Covered on the emulated
    SQLite path; DuckDB and Postgres take the native statement."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE SEQUENCE s1 START WITH 1;\n"
        "DECLARE v NUMBER; BEGIN"
        " v := s1.NEXTVAL; v := s1.NEXTVAL;"
        " END;\n/\n"
        "ALTER SEQUENCE s1 RESTART START WITH 100;\n")
    out = session.run(
        "DECLARE v NUMBER;"
        " BEGIN v := s1.NEXTVAL;"
        "  DBMS_OUTPUT.PUT_LINE(v); END;\n/\n")
    assert out == ["100"]


def test_alter_sequence_bare_restart_uses_current_start_with(session):
    """``RESTART`` with no new value resets to the sequence's own
    start_with -- which may itself have been changed by an earlier
    ALTER."""
    session.run(
        "SET FEEDBACK OFF\n"
        "CREATE SEQUENCE s1 START WITH 50;\n"
        "DECLARE v NUMBER; BEGIN v := s1.NEXTVAL; END;\n/\n"
        "ALTER SEQUENCE s1 RESTART;\n")
    out = session.run(
        "DECLARE v NUMBER;"
        " BEGIN v := s1.NEXTVAL;"
        "  DBMS_OUTPUT.PUT_LINE(v); END;\n/\n")
    assert out == ["50"]


def test_alter_sequence_missing_name_refuses(session):
    import pytest
    from sqlingpl.errors import PlsqlError
    with pytest.raises(PlsqlError) as raised:
        session.run("ALTER SEQUENCE nope RESTART;\n")
    assert raised.value.code == -2289
