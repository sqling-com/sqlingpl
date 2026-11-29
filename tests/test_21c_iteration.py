"""21c FOR iteration controls and 18c/21c qualified expressions: the edges the
Oracle-recorded probes (tests/oracle_diff/modern_plsql.sql, 18c_qualified_*,
21c_for_*, 21c_qualified_*, 21c_iteration_mix) leave out."""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


@pytest.fixture
def interp():
    i = Interpreter(capture_output=True)
    yield i
    i.close()


def say(interp, source):
    interp.run_source(source)
    return interp.take_output()


def test_a_variable_before_the_arrow_is_an_index_and_a_mutable_pairs_iterand(interp):
    got = say(interp, "DECLARE TYPE aa IS TABLE OF NUMBER INDEX BY VARCHAR2(5); k VARCHAR2(5) := 'kk'; a aa;\n"
                      "BEGIN a := aa(k => 1, 'b' => 2); FOR key, val IN PAIRS OF a LOOP"
                      " DBMS_OUTPUT.PUT_LINE(key || val); END LOOP; END;\n/\n")
    assert got == ["b2", "kk1"]


def test_a_nested_table_needs_dense_indexes(interp):
    with pytest.raises(PlsqlError, match="ORA-06533"):
        interp.run_source("DECLARE TYPE nt IS TABLE OF NUMBER; v nt; BEGIN v := nt(1 => 1, 3 => 3); END;\n/\n")


def test_a_step_must_be_positive_and_a_null_collection_is_refused(interp):
    with pytest.raises(PlsqlError, match="positive"):
        interp.run_source("BEGIN FOR i NUMBER IN 1 .. 3 BY -1 LOOP NULL; END LOOP; END;\n/\n")
    with pytest.raises(PlsqlError, match="ORA-06531"):
        interp.run_source("DECLARE TYPE nt IS TABLE OF NUMBER; v nt; BEGIN FOR x IN VALUES OF v LOOP NULL;"
                          " END LOOP; END;\n/\n")


def test_classic_loops_round_their_bounds_and_still_take_case_in_a_bound(interp):
    got = say(interp, "DECLARE n NUMBER := 2.5; BEGIN FOR i IN 0.5 .. CASE WHEN n > 2 THEN n END LOOP"
                      " DBMS_OUTPUT.PUT_LINE(i); END LOOP; END;\n/\n")
    assert got == ["1", "2", "3"]
