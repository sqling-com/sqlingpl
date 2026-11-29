"""RETURN in an anonymous block ends the block, as in Oracle.

Forms triggers leave early that way; sqlingpl let the signal escape and the
runner reported the trigger as failed with "RETURN".
"""
from sqlingpl.interpreter import Interpreter
from sqlingpl.types import StringType


def test_return_ends_the_block_and_the_script_goes_on():
    it = Interpreter(":memory:")
    it.globals.declare_variable("STEP", StringType(), None)
    it.run_source("""
BEGIN
  step := 'before';
  IF 1 = 1 THEN RETURN; END IF;
  step := 'after';
END;
/
BEGIN step := step || ' next'; END;
/
""")
    assert it.get("STEP") == "before next"
    it.close()
