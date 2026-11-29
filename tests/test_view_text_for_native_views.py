"""USER_VIEWS / ALL_VIEWS.TEXT for views sqlingpl did not create.

TEXT came only from sqlingpl's record of each CREATE VIEW, so a database
made elsewhere -- Northwind's "Alphabetical list of products" -- listed
its views with no text.  It now falls back to SQLite's stored CREATE
VIEW, in whichever schema the view lives.
"""
import sqlite3

from sqlingpl import Interpreter


def _rows(db, sql):
    db.run_source(sql)
    out = db.take_output()
    return [line for line in (out if isinstance(out, list) else [out])
            if line.startswith("|")][1:]


def test_native_views_report_their_text(tmp_path):
    path = str(tmp_path / "nw.sqlite")
    raw = sqlite3.connect(path)
    raw.executescript(
        "CREATE TABLE Products (ProductID INTEGER, ProductName TEXT, [Unit Price] NUMERIC);"
        "CREATE VIEW [Alphabetical list of products] AS SELECT * FROM Products;")
    raw.commit()
    raw.close()

    conn = sqlite3.connect(path)
    conn.execute("ATTACH ':memory:' AS stocks")
    conn.execute("CREATE VIEW stocks.native_v AS SELECT 1 AS one")
    db = Interpreter(connection=conn, capture_output=True)
    db.run_source('CREATE OR REPLACE VIEW "Made Here" AS SELECT ProductName FROM Products;\n')

    rows = _rows(db, "SELECT view_name, text FROM all_views ORDER BY view_name;\n")
    by_name = {r.split("|")[1].strip(): r.split("|")[2].strip() for r in rows}
    assert "CREATE VIEW [Alphabetical list of products]" in by_name["ALPHABETICAL LIST OF PRODUCTS"]
    assert "native_v" in by_name["NATIVE_V"]
    assert "SELECT ProductName FROM Products" in by_name["MADE HERE"]
    # and the bracketed name still queries
    assert _rows(db, "SELECT COUNT(*) AS n FROM [Alphabetical list of products];\n")
