"""Variadic SQL functions take any number of arguments.

They were registered for 1..6 only.  LEDGER's CTH_DISB_SUM_CLEAR_V joins ten
columns with ||, which becomes CONCAT of ten -- fine where SQLite has its
own CONCAT (3.44+), "wrong number of arguments to function concat" in the
Workbench's Pyodide (3.39).  GREATEST has no SQLite built-in anywhere, so
it shows the limit on every build.
"""
from conftest import Session


def test_many_arguments():
    s = Session()
    try:
        out = "\n".join(s.run(
            "SELECT GREATEST(1, 2, 3, 4, 5, 6, 7, 8, 9, 10) AS g,"
            " LEAST(10, 9, 8, 7, 6, 5, 4, 3, 2, 1) AS l,"
            " 'a' || 'b' || 'c' || 'd' || 'e' || 'f' || 'g' || 'h' || 'i' || NULL || 'j' AS c"
            " FROM dual;\n"))
        assert "| 10 " in out and "| 1 " in out, out
        assert "abcdefghij" in out, out
    finally:
        s.close()


def test_the_registered_concat_takes_ten():
    import sqlite3
    from sqlingpl.sql_functions import register_sqlite_functions
    conn = sqlite3.connect(":memory:")
    register_sqlite_functions(conn)
    assert conn.execute("SELECT CONCAT(1,2,3,4,5,6,7,8,9,NULL,'x')").fetchone()[0] == "123456789x"
