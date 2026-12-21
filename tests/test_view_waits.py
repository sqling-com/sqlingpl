"""A view before the view it reads (2026-12-21).  SQL Developer's export lists views by
name, so V_TOP comes before V_BASE.  SQLite takes such a view; DuckDB, Postgres and
MariaDB check at CREATE and refused it -- on DuckDB the script stopped there.  It waits
now on every engine, and is made as soon as what it reads is: a query between the two
finds it, where before it waited for the end of the script.
"""
from sqlingpl import Interpreter

SCRIPT = """CREATE TABLE base_t (id NUMBER, amt NUMBER);
CREATE OR REPLACE FORCE EDITIONABLE VIEW "V_TOP" ("ID", "AMT") AS SELECT id, amt FROM v_base WHERE amt > 5;
CREATE OR REPLACE FORCE EDITIONABLE VIEW "V_BASE" ("ID", "AMT") AS SELECT id, amt FROM base_t;
INSERT INTO base_t VALUES (1, 10);
"""


def test_duckdb_makes_the_waiting_view_as_soon_as_it_can():
    i = Interpreter(db_engine="duckdb", capture_output=True)
    i.run_source(SCRIPT)                      # before: ORA-00942 at line 2, the script stopped
    assert [tuple(r) for r in i.query("SELECT id, amt FROM v_top")[1]] == [(1, 10)]
    assert any("V_TOP created after waiting" in line for line in i.take_output())


def test_a_view_over_a_view_over_a_view():
    i = Interpreter(db_engine="duckdb", capture_output=True)
    i.run_source("CREATE OR REPLACE FORCE VIEW a AS SELECT n FROM b;\n"
                 "CREATE OR REPLACE FORCE VIEW b AS SELECT n FROM c;\n"
                 "CREATE TABLE c (n NUMBER);\nINSERT INTO c VALUES (7);\n")
    assert i.query("SELECT n FROM a")[1] == [(7,)]


def test_a_type_mismatch_is_reported_not_waited_on():
    """WHERE a.l2 > 0 on a VARCHAR2 column: Oracle converts, DuckDB and Postgres refuse.
    Postgres says "operator does not exist", which the waiting check took for a missing
    object -- the view went to the resubmit file; DuckDB's came out as ORA-06512.  Both
    are ORA-00932 now, at the view's own line."""
    import pytest
    from sqlingpl.errors import PlsqlError
    i = Interpreter(db_engine="duckdb", capture_output=True)
    with pytest.raises(PlsqlError) as raised:
        i.run_source("CREATE TABLE a_t (l2 VARCHAR2(10));\n"
                     "CREATE OR REPLACE FORCE VIEW v_conv AS SELECT l2 FROM a_t a WHERE a.l2 > 0;\n")
    assert raised.value.code == -932 and not i.deferred
