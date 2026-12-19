"""sqlingpl against Oracle's own answers.

tests/oracle_diff/ holds SQL and PL/SQL cases; bin/oracle-diff runs them on a real Oracle
(23ai, the local container) and on sqlingpl, and ``--record`` saves Oracle's answers in
oracle_expected.json.  This test replays only the sqlingpl side against those saved
answers -- on SQLite, and on Postgres and MariaDB when they answer (the local containers by
default) -- so it runs anywhere.  A difference not listed in KNOWN is a regression -- or a new
case to look at.
"""
import importlib.machinery
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_harness = importlib.machinery.SourceFileLoader("oracle_diff", os.path.join(ROOT, "bin", "oracle-diff")).load_module()
EXPECTED = json.load(open(os.path.join(ROOT, "tests", "oracle_diff", "oracle_expected.json")))

# Differences understood, with the reason: DELIBERATE ones are sqlingpl's choice (Dan,
# 2026-10-14); the rest are known gaps.
DELIBERATE_NUMBERS = {
    "numbers.small_number": "deliberate: 0.3 is written 0.3, not Oracle's .3",
    "numbers.to_char_leading": "deliberate: 0.5, not .5",
    "numbers.division": "deliberate leading zero; and Oracle carries 38-40 digits",
    "numbers.power_frac": "Oracle carries 38-40 digits; floating point gives 17",
    "numbers.sqrt_val": "precision, as above",
    "numbers.log_base": "precision: Oracle 2.999..., sqlingpl 3",
    "numbers.to_char_dollar": "TO_CHAR with a $ mask is one character narrower than Oracle's",
    "numbers.to_char_sci": "TO_CHAR with EEEE is one character narrower than Oracle's",
}
COMMON = dict(DELIBERATE_NUMBERS, **{
    "owa.calendarprint_showpage": "deliberate: 26ai's CALENDARPRINT escapes its own <b> into the page as text;"
                                  " here it is markup (and a line is a buffer row)",
    "dates.interval_month": "Oracle raises ORA-01839 for Jan 31 + INTERVAL '1' MONTH; sqlingpl rolls over",
    "dml.insert_select": "SQL%ROWCOUNT at the start of a new block is NULL in Oracle",
    "sql.connect_by_tree": "CONNECT BY over an inline view is not rewritten",
    "sql.sys_connect_path": "CONNECT BY over an inline view is not rewritten",
    "sql.decode_group": "a CONNECT BY row generator grouped by DECODE",
    "date_functions.arith_date_minus_date": "deliberate: -0.000012, not Oracle's -.000012",
    "wide_numbers.number_keeps_its_decimals": "deliberate: 0.0001, not Oracle's .0001",
    "date_functions.inline_view_plus_one": "date arithmetic on an inline view's derived column: not known to be a date",
    "date_functions.inline_view_minus_date": "date arithmetic on an inline view's derived column: not known to be a date",
})
KNOWN = {
    "sqlite": dict(COMMON, **{
        "dml.varchar_overflow_insert": "deliberate: SQLite does not enforce column sizes -- a feature",
        "wide_numbers.recursive_factorial_25": "SQLite's integers stop at 9.2e18; past that it is a double",
        "dml.number_precision_insert": "deliberate: nor NUMBER(p,s) precision and scale",
    }),
    "postgres": dict(COMMON, **{
        "wide_numbers.factorial_function": "Postgres has a FACTORIAL of its own; Oracle has none (ORA-00904)",
        "dml.varchar_overflow_insert": "VARCHAR2(n) is not given its length on Postgres",
        "dml.number_precision_insert": "NUMBER(p,s) is not given its precision and scale on Postgres",
    }),
    "mariadb": dict(COMMON, **{
        "plsql.triggers_order": "MariaDB runs these triggers itself and fires each row's BEFORE ROW then its AFTER ROW; "
                                "Oracle fires a batch's BEFORE ROWs first",
        "dml.currval_before_nextval": "CURRVAL before NEXTVAL is NULL on MariaDB, not ORA-08002",
        "sql.analytic_lag": "LAG / LEAD with a default value",
        "sql.string_compare": "MariaDB compares 'a ' = 'a' blank-padded",
        "sql_functions.width_bucket": "no WIDTH_BUCKET on MariaDB",
        "errors.to_number_select_into": "deliberate: MariaDB's own TO_NUMBER gives NULL for 'abc', not ORA-01722",
        "errors.to_number_sql_unhandled": "deliberate: MariaDB's own TO_NUMBER gives NULL for 'abc', not ORA-01722",
        "conversion.to_number_comma": "deliberate: MariaDB's own TO_NUMBER gives NULL for '1,234', not ORA-01722",
        "date_functions.round_none": "ROUND(date) with no format: MariaDB's own ROUND leaves a DATETIME as it is",
        "date_functions.to_date_julian": "TO_DATE(s, 'J'): MariaDB's own TO_DATE does not read J",
    }),
}


# Oracle SQL from 12c on (tests/oracle_diff/modern.*, surveyed 2026-10-19): the gaps,
# taken out one by one as each is built.
MODERN_SQLITE = {
    "modern.12c_json_table_nested": "12c+ gap: JSON_TABLE NESTED PATH",
    "modern.12c_match_recognize": "12c+ gap: MATCH_RECOGNIZE",
    "modern.12c_multiple_indexes_same_columns": "12c+ gap: CREATE BITMAP INDEX ... INVISIBLE",
    "modern.12c_temporal_validity": "12c+ gap: PERIOD FOR / AS OF PERIOD FOR",
    "modern.12c_with_function": "12c+ gap: WITH FUNCTION in a query",
    "modern.12c_with_function_dynamic": "12c+ gap: WITH FUNCTION in a query",
    "modern.18c_json_equal": "12c+ gap: JSON_EQUAL",
    "modern.19c_json_object_star": "12c+ gap: JSON_OBJECT(*)",
    "modern.19c_sql_macro_table_param": "12c+ gap: SQL_MACRO with a DBMS_TF.TABLE_T parameter",
    "modern.19c_sql_macro_table_scalar_params": "12c+ gap: SQL_MACRO (table)",
    "modern.21c_blockchain_table": "12c+ gap: CREATE BLOCKCHAIN TABLE",
    "modern.21c_json_scalar": "12c+ gap: JSON_SCALAR",
    "modern.21c_json_transform": "12c+ gap: JSON_TRANSFORM",
    "modern.21c_json_type": "12c+ gap: JSON column dot notation (t.j.a.b.string())",
    "modern.21c_sql_macro_scalar": "12c+ gap: SQL_MACRO(SCALAR)",
    "modern.23ai_annotations": "12c+ gap: ANNOTATIONS",
    "modern.23ai_domain": "12c+ gap: CREATE DOMAIN",
    "modern.23ai_duality_view": "12c+ gap: JSON RELATIONAL DUALITY VIEW",
    "modern.23ai_interval_sum": "12c+ gap: SUM / AVG over INTERVALs",
    "modern.23ai_property_graph": "12c+ gap: CREATE PROPERTY GRAPH / GRAPH_TABLE",
    "modern.23ai_time_bucket": "12c+ gap: TIME_BUCKET",
    "modern.23ai_vector_distance": "12c+ gap: VECTOR / VECTOR_DISTANCE",
}
MODERN_POSTGRES = {
    "modern.12c_match_recognize": "12c+ gap: MATCH_RECOGNIZE",
    "modern.12c_multiple_indexes_same_columns": "12c+ gap: CREATE BITMAP INDEX ... INVISIBLE",
    "modern.12c_temporal_validity": "12c+ gap: PERIOD FOR / AS OF PERIOD FOR",
    "modern.12c_with_function": "12c+ gap: WITH FUNCTION in a query",
    "modern.12c_with_function_dynamic": "12c+ gap: WITH FUNCTION in a query",
    "modern.18c_json_equal": "12c+ gap: JSON_EQUAL",
    "modern.19c_json_object_star": "12c+ gap: JSON_OBJECT(*)",
    "modern.19c_sql_macro_table_param": "12c+ gap: SQL_MACRO with a DBMS_TF.TABLE_T parameter",
    "modern.19c_sql_macro_table_scalar_params": "12c+ gap: SQL_MACRO (table)",
    "modern.21c_blockchain_table": "12c+ gap: CREATE BLOCKCHAIN TABLE",
    "modern.21c_json_transform": "12c+ gap: JSON_TRANSFORM",
    "modern.21c_json_type": "12c+ gap: JSON column dot notation (t.j.a.b.string())",
    "modern.21c_sql_macro_scalar": "12c+ gap: SQL_MACRO(SCALAR)",
    "modern.23ai_annotations": "12c+ gap: ANNOTATIONS",
    "modern.23ai_domain": "12c+ gap: CREATE DOMAIN",
    "modern.23ai_duality_view": "12c+ gap: JSON RELATIONAL DUALITY VIEW",
    "modern.23ai_property_graph": "12c+ gap: CREATE PROPERTY GRAPH / GRAPH_TABLE",
    "modern.23ai_time_bucket": "12c+ gap: TIME_BUCKET",
    "modern.23ai_vector_distance": "12c+ gap: VECTOR / VECTOR_DISTANCE",
    "modern.11g_unpivot_include_nulls": "a bare NULL column is text on Postgres, and UNION ALL will not match it with a number",
    "modern_plsql.old_insert_all_triggers": "Postgres runs these triggers itself, so a multitable INSERT's statement triggers fire INTO by INTO, not all first",
}
MODERN_MARIADB = {
    "modern.122_approx_median": "12c+ gap: APPROX_MEDIAN",
    "modern.122_approx_percentile": "12c+ gap: APPROX_PERCENTILE",
    "modern.122_json_object_absent": "12c+ gap: JSON_OBJECT ... ABSENT ON NULL keeps the null",
    "modern.12c_default_on_null": "12c+ gap: DEFAULT ON NULL with a literal default",
    "modern.12c_identity_always_refuses_a_value": "12c+ gap: GENERATED ALWAYS AS IDENTITY takes an explicit value (ORA-32795)",
    "modern.12c_identity_by_default_on_null": "12c+ gap: IDENTITY (START WITH n) ignored; next value follows an explicit one",
    "modern.12c_match_recognize": "12c+ gap: MATCH_RECOGNIZE",
    "modern.12c_multiple_indexes_same_columns": "12c+ gap: CREATE BITMAP INDEX ... INVISIBLE",
    "modern.12c_temporal_validity": "12c+ gap: PERIOD FOR / AS OF PERIOD FOR",
    "modern.12c_with_function": "12c+ gap: WITH FUNCTION in a query",
    "modern.12c_with_function_dynamic": "12c+ gap: WITH FUNCTION in a query",
    "modern.18c_json_equal": "12c+ gap: JSON_EQUAL",
    "modern.19c_json_object_star": "12c+ gap: JSON_OBJECT(*)",
    "modern.19c_sql_macro_table_param": "12c+ gap: SQL_MACRO with a DBMS_TF.TABLE_T parameter",
    "modern.19c_sql_macro_table_scalar_params": "12c+ gap: SQL_MACRO (table)",
    "modern.21c_blockchain_table": "12c+ gap: CREATE BLOCKCHAIN TABLE",
    "modern.21c_frame_exclude": "EXCLUDE in a frame on MariaDB",
    "modern.21c_groups_frame": "GROUPS frames on MariaDB",
    "modern.21c_json_scalar": "12c+ gap: JSON_SCALAR",
    "modern.21c_json_transform": "12c+ gap: JSON_TRANSFORM",
    "modern.21c_json_type": "12c+ gap: JSON column dot notation (t.j.a.b.string())",
    "modern.21c_sql_macro_scalar": "12c+ gap: SQL_MACRO(SCALAR)",
    "modern.23ai_annotations": "12c+ gap: ANNOTATIONS",
    "modern.23ai_default_on_null_for_update": "12c+ gap: DEFAULT ON NULL FOR INSERT AND UPDATE",
    "modern.23ai_domain": "12c+ gap: CREATE DOMAIN",
    "modern.23ai_duality_view": "12c+ gap: JSON RELATIONAL DUALITY VIEW",
    "modern.23ai_interval_sum": "12c+ gap: SUM / AVG over INTERVALs",
    "modern.23ai_property_graph": "12c+ gap: CREATE PROPERTY GRAPH / GRAPH_TABLE",
    "modern.23ai_returning_old_new": "12c+ gap: RETURNING OLD / NEW",
    "modern.23ai_time_bucket": "12c+ gap: TIME_BUCKET",
    "modern.23ai_vector_distance": "12c+ gap: VECTOR / VECTOR_DISTANCE",
    "modern.122_json_array_default": "JSON_ARRAY keeps its NULLs on MariaDB (ABSENT ON NULL)",
    "modern.122_json_arrayagg_nulls": "JSON_ARRAYAGG keeps its NULLs on MariaDB (ABSENT ON NULL)",
    "modern.23ai_returning_old_new_bulk": "RETURNING OLD / NEW: MariaDB has no UPDATE ... RETURNING",
    "modern.stat_aggregates": "no MEDIAN aggregate on MariaDB",
    "modern.stat_one_row": "no MEDIAN aggregate on MariaDB",
    "modern.stat_mode_ties": "no STATS_MODE on MariaDB",
    "modern.stat_percentiles": "no PERCENTILE_CONT / DISC aggregate on MariaDB",
}
for _engine, _gaps in (("sqlite", MODERN_SQLITE), ("postgres", MODERN_POSTGRES), ("mariadb", MODERN_MARIADB)):
    KNOWN[_engine].update(_gaps)


def _reachable(engine):
    if engine == "sqlite":
        return True
    try:
        with _harness._Scratch(engine):
            return True
    except Exception:
        return False


ENGINES = [e for e in ("sqlite", "postgres", "mariadb") if _reachable(e)]

CASES = dict(_harness.load_cases())


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_sqlingpl_answers_as_oracle_did(name, engine):
    if name not in CASES:
        pytest.skip("case removed")
    lines, error = _harness.sqlingpl_run(CASES[name], engine)
    expected_lines, expected_error = EXPECTED[name]
    same = (lines, error) == (expected_lines, expected_error)
    known = KNOWN[engine]
    if name in known:
        if same:
            pytest.fail("%s now matches Oracle on %s: take it out of KNOWN" % (name, engine))
        pytest.xfail(known[name])
    assert (lines, error) == (expected_lines, expected_error)
