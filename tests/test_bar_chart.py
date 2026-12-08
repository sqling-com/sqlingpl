"""BAR_CHART, Oracle 26ai (23.26.4), 2026-12-08.

tests/oracle_diff/bar_chart*.query holds Oracle's answers and replays them on SQLite,
Postgres and MariaDB.  DuckDB is not in that replay, so it is checked here -- its Python
functions used to turn every error into NULL, BAR_CHART's ORA-60714 and TO_NUMBER's
ORA-01722 among them -- along with BAR_CHART(TRUE) where a BOOLEAN is a number.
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
    ("BAR_CHART(42)", "█" * 4 + "▎" + " " * 5),     # 4 blocks and 2/8
    ("BAR_CHART(1)", " " * 10),                                # under one eighth: nothing
    ("BAR_CHART(99.99)", "█" * 10),                       # 8/8 is a whole block
    ("BAR_CHART(10, 10, 0, 2.7)", "██▊"),        # past a fractional width
    ("BAR_CHART(0.5, 10, 0, 10, '*')", "*" + " " * 9),           # a symbol rounds half up
    ("BAR_CHART(TRUE)", "█"),                             # a BOOLEAN's defaults
    ("BAR_CHART(5, 10, 10)", None),                            # no range
])
def test_bar_chart(interp, expr, want):
    assert one(interp, expr) == want


@pytest.mark.parametrize("expr, code", [
    ("BAR_CHART(5, 10, 0, 0)", -60714),
    ("BAR_CHART(5, 10, 0, NULL)", -60712),
    ("BAR_CHART(5, 10, 0, 10, 'ab')", -60708),
    ("TO_NUMBER('abc')", -1722),
])
def test_errors_are_oracles(interp, expr, code):
    with pytest.raises(PlsqlError) as raised:
        one(interp, expr)
    assert raised.value.code == code
