"""LOAD: bulk import of a delimited file."""

import pytest

from conftest import Session
from sqlingpl.errors import PlsqlError

TABLE = ("CREATE TABLE emp (id INTEGER, name VARCHAR2(20), dept INTEGER,"
         " sal NUMBER(10,2), hired DATE);")

GOOD = """id,name,dept,sal,hired
1,Alice,10,5000.50,2019-04-01
2,Bob,10,4000,2021-09-15
3,O'Hara,20,6000,2017-01-20
"""


@pytest.fixture
def csv_file(tmp_path):
    def write(text, name="data.csv"):
        path = tmp_path / name
        path.write_text(text)
        return str(path)
    return write


@pytest.fixture
def emp(session, csv_file):
    session.run("SET FEEDBACK OFF\n" + TABLE)
    return session


def values(session, sql):
    return session.run("SET FEEDBACK OFF\nSET HEADING OFF\nSET SQLFORMAT csv\n"
                       + sql + "\nSET SQLFORMAT default\n")


# ---------------------------------------------------------------------------
# The basics
# ---------------------------------------------------------------------------

def test_load_a_csv(emp, csv_file):
    out = emp.run("LOAD %s INTO emp\n" % csv_file(GOOD))
    assert out == ["3 rows loaded."]
    assert values(emp, "SELECT name FROM emp ORDER BY id;") == \
        ["Alice", "Bob", "O'Hara"]


def test_values_are_converted_to_the_column_type(emp, csv_file):
    emp.run("LOAD %s INTO emp\n" % csv_file(GOOD))
    assert values(emp, "SELECT sal FROM emp WHERE id = 1;") == ["5000.5"]
    assert values(emp, "SELECT TO_CHAR(hired,'YYYY-MM-DD') FROM emp WHERE id = 1;") \
        == ["2019-04-01"]


def test_an_empty_field_becomes_null(emp, csv_file):
    path = csv_file("id,name,dept,sal,hired\n1,Alice,,,\n")
    emp.run("LOAD %s INTO emp\n" % path)
    out = emp.block("SELECT dept INTO v FROM emp WHERE id = 1;"
                    " IF v IS NULL THEN DBMS_OUTPUT.PUT_LINE('null'); END IF;",
                    "v NUMBER;")
    assert out == ["null"]


def test_the_singular_message(emp, csv_file):
    path = csv_file("id,name,dept,sal,hired\n1,Alice,10,1,2019-04-01\n")
    assert emp.run("LOAD %s INTO emp\n" % path) == ["1 row loaded."]


def test_the_legacy_table_first_spelling_still_works(emp, csv_file):
    # "LOAD <table> <file>" predates the INTO form and must keep working.
    assert emp.run("LOAD emp %s\n" % csv_file(GOOD)) == ["3 rows loaded."]
    assert emp.run("LOAD TABLE emp %s\n" % csv_file(GOOD)) == ["3 rows loaded."]


def test_import_is_a_synonym(emp, csv_file):
    assert emp.run("IMPORT %s INTO emp\n" % csv_file(GOOD)) == ["3 rows loaded."]


def test_a_quoted_path_is_accepted(emp, csv_file):
    assert emp.run("LOAD '%s' INTO emp\n" % csv_file(GOOD)) == ["3 rows loaded."]


def test_headers_match_columns_case_insensitively(emp, csv_file):
    path = csv_file("ID,NAME,DEPT,SAL,HIRED\n1,Alice,10,1,2019-04-01\n")
    assert emp.run("LOAD %s INTO emp\n" % path) == ["1 row loaded."]


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------

def test_skip(emp, csv_file):
    path = csv_file("a note\nid,name,dept,sal,hired\n1,Alice,10,1,2019-04-01\n")
    assert emp.run("LOAD %s INTO emp SKIP 1\n" % path) == ["1 row loaded."]


def test_terminator_with_a_semicolon(emp, csv_file):
    # A lone ";" would otherwise end the command before its later options.
    path = csv_file("id;name;dept;sal;hired\n1;Alice;10;1;2019-04-01\n")
    out = emp.run("LOAD %s INTO emp TERMINATOR ; ROW_LIMIT 5\n" % path)
    assert out == ["1 row loaded."]


def test_terminator_with_a_pipe(emp, csv_file):
    path = csv_file("id|name|dept|sal|hired\n1|Alice|10|1|2019-04-01\n")
    assert emp.run("LOAD %s INTO emp TERMINATOR |\n" % path) == ["1 row loaded."]


def test_the_delimiter_is_sniffed_when_not_given(emp, csv_file):
    path = csv_file("id\tname\tdept\tsal\thired\n1\tAlice\t10\t1\t2019-04-01\n")
    assert emp.run("LOAD %s INTO emp\n" % path) == ["1 row loaded."]


def test_row_limit(emp, csv_file):
    assert emp.run("LOAD %s INTO emp ROW_LIMIT 2\n" % csv_file(GOOD)) == \
        ["2 rows loaded."]


def test_date_format(emp, csv_file):
    path = csv_file("id,name,dept,sal,hired\n1,Alice,10,1,01-APR-2019\n")
    emp.run("LOAD %s INTO emp DATE_FORMAT DD-MON-YYYY\n" % path)
    assert values(emp, "SELECT TO_CHAR(hired,'YYYY-MM-DD') FROM emp;") == \
        ["2019-04-01"]


def test_truncate_replaces_the_contents(emp, csv_file):
    path = csv_file(GOOD)
    emp.run("LOAD %s INTO emp\n" % path)
    emp.run("LOAD %s INTO emp TRUNCATE\n" % path)
    assert values(emp, "SELECT COUNT(*) FROM emp;") == ["3"]


def test_append_is_the_default(emp, csv_file):
    path = csv_file(GOOD)
    emp.run("LOAD %s INTO emp\n" % path)
    emp.run("LOAD %s INTO emp\n" % path)
    assert values(emp, "SELECT COUNT(*) FROM emp;") == ["6"]


def test_batch_size_does_not_change_the_result(emp, csv_file):
    assert emp.run("LOAD %s INTO emp BATCH_SIZE 1\n" % csv_file(GOOD)) == \
        ["3 rows loaded."]


# ---------------------------------------------------------------------------
# NEW: create the table from the file
# ---------------------------------------------------------------------------

def test_new_creates_the_table(session, csv_file):
    out = session.run("SET FEEDBACK OFF\nLOAD %s INTO staff NEW\n" % csv_file(GOOD))
    assert out == ["3 rows loaded."]
    assert values(session, "SELECT COUNT(*) FROM staff;") == ["3"]


def test_new_infers_column_types(session, csv_file):
    session.run("SET FEEDBACK OFF\nLOAD %s INTO staff NEW\n" % csv_file(GOOD))
    described = {row["name"].lower(): row["type"].upper()
                 for row in session.interp.engine.table_description("staff")}
    assert "INT" in described["id"]
    assert "VARCHAR" in described["name"]
    assert described["sal"].startswith(("NUM", "DEC"))
    assert described["hired"].startswith(("DATE", "TIMESTAMP"))


def test_new_makes_a_header_safe_as_a_column_name(session, csv_file):
    path = csv_file("first name,2nd\nAlice,1\n")
    session.run("SET FEEDBACK OFF\nLOAD %s INTO odd NEW\n" % path)
    names = [row["name"].lower()
             for row in session.interp.engine.table_description("odd")]
    assert names == ["first_name", "c_2nd"]


def test_loading_into_a_missing_table_says_to_use_new(session, csv_file):
    with pytest.raises(PlsqlError) as info:
        session.run("LOAD %s INTO nosuch\n" % csv_file(GOOD))
    assert "use NEW" in str(info.value)


# ---------------------------------------------------------------------------
# Bad data
# ---------------------------------------------------------------------------

BAD = """id,name,dept,sal,hired
1,Alice,10,5000,2019-04-01
2,Bob,notanumber,4000,2021-09-15
3,Carol,20,6000,2017-01-20
4,Dan,30
5,Erin,40,1000,not-a-date
"""


def test_bad_rows_are_rejected_and_good_rows_still_load(emp, csv_file):
    out = emp.run("LOAD %s INTO emp\n" % csv_file(BAD))
    assert out[0] == "2 rows loaded."
    assert out[1] == "3 rows rejected:"
    assert values(emp, "SELECT name FROM emp ORDER BY id;") == ["Alice", "Carol"]


def test_a_rejected_row_reports_its_line_and_reason(emp, csv_file):
    out = emp.run("LOAD %s INTO emp\n" % csv_file(BAD))
    text = "\n".join(out)
    assert "line 3" in text and "invalid number" in text
    assert "line 5" in text and "expected 5 values, found 3" in text
    assert "line 6" in text and "format string" in text


def test_the_error_limit_abandons_the_load(emp, csv_file):
    rows = "".join("%d,x,bad,1,2019-04-01\n" % n for n in range(1, 20))
    path = csv_file("id,name,dept,sal,hired\n" + rows)
    out = emp.run("LOAD %s INTO emp ERRORS 3\n" % path)
    assert any("abandoned" in line for line in out)


def test_a_header_naming_an_unknown_column_is_an_error(emp, csv_file):
    with pytest.raises(PlsqlError) as info:
        emp.run("LOAD %s INTO emp\n" % csv_file("id,nope\n1,x\n"))
    assert "has no column" in str(info.value)


def test_a_missing_file_is_reported(emp):
    with pytest.raises(PlsqlError) as info:
        emp.run("LOAD /no/such/file.csv INTO emp\n")
    assert "cannot open file" in str(info.value)


def test_an_unknown_option_is_reported(emp, csv_file):
    with pytest.raises(PlsqlError) as info:
        emp.run("LOAD %s INTO emp NONSENSE\n" % csv_file(GOOD))
    assert "unknown LOAD option" in str(info.value)


def test_an_option_missing_its_value_is_reported(emp, csv_file):
    with pytest.raises(PlsqlError) as info:
        emp.run("LOAD %s INTO emp SKIP\n" % csv_file(GOOD))
    assert "needs a value" in str(info.value)


def test_load_needs_a_file_and_a_table(session):
    with pytest.raises(PlsqlError):
        session.run("LOAD emp\n")


def test_into_must_follow_the_file(session, csv_file):
    with pytest.raises(PlsqlError) as info:
        session.run("LOAD INTO emp %s\n" % csv_file(GOOD))
    assert "<file> INTO <table>" in str(info.value)


# ---------------------------------------------------------------------------
# Transactions, and the round trip with SQLFORMAT
# ---------------------------------------------------------------------------

def test_a_load_can_be_rolled_back(db_file, csv_file):
    setup = Session(db_file)
    try:
        setup.run("SET FEEDBACK OFF\n" + TABLE + "\nCOMMIT;\n")
    finally:
        setup.interp.close()

    path = csv_file(GOOD)
    working = Session(db_file)
    try:
        working.run("SET FEEDBACK OFF\nLOAD %s INTO emp\nROLLBACK;\n" % path)
    finally:
        working.interp.close()

    checker = Session(db_file)
    try:
        assert int(checker.interp.query("SELECT COUNT(*) FROM emp")[1][0][0]) == 0
    finally:
        checker.interp.close()


def test_exported_csv_reloads(emp, csv_file, tmp_path):
    emp.run("LOAD %s INTO emp\n" % csv_file(GOOD))
    exported = str(tmp_path / "out.csv")
    emp.run("SET SQLFORMAT csv\nSPOOL %s\n"
            "SELECT id, name, dept, sal, hired FROM emp ORDER BY id;\n"
            "SPOOL OFF\nSET SQLFORMAT default\n" % exported)

    emp.run(TABLE.replace("emp", "emp_copy"))
    assert emp.run("LOAD %s INTO emp_copy\n" % exported) == ["3 rows loaded."]
    assert values(emp, "SELECT name FROM emp_copy ORDER BY id;") == \
        ["Alice", "Bob", "O'Hara"]


# ---------------------------------------------------------------------------
# FORMAT: JSON, JSONL and XML
# ---------------------------------------------------------------------------

JSON_DOC = """[
  {"id": 1, "name": "Alice", "address": {"city": "Dublin"}},
  {"id": 2, "name": "Bob", "tags": ["a", "b"]},
  {"id": 3, "name": "Carol"}
]"""

JSONL_DOC = ('{"id":1,"name":"Alice"}\n{"id":2,"name":"Bob"}\n\n'
             '{"id":3,"name":"Carol"}\n')

XML_DOC = """<employees>
  <employee id="1"><name>Alice</name>
    <address><city>Dublin</city></address></employee>
  <employee id="2"><name>Bob</name></employee>
</employees>"""


@pytest.fixture
def named_file(tmp_path):
    def write(text, name):
        path = tmp_path / name
        path.write_text(text)
        return str(path)
    return write


def test_json_is_inferred_from_the_extension(session, named_file):
    out = session.run("SET FEEDBACK OFF\nLOAD %s INTO people NEW\n"
                      % named_file(JSON_DOC, "people.json"))
    assert out == ["3 rows loaded."]
    assert values(session, "SELECT name FROM people ORDER BY id;") == \
        ["Alice", "Bob", "Carol"]


def test_json_columns_are_the_union_of_every_object(session, named_file):
    session.run("SET FEEDBACK OFF\nLOAD %s INTO people NEW\n"
                % named_file(JSON_DOC, "people.json"))
    names = [c["name"] for c in session.interp.engine.table_description("people")]
    assert names == ["id", "name", "address", "tags"]


def test_a_nested_value_is_kept_as_json_text(session, named_file):
    session.run("SET FEEDBACK OFF\nLOAD %s INTO people NEW\n"
                % named_file(JSON_DOC, "people.json"))
    # Flat load, not decomposition -- and the text is real JSON, so SQL can
    # shred it.
    assert values(session, "SELECT address FROM people WHERE id = 1;") == \
        ['"{""city"": ""Dublin""}"']
    # "->>" reads the same on both engines; json_extract does not -- DuckDB
    # returns the JSON value ("Dublin") where SQLite returns the scalar.
    assert values(session,
                  "SELECT address->>'$.city' FROM people WHERE id = 1;") \
        == ["Dublin"]


def test_an_object_missing_a_key_loads_null_there(session, named_file):
    session.run("SET FEEDBACK OFF\nLOAD %s INTO people NEW\n"
                % named_file(JSON_DOC, "people.json"))
    assert values(session, "SELECT COUNT(*) FROM people WHERE tags IS NULL;") \
        == ["2"]


def test_a_single_json_object_loads_as_one_row(session, named_file):
    path = named_file('{"id": 1, "name": "Solo"}', "one.json")
    assert session.run("SET FEEDBACK OFF\nLOAD %s INTO one NEW\n" % path) == \
        ["1 row loaded."]


def test_a_wrapped_json_array_is_found(session, named_file):
    # The common API shape: {"items": [ ... ]}.
    path = named_file('{"count": 2, "items": [{"id":1},{"id":2}]}', "wrapped.json")
    assert session.run("SET FEEDBACK OFF\nLOAD %s INTO w NEW\n" % path) == \
        ["2 rows loaded."]


def test_jsonl(session, named_file):
    out = session.run("SET FEEDBACK OFF\nLOAD %s INTO j NEW\n"
                      % named_file(JSONL_DOC, "feed.jsonl"))
    assert out == ["3 rows loaded."]          # the blank line is not a record


def test_xml_detects_the_repeating_element(session, named_file):
    out = session.run("SET FEEDBACK OFF\nLOAD %s INTO x NEW\n"
                      % named_file(XML_DOC, "emp.xml"))
    assert out == ["2 rows loaded."]
    assert values(session, "SELECT name FROM x ORDER BY id;") == ["Alice", "Bob"]


def test_xml_attributes_become_columns(session, named_file):
    session.run("SET FEEDBACK OFF\nLOAD %s INTO x NEW\n"
                % named_file(XML_DOC, "emp.xml"))
    assert values(session, "SELECT id FROM x ORDER BY id;") == ["1", "2"]


def test_xml_record_names_the_element(session, named_file):
    out = session.run("SET FEEDBACK OFF\nLOAD %s INTO x NEW RECORD employee\n"
                      % named_file(XML_DOC, "emp.xml"))
    assert out == ["2 rows loaded."]


def test_format_overrides_the_extension(session, named_file):
    path = named_file(JSONL_DOC, "feed.txt")      # would be read as CSV
    assert session.run("SET FEEDBACK OFF\nLOAD %s INTO j NEW FORMAT JSONL\n"
                       % path) == ["3 rows loaded."]


def test_an_unknown_format_is_reported(session, named_file):
    with pytest.raises(PlsqlError) as info:
        session.run("LOAD %s INTO j FORMAT YAML\n"
                    % named_file(JSONL_DOC, "feed.jsonl"))
    assert "LOAD FORMAT expects one of" in str(info.value)


def test_an_option_that_does_not_apply_to_the_format_is_rejected(session,
                                                                 named_file):
    with pytest.raises(PlsqlError) as info:
        session.run("LOAD %s INTO p NEW SKIP 1\n"
                    % named_file(JSON_DOC, "people.json"))
    assert "applies to FORMAT" in str(info.value)


def test_record_is_rejected_for_a_csv(emp, csv_file):
    with pytest.raises(PlsqlError) as info:
        emp.run("LOAD %s INTO emp RECORD employee\n" % csv_file(GOOD))
    assert "applies to FORMAT XML" in str(info.value)


def test_normalize_is_reserved_and_says_so(session, named_file):
    with pytest.raises(PlsqlError) as info:
        session.run("LOAD %s INTO p NEW NORMALIZE\n"
                    % named_file(JSON_DOC, "people.json"))
    assert "reserved but not implemented" in str(info.value)
    assert "->>" in str(info.value)


def test_malformed_json_is_reported(session, named_file):
    with pytest.raises(PlsqlError) as info:
        session.run("LOAD %s INTO p NEW\n" % named_file("{oops", "bad.json"))
    assert "not valid JSON" in str(info.value)


def test_malformed_xml_is_reported(session, named_file):
    with pytest.raises(PlsqlError) as info:
        session.run("LOAD %s INTO p NEW\n" % named_file("<a><b></a>", "bad.xml"))
    assert "not valid XML" in str(info.value)


def test_json_errors_are_reported_by_record_not_line(session, named_file):
    session.run("SET FEEDBACK OFF\nCREATE TABLE narrow (id INTEGER);\n")
    path = named_file('[{"id":1},{"id":"nope"}]', "mix.json")
    out = session.run("LOAD %s INTO narrow\n" % path)
    assert any("record 2" in line for line in out)


# ---------------------------------------------------------------------------
# Parquet
# ---------------------------------------------------------------------------

duckdb = pytest.importorskip("duckdb", reason="Parquet is read through DuckDB")


@pytest.fixture
def parquet_file(tmp_path):
    """A small Parquet file with an int, text, a float and a date."""
    path = tmp_path / "sales.parquet"
    duckdb.connect().execute(
        "COPY (SELECT * FROM (VALUES "
        "(1,'North',1200.50,DATE '2024-01-15'), "
        "(2,'South', 890.25,DATE '2024-01-18'), "
        "(3,'North',2400.00,DATE '2024-02-02')) "
        "AS t(id, region, amount, sold)) TO '%s' (FORMAT PARQUET)" % path)
    return path


def test_parquet_loads_on_either_engine(session, parquet_file):
    """DuckDB does the reading even when the load is going into SQLite."""
    session.run("SET FEEDBACK OFF\nLOAD '%s' INTO sales NEW\n" % parquet_file)
    rows = session.run("SELECT id, region FROM sales ORDER BY id;\n")
    text = "\n".join(rows)
    assert "North" in text and "South" in text
    assert len([line for line in rows if line.startswith("|")]) == 4


def test_parquet_types_survive_the_crossing(session, parquet_file):
    """The one typed source: its dates and numbers must not arrive as text."""
    session.run("SET FEEDBACK OFF\nLOAD '%s' INTO sales NEW\n" % parquet_file)
    described = "\n".join(session.run("DESCRIBE sales"))
    assert "INTEGER" in described
    assert "NUMBER" in described or "DECIMAL" in described
    assert "DATE" in described
    total = session.run("SELECT SUM(amount) AS t FROM sales;\n")
    assert "4490.75" in "\n".join(total)


def test_the_extension_chooses_parquet(session, parquet_file):
    session.run("SET FEEDBACK OFF\nLOAD '%s' INTO sales NEW\n" % parquet_file)
    assert session.run("SELECT COUNT(*) AS n FROM sales;\n")


def test_format_parquet_overrides_an_unhelpful_extension(session, parquet_file,
                                                         tmp_path):
    disguised = tmp_path / "mystery.dat"
    disguised.write_bytes(parquet_file.read_bytes())
    session.run("SET FEEDBACK OFF\n"
                "LOAD '%s' INTO sales NEW FORMAT PARQUET\n" % disguised)
    assert session.run("SELECT COUNT(*) AS n FROM sales;\n")


def test_a_binary_file_read_as_text_says_so(session, parquet_file, tmp_path):
    """It used to raise UnicodeDecodeError out of a codec."""
    disguised = tmp_path / "mystery.dat"
    disguised.write_bytes(parquet_file.read_bytes())
    with pytest.raises(PlsqlError) as caught:
        session.run("LOAD '%s' INTO sales NEW\n" % disguised)
    assert "FORMAT PARQUET" in str(caught.value)


def test_text_options_are_rejected_for_parquet(session, parquet_file):
    with pytest.raises(PlsqlError) as caught:
        session.run("LOAD '%s' INTO sales NEW SKIP 1\n" % parquet_file)
    assert "not PARQUET" in str(caught.value)
