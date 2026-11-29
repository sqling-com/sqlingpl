"""A parameter's DEFAULT is evaluated where the subprogram is declared, not where it is called."""
from sqlingpl import Interpreter


def interp():
    i = Interpreter(database=":memory:")
    i.run_source("""
CREATE TABLE out_t (v VARCHAR2(40));
CREATE OR REPLACE PACKAGE p AS
  TYPE list_t IS TABLE OF VARCHAR2(10) INDEX BY BINARY_INTEGER;
  empty_list list_t;
  dflt CONSTANT VARCHAR2(10) := 'spec';
  PROCEDURE a(x VARCHAR2 DEFAULT dflt);
  PROCEDURE c(l list_t DEFAULT empty_list);
  PROCEDURE b;
END;
/
CREATE OR REPLACE PACKAGE BODY p AS
  PROCEDURE a(x VARCHAR2 DEFAULT dflt) IS BEGIN INSERT INTO out_t VALUES (x); END;
  PROCEDURE c(l list_t DEFAULT empty_list) IS n NUMBER := l.COUNT; BEGIN INSERT INTO out_t VALUES ('count ' || n); END;
  PROCEDURE b IS BEGIN a; END;
END;
/
""")
    i.take_output()
    return i


def rows(i):
    return [r[0] for r in i.engine.connection.execute("SELECT v FROM out_t").fetchall()]


def test_a_default_naming_a_package_variable_works_from_outside_the_package():
    i = interp()
    i.run_source("BEGIN p.a; p.c; END;\n/")             # was ORA-06550: identifier 'DFLT' must be declared
    assert rows(i) == ["spec", "count 0"]


def test_the_callers_variable_of_the_same_name_is_not_the_default():
    i = interp()
    i.run_source("DECLARE dflt VARCHAR2(10) := 'caller'; BEGIN p.a; END;\n/")
    assert rows(i) == ["spec"]


def test_inside_the_package_and_with_an_argument_as_before():
    i = interp()
    i.run_source("BEGIN p.b; p.a('given'); END;\n/")
    assert rows(i) == ["spec", "given"]
