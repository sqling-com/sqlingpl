"""Several scripts in one run (2026-12-21):

    sqlingpl -d app.db views.sql tables.sql report.sql 3

Any word after the first script that ends in .sql is another script, run after it in
the same session; the other words are &1, &2 ...  A view the first script leaves waiting
(it reads a table a later script makes) is made as soon as that table is, so no
resubmit file is needed.  A later script that is not there is skipped with a warning;
EXIT ends one script, not the run; WHENEVER SQLERROR EXIT stops the run.
"""
import os

import pytest

from sqlingpl.cli import main

VIEWS = ("SET DEFINE ON\nCREATE OR REPLACE FORCE VIEW v_orders AS SELECT id, amt * &1 AS amt FROM orders_t;\n"
         "EXIT\n")
TABLES = "CREATE TABLE orders_t (id NUMBER, amt NUMBER);\nINSERT INTO orders_t VALUES (1, 10);\nCOMMIT;\nEXIT\n"
REPORT = "SELECT id, amt FROM v_orders;\n"


@pytest.fixture
def scripts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "views.sql").write_text(VIEWS)
    (tmp_path / "tables.sql").write_text(TABLES)
    (tmp_path / "report.sql").write_text(REPORT)
    return tmp_path


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_a_later_script_makes_what_a_waiting_view_reads(scripts, capsys, engine):
    status = main(["-e", engine, "views.sql", "tables.sql", "missing.resubmit.sql", "report.sql", "3"])
    captured = capsys.readouterr()
    assert status == 0
    assert "| 1  | 30  |" in captured.out                   # &1 reached the view; report.sql ran
    assert "no such file: missing.resubmit.sql -- skipped" in captured.err
    assert not os.path.exists("views.resubmit.sql")          # nothing was left waiting


def test_what_still_waits_at_the_end_goes_to_the_resubmit_file(scripts, capsys):
    main(["-e", "duckdb", "views.sql", "report.sql", "3"])
    assert os.path.exists("views.resubmit.sql")
    assert "v_orders" in open("views.resubmit.sql").read().lower()


def test_whenever_sqlerror_exit_stops_the_run(scripts, capsys):
    (scripts / "failing.sql").write_text("WHENEVER SQLERROR EXIT FAILURE\nSELECT * FROM no_such_table;\n")
    status = main(["failing.sql", "tables.sql"])
    assert status != 0
    assert "Table created" not in capsys.readouterr().out


def test_check_takes_several_scripts(scripts, capsys):
    status = main(["--check", "tables.sql", "views.sql", "report.sql", "--define", "1=3"])
    out = capsys.readouterr().out
    assert status == 0 and "in 3 files" in out
