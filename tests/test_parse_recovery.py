"""A statement that will not parse costs that statement, not the script --
when the script runs under WHENEVER SQLERROR CONTINUE.

A LEDGER schema export lost all 167 tables to one column-level GRANT, and the
ACCTS export lost everything to a stray line reading ``sql``: the whole
script is parsed before any of it runs, so a single syntax error rejected
the lot.  Under the default WHENEVER SQLERROR EXIT that is still so.
"""
import pytest

from conftest import Session
from sqlingpl.errors import PlsqlSyntaxError


def _tables(session):
    conn = session.interp.engine.connection
    return sorted(r[0].lower() for r in conn.execute(
        "SELECT name FROM main.sqlite_master WHERE type = 'table'"))


def test_column_level_grant_parses():
    s = Session()
    try:
        out = s.run('CREATE TABLE t (clear_date DATE);\n'
                    'CREATE ROLE recon_adm;\n'
                    'GRANT UPDATE ("CLEAR_DATE") ON t TO recon_adm;\n'
                    'GRANT SELECT, UPDATE (a, b) ON t TO PUBLIC;\n')
        assert not any(line.startswith("ERROR") for line in out), out
    finally:
        s.close()


def test_continue_reports_a_syntax_error_and_runs_the_rest():
    s = Session()
    try:
        out = s.run("WHENEVER SQLERROR CONTINUE\n"
                    "CREATE TABLE before_it (x NUMBER);\n"
                    "CREATE TABLE broken (x NUMBER,);\n"
                    "CREATE OR REPLACE PROCEDURE p IS\nBEGIN\n  x := ;\nEND;\n/\n"
                    "CREATE TABLE after_it (x NUMBER);\n")
        errors = [line for line in out if line.startswith("ERROR at line")]
        assert len(errors) == 2, out
        assert errors[0].startswith("ERROR at line 3:"), errors
        assert errors[1].startswith("ERROR at line 6:"), errors
        assert {"before_it", "after_it"} <= set(_tables(s))
        assert "broken" not in _tables(s)
    finally:
        s.close()


def test_continue_already_in_force_counts():
    s = Session()
    try:
        s.run("WHENEVER SQLERROR CONTINUE\n")
        out = s.run("sql\nCREATE TABLE swallowed (x NUMBER);\n"
                    "CREATE TABLE kept (x NUMBER);\n")
        assert any(line.startswith("ERROR at line 1:") for line in out), out
        assert "kept" in _tables(s)
    finally:
        s.close()


def test_exit_still_rejects_the_whole_script():
    s = Session()
    try:
        with pytest.raises(PlsqlSyntaxError):
            s.interp.run_source("CREATE TABLE never (x NUMBER);\n"
                                "BEGIN x := ; END;\n/\n")
        assert "never" not in _tables(s)
    finally:
        s.close()


def test_continue_after_the_error_does_not_count():
    s = Session()
    try:
        with pytest.raises(PlsqlSyntaxError):
            s.interp.run_source("BEGIN x := ; END;\n/\n"
                                "WHENEVER SQLERROR CONTINUE\n"
                                "CREATE TABLE later (x NUMBER);\n")
    finally:
        s.close()
