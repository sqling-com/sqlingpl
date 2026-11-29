"""Dynamic SQL gets the same Oracle rewrites as static SQL (SYSDATE, USER, ...)."""
from sqlingpl import Interpreter


def interp():
    i = Interpreter(database=":memory:")
    i.run_source("""
CREATE TABLE cls (id NUMBER, first_date DATE);
INSERT INTO cls VALUES (1, SYSDATE + 10);
INSERT INTO cls VALUES (2, SYSDATE - 10);
CREATE TABLE out_t (n NUMBER);
""")
    i.take_output()
    return i


def result(i):
    return i.engine.connection.execute("SELECT n FROM out_t ORDER BY n").fetchall()


def test_open_for_a_string_with_sysdate():
    i = interp()
    i.run_source("""DECLARE c SYS_REFCURSOR; v NUMBER;
  s VARCHAR2(200) := 'SELECT id FROM cls WHERE first_date > trunc(sysdate) AND id >= :1';
BEGIN
  OPEN c FOR s USING 1;
  LOOP FETCH c INTO v; EXIT WHEN c%NOTFOUND; INSERT INTO out_t VALUES (v); END LOOP;
  CLOSE c;
END;
/""")
    assert result(i) == [(1,)]


def test_execute_immediate_with_sysdate():
    i = interp()
    i.run_source("""DECLARE n NUMBER;
BEGIN
  EXECUTE IMMEDIATE 'SELECT count(*) FROM cls WHERE first_date < SYSDATE AND id = :x' INTO n USING 2;
  INSERT INTO out_t VALUES (n);
  EXECUTE IMMEDIATE 'INSERT INTO out_t SELECT id + 10 FROM cls WHERE first_date > trunc(sysdate)';
END;
/""")
    assert result(i) == [(1,), (11,)]


def test_dbms_sql_with_sysdate():
    i = interp()
    i.run_source("""DECLARE c INTEGER; r INTEGER;
BEGIN
  c := DBMS_SQL.OPEN_CURSOR;
  DBMS_SQL.PARSE(c, 'INSERT INTO out_t SELECT id + 20 FROM cls WHERE first_date > SYSDATE', DBMS_SQL.NATIVE);
  r := DBMS_SQL.EXECUTE(c);
  DBMS_SQL.CLOSE_CURSOR(c);
END;
/""")
    assert result(i) == [(21,)]
