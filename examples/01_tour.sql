-- A tour of the language.  Run with:  dbplsql examples/01_tour.sql
SET SERVEROUTPUT ON

PROMPT === Variables, types and expressions ===

DECLARE
  v_name    VARCHAR2(30) := 'world';
  v_count   PLS_INTEGER  := 0;
  v_price   NUMBER(10,2) := 19.995;
  v_hired   DATE         := TO_DATE('2024-03-05', 'YYYY-MM-DD');
  c_rate    CONSTANT NUMBER := 0.085;
BEGIN
  DBMS_OUTPUT.PUT_LINE('Hello, ' || v_name || '!');

  -- NUMBER is decimal, not binary floating point.
  DBMS_OUTPUT.PUT_LINE('0.1 + 0.2 = ' || (0.1 + 0.2));

  -- NUMBER(10,2) rounds on assignment.
  DBMS_OUTPUT.PUT_LINE('price      = ' || v_price);
  DBMS_OUTPUT.PUT_LINE('with tax   = ' || TO_CHAR(v_price * (1 + c_rate), 'FM$9,990.00'));
  DBMS_OUTPUT.PUT_LINE('hired      = ' || TO_CHAR(v_hired, 'FMDay, DD Month YYYY'));
  DBMS_OUTPUT.PUT_LINE('90 days on = ' || TO_CHAR(v_hired + 90, 'YYYY-MM-DD'));
END;
/

PROMPT
PROMPT === Three-valued logic: NULL is not FALSE ===

BEGIN
  IF NULL = NULL THEN
    DBMS_OUTPUT.PUT_LINE('NULL = NULL is TRUE');
  ELSIF NULL <> NULL THEN
    DBMS_OUTPUT.PUT_LINE('NULL = NULL is FALSE');
  ELSE
    DBMS_OUTPUT.PUT_LINE('NULL = NULL is neither -- it is NULL');
  END IF;

  -- The classic trap: NOT IN against a list containing NULL is never TRUE.
  IF 2 NOT IN (1, NULL) THEN
    DBMS_OUTPUT.PUT_LINE('2 NOT IN (1, NULL) fired');
  ELSE
    DBMS_OUTPUT.PUT_LINE('2 NOT IN (1, NULL) did NOT fire, as in Oracle');
  END IF;
END;
/

PROMPT
PROMPT === Loops ===

DECLARE
  v_total NUMBER := 0;
BEGIN
  FOR i IN 1 .. 10 LOOP
    CONTINUE WHEN MOD(i, 2) = 0;      -- odd numbers only
    v_total := v_total + i;
  END LOOP;
  DBMS_OUTPUT.PUT_LINE('sum of odd 1..10 = ' || v_total);

  FOR i IN REVERSE 1 .. 3 LOOP
    DBMS_OUTPUT.PUT_LINE('countdown ' || i);
  END LOOP;

  <<outer>>
  FOR i IN 1 .. 3 LOOP
    FOR j IN 1 .. 3 LOOP
      EXIT outer WHEN i * j > 4;      -- a labelled EXIT leaves both loops
      DBMS_OUTPUT.PUT_LINE(i || ' x ' || j || ' = ' || i * j);
    END LOOP;
  END LOOP outer;
END;
/

PROMPT
PROMPT === Records and collections ===

DECLARE
  TYPE t_emp     IS RECORD (id NUMBER, name VARCHAR2(30), sal NUMBER := 0);
  TYPE t_emp_tab IS TABLE OF t_emp INDEX BY PLS_INTEGER;
  TYPE t_by_name IS TABLE OF NUMBER INDEX BY VARCHAR2(30);

  v_emps    t_emp_tab;
  v_lookup  t_by_name;
  v_key     VARCHAR2(30);
BEGIN
  v_emps(1) := t_emp(1, 'Alice', 5000);
  v_emps(2) := t_emp(2, 'Bob',   4000);

  FOR i IN 1 .. v_emps.COUNT LOOP
    DBMS_OUTPUT.PUT_LINE(RPAD(v_emps(i).name, 8) ||
                         TO_CHAR(v_emps(i).sal, 'FM999,999'));
  END LOOP;

  -- An associative array can be indexed by string, and is sparse.
  v_lookup('alice') := 5000;
  v_lookup('bob')   := 4000;
  v_key := v_lookup.FIRST;
  WHILE v_key IS NOT NULL LOOP
    DBMS_OUTPUT.PUT_LINE(v_key || ' -> ' || v_lookup(v_key));
    v_key := v_lookup.NEXT(v_key);
  END LOOP;
END;
/

PROMPT
PROMPT === Exceptions ===

DECLARE
  e_over_budget EXCEPTION;
  PRAGMA EXCEPTION_INIT(e_over_budget, -20010);
  v_spend NUMBER := 150;
BEGIN
  BEGIN
    IF v_spend > 100 THEN
      RAISE e_over_budget;
    END IF;
  EXCEPTION
    WHEN e_over_budget THEN
      DBMS_OUTPUT.PUT_LINE('caught e_over_budget, SQLCODE = ' || SQLCODE);
  END;

  BEGIN
    v_spend := 1 / 0;
  EXCEPTION
    WHEN ZERO_DIVIDE THEN
      DBMS_OUTPUT.PUT_LINE('caught: ' || SQLERRM);
  END;

  BEGIN
    RAISE_APPLICATION_ERROR(-20501, 'quota exceeded for this account');
  EXCEPTION
    WHEN OTHERS THEN
      DBMS_OUTPUT.PUT_LINE('caught: ' || SQLERRM);
  END;
END;
/

PROMPT
PROMPT === Nested subprograms and recursion ===

DECLARE
  FUNCTION fib(n NUMBER) RETURN NUMBER IS
  BEGIN
    IF n <= 1 THEN RETURN n; END IF;
    RETURN fib(n - 1) + fib(n - 2);
  END fib;

  PROCEDURE describe(n NUMBER, label OUT VARCHAR2) IS
  BEGIN
    label := CASE
               WHEN n < 10   THEN 'small'
               WHEN n < 100  THEN 'medium'
               ELSE               'large'
             END;
  END describe;

  v_label VARCHAR2(10);
BEGIN
  FOR i IN 1 .. 10 LOOP
    DBMS_OUTPUT.PUT('  ' || fib(i));
  END LOOP;
  DBMS_OUTPUT.NEW_LINE;

  describe(fib(12), v_label);
  DBMS_OUTPUT.PUT_LINE('fib(12) = ' || fib(12) || ' which is ' || v_label);
END;
/
