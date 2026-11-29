"""SET SQLFORMAT: the result-set renderers, and export via SPOOL."""

import json

import pytest

from sqlingpl.errors import PlsqlError

SCHEMA = """
CREATE TABLE emp (id INTEGER, name VARCHAR2(20), sal NUMBER);
INSERT INTO emp VALUES (1,'Alice',5000.5);
INSERT INTO emp VALUES (2,'O''Hara',NULL);
"""


@pytest.fixture
def emp(session):
    session.run("SET FEEDBACK OFF\n" + SCHEMA)
    return session


def rows_of(session, fmt, columns="id, name, sal"):
    return session.run("SET SQLFORMAT %s\n"
                       "SELECT %s FROM emp ORDER BY id;\n" % (fmt, columns))


# ---------------------------------------------------------------------------
# The formats
# ---------------------------------------------------------------------------

def test_default_is_the_bordered_grid(emp):
    out = rows_of(emp, "default")
    assert out[0].startswith("+") and "| id" in out[1]


def test_text_underlines_the_headings(emp):
    out = rows_of(emp, "text", "id, name")
    assert out[0].split() == ["id", "name"]
    assert set(out[1]) <= {"-", " "}
    assert out[2].split() == ["1", "Alice"]


def test_csv(emp):
    out = rows_of(emp, "csv")
    assert out[0] == "id,name,sal"
    assert out[1] == "1,Alice,5000.5"
    assert out[2] == "2,O'Hara,"          # NULL is an empty field


def test_csv_quotes_a_field_containing_the_delimiter(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE t (v VARCHAR2(30));\n"
                "INSERT INTO t VALUES ('a,b');\n")
    out = session.run("SET SQLFORMAT csv\nSELECT v FROM t;\n")
    assert out[1] == '"a,b"'


def test_csv_doubles_an_embedded_quote(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE t (v VARCHAR2(30));\n"
                "INSERT INTO t VALUES ('say \"hi\"');\n")
    out = session.run("SET SQLFORMAT csv\nSELECT v FROM t;\n")
    assert out[1] == '"say ""hi"""'


def test_delimited_with_punctuation_arguments(emp):
    # "[" and ";" cannot be lexed as bare tokens, so the SET line has to
    # survive a quoting step before it is parsed.
    out = emp.run("SET SQLFORMAT delimited ; [ ]\n"
                  "SELECT id, name FROM emp ORDER BY id;\n")
    assert out[0] == "[id];[name]"
    assert out[1] == "[1];[Alice]"


def test_delimited_with_a_pipe(emp):
    out = emp.run("SET SQLFORMAT delimited |\n"
                  "SELECT id, name FROM emp ORDER BY id;\n")
    assert out[1] == "1|Alice"


def test_loader(emp):
    out = rows_of(emp, "loader", "id, name")
    assert out == ["1|Alice", "2|O'Hara"]      # no heading, no quoting


def test_fixed_pads_and_quotes(emp):
    out = rows_of(emp, "fixed", "id, name")
    assert out[0] == '"id""name  "'
    assert out[1] == '"1 ""Alice "'


def test_insert_names_the_table_from_the_query(emp):
    out = rows_of(emp, "insert")
    assert out[0] == "INSERT INTO emp (id,name,sal) VALUES (1,'Alice',5000.5);"


def test_insert_escapes_quotes_and_writes_null(emp):
    out = rows_of(emp, "insert")
    assert out[1].endswith("VALUES (2,'O''Hara',NULL);")


def test_json_keeps_numbers_numeric(emp):
    parsed = json.loads(rows_of(emp, "json")[0])
    assert parsed[0] == {"id": 1, "name": "Alice", "sal": 5000.5}
    assert parsed[1]["sal"] is None


def test_json_formatted_is_indented(emp):
    out = rows_of(emp, "json-formatted")
    assert out[0] == "["
    assert any(line.startswith("    ") for line in out)
    json.loads("\n".join(out))


def test_xml(emp):
    out = rows_of(emp, "xml", "id, name")
    assert out[0].startswith("<?xml")
    assert "<RESULTS>" in out
    assert "    <ID>1</ID>" in out
    assert "    <NAME>Alice</NAME>" in out


def test_xml_uses_an_empty_element_for_null(emp):
    assert "    <SAL/>" in rows_of(emp, "xml")


def test_xml_escapes_markup(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE t (v VARCHAR2(30));\n"
                "INSERT INTO t VALUES ('a < b & c');\n")
    out = session.run("SET SQLFORMAT xml\nSELECT v FROM t;\n")
    assert any("a &lt; b &amp; c" in line for line in out)


def test_html(emp):
    out = rows_of(emp, "html", "id, name")
    assert out[0] == "<table>"
    assert "<th>id</th>" in out[1]
    assert "<td>Alice</td>" in out[2]
    assert out[-1] == "</table>"


# ---------------------------------------------------------------------------
# Interaction with the other settings
# ---------------------------------------------------------------------------

def test_heading_off_drops_the_header_row(emp):
    out = emp.run("SET SQLFORMAT csv\nSET HEADING OFF\n"
                  "SELECT id FROM emp ORDER BY id;\n")
    assert out == ["1", "2"]


def test_null_setting_applies_to_text_formats(emp):
    out = emp.run("SET SQLFORMAT csv\nSET NULL (none)\n"
                  "SELECT sal FROM emp ORDER BY id;\n")
    assert out[2] == "(none)"


def test_json_ignores_the_null_setting(emp):
    # A JSON null has to be a real null, not the display text.
    out = emp.run("SET SQLFORMAT json\nSET NULL (none)\n"
                  "SELECT sal FROM emp ORDER BY id;\n")
    assert json.loads(out[0])[1]["sal"] is None


def test_feedback_still_applies(emp):
    out = emp.run("SET SQLFORMAT csv\nSET FEEDBACK ON\n"
                  "SELECT id FROM emp;\n")
    assert "2 rows selected." in out


def test_termout_off_suppresses_everything(emp):
    assert emp.run("SET SQLFORMAT csv\nSET TERMOUT OFF\n"
                   "SELECT id FROM emp;\n") == []


def test_internal_listings_keep_the_readable_layout(emp):
    # SHOW and PRINT should stay legible while SQLFORMAT is set for export.
    out = emp.run("SET SQLFORMAT csv\nSHOW TABLES\n")
    assert any(line.startswith("+") for line in out)


def test_print_keeps_the_readable_layout(emp):
    out = emp.run("SET SQLFORMAT csv\nVARIABLE n NUMBER\nEXEC :n := 7\nPRINT n\n")
    assert any(line.startswith("+") for line in out)


# ---------------------------------------------------------------------------
# SHOW and errors
# ---------------------------------------------------------------------------

def test_show_sqlformat(session):
    assert session.run("SHOW SQLFORMAT\n") == ["sqlformat default"]
    assert session.run("SET SQLFORMAT csv\nSHOW SQLFORMAT\n") == ["sqlformat csv"]


def test_show_sqlformat_includes_the_arguments(session):
    out = session.run("SET SQLFORMAT delimited ; [ ]\nSHOW SQLFORMAT\n")
    assert out == ["sqlformat delimited ; [ ]"]


def test_an_unknown_format_is_reported(session):
    with pytest.raises(PlsqlError) as info:
        session.run("SET SQLFORMAT nonsense\n")
    assert "SET SQLFORMAT expects one of" in str(info.value)


def test_sqlformat_with_no_argument_resets_to_default(session):
    session.run("SET SQLFORMAT csv\n")
    assert session.run("SET SQLFORMAT\nSHOW SQLFORMAT\n") == ["sqlformat default"]


# ---------------------------------------------------------------------------
# Export, which is what the feature is for
# ---------------------------------------------------------------------------

def test_spool_plus_sqlformat_writes_a_csv_file(emp, tmp_path):
    path = str(tmp_path / "emp.csv")
    emp.run("SET SQLFORMAT csv\nSPOOL %s\n"
            "SELECT id, name FROM emp ORDER BY id;\nSPOOL OFF\n" % path)
    with open(path) as handle:
        assert handle.read().splitlines() == ["id,name", "1,Alice", "2,O'Hara"]


def test_exported_inserts_can_be_replayed(emp, tmp_path):
    path = str(tmp_path / "emp.sql")
    emp.run("SET SQLFORMAT insert\nSPOOL %s\n"
            "SELECT id, name, sal FROM emp ORDER BY id;\nSPOOL OFF\n" % path)

    emp.run("SET SQLFORMAT default\n"
            "CREATE TABLE copy_target (id INTEGER, name VARCHAR2(20), sal NUMBER);\n")
    with open(path) as handle:
        statements = handle.read().replace("INTO emp", "INTO copy_target")
    emp.run(statements)

    out = emp.run("SET SQLFORMAT csv\nSET HEADING OFF\n"
                  "SELECT id, name FROM copy_target ORDER BY id;\n")
    assert out == ["1,Alice", "2,O'Hara"]


# ---------------------------------------------------------------------------
# A SQL "SET" clause is not a SET directive
# ---------------------------------------------------------------------------

def test_an_update_set_clause_is_left_alone(emp):
    # "SET sal = ..." often begins a line in an UPDATE; quoting its arguments
    # as though it were a directive would corrupt the SQL.
    emp.run("""
        UPDATE emp
           SET sal = sal + 1
         WHERE id = 1;
    """)
    out = emp.run("SET SQLFORMAT csv\nSET HEADING OFF\n"
                  "SELECT sal FROM emp WHERE id = 1;\n")
    assert out == ["5001.5"]


def test_a_column_named_after_a_set_option(session):
    # Even when the assigned column shares a name with a real option, the "="
    # marks it as SQL.
    session.run("SET FEEDBACK OFF\n"
                "CREATE TABLE t (define INTEGER);\nINSERT INTO t VALUES (1);\n")
    session.run("UPDATE t\n   SET define = 9;\n")
    out = session.run("SET SQLFORMAT csv\nSET HEADING OFF\nSELECT define FROM t;\n")
    assert out == ["9"]


def test_an_update_inside_a_block_is_left_alone(emp):
    out = emp.block("""
        UPDATE emp
           SET sal = 42
         WHERE id = 2;
        DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT);
    """)
    assert out == ["1"]
