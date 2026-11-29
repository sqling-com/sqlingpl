"""PgLiteAdapter exercised through the MockBridge.

pgLite itself is a JavaScript/WASM package that only runs in a browser
or Node runtime. To exercise the adapter from ordinary Python, every
call goes through a bridge; ``MockBridge`` records what the adapter
sent and returns canned pgLite-shaped results.

These tests confirm three things:

1. The adapter picks the right SQL shape -- ``$1, $2, ...`` positional
   parameters (Postgres native), not ``?`` (SQLite) or ``%s`` (psycopg).
2. It routes execution / introspection through the bridge, not through
   any driver. The tests read ``bridge.queries`` to check.
3. The result shape pgLite emits (``{rows, fields, affectedRows}``) is
   what the adapter reads back, and it converts to the ``(columns,
   rows, rowcount)`` triple SqlEngine expects.

The end-to-end SqlEngine integration is also covered: SqlEngine picks
the adapter from ``engine="pglite"``, ``open()`` accepts the bridge
object as the database argument, and downstream helpers that call
``self.connection.execute(...)`` reach the bridge's DB-API facade.
"""
from __future__ import annotations

import pytest

from sqlingpl.adapters import PgLiteAdapter, for_name
from sqlingpl.pglite_bridge import (Bridge, MockBridge, _BridgeCursor,
                                    to_dollar_placeholders)
from sqlingpl.sql_engine import SqlEngine


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

def test_for_name_returns_the_pglite_adapter():
    assert isinstance(for_name("pglite"), PgLiteAdapter)


def test_pglite_adapter_inherits_postgres_capability_flags():
    """pgLite is Postgres compiled to WASM. Every SQL-shape decision the
    adapter makes should match PostgresAdapter's."""
    adapter = PgLiteAdapter()
    assert adapter.integer_division_needs_float_lift is True
    assert adapter.needs_or_replace_view_workaround is False
    assert adapter.rewrites_identity is False
    assert adapter.supports_native_sequences is True
    assert adapter.supports_native_alter_column is True
    assert adapter.needs_oracle_type_rewrite is True


# ---------------------------------------------------------------------------
# Placeholder translation
# ---------------------------------------------------------------------------

def test_translates_question_marks_to_dollar_positional():
    """pgLite is Postgres; ``$1, $2, ...`` is what its parser expects.
    The base ``PostgresAdapter`` emits ``%s`` for psycopg -- this adapter
    overrides the pass so the SQL reaches pgLite without further work."""
    sql = "INSERT INTO emp (empno, ename, sal) VALUES (?, ?, ?)"
    out = PgLiteAdapter._translate_placeholders(sql, has_params=True)
    assert out == "INSERT INTO emp (empno, ename, sal) VALUES ($1, $2, $3)"


def test_placeholders_inside_literals_are_left_alone():
    """A ``?`` inside a string is text, not a bind, and must not become
    ``$1``. Same for identifiers."""
    sql = "SELECT '?' AS q, \"col?\" FROM t WHERE x = ?"
    out = PgLiteAdapter._translate_placeholders(sql, has_params=True)
    assert out == "SELECT '?' AS q, \"col?\" FROM t WHERE x = $1"


def test_no_percent_escaping_needed_for_pglite():
    """psycopg's format-string layer requires ``%`` to be doubled inside
    literals when params are supplied. pgLite has no such layer -- the
    JS API takes params separately -- so ``10% off`` stays as one ``%``."""
    sql = "SELECT * FROM sale WHERE label = '10% off'"
    out = PgLiteAdapter._translate_placeholders(sql, has_params=False)
    assert out == sql
    out_with_params = PgLiteAdapter._translate_placeholders(sql, has_params=True)
    assert out_with_params == sql


# ---------------------------------------------------------------------------
# Bridge cursor
# ---------------------------------------------------------------------------

def test_bridge_cursor_reads_the_pglite_result_shape():
    """The result dict pgLite emits carries rows and fields; the cursor
    facade turns that into fetchone / fetchall / description."""
    cursor = _BridgeCursor({
        "rows": [[1, "SMITH"], [2, "ALLEN"]],
        "fields": [{"name": "empno"}, {"name": "ename"}],
        "affectedRows": 0,
    })
    assert cursor.description == [("empno",), ("ename",)]
    assert cursor.fetchone() == (1, "SMITH")
    assert cursor.fetchall() == [(2, "ALLEN")]
    assert cursor.rowcount == 2


def test_bridge_cursor_survives_empty_results():
    """DDL and INSERTs come back with no rows and no fields. The cursor
    reports description=None and rowcount from affectedRows."""
    cursor = _BridgeCursor({"affectedRows": 3})
    assert cursor.description is None
    assert cursor.fetchone() is None
    assert cursor.fetchall() == []
    assert cursor.rowcount == 3


# ---------------------------------------------------------------------------
# Adapter routes through the bridge
# ---------------------------------------------------------------------------

def _fresh_engine(bridge=None, prime_defaults=True):
    """A SqlEngine wired to a MockBridge. The bridge is primed with
    plausible answers for the calls attach_system / _create_dual make on
    startup, so the engine constructs cleanly."""
    bridge = bridge if bridge is not None else MockBridge()
    if prime_defaults:
        # _create_dual runs CREATE TABLE + SELECT COUNT + INSERT via the
        # DB-API facade (self.connection.execute).
        bridge.on_query("select count", {"rows": [[0]], "fields": [{"name": "count"}]})
    return SqlEngine(database=bridge, engine="pglite"), bridge


def test_open_accepts_the_bridge_as_the_database_argument():
    """The engine picks up ``database=bridge`` as the connection stand-in
    and stores it in ``engine.connection``. Downstream helpers that call
    ``self.connection.execute(...)`` reach the bridge's DB-API facade."""
    engine, bridge = _fresh_engine()
    assert engine.connection is bridge
    # attach_system + _create_dual ran during open, so the bridge saw
    # a CREATE SCHEMA / SET search_path (via exec) and the dual setup.
    assert any("create schema" in s.lower() for s in bridge.execs)
    engine.close(commit=False)


def test_open_refuses_a_string_database_argument():
    """A caller who passes a DSN string by mistake gets a plain
    message instead of a Python AttributeError from the mock."""
    with pytest.raises(Exception) as exc:
        SqlEngine(database="postgresql://localhost/x", engine="pglite")
    assert "bridge" in str(exc.value).lower()


def test_execute_statement_sends_positional_bindings_through_the_bridge():
    """A plain scalar bind inlines rather than reaching pgLite as a
    typeless $N: pgLite's JS driver has no parameter-type channel,
    and even a trivial ``SELECT $1 AS n`` with a NUMBER bind would
    hit the server with ``text`` inference.  The bridge sees the
    scalar as a SQL literal with no params list."""
    engine, bridge = _fresh_engine()
    try:
        bridge.queries.clear()
        bridge.on_query(
            "42 AS n", {"rows": [[42]], "fields": [{"name": "n"}]})
        columns, rows, count = engine.adapter.execute_statement(
            engine, "SELECT ? AS n", [42], fetch=True)
        assert columns == ["n"]
        sent = bridge.queries[-1]
        assert sent["sql"] == "SELECT 42 AS n"
        assert sent["params"] == []
    finally:
        engine.close(commit=False)


def test_execute_statement_reads_affected_rows_for_non_fetch():
    """INSERT / UPDATE come back from pgLite with an ``affectedRows``
    counter; the adapter surfaces it as SqlEngine's rowcount."""
    engine, bridge = _fresh_engine()
    try:
        bridge.on_query("insert into emp", {"affectedRows": 7})
        _, _, rowcount = engine.adapter.execute_statement(
            engine, "INSERT INTO emp VALUES (?, ?)", [1, "X"], fetch=False)
        assert rowcount == 7
    finally:
        engine.close(commit=False)


def test_open_cursor_streams_rows_after_translating_placeholders():
    engine, bridge = _fresh_engine()
    try:
        bridge.on_query("select empno, ename", {
            "rows": [[1, "SMITH"], [2, "ALLEN"]],
            "fields": [{"name": "empno"}, {"name": "ename"}],
        })
        columns, iterator = engine.adapter.open_cursor(
            engine, "SELECT empno, ename FROM emp WHERE deptno = ?", [10])
        rows = list(iterator)
        assert columns == ["empno", "ename"]
        assert len(rows) == 2
        assert rows[0][1] == "SMITH"
        # A scalar bind inlines (pgLite has no param-type channel), so
        # the sent SQL ends up with the literal instead of ``$1``.
        assert "deptno = 10" in bridge.queries[-1]["sql"]
    finally:
        engine.close(commit=False)


def test_execute_many_loops_over_rows_because_pglite_has_no_batch():
    """pgLite's JS API has no executemany; the adapter falls back to a
    per-row loop. Rows still get counted correctly and the bridge sees
    one query per row with the same rewritten SQL."""
    engine, bridge = _fresh_engine()
    try:
        bridge.queries.clear()
        count = engine.adapter.execute_many(
            engine, "INSERT INTO emp VALUES (?, ?)",
            [(1, "A"), (2, "B"), (3, "C")])
        assert count == 3
        # Every row hit the bridge with the same rewritten SQL.
        inserts = [q for q in bridge.queries
                   if q["sql"].startswith("INSERT INTO emp")]
        assert len(inserts) == 3
        # Each row inlines its scalars, so the three statements carry
        # their own literals rather than a shared ``$1, $2`` prepared
        # shape -- pgLite's lack of a type-OID channel is what forced
        # inlining, and this test exercises the loop structure, not
        # the prepared-statement reuse.
        assert inserts[0]["sql"] == "INSERT INTO emp VALUES (1, 'A')"
        assert inserts[1]["sql"] == "INSERT INTO emp VALUES (2, 'B')"
        assert inserts[2]["sql"] == "INSERT INTO emp VALUES (3, 'C')"
    finally:
        engine.close(commit=False)


# ---------------------------------------------------------------------------
# Introspection routes through the bridge too
# ---------------------------------------------------------------------------

def test_table_names_reads_information_schema_via_the_bridge():
    engine, bridge = _fresh_engine()
    try:
        bridge.on_query("information_schema.tables", {
            "rows": [["emp"], ["dept"]],
            "fields": [{"name": "table_name"}],
        })
        names = engine.adapter.table_names(engine)
        assert set(names) == {"emp", "dept"}
    finally:
        engine.close(commit=False)


def test_table_columns_uppercases_the_names():
    engine, bridge = _fresh_engine()
    try:
        bridge.on_query("information_schema.columns", {
            "rows": [["empno"], ["ename"], ["sal"]],
            "fields": [{"name": "column_name"}],
        })
        cols = engine.adapter.table_columns(engine, "emp")
        assert cols == {"EMPNO", "ENAME", "SAL"}
    finally:
        engine.close(commit=False)


def test_object_kind_reports_view_when_table_type_says_so():
    engine, bridge = _fresh_engine()
    try:
        bridge.on_query("information_schema.tables", {
            "rows": [["VIEW"]],
            "fields": [{"name": "table_type"}],
        })
        assert engine.adapter.object_kind(engine, "emp_v") == "VIEW"
    finally:
        engine.close(commit=False)


# ---------------------------------------------------------------------------
# to_dollar_placeholders -- covers both ? and %s
# ---------------------------------------------------------------------------

def test_dollar_translator_rewrites_question_marks():
    assert to_dollar_placeholders("SELECT ? FROM t") == "SELECT $1 FROM t"


def test_dollar_translator_rewrites_percent_s():
    """PostgresAdapter's introspection queries use %s -- psycopg's
    placeholder. The bridge translates so pgLite sees $N."""
    sql = ("SELECT column_name FROM information_schema.columns "
           "WHERE lower(table_name) = lower(%s)")
    assert to_dollar_placeholders(sql).endswith("lower($1)")


def test_dollar_translator_handles_mixed_and_multiple():
    sql = "SELECT ? WHERE a = %s AND b = ? AND c = %s"
    assert to_dollar_placeholders(sql) == (
        "SELECT $1 WHERE a = $2 AND b = $3 AND c = $4")


def test_dollar_translator_leaves_literals_alone():
    """A ``?`` or ``%s`` inside a string must stay text -- and a percent
    sign not followed by ``s`` is arithmetic (modulo), not a placeholder."""
    assert to_dollar_placeholders("SELECT '?' AS q") == "SELECT '?' AS q"
    assert to_dollar_placeholders("SELECT 'x %s' AS m") == "SELECT 'x %s' AS m"
    assert to_dollar_placeholders("SELECT n % 10 FROM t") == \
        "SELECT n % 10 FROM t"


def test_dollar_translator_is_a_noop_when_nothing_to_do():
    assert to_dollar_placeholders("SELECT 1") == "SELECT 1"


# ---------------------------------------------------------------------------
# JS Date unwrapping
# ---------------------------------------------------------------------------

def test_unwrap_leaves_primitives_alone():
    from sqlingpl.pglite_bridge import _unwrap_js_values
    assert _unwrap_js_values(42) == 42
    assert _unwrap_js_values("hello") == "hello"
    assert _unwrap_js_values(None) is None
    assert _unwrap_js_values(True) is True


def test_unwrap_walks_dicts_and_lists():
    from sqlingpl.pglite_bridge import _unwrap_js_values
    result = _unwrap_js_values({"rows": [[1, "SMITH"], [2, "ALLEN"]],
                                 "fields": [{"name": "id"}, {"name": "ename"}],
                                 "affectedRows": 0})
    assert result["rows"] == [[1, "SMITH"], [2, "ALLEN"]]
    assert result["fields"] == [{"name": "id"}, {"name": "ename"}]


def test_unwrap_converts_js_date_lookalike_to_datetime():
    """Anything that quacks like a JS Date -- has toISOString() returning an
    ISO 8601 string ending in Z -- is turned into a naive UTC datetime.
    Used to serve pgLite's DATE / TIMESTAMP columns, which arrive as JsProxy
    objects after ``.to_py()`` in some Pyodide builds."""
    import datetime
    from sqlingpl.pglite_bridge import _unwrap_js_values

    class FakeJsDate:
        def toISOString(self):
            return "2025-01-15T12:30:00.000Z"

    result = _unwrap_js_values({"rows": [[FakeJsDate(), "Alice"]]})
    row = result["rows"][0]
    assert isinstance(row[0], datetime.datetime)
    assert row[0] == datetime.datetime(2025, 1, 15, 12, 30, 0)
    assert row[1] == "Alice"


def test_unwrap_survives_a_lookalike_that_cannot_be_parsed():
    from sqlingpl.pglite_bridge import _unwrap_js_values

    class Broken:
        def toISOString(self):
            return "not an iso string"

    broken = Broken()
    result = _unwrap_js_values([broken])
    # The lookalike is returned as-is when parsing fails, rather than raising.
    assert result[0] is broken


def test_unwrap_converts_js_null_lookalike_to_python_none():
    """pgLite returns JS null through to_py() as ``pyodide.ffi.JsNull`` --
    a sentinel object, not Python None -- and the grid then renders it
    as the string 'JsNull'.  Coerced to None here so ``v is None`` in
    render_bordered_grid catches it and the cell shows blank (or whatever
    SET NULL was set to)."""
    from sqlingpl.pglite_bridge import _unwrap_js_values

    class JsNull:            # class name matches what Pyodide exports
        def __repr__(self): return "null"

    result = _unwrap_js_values({"rows": [[1, JsNull()], [2, "Bob"]]})
    assert result["rows"][0][1] is None
    assert result["rows"][1][1] == "Bob"


def test_unwrap_converts_js_undefined_to_none():
    from sqlingpl.pglite_bridge import _unwrap_js_values

    class JsUndefined:
        pass

    result = _unwrap_js_values([JsUndefined(), "x"])
    assert result[0] is None
    assert result[1] == "x"
