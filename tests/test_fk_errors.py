"""Oracle's two foreign-key errors, told apart: ORA-02291 when a row's parent is missing,
ORA-02292 when a delete would leave children behind. SQLite says only "FOREIGN KEY constraint
failed" for both, so the statement decides."""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


@pytest.fixture
def db():
    i = Interpreter(database=":memory:", capture_output=True)
    i.run_source("CREATE TABLE p (id NUMBER PRIMARY KEY);\n"
                 "CREATE TABLE c (id NUMBER PRIMARY KEY, pid NUMBER REFERENCES p (id));\n"
                 "INSERT INTO p VALUES (1);\nINSERT INTO c VALUES (10, 1);\n")
    yield i
    i.close()


def test_a_missing_parent_is_02291(db):
    with pytest.raises(PlsqlError, match="ORA-02291: integrity constraint violated - parent key not found"):
        db.run_source("INSERT INTO c VALUES (11, 99);")


def test_a_delete_leaving_children_is_02292(db):
    with pytest.raises(PlsqlError, match="ORA-02292: integrity constraint violated - child record found"):
        db.run_source("DELETE FROM p WHERE id = 1;")


def test_so_is_one_inside_plsql(db):
    with pytest.raises(PlsqlError, match="ORA-02292"):
        db.run_source("BEGIN DELETE FROM p WHERE id = 1; END;\n/\n")
