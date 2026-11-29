-- A small, self-contained payroll run.
--
--     sqlingpl examples/05_payroll.sql              -- in-memory, throwaway
--     sqlingpl -d payroll.sqlite examples/05_payroll.sql -- persists to a file
--
SET SERVEROUTPUT ON

DROP TABLE IF EXISTS emp;

CREATE TABLE emp (
  id    INTEGER PRIMARY KEY,
  name  VARCHAR(30),
  dept  VARCHAR(20),
  sal   NUMBER,
  hired DATE
);

-- Seed data: quiet the per-row feedback while loading.
SET FEEDBACK OFF
INSERT INTO emp VALUES (1, 'Alice', 'Engineering', 92000, TO_DATE('2019-04-01', 'YYYY-MM-DD'));
INSERT INTO emp VALUES (2, 'Bob',   'Engineering', 78000, TO_DATE('2021-09-15', 'YYYY-MM-DD'));
INSERT INTO emp VALUES (3, 'Carol', 'Sales',      104000, TO_DATE('2017-01-20', 'YYYY-MM-DD'));
INSERT INTO emp VALUES (4, 'Dan',   'Sales',       61000, TO_DATE('2023-06-05', 'YYYY-MM-DD'));
INSERT INTO emp VALUES (5, 'Erin',  'Support',     54000, TO_DATE('2022-11-30', 'YYYY-MM-DD'));
SET FEEDBACK ON



-- A stored function: bonus percentage by years of service.
CREATE OR REPLACE FUNCTION bonus_pct(p_hired DATE) RETURN NUMBER IS
  v_years NUMBER := MONTHS_BETWEEN(SYSDATE, p_hired) / 12;
BEGIN
  RETURN CASE
           WHEN v_years >= 5 THEN 12
           WHEN v_years >= 3 THEN 8
           WHEN v_years >= 1 THEN 4
           ELSE                   0
         END;
END bonus_pct;
/

-- A stored procedure with an OUT parameter.
CREATE OR REPLACE PROCEDURE give_raise(p_id      IN  NUMBER,
                                       p_pct     IN  NUMBER,
                                       p_new_sal OUT NUMBER)
IS
BEGIN
  UPDATE emp
     SET sal = ROUND(sal * (1 + p_pct / 100), 2)
   WHERE id = p_id
  RETURNING sal INTO p_new_sal;

  IF SQL%NOTFOUND THEN
    RAISE_APPLICATION_ERROR(-20404, 'no employee with id ' || p_id);
  END IF;
END give_raise;
/


PROMPT === Payroll report ===

DECLARE
  -- A record shaped like the cursor's own select list.
  CURSOR c_staff IS
    SELECT id, name, dept, sal, hired
      FROM emp
     ORDER BY dept, sal DESC;

  r_staff   c_staff%ROWTYPE;

  -- An associative array indexed by department name.
  TYPE t_totals IS TABLE OF NUMBER INDEX BY VARCHAR2(20);
  v_totals  t_totals;

  v_dept    VARCHAR2(20);
  v_bonus   NUMBER;
  v_payroll NUMBER := 0;
BEGIN
  DBMS_OUTPUT.PUT_LINE(RPAD('NAME', 8) || RPAD('DEPT', 14) ||
                       LPAD('SALARY', 11) || LPAD('BONUS', 10));
  DBMS_OUTPUT.PUT_LINE(RPAD('-', 43, '-'));

  OPEN c_staff;
  LOOP
    FETCH c_staff INTO r_staff;
    EXIT WHEN c_staff%NOTFOUND;

    v_bonus := ROUND(r_staff.sal * bonus_pct(r_staff.hired) / 100, 2);

    DBMS_OUTPUT.PUT_LINE(
      RPAD(r_staff.name, 8) ||
      RPAD(r_staff.dept, 14) ||
      LPAD(TO_CHAR(r_staff.sal, 'FM$999,999'), 11) ||
      LPAD(TO_CHAR(v_bonus,     'FM$999,999'), 10));

    -- Reading a subscript that was never assigned raises NO_DATA_FOUND, so
    -- test with EXISTS first rather than reaching for NVL -- NVL would have
    -- to evaluate the failing subscript before it could substitute anything.
    IF v_totals.EXISTS(r_staff.dept) THEN
      v_totals(r_staff.dept) := v_totals(r_staff.dept) + r_staff.sal;
    ELSE
      v_totals(r_staff.dept) := r_staff.sal;
    END IF;
    v_payroll := v_payroll + r_staff.sal + v_bonus;
  END LOOP;
  CLOSE c_staff;

  DBMS_OUTPUT.PUT_LINE(RPAD('-', 43, '-'));

  -- Walk the associative array in key order.
  v_dept := v_totals.FIRST;
  WHILE v_dept IS NOT NULL LOOP
    DBMS_OUTPUT.PUT_LINE(RPAD(v_dept, 22) ||
                         LPAD(TO_CHAR(v_totals(v_dept), 'FM$999,999'), 11));
    v_dept := v_totals.NEXT(v_dept);
  END LOOP;

  DBMS_OUTPUT.PUT_LINE(RPAD('TOTAL incl. bonus', 22) ||
                       LPAD(TO_CHAR(v_payroll, 'FM$999,999'), 11));
END;
/


PROMPT
PROMPT === Applying raises ===

DECLARE
  v_new_sal NUMBER;
BEGIN
  give_raise(4, 7.5, v_new_sal);
  DBMS_OUTPUT.PUT_LINE('Dan is now on ' || TO_CHAR(v_new_sal, 'FM$999,999'));
  COMMIT;

  -- A nested block keeps the failure -- and its rollback -- from touching the
  -- raise that already succeeded and committed above.
  BEGIN
    give_raise(99, 10, v_new_sal);
  EXCEPTION
    WHEN OTHERS THEN
      ROLLBACK;
      DBMS_OUTPUT.PUT_LINE('Raise refused: ' || SQLERRM);
  END;
END;
/


PROMPT
PROMPT === Final salaries ===

SELECT name, dept, sal FROM emp ORDER BY sal DESC;
