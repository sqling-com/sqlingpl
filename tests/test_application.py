"""Application manifests and the schema map (sqlingpl.application).

The manifest tests need no server.  The MariaDB ones are skipped unless the
local container answers (see test_mariadb), and clean up the databases they
make.
"""
from __future__ import annotations

import io
import json
import os
import uuid
from decimal import Decimal

import pytest

from sqlingpl import application
from sqlingpl.application import ManifestError
from sqlingpl.mariadb import SchemaMap


def manifest(**overrides):
    data = {
        "application": "SHOP",
        "schemas": {"HR": {"scripts": ["hr.ddl"]},
                    "SALES": {"scripts": ["sales.ddl"], "default": True},
                    "ARCHIVE": {}},
        "load_order": ["HR", "SALES"],
        "after_load": ["grants.sql"],
        "instances": {
            "local": {"engine": "sqlite", "database": "shop.db"},
            "maria": {"engine": "mariadb", "server": "mariadb://u@h:3306",
                      "prefix": "shop_test"},
            "pg": {"engine": "postgres", "server": "postgresql://h/shop"},
        },
    }
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# Reading a manifest
# ---------------------------------------------------------------------------

def test_a_manifest_reads_with_paths_from_its_own_folder(tmp_path):
    path = tmp_path / "shop.app.json"
    path.write_text(json.dumps(manifest()))
    app = application.load(str(path))
    assert app.name == "SHOP"
    assert list(app.schemas) == ["HR", "SALES", "ARCHIVE"]
    assert app.default_schema == "SALES"
    assert app.scripts_in_order() == [str(tmp_path / "hr.ddl"),
                                      str(tmp_path / "sales.ddl"),
                                      str(tmp_path / "grants.sql")]
    assert app.instance("local").database == str(tmp_path / "shop.db")


def test_the_first_schema_is_the_default_when_none_says_so():
    data = manifest(schemas={"HR": {}, "SALES": {}})
    data.pop("load_order")
    assert application.from_dict(data).default_schema == "HR"


def test_schema_names_are_oracles_upper_case():
    app = application.from_dict(manifest(schemas={"hr": {}, "Sales": {"default": True}},
                                         load_order=["hr", "sales"]))
    assert list(app.schemas) == ["HR", "SALES"] and app.load_order == ["HR", "SALES"]


@pytest.mark.parametrize("change, message", [
    ({"application": ""}, "name the application"),
    ({"schemas": {}}, "at least one schema"),
    ({"schemas": {"HR": {"default": True}, "SALES": {"default": True}}},
     "only one schema can be the default"),
    ({"load_order": ["HR", "NOPE"]}, "not in \"schemas\""),
    ({"load_order": ["HR"]}, "leaves out SALES"),
    ({"schemas": {"HR": {"scritps": []}}}, "unknown setting scritps"),
    ({"colour": "blue"}, "unknown setting colour"),
    ({"instances": {"x": {"engine": "db2"}}}, "engine must be one of"),
    ({"instances": {"x": {"engine": "oracle", "server": "h/d"}}},
     "user/password@host:port/service"),
    ({"instances": {"x": {"engine": "oracle", "server": "u/p@h/d",
                          "prefix": "p"}}}, "takes no \"prefix\""),
    ({"instances": {"x": {"engine": "mariadb"}}}, "needs a \"server\" URL"),
    ({"instances": {"x": {"engine": "sqlite"}}}, "needs a \"database\" file"),
    ({"instances": {"x": {"engine": "sqlite", "database": "a.db", "prefix": "p"}}},
     "is its own file"),
    ({"instances": {"x": {"engine": "postgres", "server": "postgresql://h/d",
                          "prefix": "p"}}}, "database of its own"),
    ({"instances": {"x": {"engine": "mariadb", "server": "mariadb://h",
                          "prefix": "Bad-Prefix"}}}, "lower-case letters"),
    ({"instances": {"x": {"engine": "mariadb", "server": "mariadb://h",
                          "prefix": "p" * 50}}}, "longer than MariaDB allows"),
    ({"instances": {"x": {"engine": "sqlite", "bundle": "a.zip"}}},
     "not supported yet"),
])
def test_a_manifest_that_cannot_be_used_says_why(change, message):
    with pytest.raises(ManifestError) as caught:
        application.from_dict(manifest(**change))
    assert message in str(caught.value)


def test_unreadable_files_say_so(tmp_path):
    with pytest.raises(ManifestError, match="cannot read"):
        application.load(str(tmp_path / "missing.json"))
    bad = tmp_path / "bad.json"
    bad.write_text("{ not json")
    with pytest.raises(ManifestError, match="not valid JSON"):
        application.load(str(bad))


def test_choosing_an_instance():
    app = application.from_dict(manifest())
    with pytest.raises(ManifestError, match="has 3 instances; name one"):
        app.instance()
    assert app.instance("pg").engine == "postgres"
    with pytest.raises(ManifestError, match="no instance 'nope'"):
        app.instance("nope")
    assert application.from_dict(manifest(default_instance="maria")).instance().name == "maria"


# ---------------------------------------------------------------------------
# Where each schema lives
# ---------------------------------------------------------------------------

def test_physical_names_per_engine():
    app = application.from_dict(manifest())
    assert app.instance("maria").schema_map() == {
        "HR": "shop_test__hr", "SALES": "shop_test__sales", "ARCHIVE": "shop_test__archive"}
    # Postgres keeps the Oracle names, in a database of the instance's own.
    assert app.instance("pg").physical("HR") == "hr"
    assert app.instance("maria").target() == "mariadb://u@h:3306/shop_test__sales"
    assert app.instance("pg").target() == "postgresql://h/shop"


def test_qualifiers_are_pointed_at_the_instance():
    m = SchemaMap({"HR": "shop_a__hr", "SALES": "shop_a__sales"})
    assert m.apply('SELECT e.name FROM HR.EMP e JOIN "SALES"."ORDERS" o ON 1 = 1') == \
        "SELECT e.name FROM shop_a__hr.EMP e JOIN shop_a__sales.\"ORDERS\" o ON 1 = 1"
    assert m.apply("SELECT 'HR.EMP' FROM dual") == "SELECT 'HR.EMP' FROM dual"
    # Three parts: schema.package.function.
    assert m.apply("SELECT SALES.PKG.F(1) FROM dual") == \
        "SELECT shop_a__sales.PKG.F(1) FROM dual"


def test_an_alias_named_like_a_schema_is_the_alias():
    m = SchemaMap({"HR": "shop_a__hr"})
    assert m.apply("SELECT hr.name FROM HR.EMP hr WHERE hr.id = 1") == \
        "SELECT hr.name FROM shop_a__hr.EMP hr WHERE hr.id = 1"
    assert m.apply("SELECT hr.x FROM t1 a, staff hr") == \
        "SELECT hr.x FROM t1 a, staff hr"


def test_the_map_reads_both_ways():
    m = SchemaMap({"HR": "shop_a__hr"})
    assert m.physical("hr") == "shop_a__hr" and m.physical("OTHER") == "OTHER"
    assert m.logical("shop_a__hr") == "HR" and m.table("HR.EMP") == "shop_a__hr.EMP"


def test_dictionary_owners_are_the_codes_names():
    from sqlingpl import dictionary
    views = dictionary.definitions("mariadb", "sqlingpl_sys_x.",
                                   {"HR": "shop_a__hr", "SALES": "shop_a__sales"})
    assert "WHEN 'shop_a__hr' THEN 'HR'" in views["ALL_TABLES"]


# ---------------------------------------------------------------------------
# Opening instances
# ---------------------------------------------------------------------------

_SCRIPT = """
CREATE TABLE HR.EMP (id NUMBER(4) PRIMARY KEY, name VARCHAR2(20));
CREATE TABLE SALES.ORDERS (id NUMBER(4) PRIMARY KEY, emp_id NUMBER(4), total NUMBER(8,2));
INSERT INTO HR.EMP VALUES (1, '%s');
INSERT INTO ORDERS VALUES (10, 1, 99.5);
COMMIT;
CREATE VIEW ORDERS_V AS SELECT o.id, o.emp_id, e.name FROM ORDERS o JOIN HR.EMP e ON e.id = o.emp_id;
CREATE OR REPLACE FUNCTION emp_name(p NUMBER) RETURN VARCHAR2 IS v VARCHAR2(20);
BEGIN SELECT name INTO v FROM HR.EMP WHERE id = p; RETURN v; END;
/
"""


def _run(instance, who):
    interp = instance.open(stream=io.StringIO())
    try:
        interp.run_source(_SCRIPT % who)
        return (interp.engine.execute(
                    "SELECT name, emp_name(emp_id) FROM ORDERS_V", fetch=True).rows,
                interp.engine.execute(
                    "SELECT owner, table_name FROM all_tables "
                    "WHERE table_name IN ('EMP', 'ORDERS') ORDER BY 1", fetch=True).rows)
    finally:
        interp.close()


def test_a_sqlite_instance_attaches_every_schema(tmp_path):
    data = manifest(instances={"local": {"engine": "sqlite", "database": "shop.db"}})
    instance = application.from_dict(data, str(tmp_path)).instance()
    rows, owners = _run(instance, "ann")
    assert rows == [("ann", "ann")]
    assert owners == [("HR", "EMP"), ("SALES", "ORDERS")]


from test_mariadb import live, SERVER   # noqa: E402  -- shares its skip


@live
def test_two_mariadb_instances_on_one_server_keep_apart():
    token = uuid.uuid4().hex[:6]
    data = manifest(instances={
        name: {"engine": "mariadb", "server": SERVER, "prefix": "t%s_%s" % (token, name)}
        for name in ("a", "b")})
    app = application.from_dict(data)
    try:
        rows_a, owners_a = _run(app.instance("a"), "ann")
        rows_b, owners_b = _run(app.instance("b"), "bob")
        assert rows_a == [("ann", "ann")] and rows_b == [("bob", "bob")]
        # The dictionary names schemas as the code does, in either copy.
        assert owners_a == owners_b == [("HR", "EMP"), ("SALES", "ORDERS")]
    finally:
        import pymysql
        from sqlingpl.mariadb import parse_target, catalog_for
        target = parse_target(SERVER)
        target.pop("database")
        c = pymysql.connect(autocommit=True, **target)
        cur = c.cursor()
        for name in ("a", "b"):
            for schema in app.instance(name).schema_map().values():
                for database in (schema, catalog_for(schema)):
                    cur.execute("DROP DATABASE IF EXISTS `%s`" % database)
        c.close()


def test_the_cli_opens_an_instance(tmp_path, capsys):
    from sqlingpl import cli
    data = manifest(instances={"local": {"engine": "sqlite", "database": "shop.db"}})
    (tmp_path / "shop.app.json").write_text(json.dumps(data))
    code = cli.main(["--app", str(tmp_path / "shop.app.json"), "-c",
                     "SELECT SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') AS s FROM dual;"])
    assert code in (0, None)
    assert "SALES" in capsys.readouterr().out


def test_instance_without_app_is_refused(capsys):
    from sqlingpl import cli
    assert cli.main(["--instance", "x", "-c", "SELECT 1 FROM dual;"]) == 2
    assert "--instance needs --app" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Loading (Instance.load, sqling --load)
# ---------------------------------------------------------------------------

_HR = """
CREATE TABLE emp (id NUMBER(4) PRIMARY KEY, name VARCHAR2(20));
INSERT INTO emp VALUES (1, 'Ann');
CREATE OR REPLACE FUNCTION emp_name(p NUMBER) RETURN VARCHAR2 IS v VARCHAR2(20);
BEGIN SELECT name INTO v FROM emp WHERE id = p; RETURN v; END;
/
"""
_SALES = """
CREATE TABLE "SALES"."ORDERS" (id NUMBER(6) PRIMARY KEY, emp_id NUMBER(4));
CREATE TABLE "SALES"."ORDER_LOG" (msg VARCHAR2(60));
CREATE OR REPLACE TRIGGER "SALES"."ORDERS_AI" AFTER INSERT ON "SALES"."ORDERS" FOR EACH ROW
BEGIN INSERT INTO "SALES"."ORDER_LOG" VALUES ('order ' || :NEW.id); END;
/
Insert into SALES.ORDERS (ID,EMP_ID) values (10,1);
CREATE VIEW "SALES"."ORDERS_V" AS SELECT o.id, HR.emp_name(o.emp_id) AS seller FROM SALES.ORDERS o;
"""
_AFTER = """
INSERT INTO no_such_table VALUES (1);
"""


def _app(folder, instances):
    for name, text in (("hr.ddl", _HR), ("sales.ddl", _SALES), ("after.sql", _AFTER)):
        (folder / name).write_text(text)
    data = {"application": "SHOP",
            "schemas": {"HR": {"scripts": ["hr.ddl"]},
                        "SALES": {"scripts": ["sales.ddl"], "default": True}},
            "load_order": ["HR", "SALES"], "after_load": ["after.sql"],
            "instances": instances}
    (folder / "shop.app.json").write_text(json.dumps(data))
    return application.load(str(folder / "shop.app.json"))


def _load_and_check(instance):
    instance.drop()
    interp = instance.open(stream=io.StringIO())
    try:
        report = instance.load(interp)
        rows = interp.engine.execute("SELECT id, seller FROM ORDERS_V", fetch=True).rows
        logged_during_load = interp.engine.execute(
            "SELECT COUNT(*) FROM ORDER_LOG", fetch=True).rows[0][0]
        interp.run_source("INSERT INTO ORDERS VALUES (11, 1);\nCOMMIT;\n")
        logged_after = interp.engine.execute(
            "SELECT msg FROM ORDER_LOG", fetch=True).rows
        owners = interp.engine.execute(
            "SELECT owner, object_name FROM all_objects WHERE object_name IN "
            "('EMP', 'EMP_NAME', 'ORDERS') ORDER BY 2", fetch=True).rows
    finally:
        interp.close()
    assert [s.errors for s in report.steps] == [0, 0, 1]
    assert "NO_SUCH_TABLE" in report.steps[2].samples[0][1].upper()
    assert "1 errors" in report.text() and "after.sql: 1 error" in report.text()
    assert rows == [(Decimal(10), "Ann")]
    # A load runs with triggers off, as an import does; they are on again after.
    assert logged_during_load == 0 and logged_after == [("order 11",)]
    # hr.ddl's unqualified objects landed in HR, which was current for it.
    assert owners == [("HR", "EMP"), ("HR", "EMP_NAME"), ("SALES", "ORDERS")]


def test_a_load_builds_each_schema_from_its_scripts(tmp_path):
    app = _app(tmp_path, {"local": {"engine": "sqlite", "database": "shop.db"}})
    _load_and_check(app.instance())


def test_a_missing_script_stops_the_load_before_it_starts(tmp_path):
    app = _app(tmp_path, {"local": {"engine": "sqlite", "database": "shop.db"}})
    os.remove(tmp_path / "sales.ddl")
    interp = app.instance().open(stream=io.StringIO())
    try:
        with pytest.raises(ManifestError, match="no such file .*sales.ddl"):
            app.instance().load(interp)
        assert interp.engine.object_kind("HR.EMP") is None     # nothing ran
    finally:
        interp.close()


def test_the_cli_loads_and_says_how_it_went(tmp_path, capsys):
    from sqlingpl import cli
    _app(tmp_path, {"local": {"engine": "sqlite", "database": "shop.db"}})
    manifest_path = str(tmp_path / "shop.app.json")
    assert cli.main(["--app", manifest_path, "--load"]) == 1        # one error
    err = capsys.readouterr().err
    assert "[1/3] HR  hr.ddl" in err and "Loaded SHOP into instance local" in err
    # Loading again over what is there fails on every CREATE; --fresh starts over.
    assert cli.main(["--app", manifest_path, "--load", "--fresh"]) == 1
    assert "dropping the schemas of instance local" in capsys.readouterr().err


def test_load_and_fresh_need_their_partners(capsys):
    from sqlingpl import cli
    assert cli.main(["--load", "-c", "SELECT 1 FROM dual;"]) == 2
    assert cli.main(["--fresh", "-c", "SELECT 1 FROM dual;"]) == 2
    err = capsys.readouterr().err
    assert "--load needs --app" in err and "--fresh only goes with --load" in err


@live
def test_a_load_into_a_mariadb_instance(tmp_path):
    prefix = "tl%s" % uuid.uuid4().hex[:6]
    app = _app(tmp_path, {"m": {"engine": "mariadb", "server": SERVER, "prefix": prefix}})
    try:
        _load_and_check(app.instance())
    finally:
        app.instance().drop()


def _postgres_server():
    url = os.environ.get("SQLINGPL_PG_URL")
    if not url:
        return None
    try:
        import psycopg
        psycopg.connect(url, connect_timeout=2).close()
        return url
    except Exception:
        return None


@pytest.mark.skipif(_postgres_server() is None, reason="no Postgres at SQLINGPL_PG_URL")
def test_a_load_into_a_postgres_instance(tmp_path):
    # A database of the instance's own, made for the test and dropped after.
    import psycopg
    url = _postgres_server()
    name = "tl_%s" % uuid.uuid4().hex[:8]
    base = url.rsplit("/", 1)[0]
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("CREATE DATABASE %s" % name)
    try:
        app = _app(tmp_path, {"p": {"engine": "postgres", "server": "%s/%s" % (base, name)}})
        _load_and_check(app.instance())
    finally:
        with psycopg.connect(url, autocommit=True) as c:
            c.execute("DROP DATABASE IF EXISTS %s WITH (FORCE)" % name)



def test_current_schema_is_the_codes_name():
    m = SchemaMap({"HR": "shop_a__hr", "SALES": "shop_a__sales"})
    from sqlingpl.mariadb import to_mariadb
    sql = to_mariadb("SELECT SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') FROM dual",
                     current_schema=m.current_schema_sql())
    assert "WHEN 'shop_a__sales' THEN 'SALES'" in sql
