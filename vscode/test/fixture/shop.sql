CREATE TABLE product (name VARCHAR2(20), price NUMBER);
INSERT INTO product VALUES ('Gizmo', 99.5);

BEGIN
  FOR p IN (SELECT name, price FROM product) LOOP
    DBMS_OUTPUT.PUT_LINE(p.name || ' ' || TO_CHAR(p.price, 'FM$9,990.00'));
  END LOOP;
END;
/
