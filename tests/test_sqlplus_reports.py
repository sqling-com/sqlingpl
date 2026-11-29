"""SQL*Plus reports, against SQL*Plus itself.

Each script below was run through Oracle's own SQL*Plus (26ai Free, tabs
expanded) and its output recorded here; sqlingpl has to print the same thing,
line for line.  Then the pieces a 1992 report script leans on: continued
TTITLEs, COLUMN NEW_VALUE, SPOOL under TERMOUT OFF -- and the hooks a host
uses to run one without touching its own disk or shell.
"""
import io

from sqlingpl import Interpreter

BREAKS_AND_TOTALS = "set feedback off\nset linesize 60\nset pagesize 14\ncreate table rep_emp (deptno number, ename varchar2(10), sal number, descr varchar2(80));\ninsert into rep_emp values (10, 'KING', 5000, 'A long description that should wrap at a word boundary nicely here');\ninsert into rep_emp values (10, 'CLARK', 2450, 'short');\ninsert into rep_emp values (20, 'SMITH', 800, 'tiny');\nttitle left 'Page ' sql.pno\ncolumn deptno format 999\ncolumn ename format a10\ncolumn sal format 99999\ncolumn descr format A20 word_wrap\ncolumn empid heading 'Employee|ID' format 999990\ncompute sum label 'TOTAL' of sal on report\nbreak on report\nselect deptno, ename, sal, descr, deptno empid from rep_emp order by deptno, ename;\nttitle off\nclear breaks\nclear computes\ncolumn deptno noprint\nbreak on deptno\ncompute sum of sal on deptno\nselect deptno, ename, sal from rep_emp order by deptno, ename;\n"

BREAKS_AND_TOTALS_SQLPLUS = '\nPage          1\n                                              Employee\nDEPTNO ENAME         SAL DESCR                      ID\n------ ---------- ------ -------------------- --------\n    10 CLARK        2450 short                      10\n    10 KING         5000 A long description         10\n                         that should wrap at\n                         a word boundary\n                         nicely here\n\n    20 SMITH         800 tiny                       20\n                  ------\nTOTAL               8250\n\nENAME         SAL\n---------- ------\nCLARK        2450\nKING         5000\n           ------\n             7450\nSMITH         800\n           ------\n              800'

PAGES = "set feedback off\nset pagesize 6\nttitle left 'Page ' sql.pno\nselect level n from dual connect by level <= 6;\nset newpage 3\nselect level n from dual connect by level <= 3;\n"

PAGES_SQLPLUS = '\nPage          1\n         N\n----------\n         1\n         2\n\nPage          2\n         N\n----------\n         3\n         4\n\nPage          3\n         N\n----------\n         5\n         6\n\n\n\nPage          1\n         N\n----------\n         1\n\n\n\nPage          2\n         N\n----------\n         2\n\n\n\nPage          3\n         N\n----------\n         3'


def run(source):
    i = Interpreter(database=":memory:", capture_output=True)
    i.run_source(source)
    return "\n".join(i.take_output()).rstrip("\n")


def test_breaks_totals_wrapping_and_headings_as_sqlplus_prints_them():
    assert run(BREAKS_AND_TOTALS) == BREAKS_AND_TOTALS_SQLPLUS


def test_pages_titles_and_newpage_as_sqlplus_prints_them():
    assert run(PAGES) == PAGES_SQLPLUS


SCRIPT = """set feedback off
set termout off
set pagesize 30
set linesize 50
column dname new_value dept_title noprint
select dname from depts where deptno = '&1';
spool dept_report
ttitle center '&dept_title Staff' skip 1-
       left 'Department &1' right 'Page' sql.pno skip 2
column ename format a10 heading 'Name'
column sal format 99,990 heading 'Salary'
break on report
compute sum of sal on report
select ename, sal from staff where deptno = '&1' order by ename;
prompt
spool off
host pprint dept_report.lst
exit
"""


def interpreter():
    i = Interpreter(database=":memory:", capture_output=True)
    i.run_source("SET DEFINE ON\nSET FEEDBACK OFF\n"
                 "CREATE TABLE depts (deptno NUMBER, dname VARCHAR2(20));\n"
                 "INSERT INTO depts VALUES (10, 'Accounting');\n"
                 "CREATE TABLE staff (deptno NUMBER, ename VARCHAR2(10), sal NUMBER);\n"
                 "INSERT INTO staff VALUES (10, 'KING', 5000);\n"
                 "INSERT INTO staff VALUES (10, 'CLARK', 2450);\n")
    i.take_output()
    return i


def test_a_report_script_runs_through_the_hooks():
    i = interpreter()
    files, hosts = {}, []

    class Spool(io.StringIO):
        def __init__(self, name):
            super().__init__()
            self.name = name

        def close(self):
            files[self.name] = self.getvalue()
            super().close()
    i.script_loader = lambda path: SCRIPT if path.lower().startswith("dept") else None
    i.spool_opener = lambda path, mode: Spool(path if "." in path else path + ".lst")
    i.host_handler = lambda command: hosts.append(command) or True
    i.run_source("@dept_rpt 10\n")
    report = files["dept_report.lst"].split("\n")
    # NEW_VALUE gave the title its department; the continued TTITLE is whole.
    assert report[1].strip() == "Accounting Staff"
    assert report[2].startswith("Department 10") and report[2].endswith("Page         1")
    assert "CLARK" in files["dept_report.lst"] and "7,450" in files["dept_report.lst"]
    assert hosts == ["pprint dept_report.lst"]
    # TERMOUT OFF: nothing of the report on the screen.
    assert not any("CLARK" in line for line in i.take_output())


def test_a_trailing_hyphen_continues_a_report_command():
    out = run("SET FEEDBACK OFF\nTTITLE LEFT 'one' SKIP 1-\n      LEFT 'two'\n"
              "COLUMN x FORMAT 9\nSELECT 1 x FROM dual;\n").split("\n")
    assert out[1:3] == ["one", "two"]


def test_userenv_in_sql():
    assert run("SELECT USERENV('TERMINAL') FROM dual;")
