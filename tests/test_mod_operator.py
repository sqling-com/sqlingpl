"""PL/SQL's MOD operator: ``IF n MOD 50 = 0`` (LEDGER.FISP080_UPDATE_VENDOR).

Same precedence as * and /; Oracle's MOD semantics (sign of the dividend,
MOD(x, 0) = x).
"""
from conftest import Session


def test_mod_operator():
    s = Session()
    try:
        out = s.run("SET SERVEROUTPUT ON\n"
                    "DECLARE n NUMBER := 100; m NUMBER := -7;\n"
                    "BEGIN\n"
                    "  IF n MOD 50 = 0 THEN DBMS_OUTPUT.PUT_LINE('every 50'); END IF;\n"
                    "  DBMS_OUTPUT.PUT_LINE(m MOD 3 || ' ' || (2 + 7 MOD 4) || ' ' || (5 mod 0));\n"
                    "END;\n/\n")
        assert "every 50" in out, out
        assert "-1 5 5" in out, out
    finally:
        s.close()
