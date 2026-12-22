"""LOB storage clauses (2026-12-21).  The LOB clause of a CREATE TABLE is stripped
(where the bytes live is no engine's concern here), but a segment name after STORE AS
was left behind -- quoted, as DBMS_METADATA writes it, or bare with no BASICFILE /
SECUREFILE before it -- and the statement failed with a syntax error.  ALTER TABLE
... MODIFY LOB (col) (CACHE) was ORA-01735 "not implemented"; it is storage too.
"""
import pytest

from sqlingpl import Interpreter

CREATES = [
    "CREATE TABLE t (id NUMBER, doc BLOB) LOB (doc) STORE AS (TABLESPACE users ENABLE STORAGE IN ROW CHUNK 8192 RETENTION NOCACHE LOGGING)",
    'CREATE TABLE t (id NUMBER, doc BLOB) LOB ("DOC") STORE AS SECUREFILE "T_DOC_SEG" (TABLESPACE "USERS" ENABLE STORAGE IN ROW CHUNK 8192 NOCACHE LOGGING NOCOMPRESS KEEP_DUPLICATES STORAGE(INITIAL 106496 NEXT 1048576 MINEXTENTS 1 MAXEXTENTS 2147483645 PCTINCREASE 0 BUFFER_POOL DEFAULT FLASH_CACHE DEFAULT CELL_FLASH_CACHE DEFAULT))',
    "CREATE TABLE t (id NUMBER, doc CLOB) LOB (doc) STORE AS t_seg (INDEX t_idx (TABLESPACE users))",
    "CREATE TABLE t (id NUMBER, doc BLOB) LOB (doc) STORE AS hr.t_seg",
    "CREATE TABLE t (id NUMBER, doc BLOB, b CLOB) LOB (doc) STORE AS BASICFILE LOB (b) STORE AS SECUREFILE (CACHE)",
    "CREATE TABLE t (id NUMBER, doc BLOB) LOB (doc) STORE AS SECUREFILE (TABLESPACE users) TABLESPACE users",
    'CREATE TABLE t (id NUMBER, doc BLOB) LOB (doc) STORE AS SECUREFILE "T_SEG" (ENABLE STORAGE IN ROW) '
    "PARTITION BY RANGE (id) (PARTITION p1 VALUES LESS THAN (MAXVALUE))",
]


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
@pytest.mark.parametrize("create", CREATES)
def test_the_table_is_created_and_holds_a_blob(engine, create):
    i = Interpreter(db_engine=engine, capture_output=True)
    i.run_source(create + ";\nINSERT INTO t (id, doc) VALUES (1, %s);\n"
                 % ("HEXTORAW('DEADBEEF')" if "doc BLOB" in create else "'text'"))
    assert i.query("SELECT COUNT(*) FROM t")[1] == [(1,)]


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_modify_lob_is_storage_and_changes_nothing(engine):
    i = Interpreter(db_engine=engine, capture_output=True)
    i.run_source("CREATE TABLE t (doc BLOB);\nALTER TABLE t MODIFY LOB (doc) (CACHE);\n"
                 "INSERT INTO t VALUES (HEXTORAW('AB'));\n")
    assert "Table altered." in i.take_output()
    assert i.query("SELECT RAWTOHEX(doc) FROM t")[1] == [("AB",)]
