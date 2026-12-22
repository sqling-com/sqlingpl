"""Database links inside PL/SQL (2026-12-21).  0.1.17 read t@link@qualifier in SQL;
PL/SQL's own parser still stopped at the "@" -- PLS-00103 expected ')' (found '@'):

    PROCEDURE p (p_name OUT hr.emp.last_name@hq%TYPE)        -- %TYPE through a link
    v := hr.f_bonus@hq@payroll(3);                            -- a call through a link

There is no remote database here, so the name is the local one, as in SQL.
"""
import pytest

from sqlingpl import Interpreter

SETUP = """CREATE TABLE hr_emp (last_name VARCHAR2(30));
CREATE OR REPLACE FUNCTION f_bonus (n NUMBER) RETURN NUMBER IS BEGIN RETURN n * 2; END;
/
CREATE OR REPLACE FUNCTION hr.f_bonus (n NUMBER) RETURN NUMBER IS BEGIN RETURN n * 3; END;
/
"""

UNITS = [
    "CREATE OR REPLACE PROCEDURE p1 (p_name OUT hr.hr_emp.last_name%TYPE) IS BEGIN p_name := 'a'; END;",
    "CREATE OR REPLACE PROCEDURE p2 (p_name OUT hr.hr_emp.last_name@hq%TYPE) IS BEGIN p_name := 'a'; END;",
    "CREATE OR REPLACE PROCEDURE p3 (p_name OUT hr.hr_emp.last_name@hq@payroll%TYPE) IS BEGIN p_name := 'a'; END;",
    "CREATE OR REPLACE PROCEDURE p4 (p_name OUT hr_emp.last_name%TYPE@hq) IS BEGIN p_name := 'a'; END;",
    "CREATE OR REPLACE PROCEDURE p5 (r OUT hr_emp@hq.world%ROWTYPE) IS BEGIN r.last_name := 'a'; END;",
]


@pytest.fixture(params=["sqlite", "duckdb"])
def interp(request):
    i = Interpreter(db_engine=request.param, capture_output=True)
    i.run_source(SETUP)
    i.take_output()
    return i


@pytest.mark.parametrize("unit", UNITS)
def test_an_anchor_through_a_link_compiles(interp, unit):
    interp.run_source(unit + "\n/\n")
    assert any("compiled." in line for line in interp.take_output())


@pytest.mark.parametrize("call, expected", [
    ("f_bonus@hq(2)", "4"),
    ("hr.f_bonus@hq@payroll(3)", "9"),
    ("f_bonus@hq.world(5)", "10"),
])
def test_a_call_through_a_link_is_the_local_one(interp, call, expected):
    interp.run_source("SET SERVEROUTPUT ON\nDECLARE v NUMBER; BEGIN v := %s; DBMS_OUTPUT.PUT_LINE(v); END;\n/\n" % call)
    assert interp.take_output()[-1] == expected


def test_a_procedure_called_through_a_link(interp):
    interp.run_source(UNITS[0] + "\n/\nSET SERVEROUTPUT ON\n"
                      "DECLARE v VARCHAR2(30); BEGIN p1@hq@payroll(v); DBMS_OUTPUT.PUT_LINE(v); END;\n/\n")
    assert interp.take_output()[-1] == "a"


def test_check_takes_them(tmp_path, monkeypatch, capsys):
    from sqlingpl.cli import main
    monkeypatch.chdir(tmp_path)
    (tmp_path / "units.sql").write_text(SETUP + "\n/\n".join(UNITS) + "\n/\n")
    assert main(["--check", "units.sql"]) == 0, capsys.readouterr().out
