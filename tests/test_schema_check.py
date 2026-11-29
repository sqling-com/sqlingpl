"""sqlingpl.schema_check: problems in a loaded schema, with the Oracle fix."""
from conftest import Session
from sqlingpl import schema_check, subset

SETUP = """
CREATE TABLE "S"."ORD" (PK NUMBER, CUST_FK NUMBER, CRE_DATE DATE);
CREATE TABLE "S"."CUST" (PK NUMBER);
CREATE TABLE "S"."NOTES" (PK NUMBER, CUST_FK NUMBER);
CREATE TABLE "S"."LOOSE" (A NUMBER, B VARCHAR2(5));
CREATE TABLE "S"."ORD_HIST" (PK NUMBER, CUST_FK NUMBER);
CREATE TABLE "S"."CUST_BKUP" (PK NUMBER);
ALTER TABLE "S"."CUST" ADD CONSTRAINT "CUST_PK" PRIMARY KEY ("PK");
ALTER TABLE "S"."ORD" ADD CONSTRAINT "ORD_CUST_FK" FOREIGN KEY ("CUST_FK") REFERENCES "S"."CUST" ("PK");
"""


def run(**kw):
    s = Session()
    s.run(SETUP)
    engine = s.interp.engine
    catalog = subset.Catalog(engine.connection)
    fks = subset.load_keys(catalog, engine.system_table("sqlingpl_constraint"))
    out = schema_check.check(catalog, fks, **kw)
    s.close()
    return out


def by(findings, kind):
    return {f["table"]: f for f in findings if f["check"] == kind}


def test_findings_and_their_sql():
    f = run()
    nopk = by(f, "no_primary_key")
    assert nopk["S.ORD"]["sql"] == 'ALTER TABLE "S"."ORD" ADD CONSTRAINT "ORD_PK" PRIMARY KEY ("PK");'
    assert nopk["S.LOOSE"]["sql"].startswith("-- ALTER TABLE")           # nothing obvious
    assert "S.CUST" not in nopk                                           # has one
    fk = by(f, "missing_fk")
    assert fk["S.NOTES"]["sql"] == ('ALTER TABLE "S"."NOTES" ADD CONSTRAINT "NOTES_CUST_FK_FK" '
                                    'FOREIGN KEY ("CUST_FK") REFERENCES "S"."CUST" ("PK");')
    ix = by(f, "unindexed_fk")
    assert ix["S.ORD"]["sql"] == 'CREATE INDEX "S"."ORD_CUST_FK_IX" ON "S"."ORD" ("CUST_FK");'
    nul = by(f, "all_nullable")
    assert 'MODIFY ("CRE_DATE" NOT NULL)' in nul["S.ORD"]["sql"]
    assert 'MODIFY ("CUST_FK" NOT NULL)' in nul["S.ORD"]["sql"]
    assert set(by(f, "copy_table")) == {"S.CUST_BKUP"}                    # a backup
    assert not any(x["table"] == "S.ORD_HIST" for x in f)                 # history: design


def test_names_fit_oracle_and_skip_works():
    assert len(schema_check._ident("A" * 40, "_PK")) == 30
    assert schema_check._ident("ABC_DEF_", "_FK") == "ABC_DEF_FK"
    assert run(skip=["S"]) == []
    assert not any(x["table"] == "S.LOOSE" for x in run(exclude=["S.LOO*"]))


UNIQUE_SETUP = """
CREATE TABLE "U"."IDX_KEY" (CODE VARCHAR2(5) NOT NULL, D VARCHAR2(9));
CREATE UNIQUE INDEX "U"."IDX_KEY_UX" ON "U"."IDX_KEY" ("CODE");
CREATE TABLE "U"."NULL_KEY" (CODE VARCHAR2(5), D VARCHAR2(9));
CREATE UNIQUE INDEX "U"."NULL_KEY_UX" ON "U"."NULL_KEY" ("CODE");
CREATE TABLE "U"."CONS_KEY" (A NUMBER NOT NULL, B NUMBER NOT NULL);
ALTER TABLE "U"."CONS_KEY" ADD CONSTRAINT "CONS_KEY_UK" UNIQUE ("A", "B");
"""


def run_unique():
    s = Session()
    s.run(UNIQUE_SETUP)
    engine = s.interp.engine
    catalog = subset.Catalog(engine.connection)
    fks = subset.load_keys(catalog, engine.system_table("sqlingpl_constraint"))
    out = schema_check.check(catalog, fks)
    s.close()
    return out


def test_a_not_null_unique_key_counts_as_the_primary_key():
    f = run_unique()
    nopk = by(f, "no_primary_key")
    assert "U.IDX_KEY" not in nopk          # unique index on a NOT NULL column
    assert "U.CONS_KEY" not in nopk         # unique constraint from the DDL
    assert "U.IDX_KEY" not in by(f, "all_nullable")


def test_a_unique_key_that_allows_null_is_still_reported():
    nopk = by(run_unique(), "no_primary_key")
    assert "allows NULL in CODE" in nopk["U.NULL_KEY"]["detail"]
    assert 'MODIFY ("CODE" NOT NULL)' in nopk["U.NULL_KEY"]["sql"]
    assert 'PRIMARY KEY ("CODE")' in nopk["U.NULL_KEY"]["sql"]
