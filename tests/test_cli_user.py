"""sqlingpl --user NAME (2026-12-21): the session's user and current schema before
the first script, as ALTER SESSION SET CURRENT_SCHEMA = NAME would set them.  A name
written without a schema is NAME's; HR.T_QUAL stays in HR.

DuckDB made the schema but never used it: an unqualified CREATE TABLE went to main
while the dictionary said SALES, and SALES.T_PLAIN was then ORA-00942.  The schema goes
first on DuckDB's search_path now.
"""
import pytest

from sqlingpl.cli import main

DDL = """CREATE TABLE t_plain (n NUMBER);
CREATE TABLE hr.t_qual (n NUMBER);
CREATE OR REPLACE VIEW v_plain AS SELECT n FROM t_plain;
CREATE OR REPLACE PROCEDURE p_plain AS BEGIN NULL; END;
/
INSERT INTO sales.t_plain VALUES (1);
SELECT owner || '.' || object_name AS o FROM all_objects
 WHERE object_name IN ('T_PLAIN', 'T_QUAL', 'V_PLAIN', 'P_PLAIN') ORDER BY object_name;
SELECT SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') AS cs FROM dual;
SELECT COUNT(*) AS c FROM sales.v_plain;
"""


@pytest.fixture
def script(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ddl.sql").write_text(DDL)
    return tmp_path


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_unqualified_names_are_the_users_qualified_keep_their_own(script, capsys, engine):
    assert main(["-e", engine, "--user", "sales", "ddl.sql"]) == 0
    out = capsys.readouterr().out
    for name in ("SALES.P_PLAIN", "SALES.T_PLAIN", "HR.T_QUAL", "SALES.V_PLAIN"):
        assert name in out, out
    assert "| SALES " in out and "| 1 " in out           # CURRENT_SCHEMA; the row went into SALES.T_PLAIN
    assert "Session altered" not in out                # quiet: nothing was written to say so


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_a_file_keeps_them_in_the_schema(script, capsys, engine):
    db = str(script / ("u." + engine))
    assert main(["-e", engine, "-d", db, "-u", "sales", "ddl.sql"]) == 0
    capsys.readouterr()
    assert main(["-e", engine, "-d", db, "-c", "SELECT n FROM sales.t_plain"]) == 0
    assert "| 1 " in capsys.readouterr().out


def test_check_takes_user(script, capsys):
    (script / "uses.sql").write_text("SELECT n FROM sales.t_plain;\nSELECT n FROM t_plain;\n")
    status = main(["--check", "uses.sql", "--schema", "ddl.sql", "--user", "sales"])
    out = capsys.readouterr().out
    assert status == 0 and "0 errors" in out, out
