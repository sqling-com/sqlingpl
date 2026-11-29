--- date_arith_columns
CREATE TABLE t (id NUMBER, d DATE, n NUMBER(5,2));
INSERT INTO t VALUES (2, DATE '2019-06-01', 0.5);
BEGIN
  FOR r IN (SELECT TO_CHAR(d + id, 'YYYY-MM-DD HH24:MI') a, TO_CHAR(id + d, 'YYYY-MM-DD') b,
                   TO_CHAR(d + n, 'YYYY-MM-DD HH24:MI') c, TO_CHAR(d - 1/24, 'YYYY-MM-DD HH24:MI') e,
                   TO_CHAR(d + (id + 1), 'YYYY-MM-DD') f, TO_CHAR(2 * id + d, 'YYYY-MM-DD') g,
                   d - DATE '2019-01-01' h, DATE '2019-06-02' - d i, ADD_MONTHS(d, 1) - d j,
                   d - (d - id) k, TO_CHAR(t.d + t.id, 'YYYY-MM-DD') l, TO_CHAR(d + 1 * 2, 'YYYY-MM-DD') m
              FROM t)
  LOOP
    DBMS_OUTPUT.PUT_LINE(r.a || '|' || r.b || '|' || r.c || '|' || r.e || '|' || r.f || '|' || r.g);
    DBMS_OUTPUT.PUT_LINE(r.h || '|' || r.i || '|' || r.j || '|' || r.k || '|' || r.l || '|' || r.m);
  END LOOP;
END;
/
--- date_arith_update
CREATE TABLE t (id NUMBER, d DATE);
INSERT INTO t VALUES (3, DATE '2019-06-01');
UPDATE t SET d = DATE '2019-06-01' + id;
UPDATE t SET d = d - 1/24;
BEGIN FOR r IN (SELECT TO_CHAR(d, 'YYYY-MM-DD HH24:MI') d FROM t) LOOP DBMS_OUTPUT.PUT_LINE(r.d); END LOOP; END;
/
--- date_arith_literals
BEGIN
  FOR r IN (SELECT TO_CHAR(DATE '2019-06-01' + 1, 'YYYY-MM-DD') a, DATE '2019-06-02' - DATE '2019-06-01' b,
                   TO_CHAR(TIMESTAMP '2019-06-01 10:00:00' + 1, 'YYYY-MM-DD HH24:MI') c FROM dual)
  LOOP
    DBMS_OUTPUT.PUT_LINE(r.a || '|' || r.b || '|' || r.c);
  END LOOP;
END;
/
--- division_in_a_cursor
BEGIN FOR r IN (SELECT 7/2 y, 10/4 z FROM dual) LOOP DBMS_OUTPUT.PUT_LINE(r.y || ' ' || r.z); END LOOP; END;
/
