"""Using sqlingpl as a library inside a Python application.

    python examples/embed.py

Shows the four things a host application usually needs: loading PL/SQL,
calling it, moving values across the boundary, and sharing the database
connection the application already has.
"""

import os
import sqlite3
import sys

# Only needed to run this file straight from a checkout: running a script puts
# its own directory on sys.path, not the project root.  After "pip install -e ."
# the plain "from sqlingpl import ..." below is all you need.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlingpl import Interpreter, PlsqlError  # noqa: E402

PROCS = """
CREATE OR REPLACE FUNCTION line_total(p_qty NUMBER, p_price NUMBER,
                                      p_discount_pct NUMBER DEFAULT 0)
  RETURN NUMBER
IS
BEGIN
  IF p_qty <= 0 THEN
    RAISE_APPLICATION_ERROR(-20001, 'quantity must be positive');
  END IF;
  RETURN ROUND(p_qty * p_price * (1 - p_discount_pct / 100), 2);
END line_total;
/

CREATE OR REPLACE PROCEDURE split_name(p_full IN  VARCHAR2,
                                       p_first OUT VARCHAR2,
                                       p_last  OUT VARCHAR2)
IS
  v_space PLS_INTEGER := INSTR(p_full, ' ');
BEGIN
  IF v_space = 0 THEN
    p_first := p_full;
    p_last  := NULL;
  ELSE
    p_first := SUBSTR(p_full, 1, v_space - 1);
    p_last  := SUBSTR(p_full, v_space + 1);
  END IF;
END split_name;
/
"""


def main():
    print("1. Load PL/SQL and call a function")
    print("-" * 52)
    # capture_output keeps DBMS_OUTPUT and result grids out of stdout, so the
    # host decides what to do with them.
    with Interpreter(capture_output=True) as db:
        db.run_source(PROCS)

        total = db.call("line_total", 3, 19.99)
        print("   line_total(3, 19.99)        =", repr(total))

        discounted = db.call("line_total", 3, 19.99, 10)
        print("   with 10% off                =", repr(discounted))

        # Named notation works too, and declared defaults are applied.
        named = db.call("line_total", p_qty=2, p_price=5)
        print("   named, default discount     =", repr(named))

        # A function returns its value; a procedure returns its OUT parameters.
        parts = db.call("split_name", "Ada Lovelace")
        print("   split_name('Ada Lovelace')  =", parts)

        # Errors raised in PL/SQL are ordinary Python exceptions.
        try:
            db.call("line_total", 0, 5)
        except PlsqlError as exc:
            print("   invalid call raised         =", exc.sqlerrm)

    print()
    print("2. Values across the boundary")
    print("-" * 52)
    with Interpreter(capture_output=True) as db:
        db.set("v_rate", 0.075)            # a Python float ...
        db.set("v_base", 1000)
        db.set("v_total", 0)               # ... and a slot for the answer
        db.run_source("BEGIN v_total := v_base * (1 + v_rate); END;\n/\n")

        print("   v_rate  in PL/SQL           =", repr(db.get("v_rate")))
        print("   v_total                     =", repr(db.get("v_total")))
        print("   NUMBER is decimal:           ",
              db.evaluate_expression("0.1 + 0.2"), "== Decimal('0.3')")

        # One-off expressions need no block.
        stamp = db.evaluate_expression("TO_CHAR(SYSDATE, 'FMDay DD Month YYYY')")
        print("   evaluate_expression         =", repr(stamp))

    print()
    print("3. Collect output instead of printing it")
    print("-" * 52)
    with Interpreter(capture_output=True) as db:
        db.run_source("""
            BEGIN
              FOR i IN 1 .. 3 LOOP
                DBMS_OUTPUT.PUT_LINE('step ' || i);
              END LOOP;
            END;
            /
        """)
        for line in db.take_output():       # a list of lines; drains the buffer
            print("   captured:", line)

    print()
    print("4. Share the connection the application already owns")
    print("-" * 52)
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE orders (id INTEGER, qty INTEGER, price REAL)")
    connection.executemany("INSERT INTO orders VALUES (?,?,?)",
                           [(1, 3, 19.99), (2, 10, 4.50)])
    connection.commit()

    # No database path: sqlingpl adopts the live connection, so both sides see
    # the same data and the same transaction.  It is never closed by sqlingpl.
    db = Interpreter(connection=connection, capture_output=True)
    try:
        db.run_source(PROCS)
        db.run_source("""
            DECLARE
              v_new NUMBER;
            BEGIN
              FOR o IN (SELECT id, qty, price FROM orders ORDER BY id) LOOP
                -- Call the PL/SQL function here, in PL/SQL, and bind the
                -- result.  A PL/SQL function cannot be called from inside a
                -- SQL statement the way Oracle allows.
                v_new := line_total(o.qty, o.price, 5) / o.qty;

                -- o.id and o.price are record fields referenced directly in
                -- SQL, which does work.
                UPDATE orders SET price = v_new WHERE id = o.id;
              END LOOP;
              COMMIT;
            END;
            /
        """)

        # A PL/SQL variable is bound into SQL run through the query helper.
        db.set("min_qty", 5)
        columns, rows = db.query(
            "SELECT id, qty, price FROM orders WHERE qty >= min_qty")
        print("   query() ->", columns, rows)
    finally:
        db.close()

    # The host's own connection is still open and sees the updates.
    print("   host connection still usable:",
          connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], "rows")
    connection.close()

    print()
    print("5. A one-shot run")
    print("-" * 52)
    from sqlingpl import run
    session = run("BEGIN DBMS_OUTPUT.PUT_LINE('hello from run()'); END;\n/\n",
                  capture_output=True)
    try:
        print("  ", session.take_output())
    finally:
        session.close()


if __name__ == "__main__":
    main()
