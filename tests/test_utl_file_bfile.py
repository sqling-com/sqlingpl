"""UTL_FILE beyond the basics, UTL_TCP.CRLF, and BFILEs (2026-12-21).

Every expected value here is what Oracle 23ai gave for the same block: FGETATTR's
NULLs for a missing file, NO_DATA_FOUND at the end of GET_RAW, the newline FCLOSE
adds to an unfinished last line, LOADCLOBFROMFILE's offsets moving past what it
loaded, GETLENGTH working on a closed BFILE.  FGETPOS on a file being written is
the true position here; Oracle gave 0 until its buffer was flushed.
"""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


@pytest.fixture
def interp(tmp_path):
    (tmp_path / "in.txt").write_bytes(b"hello\nworld\n")
    i = Interpreter(capture_output=True)
    i.run_source("SET SERVEROUTPUT ON\nCREATE OR REPLACE DIRECTORY tdir AS '%s';\n" % tmp_path)
    i.take_output()
    i.folder = tmp_path
    return i


def run(interp, body, declare=""):
    interp.run_source("DECLARE\n%s\nBEGIN\n%s\nEND;\n/\n" % (declare, body))
    return interp.take_output()


FILE_VARS = "f UTL_FILE.FILE_TYPE; ex BOOLEAN; len NUMBER; bs BINARY_INTEGER; r RAW(100); l VARCHAR2(100);"
SAY = "DBMS_OUTPUT.PUT_LINE"


def test_fgetattr(interp):
    out = run(interp, """
      UTL_FILE.FGETATTR('TDIR', 'in.txt', ex, len, bs);
      %s(CASE WHEN ex THEN 'T' ELSE 'F' END || ' ' || len || ' ' || CASE WHEN bs > 0 THEN 'bs' END);
      UTL_FILE.FGETATTR('TDIR', 'nope.txt', ex, len, bs);
      %s(CASE WHEN ex THEN 'T' ELSE 'F' END || ' [' || len || '] [' || bs || ']');""" % (SAY, SAY), FILE_VARS)
    assert out == ["T 12 bs", "F [] []"]


def test_put_raw_and_get_raw_to_the_end(interp):
    out = run(interp, """
      f := UTL_FILE.FOPEN('TDIR', 'out.bin', 'wb'); UTL_FILE.PUT_RAW(f, HEXTORAW('DEADBEEF0A41'), TRUE); UTL_FILE.FCLOSE(f);
      f := UTL_FILE.FOPEN('TDIR', 'out.bin', 'rb');
      UTL_FILE.GET_RAW(f, r, 3); %s(RAWTOHEX(r));
      UTL_FILE.GET_RAW(f, r); %s(RAWTOHEX(r));
      BEGIN UTL_FILE.GET_RAW(f, r); EXCEPTION WHEN NO_DATA_FOUND THEN %s('NO_DATA_FOUND'); END;
      UTL_FILE.FCLOSE(f);""" % (SAY, SAY, SAY), FILE_VARS)
    assert out == ["DEADBE", "EF0A41", "NO_DATA_FOUND"]
    assert (interp.folder / "out.bin").read_bytes() == bytes.fromhex("DEADBEEF0A41")   # no newline added


def test_the_named_exceptions(interp):
    out = run(interp, """
      BEGIN f := UTL_FILE.FOPEN('TDIR', 'in.txt', 'r'); UTL_FILE.PUT_LINE(f, 'x');
      EXCEPTION WHEN UTL_FILE.INVALID_OPERATION THEN %s('write to r ' || SQLCODE); END;
      BEGIN f := UTL_FILE.FOPEN('TDIR', 'nope.txt', 'r');
      EXCEPTION WHEN UTL_FILE.INVALID_OPERATION THEN %s(SQLERRM); END;
      BEGIN f := UTL_FILE.FOPEN('NODIR', 'in.txt', 'r');
      EXCEPTION WHEN UTL_FILE.INVALID_PATH THEN %s(SQLERRM); END;
      BEGIN f := UTL_FILE.FOPEN('TDIR', 'in.txt', 'x');
      EXCEPTION WHEN UTL_FILE.INVALID_MODE THEN %s(SQLERRM); END;
      BEGIN RAISE UTL_FILE.FILE_OPEN; EXCEPTION WHEN UTL_FILE.FILE_OPEN THEN %s(SQLCODE || ' ' || SQLERRM); END;
      BEGIN RAISE UTL_FILE.INVALID_OPERATION; EXCEPTION WHEN UTL_FILE.INVALID_OPERATION THEN %s('raised ' || SQLCODE); END;
      %s(UTL_FILE.INVALID_OPERATION_ERRCODE);""" % ((SAY,) * 7), FILE_VARS)
    assert out == ["write to r -29283",
                   "ORA-29283: invalid file operation: nonexistent file or path",
                   "ORA-29280: invalid directory object",
                   "ORA-29281: invalid mode",
                   "1 User-Defined Exception",
                   "raised -29283",
                   "-29283"]


def test_file_open_is_not_every_user_defined_exception(interp):
    out = run(interp, """
      BEGIN RAISE my_error; EXCEPTION WHEN UTL_FILE.FILE_OPEN THEN %s('wrong'); WHEN my_error THEN %s('mine'); END;"""
              % (SAY, SAY), "my_error EXCEPTION;")
    assert out == ["mine"]


def test_crlf(interp):
    assert run(interp, "%s(RAWTOHEX(UTL_RAW.CAST_TO_RAW(UTL_TCP.CRLF)));" % SAY) == ["0D0A"]


def test_putf_new_line_and_the_newline_fclose_adds(interp):
    run(interp, """
      f := UTL_FILE.FOPEN('TDIR', 'out.txt', 'w');
      UTL_FILE.PUTF(f, 'a=%s b=%s\\n', 'one', 'two'); UTL_FILE.NEW_LINE(f, 2); UTL_FILE.PUT(f, 'z');
      UTL_FILE.FCLOSE(f);""", FILE_VARS)
    assert (interp.folder / "out.txt").read_bytes() == b"a=one b=two\n\n\nz\n"      # Oracle's bytes


def test_fseek_fgetpos(interp):
    out = run(interp, """
      f := UTL_FILE.FOPEN('TDIR', 'in.txt', 'r'); UTL_FILE.FSEEK(f, 3); UTL_FILE.GET_LINE(f, l);
      %s(l || ' ' || UTL_FILE.FGETPOS(f)); UTL_FILE.FCLOSE(f);""" % SAY, FILE_VARS)
    assert out == ["lo 6"]


def test_fcopy_frename_fremove(interp):
    out = run(interp, """
      UTL_FILE.FCOPY('TDIR', 'in.txt', 'TDIR', 'copy.txt', 2);
      UTL_FILE.FRENAME('TDIR', 'copy.txt', 'TDIR', 'copy2.txt', TRUE);
      f := UTL_FILE.FOPEN('TDIR', 'copy2.txt', 'r'); UTL_FILE.GET_LINE(f, l); %s(l); UTL_FILE.FCLOSE(f);
      UTL_FILE.FREMOVE('TDIR', 'copy2.txt');
      BEGIN UTL_FILE.FREMOVE('TDIR', 'copy2.txt'); EXCEPTION WHEN UTL_FILE.INVALID_OPERATION THEN %s('gone'); END;"""
              % (SAY, SAY), FILE_VARS)
    assert out == ["world", "gone"]
    assert not (interp.folder / "copy.txt").exists()


def test_frename_will_not_overwrite_unless_told(interp):
    (interp.folder / "b.txt").write_text("b")
    with pytest.raises(PlsqlError) as raised:
        run(interp, "UTL_FILE.FRENAME('TDIR', 'in.txt', 'TDIR', 'b.txt');")
    assert raised.value.code == -29292


BFILE_VARS = ("b BFILE := BFILENAME('TDIR', 'in.txt'); c CLOB; bl BLOB; d INTEGER := 1; s INTEGER := 1;"
              " lc INTEGER := 0; w INTEGER; dn VARCHAR2(30); fn VARCHAR2(30);")


def test_bfile_calls(interp):
    out = run(interp, """
      %(s)s('exists ' || DBMS_LOB.FILEEXISTS(b) || ' isopen ' || DBMS_LOB.FILEISOPEN(b));
      DBMS_LOB.FILEOPEN(b, DBMS_LOB.FILE_READONLY);
      %(s)s('len ' || DBMS_LOB.GETLENGTH(b) || ' isopen ' || DBMS_LOB.FILEISOPEN(b) || ' substr ' || RAWTOHEX(DBMS_LOB.SUBSTR(b, 4, 1)));
      DBMS_LOB.CREATETEMPORARY(c, TRUE);
      DBMS_LOB.LOADCLOBFROMFILE(c, b, DBMS_LOB.LOBMAXSIZE, d, s, 0, lc, w);
      %(s)s('clob [' || REPLACE(c, CHR(10), '|') || '] dest ' || d || ' src ' || s || ' warn ' || w);
      DBMS_LOB.CREATETEMPORARY(bl, TRUE); d := 1; s := 1;
      DBMS_LOB.LOADBLOBFROMFILE(bl, b, DBMS_LOB.LOBMAXSIZE, d, s);
      %(s)s('blob ' || RAWTOHEX(bl));
      DBMS_LOB.FILECLOSE(b);
      %(s)s('closed isopen ' || DBMS_LOB.FILEISOPEN(b) || ' len ' || DBMS_LOB.GETLENGTH(b));
      DBMS_LOB.FILEGETNAME(b, dn, fn); %(s)s('name ' || dn || ' ' || fn);
      DBMS_LOB.FILEOPEN(b); DBMS_LOB.CREATETEMPORARY(bl, TRUE); DBMS_LOB.LOADFROMFILE(bl, b, 5);
      %(s)s('loadfromfile ' || RAWTOHEX(bl));
      DBMS_LOB.FILEOPEN(b); DBMS_LOB.FILECLOSEALL;
      b := BFILENAME('TDIR', 'nope.txt'); %(s)s('missing exists ' || DBMS_LOB.FILEEXISTS(b));"""
              % {"s": SAY}, BFILE_VARS)
    assert out == ["exists 1 isopen 0",
                   "len 12 isopen 1 substr 68656C6C",
                   "clob [hello|world|] dest 13 src 13 warn 0",
                   "blob 68656C6C6F0A776F726C640A",
                   "closed isopen 0 len 12",
                   "name TDIR in.txt",
                   "loadfromfile 68656C6C6F",
                   "missing exists 0"]


def test_a_missing_file_and_an_unopened_one(interp):
    with pytest.raises(PlsqlError) as raised:
        run(interp, "b := BFILENAME('TDIR', 'nope.txt'); DBMS_LOB.FILEOPEN(b);", BFILE_VARS)
    assert raised.value.code == -22288
    with pytest.raises(PlsqlError) as raised:
        run(interp, "%s(RAWTOHEX(DBMS_LOB.SUBSTR(b, 2, 1)));" % SAY, BFILE_VARS)
    assert raised.value.code == -22289


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_a_bfile_column_read_back(tmp_path, engine):
    (tmp_path / "in.txt").write_bytes(b"hello\nworld\n")
    i = Interpreter(db_engine=engine, capture_output=True)
    i.run_source("SET SERVEROUTPUT ON\nCREATE OR REPLACE DIRECTORY tdir AS '%s';\n"
                 "CREATE TABLE docs (id NUMBER, f BFILE);\n"
                 "INSERT INTO docs VALUES (1, BFILENAME('TDIR', 'in.txt'));\n"
                 "DECLARE b BFILE; bl BLOB; d INTEGER := 1; s INTEGER := 1;\nBEGIN\n"
                 "  SELECT f INTO b FROM docs WHERE id = 1;\n"
                 "  DBMS_LOB.FILEOPEN(b);\n  DBMS_LOB.LOADBLOBFROMFILE(bl, b, DBMS_LOB.LOBMAXSIZE, d, s);\n"
                 "  DBMS_OUTPUT.PUT_LINE(DBMS_LOB.GETLENGTH(bl) || ' ' || RAWTOHEX(DBMS_LOB.SUBSTR(bl, 5, 1)));\n"
                 "END;\n/\n" % tmp_path)
    assert i.take_output()[-1] == "12 68656C6C6F"
