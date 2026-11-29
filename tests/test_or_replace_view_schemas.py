"""CREATE OR REPLACE VIEW must replace the view it names, in its own schema.

SQLite has no OR REPLACE for views, so the engine drops first.  The drop
was unqualified, and an unqualified DROP in SQLite takes the first match
in any attached database: a schema-less export (ledger.ddl's
CREATE OR REPLACE VIEW "CONTRACTS_V") dropped STOCKS.CONTRACTS_V and the
form that reads it found nothing.
"""
from conftest import Session


def _where(session, name):
    conn = session.interp.engine.connection
    found = []
    for _, db, _ in conn.execute("PRAGMA database_list").fetchall():
        if db == "temp":
            continue
        if conn.execute('SELECT 1 FROM "%s".sqlite_master WHERE type = '
                        "'view' AND name = ?" % db, [name]).fetchall():
            found.append(db)
    return sorted(found)


def test_unqualified_replace_leaves_another_schemas_view_alone():
    s = Session()
    try:
        s.run('CREATE TABLE "STOCKS"."CONTRACTS" (pk NUMBER);\n'
              'CREATE OR REPLACE VIEW "STOCKS"."CONTRACTS_V" AS '
              'SELECT pk FROM "STOCKS"."CONTRACTS";\n'
              'CREATE TABLE contracts (pk NUMBER);\n'
              'CREATE OR REPLACE VIEW "CONTRACTS_V" AS SELECT pk FROM contracts;\n')
        assert _where(s, "CONTRACTS_V") == ["main", "stocks"]
        # And replacing either again still touches only that one.
        s.run('CREATE OR REPLACE VIEW "CONTRACTS_V" AS SELECT pk + 1 AS pk FROM contracts;\n'
              'CREATE OR REPLACE VIEW "STOCKS"."CONTRACTS_V" AS '
              'SELECT pk FROM "STOCKS"."CONTRACTS";\n')
        assert _where(s, "CONTRACTS_V") == ["main", "stocks"]
    finally:
        s.close()
