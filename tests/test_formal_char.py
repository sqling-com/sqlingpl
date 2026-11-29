"""A bare CHAR is CHAR(1) as a variable, and unconstrained as a formal.

Oracle gives a parameter and a function's return value the length of the
value they carry; only a declared variable gets CHAR's default of one. Both
formals once read it as CHAR(1) -- parameters first (1992's TABRPT,
``PROCEDURE p(name IN CHAR)`` called with 'alltables'), then return values
(every Reports formula written ``return Char``: datadict's trigger
description failed with "buffer too small (90 > 1)"). One rule now covers
both. A subtype keeps its own length on either, as Oracle checks it there.
"""
from sqlingpl import Interpreter

SCRIPT = """DECLARE
  SUBTYPE code_t IS CHAR(2);
  FUNCTION f RETURN CHAR IS BEGIN RETURN 'hello world'; END;
  FUNCTION fn RETURN NCHAR IS BEGIN RETURN 'national'; END;
  FUNCTION k RETURN code_t IS BEGIN RETURN 'abc'; END;
  PROCEDURE pc(p CHAR) IS BEGIN dbms_output.put_line(p); END;
  PROCEDURE ps(p code_t) IS BEGIN dbms_output.put_line(p); END;
  c CHAR;
BEGIN
  dbms_output.put_line(f);
  dbms_output.put_line(fn);
  pc('alltables');
  BEGIN c := 'xy'; EXCEPTION WHEN value_error THEN dbms_output.put_line('variable: CHAR(1)'); END;
  BEGIN dbms_output.put_line(k); EXCEPTION WHEN value_error THEN dbms_output.put_line('subtype return: checked'); END;
  BEGIN ps('abc'); EXCEPTION WHEN value_error THEN dbms_output.put_line('subtype parameter: checked'); END;
END;
/
"""


def test_char_formals_take_the_values_length_and_variables_do_not():
    interp = Interpreter(capture_output=True)
    try:
        interp.run_source(SCRIPT)
        assert interp.take_output() == [
            "hello world", "national", "alltables", "variable: CHAR(1)",
            "subtype return: checked", "subtype parameter: checked"]
    finally:
        interp.close()


def test_a_stored_function_returning_char_from_sql():
    interp = Interpreter(capture_output=True)
    try:
        interp.run_source("CREATE OR REPLACE FUNCTION h RETURN CHAR IS BEGIN"
                          " RETURN 'stored one'; END;\n/\n")
        assert interp.query("SELECT h() FROM dual")[1] == [("stored one",)]
    finally:
        interp.close()
