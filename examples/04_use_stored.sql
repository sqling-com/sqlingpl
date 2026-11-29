-- A second session.  Nothing is defined here: every procedure, function and
-- package below was compiled by 03_stored.sql and read back out of the
-- database file.
--
--     sqlingpl -d shop.sqlite examples/03_stored.sql
--     sqlingpl -d shop.sqlite examples/04_use_stored.sql
SET SERVEROUTPUT ON

PROMPT === Calling code stored by an earlier session ===

DECLARE
  v_basket shop.t_basket;
  v_order  NUMBER;
BEGIN
  DBMS_OUTPUT.PUT_LINE('3 widgets cost ' ||
                       TO_CHAR(line_price(1, 3), 'FM$9,990.00'));

  v_basket(1).product_id := 2;  v_basket(1).qty := 2;
  v_order := shop.place_order('Grace Hopper', v_basket);
  shop.show_order(v_order);

  -- Package state is per session: this counter restarted at 0.
  DBMS_OUTPUT.PUT_LINE('Orders placed this session: ' || shop.g_orders_placed);
  DBMS_OUTPUT.PUT_LINE('Revenue across all sessions: ' ||
                       TO_CHAR(shop.revenue, 'FM$9,990.00'));
END;
/

PROMPT
PROMPT === Remaining stock ===
SELECT id, name, price, stock FROM product ORDER BY id;
