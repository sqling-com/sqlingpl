"""A host's named constants fit in NUMBER slots.

Oracle Forms' property constants are NUMBERs; formsrt names them instead and
passes HostConstant.  A module that stores one in a NUMBER table or variable
(CATS1020: prop_tab(1) := navigable) got ORA-01722 on 'NAVIGABLE'.
"""
import pytest

from sqlingpl.interpreter import Interpreter
from sqlingpl.types import HostConstant, StringType


@pytest.fixture
def it():
    i = Interpreter(":memory:")
    i.globals.declare_variable("NAVIGABLE", None, HostConstant("NAVIGABLE"))
    i.globals.declare_variable("PROPERTY_TRUE", None, HostConstant("TRUE"))
    yield i
    i.close()


def test_number_table_record_and_variable_keep_it(it):
    it.globals.declare_variable("RESULT", StringType(), None)
    it.run_source("""DECLARE
  TYPE t IS TABLE OF NUMBER INDEX BY BINARY_INTEGER;
  tab t;
  TYPE r IS RECORD (n NUMBER);
  rec r;
  v NUMBER;
  i PLS_INTEGER;
BEGIN
  tab(1) := navigable;
  rec.n := tab(1);
  v := property_true;
  i := navigable;
  IF rec.n = navigable AND v = property_true AND i = navigable THEN
    result := 'kept ' || tab(1);
  END IF;
END;
/
""")
    assert it.get("RESULT") == "kept NAVIGABLE"


def test_an_ordinary_string_still_fails(it):
    with pytest.raises(Exception, match="01722|invalid number"):
        it.run_source("DECLARE v NUMBER; BEGIN v := 'NAVIGABLE'; END;\n/\n")
