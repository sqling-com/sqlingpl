"""EngineAdapter registry, capability flags, and PostgresAdapter surface.

The refactor moves every ``self.engine == "duckdb"`` branch onto an
adapter. These tests lock in that surface: the registry picks the right
class for each engine string, the SqlEngine wires ``self.adapter`` to a
matching instance, and PostgresAdapter (Phase 2 stub) reports the
capability flags Phase 2 will build on.
"""
from __future__ import annotations

import pytest

from sqlingpl.sql_engine import SqlEngine
from sqlingpl.adapters import (DuckdbAdapter, EngineAdapter, PostgresAdapter,
                              SqliteAdapter, for_name, register_adapter)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

def test_for_name_picks_sqlite_by_default():
    """An unknown or empty name falls back to SQLite -- the always-works
    default. Matches how ``SqlEngine`` used to swallow a stray string."""
    assert isinstance(for_name(""), SqliteAdapter)
    assert isinstance(for_name("nope"), SqliteAdapter)


def test_for_name_returns_the_right_class_per_engine_string():
    assert isinstance(for_name("sqlite"), SqliteAdapter)
    assert isinstance(for_name("duckdb"), DuckdbAdapter)
    assert isinstance(for_name("postgres"), PostgresAdapter)


def test_postgres_aliases_reach_the_same_class():
    """PostgreSQL and pg are common spellings. Both should reach the
    Postgres adapter so a user typing either gets the same answer."""
    assert isinstance(for_name("postgresql"), PostgresAdapter)
    assert isinstance(for_name("PG"), PostgresAdapter)


def test_register_adapter_adds_a_custom_backend():
    class DummyAdapter(EngineAdapter):
        name = "dummy"
        label = "Dummy"
    register_adapter("dummy", DummyAdapter)
    try:
        assert isinstance(for_name("dummy"), DummyAdapter)
    finally:
        # Registry lives at module scope; leave it clean for later tests.
        from sqlingpl.adapters import _ADAPTERS
        _ADAPTERS.pop("dummy", None)


# ---------------------------------------------------------------------------
# SqlEngine wires the adapter through
# ---------------------------------------------------------------------------

def test_sqlengine_attaches_a_sqlite_adapter_on_default():
    engine = SqlEngine(":memory:")
    try:
        assert isinstance(engine.adapter, SqliteAdapter)
        # Sanity check on a live path: the adapter answers table_names().
        assert engine.adapter.table_names(engine) == []
    finally:
        engine.close(commit=False)


def test_sqlengine_delegates_describe_notes_to_the_adapter():
    """describe() used to hard-code the DuckDB numpy note. Now it comes
    from the adapter's health_notes(), which is an empty list on SQLite."""
    engine = SqlEngine(":memory:")
    try:
        label, database, notes = engine.describe()
        assert "SQLite" in label
        assert notes == []
    finally:
        engine.close(commit=False)


# ---------------------------------------------------------------------------
# Capability flags -- SQLite and DuckDB defaults
# ---------------------------------------------------------------------------

def test_sqlite_declares_the_rewrites_it_needs():
    adapter = SqliteAdapter()
    assert adapter.integer_division_needs_float_lift is True
    assert adapter.needs_or_replace_view_workaround is True
    assert adapter.rewrites_identity is True
    assert adapter.supports_savepoints is True
    assert adapter.supports_native_sequences is False
    assert adapter.supports_native_alter_column is False


def test_duckdb_declares_the_opposite():
    adapter = DuckdbAdapter()
    assert adapter.integer_division_needs_float_lift is False
    assert adapter.needs_or_replace_view_workaround is False
    assert adapter.rewrites_identity is False
    assert adapter.supports_savepoints is False
    assert adapter.supports_native_sequences is True
    assert adapter.supports_native_alter_column is True
    assert adapter.aborts_transaction_on_constraint is True


# ---------------------------------------------------------------------------
# PostgresAdapter -- Phase 2 surface
# ---------------------------------------------------------------------------

def test_postgres_flags_match_the_engine_shape():
    """Postgres capability flags are what Phase 2 will rely on. Locking
    them here so a future edit that flips one shows up in this test rather
    than as a subtle runtime difference the moment the driver is wired."""
    adapter = PostgresAdapter()
    assert adapter.name == "postgres"
    assert adapter.label == "PostgreSQL"
    # / on integers rounds like SQLite (7/2 -> 3), so float lift applies.
    assert adapter.integer_division_needs_float_lift is True
    # CREATE OR REPLACE VIEW is native.
    assert adapter.needs_or_replace_view_workaround is False
    # GENERATED AS IDENTITY is native.
    assert adapter.rewrites_identity is False
    # Native sequences, native alter column, savepoints all supported.
    assert adapter.supports_native_sequences is True
    assert adapter.supports_native_alter_column is True
    assert adapter.supports_savepoints is True
    # Native TRUNCATE.
    assert adapter.truncate_table_sql("emp") == "TRUNCATE TABLE emp"
    # date + INTERVAL.
    assert "INTERVAL '1 day'" in adapter.day_offset_sql("d", "+", "3")


def test_postgres_refuses_in_memory_database():
    """Postgres has no :memory: mode. Passing one must fail with a plain
    message rather than surface as a driver traceback."""
    with pytest.raises(Exception) as exc:
        SqlEngine(":memory:", engine="postgres")
    assert "no in-memory database" in str(exc.value).lower() \
        or "not installed" in str(exc.value).lower()


def test_postgres_bare_functions_covers_the_oracle_pseudo_columns():
    adapter = PostgresAdapter()
    for name in ("SYSDATE", "SYSTIMESTAMP", "CURRENT_DATE", "USER", "SYS_GUID"):
        assert name in adapter.bare_functions
