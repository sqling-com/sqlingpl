"""ALTER TABLE ... MODIFY keeps the table when the schema has broken views,
and WHENEVER SQLERROR CONTINUE still reports what failed.

Loading stocks.ddl + purch.ddl in the browser lost most of their tables
without a word: every MODIFY rebuilds the table and renames the copy into
place, SQLite refused the rename because some unrelated view named a
schema that was not loaded, the failure path dropped the copy as well --
and CONTINUE printed nothing about any of it.
"""
from conftest import Session


def _tables(session, db):
    conn = session.interp.engine.connection
    return sorted(r[0] for r in conn.execute(
        'SELECT name FROM "%s".sqlite_master WHERE type = \'table\'' % db))


def test_modify_survives_a_broken_view_in_the_schema():
    s = Session()
    try:
        s.run('CREATE TABLE "STOCKS"."AMENDMENTS" (pk NUMBER, note VARCHAR2(10));\n'
              'INSERT INTO "STOCKS"."AMENDMENTS" VALUES (1, \'kept\');\n')
        # A view over something that does not exist, as a partial load leaves.
        s.interp.engine.connection.execute(
            "CREATE VIEW stocks.broken_v AS SELECT * FROM stocks.no_such_table")
        s.run('ALTER TABLE "STOCKS"."AMENDMENTS" MODIFY ("PK" NOT NULL ENABLE);\n')
        assert "AMENDMENTS" in _tables(s, "stocks")
        assert s.run('SELECT note FROM "STOCKS"."AMENDMENTS";\n').count("kept") or \
            any("kept" in line for line in s.run('SELECT note FROM "STOCKS"."AMENDMENTS";\n'))
    finally:
        s.close()


def test_continue_reports_the_error_and_goes_on():
    s = Session()
    try:
        out = s.run("WHENEVER SQLERROR CONTINUE\n"
                    "SELECT * FROM no_such_table;\n"
                    "CREATE TABLE after_it (x NUMBER);\n")
        assert any(line.startswith("ERROR at line") and "no_such_table" in line.lower()
                   for line in out), out
        assert "after_it" in [t.lower() for t in _tables(s, "main")]
    finally:
        s.close()
