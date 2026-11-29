"""What 1992 install scripts and SQL*Forms 3.0 code lean on (a 1992 legacy application)."""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


def run(i, source):
    i.run_source("SET SERVEROUTPUT ON\n" + source)
    return i.take_output()


@pytest.fixture
def i():
    return Interpreter(database=":memory:", capture_output=True)


def test_select_unique_is_select_distinct(i):
    out = run(i, "SELECT UNIQUE x FROM (SELECT 1 x FROM dual UNION ALL SELECT 1 FROM dual);\n"
                 "SELECT 'select unique' FROM dual;\n")
    assert "select unique" in "\n".join(out)
    rows = i.engine.execute(*i.engine.prepare(
        "SELECT UNIQUE x FROM (SELECT 1 x FROM dual UNION ALL SELECT 1 FROM dual)",
        lambda n: (False, None)), fetch=True).rows
    assert len(rows) == 1


def test_a_public_synonym_named_as_its_table(i):
    run(i, "CREATE TABLE reqstatus (status CHAR(12));\n"
           "CREATE PUBLIC SYNONYM reqstatus FOR reqstatus;\n"
           "INSERT INTO reqstatus VALUES ('VOID');\n")
    assert i.engine.execute("SELECT COUNT(*) FROM reqstatus", fetch=True).rows[0][0] == 1


def test_a_synonym_that_fails_leaves_nothing_behind(i):
    run(i, "CREATE TABLE a (x CHAR(3));\nCREATE TABLE b (x CHAR(3));\n")
    with pytest.raises(PlsqlError) as info:
        i.run_source("CREATE SYNONYM b FOR a;\n")
    assert info.value.code == -955
    i.run_source("INSERT INTO b VALUES ('k');\n")            # b is still the table
    assert i.engine.execute("SELECT COUNT(*) FROM b", fetch=True).rows[0][0] == 1


def test_an_index_named_as_its_table(i):
    run(i, "CREATE TABLE cli_prod (cp_id NUMBER);\n"
           "CREATE UNIQUE INDEX cli_prod ON cli_prod(cp_id);\n"
           "INSERT INTO cli_prod VALUES (1);\n")
    with pytest.raises(PlsqlError) as info:
        i.run_source("INSERT INTO cli_prod VALUES (1);\n")
    assert info.value.code == -1                               # the uniqueness is kept
    i.run_source("DROP INDEX cli_prod;\nINSERT INTO cli_prod VALUES (1);\n")


def test_rownum_in_a_cursor_keeps_its_name(i):
    out = run(i, "BEGIN FOR r IN (SELECT dummy, rownum FROM dual) LOOP\n"
                 "  DBMS_OUTPUT.PUT_LINE(r.dummy || r.rownum); END LOOP; END;\n/\n")
    assert out[-1] == "X1"


def test_a_char_parameter_takes_the_arguments_length(i):
    out = run(i, "DECLARE PROCEDURE p(x IN CHAR) IS BEGIN DBMS_OUTPUT.PUT_LINE('[' || x || ']'); END;\n"
                 "BEGIN p('alltables'); END;\n/\n")
    assert out[-1] == "[alltables]"


def test_a_host_answers_bare_binds_nothing_declares(i):
    from sqlingpl.scope import Variable
    from sqlingpl.types import StringType
    item = Variable("FIELD", StringType(None), "from the host")
    i.bind_fallback = lambda name: item if name.upper() == "FIELD" else None
    out = run(i, "BEGIN DBMS_OUTPUT.PUT_LINE(:field); :field := 'set'; END;\n/\n")
    assert out[-1] == "from the host" and item.value == "set"
    rows = i.engine.execute(*i.engine.prepare("SELECT :field FROM dual", lambda n: (False, None)),
                            fetch=True).rows
    assert rows[0][0] == "set"
