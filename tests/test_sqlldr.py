"""sqlldr -- the Oracle SQL*Loader-compatible CLI and .ctl parser.

Covers the shapes a migrating customer script relies on: the mode
keywords (APPEND / REPLACE / TRUNCATE / INSERT), the field-delimiter
clause, TRAILING NULLCOLS, and the key=value CLI invocation.
"""

from __future__ import annotations

import os
import tempfile

import pytest

from sqlingpl import sqlldr
from sqlingpl.sql_engine import SqlEngine


# ---------------------------------------------------------------------------
# parse_control
# ---------------------------------------------------------------------------


def test_parse_minimal():
    ctl = sqlldr.parse_control(
        "LOAD DATA\nINFILE 'f.csv'\nAPPEND\nINTO TABLE t\n"
        "FIELDS TERMINATED BY ','\n(a, b)\n")
    assert ctl.infile == "f.csv"
    assert ctl.mode == "APPEND"
    assert ctl.table == "t"
    assert ctl.delimiter == ","
    assert ctl.enclosure is None
    assert ctl.trailing_nullcols is False
    assert [c[0] for c in ctl.columns] == ["a", "b"]


def test_parse_enclosure_and_trailing_nullcols():
    ctl = sqlldr.parse_control(
        "LOAD DATA\nTRUNCATE\nINTO TABLE t\n"
        "FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '\"'\n"
        "TRAILING NULLCOLS\n(a, b, c)\n")
    assert ctl.mode == "TRUNCATE"
    assert ctl.delimiter == ","
    assert ctl.enclosure == '"'
    assert ctl.trailing_nullcols is True


def test_parse_tab_terminator():
    """TAB is spelled as the word, not the character."""
    ctl = sqlldr.parse_control(
        "LOAD DATA\nAPPEND\nINTO TABLE t\n"
        "FIELDS TERMINATED BY 'TAB'\n(a)\n")
    assert ctl.delimiter == "\t"


def test_parse_default_mode_is_insert():
    """``INSERT`` is the default when no mode keyword is present."""
    ctl = sqlldr.parse_control(
        "LOAD DATA\nINTO TABLE t\nFIELDS TERMINATED BY ','\n(a)\n")
    assert ctl.mode == "INSERT"


# ---------------------------------------------------------------------------
# load_from_control
# ---------------------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path):
    csv = tmp_path / "promo.csv"
    # No header row -- Oracle sqlldr doesn't drop one unless SKIP is in
    # the control file.  Test data is the three rows the control's
    # column list binds to positionally.
    csv.write_text(
        "1,Ten,email\n"
        "2,Five,print\n"
        "3,Free,online\n")
    ctl = tmp_path / "promo.ctl"
    ctl.write_text(
        "LOAD DATA\nINFILE 'promo.csv'\nAPPEND\n"
        "INTO TABLE promotions\n"
        "FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '\"'\n"
        "TRAILING NULLCOLS\n"
        "(promo_id, promo_name, promo_subcategory)\n")
    return tmp_path, csv, ctl


def test_load_from_control_appends(workspace):
    _, _, ctl = workspace
    engine = SqlEngine(":memory:", engine="sqlite")
    engine.execute(
        "CREATE TABLE promotions "
        "(promo_id INTEGER, promo_name VARCHAR2(20), promo_subcategory VARCHAR2(20))")
    try:
        sqlldr.load_from_control(str(ctl), engine=engine)
        rows = engine.execute(
            "SELECT COUNT(*) FROM promotions", fetch=True).rows
        assert int(rows[0][0]) == 3
    finally:
        engine.close()


def test_load_from_control_truncate_wipes_first(workspace):
    tmp_path, _, _ = workspace
    ctl_t = tmp_path / "trunc.ctl"
    ctl_t.write_text(
        "LOAD DATA\nINFILE 'promo.csv'\nTRUNCATE\n"
        "INTO TABLE promotions\n"
        "FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '\"'\n"
        "TRAILING NULLCOLS\n"
        "(promo_id, promo_name, promo_subcategory)\n")
    engine = SqlEngine(":memory:", engine="sqlite")
    engine.execute(
        "CREATE TABLE promotions "
        "(promo_id INTEGER, promo_name VARCHAR2(20), promo_subcategory VARCHAR2(20))")
    engine.execute("INSERT INTO promotions VALUES (99, 'stale', 'row')")
    try:
        sqlldr.load_from_control(str(ctl_t), engine=engine)
        rows = engine.execute(
            "SELECT COUNT(*) FROM promotions", fetch=True).rows
        assert int(rows[0][0]) == 3  # stale row gone
    finally:
        engine.close()


def test_load_from_control_data_overrides_infile(workspace):
    """``data=`` wins over ``INFILE`` -- Oracle sqlldr behaviour."""
    tmp_path, _, ctl = workspace
    other = tmp_path / "other.csv"
    other.write_text("7,Alt,sms\n")
    engine = SqlEngine(":memory:", engine="sqlite")
    engine.execute(
        "CREATE TABLE promotions "
        "(promo_id INTEGER, promo_name VARCHAR2(20), promo_subcategory VARCHAR2(20))")
    try:
        sqlldr.load_from_control(str(ctl), data=str(other), engine=engine)
        rows = engine.execute(
            "SELECT promo_id FROM promotions", fetch=True).rows
        assert [int(r[0]) for r in rows] == [7]
    finally:
        engine.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_runs_end_to_end(workspace, capsys):
    tmp_path, _, ctl = workspace
    dbfile = tmp_path / "test.db"
    engine = SqlEngine(str(dbfile), engine="sqlite")
    engine.execute(
        "CREATE TABLE promotions "
        "(promo_id INTEGER, promo_name VARCHAR2(20), promo_subcategory VARCHAR2(20))")
    engine.commit()
    engine.close()

    code = sqlldr.main([
        "userid=%s" % dbfile,
        "control=%s" % ctl])
    assert code == 0

    verify = SqlEngine(str(dbfile), engine="sqlite")
    try:
        rows = verify.execute(
            "SELECT COUNT(*) FROM promotions", fetch=True).rows
        assert int(rows[0][0]) == 3
    finally:
        verify.close()


def test_cli_help_prints_usage(capsys):
    assert sqlldr.main(["--help"]) == 0
    assert "sqling-sqlldr" in capsys.readouterr().out


def test_cli_missing_control_errors(capsys):
    """Without ``control=`` the CLI exits 2 and names the required args."""
    assert sqlldr.main(["userid=:memory:"]) == 2
    assert "control" in capsys.readouterr().err
