"""A column of an object type, named the way Oracle code names it.

``people.home addr_t`` is stored as HOME_STREET and HOME_CITY. Reading or
changing it as ``p.home.city``, ``p.home`` (into a variable or a cursor
record), ``SET p.home.city = ...`` or ``SET home = addr_t(...)`` failed
before; and a session after the one that made the table did not know the
column was an object at all, so even INSERT ... addr_t(...) failed there.
"""
import os

import pytest

from sqlingpl import Interpreter

TYPES = """
CREATE OR REPLACE TYPE addr_t AS OBJECT (street VARCHAR2(30), city VARCHAR2(20));
/
CREATE OR REPLACE TYPE cust_t AS OBJECT (name VARCHAR2(20), addr addr_t);
/
CREATE TABLE people (id NUMBER, home addr_t);
INSERT INTO people VALUES (1, addr_t('Elm', 'Miami'));
INSERT INTO people VALUES (2, addr_t('Oak', 'Tampa'));
CREATE TABLE customers (id NUMBER, c cust_t);
INSERT INTO customers VALUES (1, cust_t('Ann', addr_t('Pine', 'Ocala')));
COMMIT;
"""


def _rows(s, sql):
    # As shown: DuckDB's NUMBER comes back 1.000, which the engine shows as 1.
    from sqlingpl.types import to_display
    return [tuple(to_display(v) if v is not None else None for v in row) for row in s.query(sql)[1]]


def _out(s, source):
    s.take_output()
    s.run_source("SET SERVEROUTPUT ON\n" + source)
    return s.take_output()


@pytest.fixture(params=["sqlite", "duckdb"])
def database(request, tmp_path):
    if request.param == "duckdb":
        pytest.importorskip("duckdb")
    path = str(tmp_path / ("o." + ("duckdb" if request.param == "duckdb" else "sqlite")))
    return lambda: Interpreter(database=path, db_engine=request.param, capture_output=True)


@pytest.fixture
def s(database):
    session = database()
    session.run_source(TYPES)
    yield session
    session.close()


def test_an_attribute_in_select_and_where(s):
    assert _rows(s, "SELECT p.id, p.home.city FROM people p ORDER BY p.id") == [("1", "Miami"), ("2", "Tampa")]
    assert _rows(s, "SELECT p.id FROM people p WHERE p.home.city = 'Tampa'") == [("2",)]


def test_an_attribute_updated(s):
    s.run_source("UPDATE people p SET p.home.city = 'Orlando' WHERE p.id = 2;")
    assert _rows(s, "SELECT home_city FROM people WHERE id = 2") == [("Orlando",)]


def test_the_whole_object_replaced_and_nulled(s):
    s.run_source("UPDATE people SET home = addr_t('Pine', 'Naples') WHERE id = 1;\n"
                 "UPDATE people p SET p.home = NULL WHERE p.id = 2;")
    assert _rows(s, "SELECT id, home_street, home_city FROM people ORDER BY id") == [
        ("1", "Pine", "Naples"), ("2", None, None)]


def test_the_whole_object_into_a_variable_and_a_cursor_record(s):
    assert _out(s, """
DECLARE
  h addr_t;
BEGIN
  SELECT p.home INTO h FROM people p WHERE p.id = 1;
  DBMS_OUTPUT.PUT_LINE(h.street || ', ' || h.city);
  FOR r IN (SELECT p.id, p.home FROM people p ORDER BY p.id) LOOP
    DBMS_OUTPUT.PUT_LINE(r.id || ' ' || r.home.city);
  END LOOP;
END;
/""") == ["Elm, Miami", "1 Miami", "2 Tampa"]


def test_a_nested_object(s):
    assert _rows(s, "SELECT x.c.name, x.c.addr.city FROM customers x") == [("Ann", "Ocala")]
    s.run_source("UPDATE customers x SET x.c.addr.city = 'Tampa';\n"
                 "UPDATE customers SET c = cust_t('Bob', addr_t('Oak', 'Ocala')) WHERE id = 1;")
    assert _out(s, """
DECLARE v cust_t;
BEGIN
  SELECT x.c INTO v FROM customers x WHERE x.id = 1;
  DBMS_OUTPUT.PUT_LINE(v.name || ' / ' || v.addr.street || ' / ' || v.addr.city);
END;
/""") == ["Bob / Oak / Ocala"]


def test_an_object_shows_as_sql_plus_shows_it(s):
    from sqlingpl.types import to_display
    value = s.query("SELECT x.c FROM customers x")[1][0][0]
    assert to_display(value) == "CUST_T('Ann', ADDR_T('Pine', 'Ocala'))"


def test_a_later_session_knows_the_object_columns(database):
    first = database()
    first.run_source(TYPES)
    first.close()
    later = database()
    later.run_source("INSERT INTO people VALUES (3, addr_t('Bay', 'Destin'));\n"
                     "UPDATE people p SET p.home.city = 'Naples' WHERE p.id = 1;")
    assert _rows(later, "SELECT p.id, p.home.city FROM people p ORDER BY p.id") == [
        ("1", "Naples"), ("2", "Tampa"), ("3", "Destin")]
    later.run_source("DROP TABLE people;")
    assert [n for n, _ in later.catalog.object_tables()] == ["CUSTOMERS"]


def test_tables_without_object_columns_are_untouched(s):
    s.run_source("CREATE TABLE plain (id NUMBER, city VARCHAR2(20));\n"
                 "INSERT INTO plain VALUES (1, 'X');")
    assert _rows(s, "SELECT p.city FROM plain p") == [("X",)]
    assert _rows(s, "SELECT pl.id, p.home.city FROM plain pl, people p WHERE p.id = pl.id") == [("1", "Miami")]


def _postgres():
    env = os.environ.get("SQLINGPL_PG_URL")
    for dsn in filter(None, (env, "dbname=sqlingpl_test")):
        try:
            import psycopg
            psycopg.connect(dsn, connect_timeout=2).close()
            return dsn
        except Exception:
            continue
    return None


PG = _postgres()


@pytest.mark.skipif(PG is None, reason="No PostgreSQL reachable")
def test_object_columns_on_postgres():
    s = Interpreter(database=PG, db_engine="postgres", capture_output=True)
    try:
        s.run_source("DROP TABLE IF EXISTS customers;\nDROP TABLE IF EXISTS people;")
        s.run_source(TYPES)
        assert _rows(s, "SELECT p.home.city FROM people p WHERE p.id = 2") == [("Tampa",)]
        s.run_source("UPDATE customers x SET x.c.addr.city = 'Tampa';")
        assert _out(s, """
DECLARE v cust_t;
BEGIN
  SELECT x.c INTO v FROM customers x WHERE x.id = 1;
  DBMS_OUTPUT.PUT_LINE(v.name || ' / ' || v.addr.city);
END;
/""") == ["Ann / Tampa"]
    finally:
        s.run_source("DROP TABLE customers;\nDROP TABLE people;")
        s.close()
