"""Postgres-specific SQL rewrites, exercised without needing a live Postgres.

``rewrite_nvl`` handles NVL / NVL2 for every engine (COALESCE / CASE are
standard SQL), so it is tested from the general suite via ``test_builtins``.
The rewrites tested here are Postgres-only:

* ``rewrite_oracle_jsonpath`` -- ``col->>'$.a.b'`` -> Postgres jsonb
  operators.  Applied under the ``needs_jsonpath_rewrite`` capability.
"""

from __future__ import annotations

from sqlingpl.sql_engine import rewrite_nvl, rewrite_oracle_jsonpath


# ---------------------------------------------------------------------------
# NVL / NVL2 (universal)
# ---------------------------------------------------------------------------

def _n(sql):
    """Collapse runs of whitespace so rewrite-output whitespace is not the
    test.  The rewrite preserves whatever spacing sat between arguments in
    the source, which shows up as double-spaces in the outputs."""
    import re
    return re.sub(r"\s+", " ", sql).strip()


def test_nvl_becomes_coalesce():
    assert _n(rewrite_nvl("SELECT NVL(sal, 0) FROM emp")) \
        == "SELECT COALESCE(sal, 0) FROM emp"


def test_nvl_is_case_insensitive():
    assert _n(rewrite_nvl("select nvl(x, 1)")) == "select COALESCE(x, 1)"


def test_nvl_walks_into_nested_calls():
    """Two-argument NVL nested inside another NVL is rewritten in one pass."""
    assert _n(rewrite_nvl("NVL(NVL(a, b), c)")) \
        == "COALESCE(COALESCE(a, b), c)"


def test_nvl_leaves_a_column_alone():
    """A column literally named nvl (rare, but valid) must not be rewritten;
    the pattern requires an opening paren, so this stays as-is."""
    assert rewrite_nvl("SELECT t.nvl FROM t") == "SELECT t.nvl FROM t"


def test_nvl_inside_a_string_literal_is_untouched():
    assert rewrite_nvl("SELECT 'NVL(x, 0)' FROM dual") \
        == "SELECT 'NVL(x, 0)' FROM dual"


def test_nvl2_becomes_case():
    out = rewrite_nvl("SELECT NVL2(sal, sal * 2, 0) FROM emp")
    assert "CASE WHEN (sal) IS NOT NULL THEN" in out
    assert "sal * 2" in out
    assert "ELSE" in out and "END" in out


def test_nvl_with_wrong_argument_count_is_left_recognisable():
    """A miscounted NVL is left as ``NVL(...)`` rather than half-rewritten,
    so the engine's own error message points at the real problem."""
    assert _n(rewrite_nvl("NVL(a, b, c)")) == "NVL(a, b, c)"


# ---------------------------------------------------------------------------
# JSON-path shorthand (Postgres-only)
# ---------------------------------------------------------------------------

def test_top_level_key_uses_double_arrow():
    assert rewrite_oracle_jsonpath("SELECT item->>'$.sku' FROM json_orders") \
        == "SELECT (item)::jsonb->>'sku' FROM json_orders"


def test_nested_path_uses_hash_arrow():
    assert rewrite_oracle_jsonpath("SELECT addr->>'$.city.name' FROM people") \
        == "SELECT (addr)::jsonb #>> '{city,name}' FROM people"


def test_array_index_appears_as_path_segment():
    assert rewrite_oracle_jsonpath("SELECT j->>'$.items[0].sku' FROM t") \
        == "SELECT (j)::jsonb #>> '{items,0,sku}' FROM t"


def test_qualified_column_survives():
    assert rewrite_oracle_jsonpath("SELECT o.item->>'$.sku' FROM o") \
        == "SELECT (o.item)::jsonb->>'sku' FROM o"


def test_a_column_without_json_path_is_unchanged():
    """``->>`` without the ``'$.a'`` shape is a legitimate JSON operator
    reference the user wrote themselves; we do not touch it."""
    sql = "SELECT t.data->>'name' FROM t"
    assert rewrite_oracle_jsonpath(sql) == sql


# ---------------------------------------------------------------------------
# CREATE VIEW IF NOT EXISTS -> CREATE OR REPLACE VIEW (Postgres-only)
# ---------------------------------------------------------------------------
#
# SQLite / DuckDB accept the ``IF NOT EXISTS`` spelling as written; Postgres
# does not.  Its own substitute is ``CREATE OR REPLACE VIEW``, which has the
# same effect for a script that just wants the view present after the call
# (which is every use we have seen).

def test_view_if_not_exists_rewritten_on_postgres():
    """The rewrite lives on SqlEngine.rewrite_view_ddl; drive it through a
    tiny SqlEngine set up on the PostgresAdapter without opening a real
    connection."""
    from sqlingpl.sql_engine import SqlEngine

    class _Bare(SqlEngine):
        def __init__(self):
            from sqlingpl.adapters import PostgresAdapter
            self.adapter = PostgresAdapter()
            # rewrite_view_ddl reads self.connection.execute for the
            # OR-REPLACE workaround (SQLite path).  The Postgres path we
            # exercise here never touches it, so any stub works.
            self.connection = None

    engine = _Bare()
    sql = "CREATE VIEW IF NOT EXISTS emp_v AS SELECT * FROM emp"
    out = engine.rewrite_view_ddl(sql)
    assert "CREATE OR REPLACE VIEW" in out
    assert "IF NOT EXISTS" not in out
    assert "emp_v" in out


def test_view_if_not_exists_untouched_on_sqlite():
    """SQLite accepts the clause; rewrite_view_ddl must leave it alone."""
    from sqlingpl.sql_engine import SqlEngine

    class _Bare(SqlEngine):
        def __init__(self):
            from sqlingpl.adapters import SqliteAdapter
            self.adapter = SqliteAdapter()
            self.connection = None

    engine = _Bare()
    sql = "CREATE VIEW IF NOT EXISTS emp_v AS SELECT * FROM emp"
    assert engine.rewrite_view_ddl(sql) == sql


# ---------------------------------------------------------------------------
# FORCE / NOFORCE -- Oracle-only modifier on CREATE VIEW
# ---------------------------------------------------------------------------
#
# Oracle's ``CREATE [OR REPLACE] [FORCE|NOFORCE] VIEW ...`` lets a view be
# created before its base tables exist.  None of the engines here honour
# that (SQLite, Postgres, DuckDB all reject the word), and the runtime
# does not enforce base-table presence either way, so the rewriter drops
# it.  Kept behind an adapter flag (``supports_force_view``) so a future
# engine that does understand FORCE can opt back in.


def _sqlite_engine():
    from sqlingpl.sql_engine import SqlEngine
    from sqlingpl.adapters import SqliteAdapter

    class _Bare(SqlEngine):
        def __init__(self):
            self.adapter = SqliteAdapter()
            self.connection = None
    return _Bare()


def _pg_engine():
    from sqlingpl.sql_engine import SqlEngine
    from sqlingpl.adapters import PostgresAdapter

    class _Bare(SqlEngine):
        def __init__(self):
            self.adapter = PostgresAdapter()
            self.connection = None
    return _Bare()


def test_force_view_stripped_plain():
    """``CREATE FORCE VIEW`` becomes ``CREATE VIEW``."""
    out = _sqlite_engine().rewrite_view_ddl(
        "CREATE FORCE VIEW v AS SELECT * FROM t")
    assert out == "CREATE VIEW v AS SELECT * FROM t"


def test_force_view_stripped_with_or_replace_on_pg():
    """``CREATE OR REPLACE FORCE VIEW`` -> ``CREATE OR REPLACE VIEW`` on
    an engine that natively supports OR REPLACE."""
    out = _pg_engine().rewrite_view_ddl(
        "CREATE OR REPLACE FORCE VIEW v AS SELECT 1")
    assert out == "CREATE OR REPLACE VIEW v AS SELECT 1"
    assert "FORCE" not in out.upper()


def test_noforce_view_stripped():
    """NOFORCE occupies the same syntax slot as FORCE and is treated the
    same way -- stripped when the adapter does not support it."""
    out = _sqlite_engine().rewrite_view_ddl(
        "CREATE NOFORCE VIEW v AS SELECT * FROM t")
    assert out == "CREATE VIEW v AS SELECT * FROM t"


def test_force_left_alone_when_adapter_supports_it():
    """Opting in via the flag keeps FORCE in the rewritten SQL."""
    engine = _sqlite_engine()
    engine.adapter.supports_force_view = True
    out = engine.rewrite_view_ddl("CREATE FORCE VIEW v AS SELECT 1")
    assert "FORCE" in out.upper()


def test_force_view_records_in_catalog():
    """After the FORCE strip, ``_CREATE_VIEW_NAME`` matches so the
    catalog still records the view name.  Without the strip, that
    regex misses ``CREATE FORCE VIEW`` and USER_VIEWS.text is empty."""
    engine = _sqlite_engine()
    stripped = engine.rewrite_view_ddl(
        "CREATE FORCE VIEW my_v AS SELECT * FROM t")
    match = engine._CREATE_VIEW_NAME.match(stripped)
    assert match is not None
    assert match.group(1) == "my_v"


def test_editionable_view_stripped():
    """Oracle 12c EDITIONABLE marker: same syntax slot as FORCE, same
    treatment.  Neither of ours honours edition-based redefinition.
    Uses Postgres so OR REPLACE stays intact (SQLite rewrites it too)."""
    out = _pg_engine().rewrite_view_ddl(
        "CREATE OR REPLACE EDITIONABLE VIEW v AS SELECT 1")
    assert out == "CREATE OR REPLACE VIEW v AS SELECT 1"


def test_noneditionable_view_stripped():
    out = _sqlite_engine().rewrite_view_ddl(
        "CREATE NONEDITIONABLE VIEW v AS SELECT 1")
    assert out == "CREATE VIEW v AS SELECT 1"


def test_editionable_and_force_together_either_order():
    """stocks.sql has ``CREATE OR REPLACE EDITIONABLE FORCE VIEW`` and
    Oracle also accepts them the other way round.  One regex pass
    consumes both modifiers in either order."""
    engine = _pg_engine()
    a = engine.rewrite_view_ddl(
        "CREATE OR REPLACE EDITIONABLE FORCE VIEW v AS SELECT 1")
    b = engine.rewrite_view_ddl(
        "CREATE OR REPLACE FORCE EDITIONABLE VIEW v AS SELECT 1")
    assert a == "CREATE OR REPLACE VIEW v AS SELECT 1"
    assert b == "CREATE OR REPLACE VIEW v AS SELECT 1"


# ---------------------------------------------------------------------------
# DECODE -> CASE (universal, all engines)
# ---------------------------------------------------------------------------

from sqlingpl.sql_engine import rewrite_decode


def test_decode_becomes_case():
    out = _n(rewrite_decode("DECODE(x, 1, 'a', 2, 'b', 'other')"))
    assert "CASE WHEN (x) IS NOT DISTINCT FROM ( 1) THEN ( 'a')" in out
    assert "ELSE ( 'other') END" in out


def test_decode_without_default_falls_to_null():
    """A DECODE with an even trailing arg count has no default; Oracle
    returns NULL when nothing matches, and the rewrite makes it explicit."""
    out = _n(rewrite_decode("DECODE(x, 1, 'a')"))
    assert "ELSE (NULL) END" in out


def test_decode_preserves_null_equality():
    """DECODE(NULL, NULL, ...) matches on Oracle; the rewrite uses
    IS NOT DISTINCT FROM so plain = does not turn the match into NULL."""
    out = rewrite_decode("DECODE(NULL, NULL, 'null-match', 'no')")
    assert "IS NOT DISTINCT FROM" in out
    assert "'no'" in out


def test_decode_nested_calls_are_rewritten():
    inner = "DECODE(y, 1, 'a', 'b')"
    out = rewrite_decode("DECODE(x, %s, 'z', 'default')" % inner)
    # Both DECODEs turn into CASE; the outer sees the rewritten inner as its
    # value branch.
    assert out.count("CASE") == 2
    assert "'default'" in out


def test_decode_too_few_arguments_is_left_recognisable():
    """A single-argument DECODE has no key/value pair -- leave the call so
    the engine's error message points at the real problem."""
    assert rewrite_decode("DECODE(x)") == "DECODE(x)"


def test_decode_inside_string_literal_is_untouched():
    assert rewrite_decode("SELECT 'DECODE(x, 1, 2)' FROM dual") \
        == "SELECT 'DECODE(x, 1, 2)' FROM dual"


# ---------------------------------------------------------------------------
# FETCH FIRST / OFFSET ROWS (universal)
# ---------------------------------------------------------------------------

from sqlingpl.sql_engine import rewrite_fetch_first


def test_fetch_first_n_rows_only_becomes_limit():
    assert rewrite_fetch_first(
        "SELECT * FROM t ORDER BY x FETCH FIRST 5 ROWS ONLY") \
        == "SELECT * FROM t ORDER BY x LIMIT 5"


def test_fetch_next_is_the_same_as_first():
    assert rewrite_fetch_first(
        "SELECT * FROM t FETCH NEXT 3 ROWS ONLY") \
        == "SELECT * FROM t LIMIT 3"


def test_singular_row_keyword_matches():
    assert rewrite_fetch_first("SELECT * FROM t FETCH FIRST 1 ROW ONLY") \
        == "SELECT * FROM t LIMIT 1"


def test_offset_rows_drops_the_rows_keyword():
    # Postgres / DuckDB take a bare OFFSET; SQLite refuses it without a
    # LIMIT, which the second argument turns on for that engine.
    assert rewrite_fetch_first("SELECT * FROM t ORDER BY x OFFSET 2 ROWS") \
        == "SELECT * FROM t ORDER BY x OFFSET 2"


def test_offset_then_fetch_lands_as_limit_offset():
    """SQLite requires ``LIMIT n OFFSET m``; the piece-wise rewrite would
    leave ``OFFSET m LIMIT n``, so the swap is part of the rewrite."""
    out = rewrite_fetch_first(
        "SELECT * FROM t ORDER BY x OFFSET 1 ROWS FETCH NEXT 3 ROWS ONLY")
    assert out == "SELECT * FROM t ORDER BY x LIMIT 3 OFFSET 1"


def test_bare_offset_gets_limit_minus_one_when_required():
    """SQLite refuses a lone OFFSET; the second argument prepends
    ``LIMIT -1`` so it accepts the statement."""
    out = rewrite_fetch_first(
        "SELECT * FROM t ORDER BY x OFFSET 2", bare_offset_needs_limit=True)
    assert "LIMIT -1 OFFSET 2" in out


def test_rewrite_is_idempotent_on_already_rewritten_sql():
    """A second pass through the rewrite must not mangle SQL that has
    already been through it once (the ``execute`` path re-runs the
    prepare-time rewrites)."""
    once = rewrite_fetch_first(
        "SELECT * FROM t OFFSET 1 ROWS FETCH NEXT 2 ROWS ONLY",
        bare_offset_needs_limit=True)
    twice = rewrite_fetch_first(once, bare_offset_needs_limit=True)
    assert once == twice


# ---------------------------------------------------------------------------
# String concatenation NULL semantics (universal)
# ---------------------------------------------------------------------------
#
# Oracle treats NULL in ``||`` as an empty string; every engine sqlingpl
# supports follows the SQL-standard "NULL propagates" rule instead.  The
# rewrite turns ``a || b || c`` into ``CONCAT(a, b, c)`` -- every
# supported engine's CONCAT ignores NULL and coerces to text.

from sqlingpl.sql_engine import rewrite_string_concat


def test_concat_two_operands():
    assert rewrite_string_concat("SELECT a || b FROM t") \
        == "SELECT CONCAT(a, b) FROM t"


def test_concat_chain_becomes_flat_call():
    assert rewrite_string_concat("SELECT a || b || c FROM t") \
        == "SELECT CONCAT(a, b, c) FROM t"


def test_concat_with_a_string_literal():
    assert rewrite_string_concat("SELECT '[' || col || ']' FROM t") \
        == "SELECT CONCAT('[', col, ']') FROM t"


def test_comma_ends_the_chain():
    """A comma between two operands starts the next SELECT column, not the
    next argument to CONCAT."""
    assert rewrite_string_concat("SELECT a || b, c FROM t") \
        == "SELECT CONCAT(a, b), c FROM t"


def test_where_and_comparison_end_the_chain():
    """WHERE, AND, and comparison operators all sit outside the chain --
    ``a || b = 'ab'`` becomes ``CONCAT(a, b) = 'ab'``, not
    ``CONCAT(a, b = 'ab')``."""
    assert rewrite_string_concat("SELECT * FROM t WHERE a || b = 'ab'") \
        == "SELECT * FROM t WHERE CONCAT(a, b) = 'ab'"


def test_chain_inside_a_function_call():
    assert rewrite_string_concat("SELECT UPPER(a || b) FROM t") \
        == "SELECT UPPER(CONCAT(a, b)) FROM t"


def test_pipes_inside_string_literal_are_untouched():
    assert rewrite_string_concat("SELECT 'not ||' FROM t") \
        == "SELECT 'not ||' FROM t"


def test_no_pipes_no_change():
    sql = "SELECT a FROM t ORDER BY a"
    assert rewrite_string_concat(sql) == sql


def test_case_expression_operand():
    assert rewrite_string_concat(
        "SELECT CASE WHEN a IS NULL THEN 'n' ELSE a || 'x' END FROM t") \
        == "SELECT CASE WHEN a IS NULL THEN 'n' ELSE CONCAT(a, 'x') END FROM t"


def test_function_call_as_operand():
    assert rewrite_string_concat("SELECT LPAD(a, 5) || '-' || b FROM t") \
        == "SELECT CONCAT(LPAD(a, 5), '-', b) FROM t"


def test_rewrite_is_idempotent():
    sql = "SELECT a || b || c FROM t WHERE d || e = 'de'"
    once = rewrite_string_concat(sql)
    twice = rewrite_string_concat(once)
    assert once == twice


def test_parenthesised_sub_chain_recursed_into():
    """``'x' || ('x' || NULL)`` -- the inner chain must be rewritten
    before the outer, or the outer's substitution eats the inner
    parenthesis balance."""
    out = rewrite_string_concat("SELECT 'x' || ('x' || NULL) FROM dual")
    assert out == "SELECT CONCAT('x', (CONCAT('x', NULL))) FROM dual"


def test_three_level_nesting():
    out = rewrite_string_concat("SELECT a || (b || (c || d)) FROM t")
    assert out == "SELECT CONCAT(a, (CONCAT(b, (CONCAT(c, d))))) FROM t"


def test_nested_chain_inside_function_call():
    """A chain inside UPPER() -- there is no outer chain, but the paren
    group's contents still get rewritten by the recursion."""
    out = rewrite_string_concat("SELECT UPPER(a || b || c) FROM t")
    assert out == "SELECT UPPER(CONCAT(a, b, c)) FROM t"
