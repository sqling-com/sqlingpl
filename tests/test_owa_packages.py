"""The PL/SQL Web Toolkit's OWA packages in the engine itself -- outside a web request,
as in SQL*Plus (the PL/SQL playground, a script). What SHOWPAGE prints was checked
against Oracle 26ai (tests/oracle_diff/owa.sql); the gateway's side is owart's tests."""
import pytest

from sqlingpl import Interpreter


@pytest.fixture
def interp():
    i = Interpreter(capture_output=True)
    yield i
    i.close()


def say(interp, block):
    interp.run_source(block + "\n/\n")
    return interp.take_output()


def test_mime_header_and_showpage_as_sqlplus_shows_them(interp):
    assert say(interp, "BEGIN htp.init; owa_util.mime_header('text/plain'); htp.p('hi'); owa_util.showpage; END;") == [
        "Content-type: text/plain", "Content-length: 3", "", "hi"]
    # no header of its own: Oracle's default one; and the page read once
    assert say(interp, "BEGIN htp.init; htp.p('a'); owa_util.showpage; owa_util.showpage; END;") == [
        "Content-type: text/html", "Content-length: 2", "", "a"]


def test_the_cgi_environment_outside_a_request(interp):
    assert say(interp, "BEGIN dbms_output.put_line('[' || owa_util.get_cgi_env('REQUEST_METHOD') || ']'); END;") == ["[]"]
    got = say(interp, "DECLARE n owa.vc_arr; v owa.vc_arr; BEGIN n(1) := 'REQUEST_METHOD'; v(1) := 'GET';"
                      " owa.init_cgi_env(1, n, v); dbms_output.put_line(owa_util.get_cgi_env('REQUEST_METHOD')"
                      " || owa.num_cgi_vars); END;")
    assert got == ["GET1"]


def test_the_query_printers_write_a_line_a_row(interp):
    interp.run_source("CREATE TABLE t (id NUMBER, name VARCHAR2(9));\nINSERT INTO t VALUES (1, 'Ann');\n")
    interp.take_output()
    got = say(interp, "DECLARE more BOOLEAN; BEGIN htp.init; more := owa_util.tablePrint('t', 'BORDER',"
                      " owa_util.html_table, 'id, name'); owa_util.showpage; END;")
    assert got[3:] == ["<table  BORDER>", "<tr>", "<th>id</th>", "<th>name</th>", "</tr>", "<tr>",
                       '<td align="left">1</td>', '<td align="left">Ann</td>', "</tr>", "</table>"]


def test_the_other_owa_packages(interp):
    got = say(interp, "DECLARE s VARCHAR2(50) := 'Hello World'; n INTEGER; m owa_text.multi_line; BEGIN"
                      " n := owa_pattern.change(s, 'o', '[&]', 'g'); owa_text.stream2multi('a' || CHR(10) || 'b', m);"
                      " dbms_output.put_line(n || ' ' || s || ' ' || m.num_rows || ' ' || owa_util.get_version); END;")
    assert got == ["2 Hell[o] W[o]rld 2 3.0.0.0.0"]


def test_a_database_s_own_package_of_a_toolkit_name_wins(interp):
    interp.run_source("CREATE OR REPLACE PACKAGE owa_text AS FUNCTION mine RETURN VARCHAR2; END;\n/\n"
                      "CREATE OR REPLACE PACKAGE BODY owa_text AS FUNCTION mine RETURN VARCHAR2 IS"
                      " BEGIN RETURN 'mine'; END; END;\n/\n")
    interp.take_output()
    assert say(interp, "BEGIN dbms_output.put_line(owa_text.mine); END;") == ["mine"]


def test_the_toolkits_own_routines_are_not_the_users(interp):
    """Supplied, as Oracle's SYS packages are: nothing in the user's catalog."""
    say(interp, "BEGIN htp.init; owa_util.mime_header; END;")
    assert interp.catalog.load("OWA_UTIL", "PACKAGE") is None


def test_a_prompt_with_an_apostrophe(interp):
    """The lexer read the apostrophe as a string opening and the script stopped."""
    interp.run_source("PROMPT === the toolkit's own ===\nBEGIN dbms_output.put_line('x\\d'); END;\n/\n")
    assert interp.take_output() == ["=== the toolkit's own ===", "x\\d"]
    interp.run_source("DECLARE\n  prompt VARCHAR2(9) := 'it''s';\nBEGIN\n  dbms_output.put_line(prompt);\nEND;\n/\n")
    assert interp.take_output() == ["it's"]
