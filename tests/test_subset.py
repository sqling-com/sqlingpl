"""sqlingpl.subset on a plain sqlingpl session -- the Workbench's setting.

The keys come from sqlingpl's own constraint catalog (no DDL text), and the
Oracle script it writes, run here in testing mode, selects each kept table's
rows: the newest seed rows by primary key, their children, the parents of
everything kept, and a self-reference followed to the top.
"""
import re

import pytest

from conftest import Session
from sqlingpl import subset

SETUP = """
CREATE TABLE "S"."REGION" (ID NUMBER, NAME VARCHAR2(20));
CREATE TABLE "S"."EMP" (ID NUMBER, MANAGER_ID NUMBER, REGION_ID NUMBER);
CREATE TABLE "S"."ORD" (ID NUMBER, EMP_ID NUMBER, STATUS VARCHAR2(10));
CREATE TABLE "S"."ITEM" (ORD_ID NUMBER, LINE NUMBER);
CREATE TABLE "S"."LU_STATUS" (STATUS VARCHAR2(10), NOTE VARCHAR2(10));
ALTER TABLE "S"."REGION" ADD CONSTRAINT "REGION_PK" PRIMARY KEY ("ID");
ALTER TABLE "S"."EMP" ADD CONSTRAINT "EMP_PK" PRIMARY KEY ("ID");
ALTER TABLE "S"."ORD" ADD CONSTRAINT "ORD_PK" PRIMARY KEY ("ID");
ALTER TABLE "S"."LU_STATUS" ADD CONSTRAINT "LU_STATUS_PK" PRIMARY KEY ("STATUS");
ALTER TABLE "S"."EMP" ADD CONSTRAINT "EMP_MGR_FK" FOREIGN KEY ("MANAGER_ID") REFERENCES "S"."EMP" ("ID");
ALTER TABLE "S"."EMP" ADD CONSTRAINT "EMP_REG_FK" FOREIGN KEY ("REGION_ID") REFERENCES "S"."REGION" ("ID");
ALTER TABLE "S"."ORD" ADD CONSTRAINT "ORD_EMP_FK" FOREIGN KEY ("EMP_ID") REFERENCES "S"."EMP" ("ID");
ALTER TABLE "S"."ITEM" ADD CONSTRAINT "ITEM_ORD_FK" FOREIGN KEY ("ORD_ID") REFERENCES "S"."ORD" ("ID");
INSERT INTO "S"."REGION" VALUES (1, 'north');
INSERT INTO "S"."REGION" VALUES (2, 'south');
INSERT INTO "S"."EMP" VALUES (1, NULL, 1);
INSERT INTO "S"."EMP" VALUES (2, 1, 1);
INSERT INTO "S"."EMP" VALUES (3, 2, 2);
INSERT INTO "S"."LU_STATUS" VALUES ('OPEN', 'o');
INSERT INTO "S"."LU_STATUS" VALUES ('SHIPPED', 's');
""" + "".join("INSERT INTO \"S\".\"ORD\" VALUES (%d, %d, '%s');\n"
              "INSERT INTO \"S\".\"ITEM\" VALUES (%d, 1);\n"
              % (o, (o % 3) + 1, "OPEN" if o % 2 else "SHIPPED", o) for o in range(1, 31))


@pytest.fixture
def model():
    s = Session()
    s.run(SETUP)
    engine = s.interp.engine
    catalog = subset.Catalog(engine.connection)
    fks = subset.load_keys(catalog, engine.system_table("sqlingpl_constraint"))
    yield s, catalog, fks
    s.close()


def selected(conn, text):
    out = {}
    for stmt in re.findall(r"^SELECT \* FROM .*?;$", text, re.S | re.M):
        table = re.match(r'SELECT \* FROM "[^"]+"\."([^"]+)"', stmt).group(1)
        out[table] = sorted(conn.execute(stmt.rstrip(";")).fetchall(), key=repr)
    return out


def test_keys_come_from_the_catalog(model):
    _, catalog, fks = model
    assert len(fks) == 4
    assert catalog.pks[catalog.find("S", "ORD")] == ["ID"]


def test_newest_seed_rows_and_their_closure(model):
    s, catalog, fks = model
    edges = subset.resolve_edges(catalog, fks)
    text, tables = subset.oracle_script(catalog, edges, ["S.ORD:3"], "x.sql", testing=True)
    rows = selected(s.interp.engine.connection, text)
    assert [r[0] for r in rows["ORD"]] == [28, 29, 30]          # newest by ID
    assert sorted(r[0] for r in rows["ITEM"]) == [28, 29, 30]   # their children
    assert sorted(r[0] for r in rows["EMP"]) == [1, 2, 3]       # reps + manager chain
    assert [t[1].upper() for t in tables].index("EMP") < \
        [t[1].upper() for t in tables].index("ORD")             # parents first


def test_declared_fk_and_suggestions(model):
    s, catalog, fks = model
    lines = subset.suggest_fks(catalog, fks)
    assert '--fk "S.ORD(STATUS)=S.LU_STATUS(STATUS)"' not in lines   # STATUS is generic
    extra = subset.declared_fks(["S.ORD(STATUS)=S.LU_STATUS(STATUS)"])
    edges = subset.resolve_edges(catalog, fks + extra, exclude=["S.ITEM"])
    text, tables = subset.oracle_script(catalog, edges, ["S.ORD:2"], "x.sql", testing=True)
    names = [t[1].upper() for t in tables]
    assert "LU_STATUS" in names and "ITEM" not in names


def test_bad_input_raises_instead_of_exiting(model):
    _, catalog, _ = model
    with pytest.raises(ValueError):
        subset.parse_seed("S.NOPE", catalog)
    with pytest.raises(ValueError):
        subset.declared_fks(["not a key"])


def test_order_by_overrides_the_newest_first_default(model):
    s, catalog, fks = model
    edges = subset.resolve_edges(catalog, fks)
    text, _ = subset.oracle_script(catalog, edges, ["S.ORD:3:STATUS = 'OPEN' ORDER BY ID"],
                                   "x.sql", testing=True)
    rows = selected(s.interp.engine.connection, text)
    assert [r[0] for r in rows["ORD"]] == [1, 3, 5]             # oldest open ones
    text, _ = subset.oracle_script(catalog, edges, ["S.ORD:2:ORDER BY ID"], "x.sql")
    assert 'ORDER BY ID FETCH FIRST 2 ROWS ONLY' in text


def test_split_order_by_leaves_subqueries_and_strings_alone():
    f = subset.split_order_by
    assert f("STATUS = 'A' ORDER BY CRE_DATE DESC") == ("STATUS = 'A'", "CRE_DATE DESC")
    assert f("ORDER BY X") == ("", "X")
    assert f("A IN (SELECT a FROM t ORDER BY b)") == ("A IN (SELECT a FROM t ORDER BY b)", "")
    assert f("NOTE = 'ORDER BY x'") == ("NOTE = 'ORDER BY x'", "")


def test_suggests_a_column_named_like_a_declared_fk():
    # DISB_FK is declared on one child; another child carries the same column
    # with no constraint -- the case that hid LEDGER's DISBURSEMENTS_COMMENTS.
    s = Session()
    try:
        s.run('CREATE TABLE "F"."DISB" (PK NUMBER);\n'
              'CREATE TABLE "F"."DETAILS" (PK NUMBER, DISB_FK NUMBER);\n'
              'CREATE TABLE "F"."COMMENTS" (PK NUMBER, DISB_FK NUMBER);\n'
              'CREATE TABLE "F"."COMMENTS_HISTS" (PK NUMBER, DISB_FK NUMBER);\n'
              'CREATE TABLE "F"."DETAILS_T" (PK NUMBER, DISB_FK NUMBER);\n'
              'ALTER TABLE "F"."DISB" ADD CONSTRAINT "DISB_PK" PRIMARY KEY ("PK");\n'
              'ALTER TABLE "F"."DETAILS" ADD CONSTRAINT "D_FK" FOREIGN KEY ("DISB_FK") '
              'REFERENCES "F"."DISB" ("PK");\n')
        engine = s.interp.engine
        catalog = subset.Catalog(engine.connection)
        fks = subset.load_keys(catalog, engine.system_table("sqlingpl_constraint"))
        lines = subset.suggest_fks(catalog, fks)
        assert '--fk "F.COMMENTS(DISB_FK)=F.DISB(PK)"' in lines
        assert not any("DETAILS(DISB_FK)" in l for l in lines)       # already declared
        assert not any("_HISTS" in l or "DETAILS_T" in l for l in lines)  # copies
    finally:
        s.close()


def test_suggestions_leave_out_skipped_schemas_and_excluded_tables():
    s = Session()
    try:
        s.run('CREATE TABLE "F"."DISB" (PK NUMBER);\n'
              'CREATE TABLE "F"."DETAILS" (PK NUMBER, DISB_FK NUMBER);\n'
              'CREATE TABLE "F"."COMMENTS" (PK NUMBER, DISB_FK NUMBER);\n'
              'ALTER TABLE "F"."DISB" ADD CONSTRAINT "DISB_PK" PRIMARY KEY ("PK");\n'
              'ALTER TABLE "F"."DETAILS" ADD CONSTRAINT "D_FK" FOREIGN KEY ("DISB_FK") '
              'REFERENCES "F"."DISB" ("PK");\n')
        engine = s.interp.engine
        catalog = subset.Catalog(engine.connection)
        fks = subset.load_keys(catalog, engine.system_table("sqlingpl_constraint"))
        line = '--fk "F.COMMENTS(DISB_FK)=F.DISB(PK)"'
        assert line in subset.suggest_fks(catalog, fks)
        assert subset.suggest_fks(catalog, fks, skip=["F"]) == []
        assert line not in subset.suggest_fks(catalog, fks, exclude=["F.COMMENTS"])   # child
        assert line not in subset.suggest_fks(catalog, fks, exclude=["F.DIS*"])       # parent
    finally:
        s.close()


def test_full_tables_are_copied_whole_and_first(model):
    s, catalog, fks = model
    edges = subset.resolve_edges(catalog, fks)
    full = subset.resolve_full(catalog, ["S.LU_*", "S.REGION"])
    names = [t[1].upper() for t in full]
    assert names == ["LU_STATUS", "REGION"]
    text, tables = subset.oracle_script(catalog, edges, ["S.ORD:2"], "x.sql",
                                        testing=True, full=full)
    order = [t[1].upper() for t in tables]
    assert order[:2] == ["LU_STATUS", "REGION"]                 # first
    assert 'SELECT * FROM "S"."LU_STATUS";' in text              # whole
    assert "-- copied whole (code tables): S.LU_STATUS, S.REGION" in text
    # Not traced through: no WITH clause builds a set for a full table, and
    # the data tables' sets never read one.
    assert 'SELECT * FROM "S"."REGION" t WHERE' not in text
    assert "REGION" not in text.split('SELECT * FROM "S"."REGION";')[1]


def test_code_table_suggestions(model):
    _, catalog, fks = model
    names = dict(subset.suggest_code_tables(catalog, fks))
    assert "S.LU_STATUS" in names                                # by name
    assert "S.REGION" in names                                   # referenced, refers to none
    assert "S.ITEM" not in names
    assert subset.suggest_code_tables(catalog, fks, skip=["S"]) == []


def test_settings_round_trip(model):
    s, _, _ = model
    conn = s.interp.engine.connection
    table = s.interp.engine.system_table(subset.SETTINGS_TABLE)
    assert subset.load_settings(conn, table) == {}
    subset.save_settings(conn, table, {"full": ["S.LU_*"], "skip": ["FA"]})
    assert subset.load_settings(conn, table) == {"full": ["S.LU_*"], "skip": ["FA"]}


def test_percent_is_a_wildcard_too():
    from sqlingpl.subset import excluded
    assert excluded("STOCKS", "LU_STATUSES", set(), ["STOCKS.LU_%"])
    assert excluded("STOCKS", "AMEND_HISTS", set(), ["%.%_HISTS"])
    assert not excluded("STOCKS", "CONTRACTS", set(), ["STOCKS.LU_%"])
