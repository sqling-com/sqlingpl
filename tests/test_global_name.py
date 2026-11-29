"""GLOBAL_NAME exists: PURCH's BUILD_REPORT_URL reads it to pick a connect
string, and every report launch failed on ORA-00942 without it."""
import pytest

from conftest import Session


def test_global_name_has_one_row():
    s = Session()
    try:
        out = "\n".join(s.run("SELECT global_name FROM global_name;\n"))
        assert "SQLINGPL" in out and "1 row selected" in out, out
    finally:
        s.close()
