"""An INSERT whose values do not match its columns, by Oracle's two codes.

Oracle has one for each direction and scripts written against it read them:
ORA-00947 for too few values, ORA-00913 for too many. Both ended up as the
catch-all ORA-06512, which says nothing about what to fix.

Each engine words it its own way -- SQLite twice over, "table t has 2 columns
but 1 values were supplied" against the table and "2 values for 1 columns"
against a named column list, Postgres "INSERT has more expressions than
target columns" -- so the mapping covers each wording rather than one.

The four cases below were run against Oracle 23ai first; these are its
answers.
"""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


@pytest.fixture
def db():
    i = Interpreter(database=":memory:", capture_output=True)
    i.run_source("CREATE TABLE t (a VARCHAR2(10), b NUMBER);")
    yield i
    i.close()


def code(db, sql):
    with pytest.raises(PlsqlError) as raised:
        db.run_source(sql + ";")
    return raised.value.code


@pytest.mark.parametrize("sql,expected,why", [
    ("INSERT INTO t VALUES ('x')", -947, "one value for two columns"),
    ("INSERT INTO t VALUES ('x', 1, 2)", -913, "three values for two columns"),
    ("INSERT INTO t (a) VALUES ('x', 1)", -913, "two values for one named column"),
    ("INSERT INTO t (a, b) VALUES ('x')", -947, "one value for two named columns"),
])
def test_oracle_s_own_code_comes_back(db, sql, expected, why):
    assert code(db, sql) == expected, why


def test_a_matching_insert_is_untouched(db):
    db.run_source("INSERT INTO t VALUES ('x', 1);")
    db.run_source("INSERT INTO t (a) VALUES ('y');")
    result = db.engine.execute("SELECT COUNT(*) FROM t", (), fetch=True)
    assert result.rows[0][0] == 2


def test_the_message_says_which_way_round(db):
    with pytest.raises(PlsqlError) as raised:
        db.run_source("INSERT INTO t VALUES ('x');")
    assert "not enough values" in str(raised.value)

