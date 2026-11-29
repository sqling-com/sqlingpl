"""ALTER SESSION SET NLS_DATE_FORMAT.

A DATE keeps its time; only the default *display* drops it.  sqlingpl's
default is YYYY-MM-DD (Oracle's own DD-MON-RR is the wrong default, but an
application that asks for another format gets it).  The setting is the
session's: TO_CHAR(d), d || '', TO_DATE(text) with no mask and
SYS_CONTEXT('USERENV', 'NLS_DATE_FORMAT') follow it, in PL/SQL and in SQL --
and another session in the same process keeps its own.
"""
import io

from sqlingpl.interpreter import Interpreter

BLOCK = """DECLARE d DATE := TO_DATE('2026-12-27 15:30:45', 'YYYY-MM-DD HH24:MI:SS');
BEGIN
  DBMS_OUTPUT.PUT_LINE(d || '|' || TO_CHAR(d) || '|' || TO_CHAR(d, 'HH24:MI:SS')
                       || '|' || SYS_CONTEXT('USERENV', 'NLS_DATE_FORMAT'));
END;
/
"""


def _session():
    stream = io.StringIO()
    interp = Interpreter(database=":memory:", stream=stream)

    def run(source):
        before = stream.tell()
        interp.run_source(source)
        stream.seek(before)
        text = stream.read()
        stream.seek(0, io.SEEK_END)
        return text.strip().splitlines()
    return interp, run


def test_the_default_is_yyyy_mm_dd_and_the_time_is_kept():
    _, run = _session()
    assert run(BLOCK) == ["2026-12-27|2026-12-27|15:30:45|YYYY-MM-DD"]


def test_alter_session_sets_the_default_display():
    _, run = _session()
    assert run("ALTER SESSION SET NLS_DATE_FORMAT = 'DD-MON-YYYY';") == ["Session altered."]
    assert run(BLOCK) == ["27-DEC-2026|27-DEC-2026|15:30:45|DD-MON-YYYY"]


def test_to_date_without_a_mask_reads_the_session_format():
    _, run = _session()
    run("ALTER SESSION SET NLS_DATE_FORMAT = 'MM/DD/YYYY';")
    out = run("BEGIN DBMS_OUTPUT.PUT_LINE(TO_CHAR(TO_DATE('07/04/2026'), 'YYYY-MM-DD')); END;\n/\n")
    assert out == ["2026-07-04"]


def test_sql_to_char_of_a_date_column_follows_the_session():
    interp, run = _session()
    run("CREATE TABLE t (d DATE, v VARCHAR2(30));"
        "INSERT INTO t VALUES (TO_DATE('2026-03-05 10:11:12', 'YYYY-MM-DD HH24:MI:SS'), 'plain text');")
    query = "SELECT TO_CHAR(d), TO_CHAR(v), TO_CHAR(d, 'HH24:MI') FROM t"
    rows = lambda: interp.engine.execute(
        interp.engine.prepare(query, interp.make_resolver(interp.globals))[0], fetch=True).rows
    assert rows() == [("2026-03-05", "plain text", "10:11")]
    run("ALTER SESSION SET NLS_DATE_FORMAT = 'DD-MON-YYYY HH24:MI';")
    assert rows() == [("05-MAR-2026 10:11", "plain text", "10:11")]


def test_each_session_keeps_its_own_format():
    _, first = _session()
    _, second = _session()
    first("ALTER SESSION SET NLS_DATE_FORMAT = 'DD-MON-YYYY';")
    assert second(BLOCK) == ["2026-12-27|2026-12-27|15:30:45|YYYY-MM-DD"]
    assert first(BLOCK) == ["27-DEC-2026|27-DEC-2026|15:30:45|DD-MON-YYYY"]


def test_other_nls_settings_are_said_to_be_not_applied():
    _, run = _session()
    out = run("ALTER SESSION SET NLS_DATE_FORMAT = 'DD-MON-YYYY' NLS_LANGUAGE = 'FRENCH';")
    assert out == ["Session altered.  NLS_LANGUAGE not applied."]
