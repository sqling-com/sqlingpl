"""Money adds up as Oracle's does.

SQLite keeps a NUMBER that is not whole as a binary double: a column of
prices summed to 27551.444999999996 where Oracle's decimal NUMBER has
27551.445, and every rounding to the cent after that -- ROUND, TO_CHAR, a
report's total -- came out a cent short.  SUM now adds in decimal, and a
double is read as the decimal it stands for (its first 15 digits)."""

import pytest

from conftest import ENGINE


def one(session, sql):
    return session.interp.engine.execute(sql, fetch=True).rows[0]


@pytest.fixture
def prices(session):
    # three lines whose exact total is 27551.445 (each a price, a quantity, a discount)
    session.run("SET FEEDBACK OFF\nCREATE TABLE lines (o NUMBER, price NUMBER(10,2), qty NUMBER, disc NUMBER(4,2));\n"
                "INSERT INTO lines VALUES (1, 17.45, 3, 0);\nINSERT INTO lines VALUES (1, 0.1, 1, 0);\n"
                "INSERT INTO lines VALUES (1, 0.2, 1, 0);\nINSERT INTO lines VALUES (2, 10.1, 3, 0.15);\n"
                "INSERT INTO lines VALUES (2, 1.01, 1, 0);\nCOMMIT;\n")
    return session


def test_sum_is_decimal(prices):
    assert str(one(prices, "SELECT SUM(price) FROM lines WHERE o = 1 AND qty = 1")[0]) == "0.3"
    assert str(one(prices, "SELECT SUM(price * qty * (1 - disc)) FROM lines WHERE o = 2")[0]) == "26.765"


def test_rounding_a_sum_to_the_cent(prices):
    assert str(one(prices, "SELECT ROUND(SUM(price * qty * (1 - disc)), 2) FROM lines WHERE o = 2")[0]) == "26.77"
    assert one(prices, "SELECT TO_CHAR(SUM(price * qty * (1 - disc)), 'FM990D00') FROM lines WHERE o = 2")[0] == "26.77"


def test_sum_of_whole_numbers_and_of_none(prices):
    assert one(prices, "SELECT SUM(qty) FROM lines")[0] == 9
    assert one(prices, "SELECT SUM(qty) FROM lines WHERE o = 99")[0] is None


@pytest.mark.skipif(ENGINE != "sqlite", reason="SQLite's window functions")
def test_sum_as_a_window_function(prices):
    rows = prices.interp.engine.execute(
        "SELECT price, SUM(price) OVER (ORDER BY price ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) FROM lines "
        "WHERE qty = 1 ORDER BY price", fetch=True).rows
    assert [str(r[1]) for r in rows] == ["0.1", "0.3", "1.21"]


def test_round_and_trunc_read_a_double_as_its_decimal(session):
    row = one(session, "SELECT ROUND(1.005, 2), TRUNC(1.15, 2), ROUND(2.5), ROUND(-2.5), TRUNC(-1.15, 1) FROM dual")
    assert [str(x) for x in row] == ["1.01", "1.15", "3", "-3", "-1.1"]


# ---- a NUMBER(p,s) column keeps s places, as Oracle stores it ----------------

@pytest.fixture
def scaled(session):
    session.run("SET FEEDBACK OFF\nCREATE TABLE sc (id NUMBER, n NUMBER(10,2), m NUMBER(5), k NUMBER(3,1),"
                " neg NUMBER(6,-2), d DECIMAL(8,3), x NUMBER, txt VARCHAR2(20));\n")
    return session


def row(session, where="1 = 1"):
    return [None if v is None else str(v) for v in
            session.interp.engine.execute("SELECT n, m, k, neg, d, x, txt FROM sc WHERE %s" % where, fetch=True).rows[0]]


def test_insert_values_rounds_to_the_scale(scaled):
    scaled.run("INSERT INTO sc VALUES (1, 1.005, 2.5, 12.34, 1250, 1.23456, 1.23456, 'a, 1.5');\n"
               "INSERT INTO sc (id, n, m) VALUES (2, 2.675, -2.5);\nCOMMIT;\n")
    assert row(scaled, "id = 1") == ["1.01", "3", "12.3", "1300", "1.235", "1.23456", "a, 1.5"]
    assert row(scaled, "id = 2")[:2] == ["2.68", "-3"]


def test_insert_select_and_update_round_too(scaled):
    scaled.run("INSERT INTO sc (id, n, txt) SELECT 3, 3.14159, 'sel' FROM dual;\n"
               "UPDATE sc SET n = n * 1.005, k = 5.55 WHERE id = 3;\n"
               "INSERT INTO sc (id, m) VALUES (4, 1);\n"
               "UPDATE sc t SET t.m = 7.5 WHERE id = 4;\n"
               "UPDATE sc SET (n, m) = (SELECT 2.345, 3.5 FROM dual) WHERE id = 3;\nCOMMIT;\n")
    assert row(scaled, "id = 3")[:3] == ["2.35", "4", "5.6"]
    assert row(scaled, "id = 4")[1] == "8"


def test_plsql_and_merge_round(scaled):
    scaled.run("DECLARE v NUMBER := 4.444; BEGIN INSERT INTO sc (id, n, m) VALUES (5, v, v); END;\n/\n"
               "MERGE INTO sc USING (SELECT 5 id, 5.555 v FROM dual UNION ALL SELECT 6, 6.666 FROM dual) s"
               " ON (sc.id = s.id) WHEN MATCHED THEN UPDATE SET sc.n = s.v"
               " WHEN NOT MATCHED THEN INSERT (id, n) VALUES (s.id, s.v);\nCOMMIT;\n")
    assert row(scaled, "id = 5")[:2] == ["5.56", "4"]
    assert row(scaled, "id = 6")[0] == "6.67"
