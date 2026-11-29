"""%ROWTYPE on a name that is a subprogram in scope fails as Oracle does (PLS-00310)."""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


@pytest.fixture
def interp():
    i = Interpreter(database=":memory:")
    i.run_source("""CREATE TABLE app (id NUMBER, name VARCHAR2(10));
INSERT INTO app VALUES (1, 'x');
CREATE OR REPLACE PACKAGE k AS PROCEDURE app; PROCEDURE ok; END;
/
CREATE OR REPLACE PACKAGE BODY k AS
  CURSOR app_row IS SELECT * FROM app;
  PROCEDURE app IS r app%ROWTYPE; BEGIN NULL; END;
  PROCEDURE ok IS r app_row%ROWTYPE; BEGIN SELECT * INTO r FROM app; END;
END;
/
""")
    i.take_output()
    return i


def test_inside_the_package_the_name_is_its_procedure(interp):
    with pytest.raises(PlsqlError, match="PLS-00310"):
        interp.run_source("BEGIN k.app; END;\n/")


def test_a_cursor_over_the_table_is_the_way_round_it(interp):
    interp.run_source("BEGIN k.ok; END;\n/")


def test_outside_the_package_the_name_is_the_table(interp):
    interp.run_source("DECLARE r app%ROWTYPE; BEGIN SELECT * INTO r FROM app; END;\n/")
