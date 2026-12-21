"""ALTER TABLE ... MODIFY on a table with a GENERATED ALWAYS identity column
(2026-12-21).  On SQLite a MODIFY rebuilds the table, and the rows were copied with
an INSERT that the identity check refused as a user's: a schema script's ALTER
TABLE ... MODIFY (pk NOT NULL ENABLE) failed with ORA-32795, where Oracle takes it.  The rows keep their keys and the identity goes on from them;
an INSERT that gives the column a value is still refused, as in Oracle.
"""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


@pytest.mark.parametrize("ddl", [
    "CREATE TABLE t (PK NUMBER GENERATED ALWAYS AS IDENTITY MINVALUE 1 MAXVALUE "
    "9999999999999999999999999999 INCREMENT BY 1 START WITH 1 CACHE 20 NOORDER NOCYCLE "
    "NOKEEP NOSCALE, NOTE VARCHAR2(50))",
    'CREATE TABLE t ("PK" NUMBER GENERATED ALWAYS AS IDENTITY, "NOTE" VARCHAR2(50))',
])
def test_modify_keeps_the_rows_and_their_keys(ddl):
    i = Interpreter(capture_output=True)
    i.run_source(ddl + ";\nINSERT INTO t (note) VALUES ('first');\n"
                       "INSERT INTO t (note) VALUES ('second');\n")
    i.run_source("ALTER TABLE t MODIFY (pk NOT NULL ENABLE);\n")
    i.run_source("INSERT INTO t (note) VALUES ('third');\n")
    assert [tuple(r) for r in i.query("SELECT pk, note FROM t ORDER BY pk")[1]] == \
        [(1, "first"), (2, "second"), (3, "third")]
    with pytest.raises(PlsqlError) as raised:
        i.run_source("INSERT INTO t (pk, note) VALUES (99, 'explicit');\n")
    assert raised.value.code == -32795


def test_an_identity_typed_with_a_comma_is_still_always():
    """NUMBER(10,0) GENERATED ALWAYS: the comma in the type split the column when the
    table's definition was read, and an INSERT giving it a value went through."""
    i = Interpreter(capture_output=True)
    i.run_source('CREATE TABLE t ("PK" NUMBER(10,0) GENERATED ALWAYS AS IDENTITY MINVALUE 1 '
                 'MAXVALUE 9999999999999999999999999999 INCREMENT BY 1 START WITH 1 CACHE 20 '
                 'NOORDER NOCYCLE NOKEEP NOSCALE, "AMOUNT" NUMBER(10,2), "NOTE" VARCHAR2(50));\n')
    with pytest.raises(PlsqlError) as raised:
        i.run_source("INSERT INTO t (pk, note) VALUES (99, 'explicit');\n")
    assert raised.value.code == -32795
    i.run_source("INSERT INTO t (amount, note) VALUES (1.5, 'auto');\n")
    assert [tuple(r) for r in i.query("SELECT pk, note FROM t")[1]] == [(1, "auto")]
