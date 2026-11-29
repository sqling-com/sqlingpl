"""Oracle literal forms an export writes and no engine underneath reads:
N'...', 1.5d / 2f, BINARY_DOUBLE_NAN / _INFINITY, INTERVAL '...' YEAR TO MONTH
/ DAY TO SECOND, and TO_TIMESTAMP_TZ with a TZH:TZM mask (a Data Pump dump's
INSERTs use each of them)."""

from sqlingpl import mariadb
from sqlingpl.sql_engine import rewrite_oracle_literals, rewrite_rowid_for_postgres


def cells(rows):
    return [line for line in rows if line.startswith("|")]


def test_national_and_typed_number_literals_in_sql(session):
    out = session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE lit_t (s NVARCHAR2(10), f BINARY_FLOAT, d BINARY_DOUBLE);\n"
        "INSERT INTO lit_t VALUES (N'Ωmega', 1.25f, -2.5e-3d);\n"
        "INSERT INTO lit_t VALUES (n'x''y', 2F, BINARY_DOUBLE_INFINITY);\n"
        "SELECT s, f, d FROM lit_t ORDER BY f;\n")
    text = "\n".join(cells(out))
    assert "Ωmega" in text and "1.25" in text and "-0.0025" in text, out
    assert "x'y" in text and "inf" in text.lower(), out


def test_typed_number_literals_in_plsql(session):
    out = session.run(
        "SET SERVEROUTPUT ON\n"
        "DECLARE x BINARY_DOUBLE := 1.5d; y BINARY_FLOAT := 2f; s VARCHAR2(10) := N'ab';\n"
        "BEGIN DBMS_OUTPUT.PUT_LINE(x + y || s); END;\n/\n")
    assert "3.5ab" in out, out


def test_interval_literals_store_their_text(session):
    out = session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE iv_t (ym INTERVAL YEAR(4) TO MONTH, ds INTERVAL DAY(3) TO SECOND(6));\n"
        "INSERT INTO iv_t VALUES (INTERVAL '12-3' YEAR(9) TO MONTH,"
        " INTERVAL '4 05:06:07.89' DAY(9) TO SECOND(9));\n"
        "SELECT ym, ds FROM iv_t;\n")
    text = "\n".join(cells(out))
    assert "12-3" in text and "4 05:06:07.89" in text, out


def test_an_interval_in_arithmetic_is_left_alone():
    sql = "SELECT d + INTERVAL '1-0' YEAR TO MONTH, INTERVAL '0 01:00:00' DAY TO SECOND - x FROM t"
    assert rewrite_oracle_literals(sql, "sqlite") == sql


def test_literal_forms_inside_quotes_are_data():
    sql = "SELECT 'N''a'' 1.5d BINARY_FLOAT_NAN INTERVAL ''1-2'' YEAR TO MONTH' FROM dual"
    assert rewrite_oracle_literals(sql, "sqlite") == sql


def test_names_that_end_like_a_suffix_are_not_numbers():
    sql = "SELECT col1d, x2f, t.N FROM t"
    assert rewrite_oracle_literals(sql, "sqlite") == sql


def test_binary_constants_per_engine():
    sql = "VALUES (BINARY_FLOAT_NAN, BINARY_DOUBLE_INFINITY, -BINARY_DOUBLE_INFINITY)"
    assert rewrite_oracle_literals(sql, "sqlite") == "VALUES (NULL, 9e999, -9e999)"
    assert "'NaN'" in rewrite_oracle_literals(sql, "postgres")
    assert rewrite_oracle_literals(sql, "mariadb") == "VALUES (NULL, NULL, -NULL)"


def test_to_timestamp_tz_keeps_the_local_time(session):
    out = session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE tz_t (t TIMESTAMP(3) WITH TIME ZONE);\n"
        "INSERT INTO tz_t VALUES (TO_TIMESTAMP_TZ('2024-02-29 13:14:15.123 -05:00',"
        " 'YYYY-MM-DD HH24:MI:SS.FF TZH:TZM'));\n"
        "SELECT TO_CHAR(t, 'YYYY-MM-DD HH24:MI:SS') t FROM tz_t;\n"
        "SET SERVEROUTPUT ON\n"
        "BEGIN DBMS_OUTPUT.PUT_LINE(TO_CHAR(TO_TIMESTAMP_TZ('2020-01-02 03:04:05 +02:00',"
        " 'YYYY-MM-DD HH24:MI:SS TZH:TZM'), 'YYYY-MM-DD HH24:MI')); END;\n/\n")
    assert "2024-02-29 13:14:15" in "\n".join(out), out
    assert "2020-01-02 03:04" in out, out


def test_a_rowid_column_type_on_postgres_is_text():
    sql = 'CREATE TABLE "T" (\n  "ID" NUMBER,\n  "RID" ROWID,\n  "N" VARCHAR2(10)\n)'
    assert '"RID" VARCHAR(18)' in rewrite_rowid_for_postgres(sql)
    assert rewrite_rowid_for_postgres("SELECT t.ROWID, ROWID FROM t") == \
        "SELECT t.ctid::text, ctid::text FROM t"
    assert rewrite_rowid_for_postgres("SELECT 'ROWID' FROM t") == "SELECT 'ROWID' FROM t"


def test_mariadb_fraction_digits_stop_at_six():
    sql = mariadb.rewrite_types("CREATE TABLE t (a TIMESTAMP(9), b TIMESTAMP(3) WITH TIME ZONE, c TIMESTAMP)")
    assert "a DATETIME(6)" in sql and "b DATETIME(3)" in sql and "c DATETIME(6)" in sql, sql


def test_a_long_concatenation_nests_its_concat_calls():
    """A 120000-character CLOB comes as 120 TO_CLOB pieces; Postgres takes at
    most 100 arguments to a function."""
    from sqlingpl.sql_engine import rewrite_string_concat
    sql = "SELECT " + " || ".join("'%d'" % i for i in range(250)) + " FROM dual"
    out = rewrite_string_concat(sql)
    assert out.count("CONCAT(") == 4, out[:200]
    import re
    for call in re.findall(r"CONCAT\(([^()]*)\)", out):
        assert call.count(",") < 100


def test_urowid_is_text_on_postgres():
    from sqlingpl.sql_engine import SqlEngine
    rows = SqlEngine._ORACLE_SIZED_TYPES
    sql = "CREATE TABLE t (a UROWID(4000), b UROWID)"
    for pattern, replacement in rows:
        if replacement is not None and "UROWID" in pattern.pattern:
            sql = pattern.sub(replacement, sql)
    assert sql == "CREATE TABLE t (a VARCHAR(4000), b VARCHAR(4000))"


def test_urowid_with_a_size_on_mariadb():
    sql = mariadb.rewrite_types("CREATE TABLE t (a UROWID(4000), b UROWID, c ROWID)")
    assert "a VARCHAR(4000)" in sql and "b VARCHAR(4000)" in sql and "c VARCHAR(64)" in sql, sql


def test_mariadb_reads_big_integral_numbers():
    from decimal import Decimal
    from sqlingpl.mariadb import _from_db
    assert _from_db(Decimal("12.000000000000000000000000000000")) == Decimal(12)
    assert str(_from_db(Decimal("12.000000000000000000000000000000"))) == "12"
    assert _from_db(Decimal("1E+300")) == Decimal("1E+300")
    assert _from_db(Decimal("1" + "0" * 34 + "." + "0" * 30)) == 10 ** 34


def test_to_timestamp_keeps_its_fraction_and_reads_a_region(session):
    """An export's TO_TIMESTAMP('... .123456', '... .FF') kept no fraction on
    SQLite; a region (TZR, TZR TZD) is read, its local time kept."""
    out = session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE ts_f (n NUMBER, t TIMESTAMP(6), z TIMESTAMP WITH TIME ZONE);\n"
        "INSERT INTO ts_f VALUES (1, TO_TIMESTAMP('2024-02-29 13:14:15.123456','YYYY-MM-DD HH24:MI:SS.FF'),"
        " TO_TIMESTAMP_TZ('2024-01-01 00:15:00.5 America/New_York','YYYY-MM-DD HH24:MI:SS.FF TZR'));\n"
        "INSERT INTO ts_f VALUES (2, TO_TIMESTAMP('2024-02-29 13:14:15','YYYY-MM-DD HH24:MI:SS'),"
        " TO_TIMESTAMP_TZ('2024-11-03 01:30:00 America/New_York EDT','YYYY-MM-DD HH24:MI:SS TZR TZD'));\n"
        "SELECT n, TO_CHAR(t, 'YYYY-MM-DD HH24:MI:SS.FF6') t, TO_CHAR(z, 'YYYY-MM-DD HH24:MI:SS') z FROM ts_f ORDER BY n;\n")
    text = "\n".join(out)
    assert "2024-02-29 13:14:15.123456" in text, text
    assert "2024-01-01 00:15:00" in text and "2024-11-03 01:30:00" in text, text
