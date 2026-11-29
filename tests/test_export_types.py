"""What an export script writes for BFILE, REF, JSON and XMLTYPE columns.

A BFILE is the text DIRECTORY/file (BFILENAME); a REF column holds text, and
REF(t) gives a row's identity (there are no object ids here); JSON written
with Oracle's EXTENDED syntax ({"$oracleDate": ...}) is kept as the plain JSON
Oracle serializes it as; an XMLTYPE's storage clause, and a column declared
"SYS"."XMLTYPE", are what an exp script has."""

import json

import pytest

from conftest import ENGINE


def rows(session, sql):
    return [tuple(r) for r in session.interp.engine.execute(sql, fetch=True).rows]


def test_a_bfile_is_its_directory_and_name(session):
    out = session.run('SET FEEDBACK OFF\nCREATE TABLE "B" ("ID" NUMBER, "F" BFILE);\n'
                      "INSERT INTO \"B\" VALUES (1, BFILENAME('BF_DIR', 'a.txt'));\n"
                      'INSERT INTO "B" VALUES (2, NULL);\nCOMMIT;\n')
    assert not [line for line in out if "ORA-" in line], out
    assert rows(session, 'SELECT ID, F FROM "B" ORDER BY ID') == [(1, "BF_DIR/a.txt"), (2, None)]


def test_a_ref_finds_its_row_and_its_scope_is_accepted(session):
    out = session.run('SET FEEDBACK OFF\nCREATE TYPE pt_t AS OBJECT (n VARCHAR2(10));\n/\n'
                      'CREATE TABLE "PTS" OF "PT_T" OIDINDEX (PCTFREE 10);\n'
                      'ALTER TABLE "PTS" MODIFY ("SYS_NC_OID$" DEFAULT SYS_OP_GUID());\n'
                      'INSERT INTO "PTS" VALUES ("PT_T"(\'p1\'));\n'
                      'INSERT INTO "PTS" VALUES ("PT_T"(\'p2\'));\n'
                      'CREATE TABLE "R" ("ID" NUMBER, "S" REF "PT_T");\n'
                      'ALTER TABLE "R" ADD (SCOPE FOR ( "S" ) IS "PTS");\n'
                      'INSERT INTO "R" ("ID", "S") VALUES (1, (SELECT REF(t) FROM "PTS" t WHERE t."N" = \'p2\' AND ROWNUM = 1));\n'
                      'COMMIT;\n')
    assert not [line for line in out if "ORA-" in line], out
    (ref,), = rows(session, 'SELECT S FROM "R"')
    assert ref is not None
    assert rows(session, 'SELECT N FROM "PTS" t WHERE REF(t) = (SELECT S FROM "R")') == [("p2",)]


@pytest.mark.skipif(ENGINE != "sqlite", reason="read back with SQLite's json functions")
def test_extended_json_is_kept_as_plain_json(session):
    out = session.run('SET FEEDBACK OFF\nCREATE TABLE "J" ("ID" NUMBER, "J" JSON);\n'
                      'INSERT INTO "J" VALUES (1, JSON(\'{"d":{"$oracleDate":"2024-02-29T00:00:00"},'
                      '"r":{"$binary":"3q2+7w=="},"n":{"$numberDouble":1.25},"a":[1,"x"]}\' EXTENDED));\n'
                      'INSERT INTO "J" VALUES (2, JSON(\'[1,2]\'));\nCOMMIT;\n')
    assert not [line for line in out if "ORA-" in line], out
    got = [json.loads(j) for _, j in rows(session, 'SELECT ID, J FROM "J" ORDER BY ID')]
    assert got == [{"d": "2024-02-29T00:00:00", "r": "DEADBEEF", "n": 1.25, "a": [1, "x"]}, [1, 2]]


def test_an_exp_xmltype_column_and_its_storage(session):
    out = session.run('SET FEEDBACK OFF\n'
                      'CREATE TABLE "X" ("ID" NUMBER, "X" "SYS"."XMLTYPE") PCTFREE 10 XMLTYPE "X" STORE AS SECUREFILE CLOB'
                      '  (TABLESPACE "USERS" ENABLE STORAGE IN ROW CHUNK 8192 STORAGE(INITIAL 262144 BUFFER_POOL DEFAULT));\n'
                      "INSERT INTO \"X\" VALUES (1, XMLTYPE('<r><v>x</v></r>'));\nCOMMIT;\n")
    assert not [line for line in out if "ORA-" in line], out
    assert rows(session, 'SELECT ID FROM "X"') == [(1,)]


def test_a_vector_is_its_text(session):
    """VECTOR(dims, format[, SPARSE]) holds Oracle's text for the vector;
    TO_VECTOR / FROM_VECTOR read and write it as it is."""
    out = session.run('SET FEEDBACK OFF\nCREATE TABLE "V" ("ID" NUMBER, "F" VECTOR(3, FLOAT32), "S" VECTOR(10, FLOAT32, SPARSE), "A" VECTOR);\n'
                      "INSERT INTO \"V\" VALUES (1, '[1.5,-2.25,3.0]', '[10,[1,7],[0.5,-1.5]]', TO_VECTOR('[1,2]', 2, FLOAT64));\n"
                      "COMMIT;\n")
    assert not [line for line in out if "ORA-" in line], out
    assert rows(session, 'SELECT ID, F, S, A FROM "V"') == [(1, "[1.5,-2.25,3.0]", "[10,[1,7],[0.5,-1.5]]", "[1,2]")]
    assert rows(session, 'SELECT FROM_VECTOR(F) FROM "V"') == [("[1.5,-2.25,3.0]",)]


@pytest.mark.skipif(ENGINE != "sqlite", reason="read back with SQLite's json functions")
def test_an_sdo_geometry_is_its_attributes(session):
    """MDSYS.SDO_GEOMETRY is known without its CREATE TYPE: a point's
    attributes are columns, the element info and ordinates JSON."""
    out = session.run('SET FEEDBACK OFF\nCREATE TABLE "G" ("ID" NUMBER, "LOC" "MDSYS"."SDO_GEOMETRY");\n'
                      'INSERT INTO "G" VALUES (1, "MDSYS"."SDO_GEOMETRY"(2001, 4326, "MDSYS"."SDO_POINT_TYPE"(-121.9, 37.6, NULL), NULL, NULL));\n'
                      'INSERT INTO "G" VALUES (2, MDSYS.SDO_GEOMETRY(2003, NULL, NULL, MDSYS.SDO_ELEM_INFO_ARRAY(1, 1003, 3),'
                      ' MDSYS.SDO_ORDINATE_ARRAY(1, 1, 5, 7)));\nCOMMIT;\n')
    assert not [line for line in out if "ORA-" in line], out
    got = rows(session, 'SELECT ID, LOC_SDO_GTYPE, LOC_SDO_SRID, LOC_SDO_POINT_X, LOC_SDO_POINT_Y, LOC_SDO_ELEM_INFO,'
                        ' LOC_SDO_ORDINATES FROM "G" ORDER BY ID')
    assert [float(x) for x in got[0][:5]] == [1, 2001, 4326, -121.9, 37.6]
    assert got[1][1] == 2003 and json.loads(got[1][5]) == [1, 1003, 3] and json.loads(got[1][6]) == [1, 1, 5, 7]
