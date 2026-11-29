-- Stored program units.  Run against a FILE database so they persist:
--
--     sqlingpl -d shop.sqlite examples/03_stored.sql
--     sqlingpl -d shop.sqlite examples/04_use_stored.sql
--
-- The second script never defines anything: it calls what this one left behind
-- in the database file.
SET SERVEROUTPUT ON

DROP TABLE IF EXISTS order_line;
DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS product;

CREATE TABLE product (
  id     INTEGER PRIMARY KEY,
  name   VARCHAR(40),
  price  NUMBER,
  stock  INTEGER
);

CREATE TABLE orders (
  id       INTEGER PRIMARY KEY,
  customer VARCHAR(40),
  placed   DATE,
  total    NUMBER
);

CREATE TABLE order_line (
  order_id   INTEGER REFERENCES orders(id),
  product_id INTEGER REFERENCES product(id),
  qty        INTEGER,
  line_total NUMBER
);

-- Seed data: quiet the per-row feedback while loading.
SET FEEDBACK OFF
INSERT INTO product VALUES (1, 'Widget',  9.99, 100);
INSERT INTO product VALUES (2, 'Gadget', 24.50,  20);
INSERT INTO product VALUES (3, 'Doohickey', 4.25, 0);
SET FEEDBACK ON



-- A standalone function.
CREATE OR REPLACE FUNCTION line_price(p_product_id NUMBER, p_qty NUMBER)
  RETURN NUMBER
IS
  v_price NUMBER;
BEGIN
  SELECT price INTO v_price FROM product WHERE id = p_product_id;
  RETURN ROUND(v_price * p_qty, 2);
EXCEPTION
  WHEN NO_DATA_FOUND THEN
    RAISE_APPLICATION_ERROR(-20001, 'no such product: ' || p_product_id);
END line_price;
/


-- A standalone procedure with an OUT parameter.
CREATE OR REPLACE PROCEDURE reserve_stock(p_product_id IN  NUMBER,
                                          p_qty        IN  NUMBER,
                                          p_ok         OUT BOOLEAN)
IS
  v_stock NUMBER;
BEGIN
  SELECT stock INTO v_stock FROM product WHERE id = p_product_id;
  IF v_stock >= p_qty THEN
    UPDATE product SET stock = stock - p_qty WHERE id = p_product_id;
    p_ok := TRUE;
  ELSE
    p_ok := FALSE;
  END IF;
END reserve_stock;
/


-- A package: a spec describing the interface, and a body implementing it.
CREATE OR REPLACE PACKAGE shop IS
  -- Package state lives for the whole session.
  g_orders_placed  NUMBER;

  e_out_of_stock   EXCEPTION;
  PRAGMA EXCEPTION_INIT(e_out_of_stock, -20002);

  TYPE t_line     IS RECORD (product_id NUMBER, qty NUMBER);
  TYPE t_basket   IS TABLE OF t_line INDEX BY PLS_INTEGER;

  FUNCTION  place_order(p_customer VARCHAR2, p_basket t_basket) RETURN NUMBER;
  PROCEDURE show_order(p_order_id NUMBER);
  FUNCTION  revenue RETURN NUMBER;
END shop;
/

CREATE OR REPLACE PACKAGE BODY shop IS

  -- Private to the body: not visible to callers of the package.
  FUNCTION next_order_id RETURN NUMBER IS
    v_id NUMBER;
  BEGIN
    SELECT NVL(MAX(id), 0) + 1 INTO v_id FROM orders;
    RETURN v_id;
  END next_order_id;

  FUNCTION place_order(p_customer VARCHAR2, p_basket t_basket) RETURN NUMBER IS
    v_order_id NUMBER := next_order_id;
    v_total    NUMBER := 0;
    v_line     NUMBER;
    v_product  NUMBER;
    v_qty      NUMBER;
    v_ok       BOOLEAN;
  BEGIN
    INSERT INTO orders (id, customer, placed, total)
    VALUES (v_order_id, p_customer, SYSDATE, 0);

    FOR i IN 1 .. p_basket.COUNT LOOP
      -- Copy the record's fields into scalars: SQL binds scalar variables,
      -- not the components of a PL/SQL composite.
      v_product := p_basket(i).product_id;
      v_qty     := p_basket(i).qty;

      reserve_stock(v_product, v_qty, v_ok);
      IF NOT v_ok THEN
        ROLLBACK;
        RAISE e_out_of_stock;
      END IF;

      v_line  := line_price(v_product, v_qty);
      v_total := v_total + v_line;

      INSERT INTO order_line (order_id, product_id, qty, line_total)
      VALUES (v_order_id, v_product, v_qty, v_line);
    END LOOP;

    UPDATE orders SET total = v_total WHERE id = v_order_id;
    g_orders_placed := g_orders_placed + 1;
    COMMIT;
    RETURN v_order_id;
  END place_order;

  PROCEDURE show_order(p_order_id NUMBER) IS
    v_customer VARCHAR2(40);
    v_total    NUMBER;
  BEGIN
    SELECT customer, total INTO v_customer, v_total
      FROM orders WHERE id = p_order_id;

    DBMS_OUTPUT.PUT_LINE('Order ' || p_order_id || ' for ' || v_customer);
    FOR l IN (SELECT p.name, ol.qty, ol.line_total
                FROM order_line ol JOIN product p ON p.id = ol.product_id
               WHERE ol.order_id = p_order_id) LOOP
      DBMS_OUTPUT.PUT_LINE('  ' || RPAD(l.name, 12) || LPAD(l.qty, 3) ||
                           LPAD(TO_CHAR(l.line_total, 'FM9,990.00'), 12));
    END LOOP;
    DBMS_OUTPUT.PUT_LINE('  ' || RPAD('TOTAL', 15) ||
                         LPAD(TO_CHAR(v_total, 'FM$9,990.00'), 12));
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      DBMS_OUTPUT.PUT_LINE('No order ' || p_order_id);
  END show_order;

  FUNCTION revenue RETURN NUMBER IS
    v_total NUMBER;
  BEGIN
    SELECT NVL(SUM(total), 0) INTO v_total FROM orders;
    RETURN v_total;
  END revenue;

BEGIN
  -- The body's BEGIN section is the package initialiser.  It runs once, the
  -- first time anything in the package is touched in a session.
  g_orders_placed := 0;
  DBMS_OUTPUT.PUT_LINE('(shop package initialised)');
END shop;
/

PROMPT
PROMPT === Placing orders ===

DECLARE
  v_basket  shop.t_basket;
  v_order   NUMBER;
BEGIN
  v_basket(1).product_id := 1;  v_basket(1).qty := 3;
  v_basket(2).product_id := 2;  v_basket(2).qty := 1;

  v_order := shop.place_order('Ada Lovelace', v_basket);
  shop.show_order(v_order);

  -- A basket that cannot be filled raises the package's own exception.
  DECLARE
    v_bad shop.t_basket;
  BEGIN
    v_bad(1).product_id := 3;  v_bad(1).qty := 5;   -- Doohickey, 0 in stock
    v_order := shop.place_order('Charles Babbage', v_bad);
  EXCEPTION
    WHEN shop.e_out_of_stock THEN
      DBMS_OUTPUT.PUT_LINE('Order refused: out of stock');
  END;

  DBMS_OUTPUT.PUT_LINE('Orders placed this session: ' || shop.g_orders_placed);
  DBMS_OUTPUT.PUT_LINE('Revenue so far: ' || TO_CHAR(shop.revenue, 'FM$9,990.00'));
END;
/

PROMPT
PROMPT === What is now stored in the database file ===
SHOW OBJECTS
