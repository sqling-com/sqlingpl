"""csv_loader -- the standalone CSV loader library.

Covers the four library-shape promises:
  1. Text-in API (no file paths required)
  2. Preview without execute (no connection required)
  3. Plain DBAPI connections, not just SqlEngine
  4. Emit SQL as text (for redirection to a script file)
"""

from __future__ import annotations

import io
import sqlite3

import pytest

from sqlingpl import csv_loader


CTL = (
    "LOAD DATA\n"
    "APPEND\n"
    "INTO TABLE promotions\n"
    "FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '\"'\n"
    "(promo_id, promo_name, promo_subcategory)\n"
)

CSV = "1,Ten,email\n2,Five,print\n3,Free,online\n"


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


def test_preview_parses_control_and_samples_rows():
    pv = csv_loader.preview(CSV, control_text=CTL, rows=10)
    assert pv.control.table == "promotions"
    assert pv.columns == ["promo_id", "promo_name", "promo_subcategory"]
    assert len(pv.sample) == 3
    assert pv.sample[0] == ["1", "Ten", "email"]
    assert pv.warnings == []


def test_preview_without_control_builds_generic_columns():
    pv = csv_loader.preview("a,b,c\n1,2,3\n", rows=5)
    assert pv.control is None
    assert pv.columns == ["c1", "c2", "c3"]
    assert len(pv.sample) == 2


def test_preview_as_dict_is_json_shaped():
    pv = csv_loader.preview(CSV, control_text=CTL, rows=2)
    d = pv.as_dict()
    assert d["control"]["table"] == "promotions"
    assert "sample" in d and "columns" in d and "warnings" in d


def test_preview_warns_about_shape_mismatch():
    """A row with fewer fields than columns raises a warning, not an error."""
    short = "1,Ten\n2,Five,print\n"
    pv = csv_loader.preview(short, control_text=CTL, rows=5)
    assert any("row 1 has 2 fields" in w for w in pv.warnings)


# ---------------------------------------------------------------------------
# load_from_control_text -- plain DBAPI connection
# ---------------------------------------------------------------------------


def test_load_from_control_text_with_sqlite3_connection():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE promotions "
                 "(promo_id INTEGER, promo_name TEXT, promo_subcategory TEXT)")
    try:
        result = csv_loader.load_from_control_text(CTL, CSV, connection=conn)
        assert result.loaded == 3
        assert result.failures == []
        rows = list(conn.execute("SELECT * FROM promotions ORDER BY promo_id"))
        assert rows == [(1, "Ten", "email"), (2, "Five", "print"),
                        (3, "Free", "online")]
    finally:
        conn.close()


def test_load_from_control_text_truncates_in_truncate_mode():
    ctl = CTL.replace("APPEND", "TRUNCATE")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE promotions "
                 "(promo_id INTEGER, promo_name TEXT, promo_subcategory TEXT)")
    conn.execute(
        "INSERT INTO promotions VALUES (99, 'stale', 'row')")
    try:
        result = csv_loader.load_from_control_text(ctl, CSV, connection=conn)
        assert result.loaded == 3
        count = conn.execute(
            "SELECT COUNT(*) FROM promotions").fetchone()[0]
        assert count == 3        # stale row wiped
    finally:
        conn.close()


def test_load_from_control_text_with_sqlingpl_engine():
    """Same signature works against a sqlingpl SqlEngine."""
    from sqlingpl.sql_engine import SqlEngine
    engine = SqlEngine(":memory:", engine="sqlite")
    engine.execute(
        "CREATE TABLE promotions "
        "(promo_id INTEGER, promo_name VARCHAR2(20), promo_subcategory VARCHAR2(20))")
    try:
        result = csv_loader.load_from_control_text(CTL, CSV, engine=engine)
        assert result.loaded == 3
    finally:
        engine.close()


def test_load_from_control_text_requires_engine_or_connection():
    with pytest.raises(ValueError, match="engine|connection"):
        csv_loader.load_from_control_text(CTL, CSV)


# ---------------------------------------------------------------------------
# load_csv shortcut
# ---------------------------------------------------------------------------


def test_load_csv_shortcut_with_explicit_columns(tmp_path):
    data = tmp_path / "data.csv"
    data.write_text("alpha,1\nbravo,2\n")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (name TEXT, n INTEGER)")
    try:
        result = csv_loader.load_csv(
            str(data), "t", columns=["name", "n"], connection=conn)
        assert result.loaded == 2
    finally:
        conn.close()


def test_load_csv_shortcut_without_explicit_columns_uses_table_description(tmp_path):
    """``columns=`` is optional -- fall back to the table's own column order."""
    data = tmp_path / "data.csv"
    data.write_text("gamma,3\ndelta,4\n")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (name TEXT, n INTEGER)")
    try:
        result = csv_loader.load_csv(str(data), "t", connection=conn)
        assert result.loaded == 2
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# emit_sql_from_control_text -- no connection, no execute
# ---------------------------------------------------------------------------


def test_emit_sql_produces_inserts():
    statements = list(csv_loader.emit_sql_from_control_text(CTL, CSV))
    assert len(statements) == 3
    assert statements[0] == (
        'INSERT INTO "promotions" '
        '("promo_id", "promo_name", "promo_subcategory") '
        "VALUES (1, 'Ten', 'email');")


def test_emit_sql_truncate_mode_emits_delete_first():
    ctl = CTL.replace("APPEND", "TRUNCATE")
    statements = list(csv_loader.emit_sql_from_control_text(ctl, CSV))
    assert statements[0] == 'DELETE FROM "promotions";'
    assert len(statements) == 4         # DELETE + 3 INSERTs


def test_emit_sql_escapes_single_quotes():
    ctl_min = (
        "LOAD DATA\nAPPEND\nINTO TABLE items\n"
        "FIELDS TERMINATED BY ','\n(name)\n")
    data = "it's a trap\n"
    statements = list(csv_loader.emit_sql_from_control_text(ctl_min, data))
    assert "'it''s a trap'" in statements[0]


def test_emit_sql_null_for_empty_field():
    ctl_min = (
        "LOAD DATA\nAPPEND\nINTO TABLE t\n"
        "FIELDS TERMINATED BY ','\n(a, b)\n")
    data = "1,alpha\n2,\n"
    statements = list(csv_loader.emit_sql_from_control_text(ctl_min, data))
    assert statements[1].endswith("(2, NULL);")


def test_emit_sql_needs_column_list_when_control_omits_it():
    ctl_no_cols = (
        "LOAD DATA\nAPPEND\nINTO TABLE t\n"
        "FIELDS TERMINATED BY ','\n")
    data = "1,alpha\n"
    with pytest.raises(Exception, match="column list"):
        list(csv_loader.emit_sql_from_control_text(ctl_no_cols, data))


def test_emit_sql_accepts_columns_argument_as_fallback():
    """When the control omits the list, ``columns=`` fills it in."""
    ctl_no_cols = (
        "LOAD DATA\nAPPEND\nINTO TABLE t\n"
        "FIELDS TERMINATED BY ','\n")
    data = "1,alpha\n"
    statements = list(csv_loader.emit_sql_from_control_text(
        ctl_no_cols, data, columns=["id", "name"]))
    assert len(statements) == 1
    assert statements[0].startswith('INSERT INTO "t" ("id", "name")')
