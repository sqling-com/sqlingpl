"""What a real web-toolkit application -- a wiki engine written for ORDS and
mod_plsql (owart samples/wiki) -- needed from the engine that it did not have.

Each test is one of those gaps, as small as it goes."""
import pytest

from sqlingpl import Interpreter


@pytest.fixture
def interp():
    i = Interpreter(capture_output=True)
    yield i
    i.close()


def out(interp, block):
    interp.run_source(block + "\n/\n")
    return interp.take_output()


# -------------------------------------------- defaults around row triggers

def test_a_row_trigger_sees_and_keeps_the_column_defaults(interp):
    """Replayed for a BEFORE ROW trigger, an INSERT used to pass NULL for every
    column it left out -- a sequence default on a NOT NULL key refused the row
    (ORA-01400), and DEFAULT SYSDATE was lost. :NEW starts with the defaults."""
    interp.run_source(
        "CREATE SEQUENCE s1 NOCACHE;\n"
        "CREATE TABLE t (id NUMBER DEFAULT ON NULL s1.nextval NOT NULL, x VARCHAR2(9),"
        " d DATE DEFAULT SYSDATE NOT NULL, k VARCHAR2(3) DEFAULT 'abc');\n"
        "CREATE OR REPLACE TRIGGER t_bi BEFORE INSERT ON t FOR EACH ROW\n"
        "BEGIN :new.x := UPPER(:new.x) || :new.k; END;\n/\n"
        "INSERT INTO t (x) VALUES ('a');\n"
        "INSERT INTO t (x) SELECT 'b' FROM dual UNION ALL SELECT 'c' FROM dual;\n"
        "INSERT INTO t (id, x) VALUES (NULL, 'd');\n"
        "INSERT INTO t (id, x, k) VALUES (99, 'e', 'zz');\n")
    rows = interp.query("SELECT id, x, k, CASE WHEN d IS NULL THEN 'none' END FROM t ORDER BY id")[1]
    assert [(int(a), b, c, d) for a, b, c, d in rows] == [
        (1, "Aabc", "abc", None), (2, "Babc", "abc", None), (3, "Cabc", "abc", None),
        (4, "Dabc", "abc", None), (99, "Ezz", "zz", None)]


# ------------------------------------------------- KEEP (DENSE_RANK ...)

def test_keep_dense_rank_first_and_last(interp):
    interp.run_source(
        "CREATE TABLE k (g NUMBER, who VARCHAR2(5), d DATE);\n"
        "INSERT INTO k VALUES (1, 'a', DATE '2024-01-03');\n"
        "INSERT INTO k VALUES (1, 'b', DATE '2024-01-01');\n"
        "INSERT INTO k VALUES (1, 'c', DATE '2024-01-01');\n"
        "INSERT INTO k VALUES (2, 'z', NULL);\n")
    rows = interp.query(
        "SELECT g, MAX(who) KEEP (DENSE_RANK FIRST ORDER BY d),"
        " MIN(who) KEEP (DENSE_RANK LAST ORDER BY d),"
        " COUNT(*) KEEP (DENSE_RANK FIRST ORDER BY d) FROM k GROUP BY g ORDER BY g")[1]
    assert [(int(g), f, l, int(n)) for g, f, l, n in rows] == [(1, "c", "a", 2), (2, "z", "z", 1)]
    # descending, a NULL key ranks first -- Oracle's default NULLS FIRST for DESC
    assert interp.query("SELECT MAX(who) KEEP (DENSE_RANK FIRST ORDER BY d DESC) FROM k")[1] == [("z",)]


# ------------------------------------------------- regular expressions

@pytest.mark.parametrize("sql, want", [
    ("regexp_replace('aXbXc', 'x', '-', 1, 0, 'i')", "a-b-c"),
    ("regexp_replace('aXbXc', 'X', '-', 1, 2)", "aXb-c"),
    ("regexp_replace('aXbXc', 'X', '-', 3)", "aXb-c"),
    ("regexp_substr('k1=a;k2=b', '([a-z0-9]+)=([a-z])', 1, 2, null, 2)", "b"),
    ("regexp_instr('aXbXc', 'X', 1, 2)", 4),
    ("regexp_instr('aXbXc', 'X', 1, 1, 1)", 3),
    ("regexp_count('a1b22c333', '[[:digit:]]+')", 3),
    ("regexp_replace('[[Old]] and [[old|x]]', '\\[\\[\\s*old\\s*(\\||\\]\\])', '[[New\\1', 1, 0, 'i')",
     "[[New]] and [[New|x]]"),
])
def test_regexp_functions_take_oracles_whole_argument_list_in_sql(interp, sql, want):
    got = interp.query("SELECT %s FROM dual" % sql)[1][0][0]
    assert (int(got) if isinstance(want, int) else got) == want


@pytest.mark.parametrize("text, hit", [("a[b", True), ("a]b", True), ("a|b", True), ("abc", False)])
def test_a_bracket_expression_may_open_with_a_bracket(interp, text, hit):
    """POSIX ``[][|<>]``: a ] straight after [ is a literal, and so is a [."""
    got = out(interp, "BEGIN dbms_output.put_line(CASE WHEN regexp_like('%s', '[][|<>{}]')"
                      " THEN 'Y' ELSE 'N' END); END;" % text)
    assert got == ["Y" if hit else "N"]


def test_cntrl_is_a_control_character_class(interp):
    """Untranslated, Python read [[:cntrl:]] as one of [ : c n t r l, then ]."""
    got = out(interp, "BEGIN dbms_output.put_line(regexp_replace('a' || chr(1) || 'Control]b',"
                      " '[[:cntrl:]]', '')); END;")
    assert got == ["aControl]b"]


# ------------------------------------------- supplied functions from SQL

@pytest.mark.parametrize("call, want", [
    ("dbms_lob.getlength(x)", 17), ("dbms_lob.instr(x, '[[a]]')", 7),
    ("dbms_lob.instr(x, 'o', 1, 2)", 14), ("dbms_lob.substr(x, 5, 1)", "hello"),
    ("sys.dbms_lob.getlength(x)", 17), ("utl_url.escape('a b')", "a%20b"),
])
def test_a_supplied_packages_function_works_in_sql(interp, call, want):
    """They were stubbed to NULL there, as for a package nobody had loaded."""
    interp.run_source("CREATE TABLE c (x CLOB);\nINSERT INTO c VALUES ('hello [[a]] world');\n")
    got = interp.query("SELECT %s FROM c" % call)[1][0][0]
    assert (int(got) if isinstance(want, int) else got) == want


def test_dbms_lob_durations_and_oracle_charset_names(interp):
    got = out(interp, "DECLARE c CLOB; BEGIN dbms_lob.createtemporary(c, TRUE, dbms_lob.call);"
                      " dbms_lob.writeappend(c, 3, 'abc');"
                      " dbms_output.put_line(dbms_lob.getlength(c) || ' ' || utl_url.escape('a é', TRUE, 'AL32UTF8'));"
                      " END;")
    assert got == ["3 a%20%C3%A9"]


def test_unistr_and_nchr(interp):
    """UNISTR('\\FEFF') is the byte-order mark a CSV download starts with."""
    got = out(interp, "BEGIN dbms_output.put_line(unistr('caf\\00E9 \\\\ \\D83D\\DE00') || ' '"
                      " || rawtohex(utl_raw.cast_to_raw(unistr('\\FEFF'))) || ' ' || length(nchr(65279))); END;")
    assert got == ["café \\ \U0001F600 EFBBBF 1"]
    assert interp.query("SELECT unistr('caf\\00E9') FROM dual")[1] == [("café",)]


def test_utl_compress_writes_gzip_the_way_oracle_does(interp):
    """A 10-byte header with no options, the deflate data, then CRC-32 and size: the
    layout a zip writer in PL/SQL takes apart (checked against Oracle 26ai)."""
    got = out(interp, "DECLARE g BLOB := utl_compress.lz_compress(utl_raw.cast_to_raw('hello hello hello'));"
                      " BEGIN dbms_output.put_line(rawtohex(dbms_lob.substr(g, 10, 1)) || ' '"
                      " || rawtohex(dbms_lob.substr(g, 4, dbms_lob.getlength(g) - 7)) || ' '"
                      " || utl_raw.cast_to_varchar2(utl_compress.lz_uncompress(g))); END;")
    assert got == ["1F8B0800000000000003 8088F9E5 hello hello hello"]       # the header and CRC Oracle writes


def test_utl_raw_binary_integers(interp):
    got = out(interp, "BEGIN dbms_output.put_line(rawtohex(utl_raw.cast_from_binary_integer(258, utl_raw.little_endian))"
                      " || ' ' || rawtohex(utl_raw.cast_from_binary_integer(258)) || ' '"
                      " || utl_raw.cast_to_binary_integer(hextoraw('02010000'), utl_raw.little_endian)); END;")
    assert got == ["02010000 00000102 258"]


# ------------------------------------------------ choosing an overload

OVERLOADS = """CREATE OR REPLACE PACKAGE ov AS
  TYPE ml IS RECORD (n INTEGER);
  TYPE rl IS RECORD (k INTEGER);
  TYPE va IS TABLE OF VARCHAR2(10) INDEX BY BINARY_INTEGER;
  FUNCTION m(line IN VARCHAR2, pat IN VARCHAR2, b OUT va) RETURN VARCHAR2;
  FUNCTION m(ml_ IN ml, pat IN VARCHAR2, r OUT rl) RETURN VARCHAR2;
  FUNCTION c(x IN OUT VARCHAR2) RETURN VARCHAR2;
  PROCEDURE c(x IN OUT VARCHAR2);
  PROCEDURE p(q IN VARCHAR2);
  PROCEDURE p(h IN INTEGER);
  FUNCTION handle RETURN INTEGER;
END;
/
CREATE OR REPLACE PACKAGE BODY ov AS
  FUNCTION m(line IN VARCHAR2, pat IN VARCHAR2, b OUT va) RETURN VARCHAR2 IS BEGIN RETURN 'text'; END;
  FUNCTION m(ml_ IN ml, pat IN VARCHAR2, r OUT rl) RETURN VARCHAR2 IS BEGIN r.k := 7; RETURN 'record'; END;
  FUNCTION c(x IN OUT VARCHAR2) RETURN VARCHAR2 IS BEGIN x := 'f'; RETURN 'f'; END;
  PROCEDURE c(x IN OUT VARCHAR2) IS BEGIN x := 'p'; END;
  PROCEDURE p(q IN VARCHAR2) IS BEGIN dbms_output.put_line('query ' || q); END;
  PROCEDURE p(h IN INTEGER) IS BEGIN dbms_output.put_line('handle ' || h); END;
  FUNCTION handle RETURN INTEGER IS BEGIN RETURN 3; END;
END;
/
"""


def test_a_record_argument_reaches_the_overload_of_its_type(interp):
    """OWA_PATTERN.MATCH(multi_line, pat, row_list) beside MATCH(line, pat, vc_arr)."""
    interp.run_source(OVERLOADS)
    interp.take_output()
    got = out(interp, "DECLARE m ov.ml; r ov.rl; b ov.va; BEGIN dbms_output.put_line(ov.m(m, 'x', r) || r.k"
                      " || ' ' || ov.m('a', 'x', b)); END;")
    assert got == ["record7 text"]


def test_a_call_statement_reaches_the_procedure_of_a_name_that_is_both(interp):
    """OWA_PATTERN.CHANGE is a function and a procedure."""
    interp.run_source(OVERLOADS)
    interp.take_output()
    got = out(interp, "DECLARE s VARCHAR2(5); t VARCHAR2(5); BEGIN ov.c(s); t := ov.c(t);"
                      " dbms_output.put_line(s || t); END;")
    assert got == ["pf"]


def test_a_function_call_argument_is_the_kind_it_returns(interp):
    """OWA_UTIL.CELLSPRINT(OWA_UTIL.BIND_VARIABLES(...)): the cursor overload."""
    interp.run_source(OVERLOADS)
    interp.take_output()
    assert out(interp, "BEGIN ov.p(ov.handle); ov.p('select'); END;") == ["handle 3", "query select"]


# ------------------------------------------------ the PL/SQL call stack

def test_format_call_stack_lays_out_the_frames_as_oracle_does(interp):
    """Checked against Oracle 26ai: newest first, each line counted from its own
    unit's first line, a package member named with its package."""
    interp.run_source(
        "CREATE OR REPLACE PACKAGE cs_pkg AS PROCEDURE p; END;\n/\n"
        "CREATE OR REPLACE PACKAGE BODY cs_pkg AS\n"
        "PROCEDURE p IS\n"
        "  o VARCHAR2(100);\n"
        "BEGIN\n"
        "  dbms_output.put_line(dbms_utility.format_call_stack);\n"
        "END;\n"
        "END;\n/\n"
        "CREATE OR REPLACE PROCEDURE cs_proc IS\n"
        "BEGIN\n"
        "  cs_pkg.p;\n"
        "END;\n/\n")
    interp.take_output()
    got = out(interp, "BEGIN\n  cs_proc;\nEND;")
    assert got[:3] == ["----- PL/SQL Call Stack -----", "  object      line  object", "  handle    number  name"]
    frames = [line.split("\t", 1)[1] for line in got[3:6]]
    user = interp._current_user_upper()
    assert frames == ["   5  package body %s.CS_PKG.P" % user, "   3  procedure %s.CS_PROC" % user,
                      "   2  anonymous block"]
    assert out(interp, "BEGIN dbms_output.put_line(dbms_utility.format_call_stack); END;")[3].endswith(
        "   1  anonymous block")
