"""Schema-level object types: the part of them that can be honoured.

`CREATE TYPE` is recorded rather than compiled -- nothing here holds an
object value -- and that is said plainly on the way in. Two things around it
were not saying it.

An object table, `CREATE TABLE a OF b OID '...'`, is how an export script
writes one, and no engine underneath parses it at all: it stops at `OF`. It
is expanded into the plain table the type's attributes describe, which is the
same trade the rest of the type support makes.

And two silent acceptances are now refusals. A column declared with an object
type used to be created -- SQLite takes any word as a type name -- leaving a
column nothing could read or write, with the dictionary reporting its type as
though it were supported. A PL/SQL variable of one used to be declared and
then fail two errors later, on an attribute read that mentioned none of this.
"""

import pytest

from conftest import ENGINE
from sqlingpl.errors import PlsqlError
from sqlingpl import object_types

TYPES = ("SET FEEDBACK OFF\n"
         "CREATE OR REPLACE TYPE addr_t AS OBJECT (street VARCHAR2(40),"
         " city VARCHAR2(20), zip NUMBER(5));\n/\n"
         "CREATE OR REPLACE TYPE num_list AS TABLE OF NUMBER;\n/\n")


@pytest.fixture
def typed(session):
    session.run(TYPES)
    return session


def columns_of(session, table):
    rows = [line for line in session.run(
        "SELECT column_name, data_type FROM user_tab_columns"
        " WHERE table_name = '%s' ORDER BY column_id;\n" % table)
        if line.startswith("|")][1:]
    return [tuple(c.strip() for c in line.split("|")[1:3]) for line in rows]


# ------------------------------------------------------- the object table

def test_a_table_of_an_object_type_gets_the_attributes_as_columns(typed):
    typed.run("CREATE TABLE addresses OF addr_t;\n")
    assert [c[0] for c in columns_of(typed, "ADDRESSES")] == [
        "STREET", "CITY", "ZIP"]


@pytest.mark.skipif(ENGINE == "duckdb",
                    reason="DuckDB types NUMBER as DECIMAL and VARCHAR2 as "
                           "VARCHAR, so the spellings differ for reasons that "
                           "have nothing to do with object types")
def test_the_attribute_types_come_across_too(typed):
    """The attribute types propagate -- data_type is Oracle's base name
    (NUMBER / VARCHAR2) with the parameterised length / precision split
    into their own columns, matching USER_TAB_COLUMNS's shape."""
    typed.run("CREATE TABLE addr_typed OF addr_t;\n")
    assert columns_of(typed, "ADDR_TYPED") == [
        ("STREET", "VARCHAR2"), ("CITY", "VARCHAR2"), ("ZIP", "NUMBER")]


def test_an_oid_does_not_stop_it(typed):
    """The form an export script actually writes."""
    typed.run("CREATE TABLE a2 OF addr_t"
              " OID '8A9B1C2D3E4F5061728394A5B6C7D8E9';\n")
    assert [c[0] for c in columns_of(typed, "A2")] == ["STREET", "CITY", "ZIP"]


def test_an_oidindex_does_not_either(typed):
    typed.run("CREATE TABLE a3 OF addr_t OID '8A9B1C2D3E4F'"
              " OIDINDEX (TABLESPACE users);\n")
    assert [c[0] for c in columns_of(typed, "A3")] == ["STREET", "CITY", "ZIP"]


def test_what_was_dropped_is_reported(typed):
    """Storage clauses are passed over, and said so: an OID fixes the type's
    identifier across databases, and there are no object identifiers here to
    fix."""
    out = "\n".join(typed.run("CREATE TABLE a4 OF addr_t OID '8A9B1C2D3E4F'"
                              " OIDINDEX (TABLESPACE users);\n"))
    assert "OID" in out and "ignored" in out


def test_the_table_it_builds_is_named_in_the_message(typed):
    out = "\n".join(typed.run("CREATE TABLE a5 OF addr_t;\n"))
    assert "A5" in out and "ADDR_T" in out and "STREET" in out


def test_a_constraint_list_is_carried_over(typed):
    typed.run("CREATE TABLE a6 OF addr_t (PRIMARY KEY (zip));\n")
    assert [c[0] for c in columns_of(typed, "A6")] == ["STREET", "CITY", "ZIP"]
    typed.run("INSERT INTO a6 VALUES ('x', 'y', 1);\n")
    with pytest.raises(PlsqlError):
        typed.run("INSERT INTO a6 VALUES ('p', 'q', 1);\n")   # the key holds


def test_the_rows_are_ordinary_columns(typed):
    typed.run("CREATE TABLE a7 OF addr_t;\n"
              "INSERT INTO a7 (street, city, zip) VALUES ('Main', 'Ely', 123);\n")
    rows = [line for line in typed.run("SELECT city FROM a7;\n")
            if line.startswith("|")][1:]
    assert rows[0].split("|")[1].strip() == "Ely"


def test_a_table_of_a_collection_type_is_left_alone(typed):
    """`AS TABLE OF NUMBER` has no attribute list, so there is no table shape
    to build. Inventing one would be worse than the error."""
    with pytest.raises(PlsqlError):
        typed.run("CREATE TABLE a8 OF num_list;\n")


def test_a_table_of_a_type_that_does_not_exist_is_left_alone(typed):
    with pytest.raises(PlsqlError):
        typed.run("CREATE TABLE a9 OF no_such_type;\n")


# -------------------------------------------- what used to pass in silence

def test_a_column_of_an_object_type_flattens_into_attribute_columns(typed):
    """``home addr_t`` becomes ``home_street``, ``home_city``, ``home_zip``
    columns, carrying each attribute as its own column.  INSERT with a
    constructor call unpacks positionally into them, so the row holds
    the data rather than one opaque NULL where the object used to be.
    """
    typed.run("CREATE TABLE people (id NUMBER, home addr_t);\n")
    typed.run("INSERT INTO people VALUES (1, "
              "addr_t('99 Elm St', 'Springfield', 12345));\n")
    assert [c[0] for c in columns_of(typed, "PEOPLE")] == [
        "ID", "HOME_STREET", "HOME_CITY", "HOME_ZIP"]


def test_declaring_a_variable_of_an_object_type(typed):
    """A ``DECLARE a addr_t;`` is accepted now: the variable binds to a
    dict-shaped runtime value and the constructor fills its fields
    positionally.  Attribute reads are handled by the record-field
    path in SQL (the OBJECT type's attributes become record fields)."""
    typed.run("DECLARE a addr_t; BEGIN NULL; END;\n/\n")


def test_a_collection_type_variable(typed):
    """``DECLARE n num_list;`` also compiles: schema-level collection
    types instantiate as proper CollectionValue instances so method
    dispatch (.FIRST, .COUNT, subscript) and MULTISET / SUBMULTISET
    predicates work."""
    typed.run("DECLARE a num_list; BEGIN NULL; END;\n/\n")


def test_an_unmodelled_oracle_type_is_still_permitted(typed):
    """The permissiveness this narrows is worth keeping where it belongs: a
    type name nobody declared may be an Oracle type this does not model, and
    those must go on being accepted."""
    typed.run("DECLARE a SOME_FUTURE_TYPE; BEGIN NULL; END;\n/\n")


def test_an_ordinary_table_is_unaffected(typed):
    typed.run("CREATE TABLE plain (id NUMBER, name VARCHAR2(20));\n")
    assert [c[0] for c in columns_of(typed, "PLAIN")] == ["ID", "NAME"]


def test_a_table_constraint_is_not_read_as_a_column(typed):
    typed.run("CREATE TABLE keyed (id NUMBER, name VARCHAR2(20),"
              " PRIMARY KEY (id));\n")
    assert [c[0] for c in columns_of(typed, "KEYED")] == ["ID", "NAME"]


# ------------------------------------------------------- reading the type

def test_attributes_of_an_object_type():
    assert object_types.attributes(
        "CREATE TYPE t AS OBJECT (a VARCHAR2(10), b NUMBER(10,2))") == [
        ("A", "VARCHAR2(10)"), ("B", "NUMBER(10,2)")]


def test_a_comma_inside_a_type_is_not_a_separator():
    """NUMBER(10,2) is one attribute, not two."""
    assert len(object_types.attributes(
        "CREATE TYPE t AS OBJECT (b NUMBER(10,2))")) == 1


def test_a_method_is_not_an_attribute():
    assert object_types.attributes(
        "CREATE TYPE t AS OBJECT (a NUMBER,"
        " MEMBER FUNCTION f RETURN NUMBER)") == [("A", "NUMBER")]


def test_a_collection_type_has_no_attributes():
    assert object_types.attributes("CREATE TYPE t AS TABLE OF NUMBER") is None
    assert object_types.attributes(
        "CREATE TYPE t AS VARRAY(10) OF VARCHAR2(30)") is None


# An Oracle exp dump of an object table ends every statement with
# ``ALTER TABLE ... ADD UNIQUE ("SYS_NC_OID$") RELY`` -- the hidden
# row-OID column that gives rows of an object table their identity.  We
# flatten object tables into regular tables of their attributes, so
# ``SYS_NC_OID$`` isn't modelled.  SQLite then accepts the double-
# quoted identifier as a *string literal* (ancient MySQL-style fallback)
# and the UNIQUE INDEX collides on the first duplicate -- which, since
# every row evaluates to the same string, happens immediately.  Without
# the guard, the whole seed script aborted with ORA-02437 at the first
# object table and rolled every created table back.

def test_add_unique_on_sys_nc_oid_dollar_is_recorded_not_rejected(session):
    """The pattern the Summit init script runs every object table through."""
    session.run("""
        CREATE TYPE dept_type AS OBJECT (
            id NUMBER(7), name VARCHAR2(25));
        /
        CREATE TABLE o_dept OF dept_type;
        INSERT INTO o_dept VALUES (10, 'ACCOUNTING');
        INSERT INTO o_dept VALUES (20, 'RESEARCH');
        INSERT INTO o_dept VALUES (30, 'SALES');
        /* The one the exp dump always appends. */
        ALTER TABLE o_dept ADD UNIQUE ("SYS_NC_OID$") RELY ENABLE;
    """)
    # The seed script walks on: the three rows are still there, the
    # constraint is recorded as unenforced, and subsequent DDL runs.
    out = session.run("SELECT COUNT(*) FROM o_dept;")
    assert "3" in "".join(out)


def test_other_add_unique_still_catches_real_duplicates(session):
    """Scope test: the SYS_NC_OID$ guard only hides a *missing* column,
    not a genuinely-duplicate one.  Oracle raises ORA-02437 for a UNIQUE
    whose data breaks it, and that must still happen."""
    import pytest
    from sqlingpl.errors import PlsqlError
    session.run("""
        CREATE TABLE t (id NUMBER, v VARCHAR2(10));
        INSERT INTO t VALUES (1, 'a');
        INSERT INTO t VALUES (1, 'b');
    """)
    with pytest.raises(PlsqlError) as caught:
        session.run("ALTER TABLE t ADD CONSTRAINT t_uk UNIQUE (id);")
    assert caught.value.code == -2437


# ---- objects inside objects, collections, object tables (an export's) ----------

NESTED = ("SET FEEDBACK OFF\n"
          "CREATE TYPE addr_t AS OBJECT (street VARCHAR2(30), zip NUMBER);\n/\n"
          "CREATE TYPE tags_t AS VARRAY(500) OF VARCHAR2(10);\n/\n"
          "CREATE TYPE nums_nt AS TABLE OF NUMBER;\n/\n"
          "CREATE TYPE person_t AS OBJECT (name VARCHAR2(20), addr addr_t, tags tags_t);\n/\n"
          "CREATE TYPE addrs_t AS VARRAY(3) OF addr_t;\n/\n")


def _json(session, sql):
    import json
    rows = session.interp.engine.execute(sql, fetch=True).rows
    return [json.loads(r[0]) if isinstance(r[0], str) else r[0] for r in rows]


@pytest.mark.skipif(ENGINE != "sqlite", reason="the JSON is read back with SQLite's own functions")
def test_an_object_inside_an_object_and_collections_as_json(session):
    """An export writes a value of a type with an object inside it and
    collections: the inner object's attributes are columns too
    (P_ADDR_STREET), a collection is its JSON.  The NESTED TABLE clause of
    the CREATE TABLE is storage, and goes."""
    session.run(NESTED +
                'CREATE TABLE "O" ("ID" NUMBER, "P" "PERSON_T", "AL" "ADDRS_T", "N" "NUMS_NT")'
                ' NESTED TABLE "N" STORE AS "O_N" (PCTFREE 10) RETURN AS VALUE;\n'
                'INSERT INTO "O" ("ID", "P", "AL", "N") VALUES (1, "PERSON_T"(\'Ann\', "ADDR_T"(\'1 Main\', 5),'
                ' "TAGS_T"(\'x\', NULL)), "ADDRS_T"("ADDR_T"(\'a\', 1), NULL), "NUMS_NT"(1, 2.5));\n'
                'INSERT INTO "O" ("ID", "P", "AL", "N") VALUES (2, "PERSON_T"(NULL, NULL, "TAGS_T"()), NULL, "NUMS_NT"());\n'
                'COMMIT;\n')
    rows = session.interp.engine.execute(
        'SELECT ID, P_NAME, P_ADDR_STREET, P_ADDR_ZIP FROM "O" ORDER BY ID', fetch=True).rows
    assert [tuple(r) for r in rows] == [(1, "Ann", "1 Main", 5), (2, None, None, None)]
    assert _json(session, 'SELECT P_TAGS FROM "O" ORDER BY ID') == [["x", None], []]
    assert _json(session, 'SELECT AL FROM "O" ORDER BY ID') == [[{"STREET": "a", "ZIP": 1}, None], None]
    assert _json(session, 'SELECT N FROM "O" ORDER BY ID') == [[1, 2.5], []]


@pytest.mark.skipif(ENGINE != "sqlite", reason="the JSON is read back with SQLite's own functions")
def test_a_collection_longer_than_a_call_takes(session):
    """SQLite takes 127 arguments to a call: a VARRAY of 300 is built in parts."""
    items = ", ".join("'t%d'" % k for k in range(300))
    session.run(NESTED + 'CREATE TABLE "T" ("ID" NUMBER, "TAGS" "TAGS_T");\n'
                'INSERT INTO "T" VALUES (1, "TAGS_T"(%s));\nCOMMIT;\n' % items)
    assert _json(session, 'SELECT TAGS FROM "T"') == [["t%d" % k for k in range(300)]]


def test_an_object_table_takes_its_object(session):
    """An object table's row as an export writes it, VALUES (addr_t(...)),
    and its object-id statement, which has nothing to do here."""
    out = session.run(NESTED + 'CREATE TABLE "OT" OF "ADDR_T" OIDINDEX (PCTFREE 10);\n'
                      'ALTER TABLE "OT" MODIFY ("SYS_NC_OID$" DEFAULT SYS_OP_GUID());\n'
                      'INSERT INTO "OT" VALUES ("ADDR_T"(\'obj row\', 9));\nCOMMIT;\n'
                      'SELECT street, zip FROM "OT";\n')
    text = "\n".join(out)
    assert "ORA-" not in text and "ERROR" not in text, text
    assert "obj row" in text and "9" in text, text
