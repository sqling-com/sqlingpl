"""DATEDIFF / DATEADD (26ai), the 23.9 UUID functions, CEIL / FLOOR of a date, and
RAWTOHEX(SYS_GUID()), 2026-12-08.

tests/oracle_diff/datediff_uuid.query holds Oracle 23.26.4's answers and replays them on
SQLite, Postgres and MariaDB; DuckDB, which that replay leaves out, is checked here, with
the DuckDB-only fixes found on the way: SYS_GUID() with parentheses did not bind, bare
SYS_GUID gave DuckDB's hyphenated UUID, RAWTOHEX / HEXTORAW did not exist, and UUID() was
DuckDB's UUID type rather than a RAW.
"""
import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


@pytest.fixture(params=["sqlite", "duckdb"])
def interp(request):
    return Interpreter(db_engine=request.param, capture_output=True)


def one(interp, expr):
    return interp.query("SELECT %s FROM dual" % expr)[1][0][0]


@pytest.mark.parametrize("expr, want", [
    ("DATEDIFF(YEAR, TIMESTAMP '2025-12-31 23:59:59', TIMESTAMP '2026-01-01 00:00:01')", 1),
    ("DATEDIFF(WEEK, DATE '2026-08-15', DATE '2026-08-16')", 1),         # weeks start on Sunday
    ("DATEDIFF('day', DATE '2026-08-19', DATE '2026-08-01')", -18),
    ("TO_CHAR(DATEADD(MONTH, 1, DATE '2026-02-28'), 'YYYY-MM-DD')", "2026-03-28"),
    ("TO_CHAR(DATEADD(DAY, -1.5, DATE '2026-08-19'), 'YYYY-MM-DD')", "2026-08-17"),
    ("TO_CHAR(DATEADD(MILLISECOND, 1500, TIMESTAMP '2026-08-19 00:00:00'), 'HH24:MI:SS.FF3')", "00:00:01.500"),
    ("RAW_TO_UUID(HEXTORAW('5F0B2A3E3C9A4D7E9B1A2E6C4D8F9A01'))", "5f0b2a3e-3c9a-4d7e-9b1a-2e6c4d8f9a01"),
    ("RAWTOHEX(UUID_TO_RAW('{5f0b2a3e3c9a4d7e9b1a2e6c4d8f9a01}'))", "5F0B2A3E3C9A4D7E9B1A2E6C4D8F9A01"),
    ("CASE WHEN IS_UUID('5f0b2a3e-3c9a-1d7e-9b1a-2e6c4d8f9a01') THEN 'Y' ELSE 'N' END", "N"),   # version 1
    ("LENGTH(RAW_TO_UUID(UUID()))", 36),
    ("LENGTH(RAWTOHEX(SYS_GUID()))", 32),
    ("LENGTH(SYS_GUID)", 32),
    ("TO_CHAR(CEIL(TIMESTAMP '2026-08-19 10:00:00'), 'YYYY-MM-DD HH24:MI')", "2026-08-20 00:00"),
    ("TO_CHAR(FLOOR(TIMESTAMP '2026-08-19 10:00:00'), 'YYYY-MM-DD HH24:MI')", "2026-08-19 00:00"),
])
def test_answers(interp, expr, want):
    assert one(interp, expr) == want


@pytest.mark.parametrize("expr, code", [
    ("DATEDIFF('FORTNIGHT', DATE '2026-01-01', DATE '2026-01-05')", -3410),
    ("RAW_TO_UUID(HEXTORAW('5F0B2A3E'))", -62432),
    ("UUID_TO_RAW('bad')", -62432),
])
def test_errors(interp, expr, code):
    with pytest.raises(PlsqlError) as raised:
        one(interp, expr)
    assert raised.value.code == code


def test_sys_guid_is_fresh_per_row(interp):
    interp.run_source("CREATE TABLE g (id VARCHAR2(32) DEFAULT SYS_GUID(), n NUMBER);\n"
                      "INSERT INTO g (n) VALUES (1);\nINSERT INTO g (n) VALUES (2);\n")
    assert [tuple(r) for r in interp.query("SELECT COUNT(DISTINCT id), MIN(LENGTH(id)) FROM g")[1]] == [(2, 32)]
