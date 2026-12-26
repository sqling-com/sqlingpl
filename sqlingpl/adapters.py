"""Database-engine adapters.

The dialect knowledge sqlingpl needs was, for a long time, spread through
``sql_engine.py`` as ``if self.engine == "duckdb":`` branches on ~30
methods. This module pulls that out into an abstract ``EngineAdapter``
with one method per branch point, and one subclass per backend.

``SqlEngine`` still owns session state (connection, cursor, transaction
flag, catalog qualifier, and so on). The adapter is a dialect library:
it reads and writes engine state as needed but does not persist any of
its own. That keeps the split honest -- a new backend adds a subclass
here without needing to touch ``SqlEngine`` state management.

The three adapters:

* ``SqliteAdapter`` -- the default. sqlite3 from the stdlib.
* ``DuckdbAdapter`` -- optional; imports ``duckdb`` lazily.
* ``PostgresAdapter`` -- stub for Phase 2. Fills in against ``psycopg``.
* ``MariaDbAdapter`` -- in ``mariadb.py``; MariaDB in its Oracle mode,
  through ``pymysql``.

To add another backend, subclass ``EngineAdapter`` and implement the
NotImplementedError methods. ``for_name()`` at the bottom picks the
adapter for a given engine string.
"""

from __future__ import annotations

import re
import sqlite3
from decimal import Decimal
from typing import Any, List, Optional, Set, TYPE_CHECKING

from . import errors
from . import oracle_text as _oracle_text
from .sql_functions import (register_duckdb_functions,
                            register_sqlite_functions)

if TYPE_CHECKING:
    from .sql_engine import SqlEngine


#: user/password@target -- Oracle, as SQL*Plus writes it
_DSN_SLASH_PASSWORD = re.compile(r"^(\s*[^/\s@]+)/[^@]*(@)")
#: scheme://user:password@host -- Postgres, MariaDB
_DSN_URL_PASSWORD = re.compile(r"(://[^:/@\s]+):[^@/\s]*(@)")
#: password=secret -- a libpq keyword DSN
_DSN_KEYWORD_PASSWORD = re.compile(r"(?i)(\bpassword\s*=\s*)\S+")


def mask_password(text: str) -> str:
    """A connection string with its password replaced by ``***``.

    Printed on a terminal, pasted into a ticket, read over a shoulder: the
    address is what identifies the database, and the password is not part of
    identifying it.
    """
    out = text or ""
    out = _DSN_URL_PASSWORD.sub(r"\1:***\2", out)
    if "://" not in out:
        out = _DSN_SLASH_PASSWORD.sub(r"\1/***\2", out)
    return _DSN_KEYWORD_PASSWORD.sub(r"\1***", out)


def _as_sql_literal(value):
    """SQL text for a value if it can safely inline, else None.

    Used by ``PgLiteAdapter`` to work around pgLite's absent parameter-
    type-OID channel: a scalar bind arrives at the server as unknown
    type and ``COALESCE($int, $null)`` reaches ``text`` -- inlining
    plain scalars sidesteps that entirely.  Strings are escaped only
    by SQL-standard quote doubling.
    """
    if value is None:
        return "NULL"
    if value is True:
        return "TRUE"
    if value is False:
        return "FALSE"
    if isinstance(value, (int,)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        # NaN / Infinity are not representable as a plain literal; let
        # them stay bound and whatever error Postgres raises surface.
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return repr(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, str):
        # Short strings inline for pgLite; a very long literal would
        # bloat the SQL text and defeat prepared-statement caching, so
        # keep those as binds (pgLite handles text binds correctly on
        # their own -- the type-inference bug is specific to NULL +
        # numeric contexts).
        if len(value) > 1024:
            return None
        return "'" + value.replace("'", "''") + "'"
    return None


# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------

class EngineAdapter:
    """Dialect-specific behaviour for one database backend.

    A ``SqlEngine`` owns one adapter, set at connection time. Every method
    that used to branch on the engine string now dispatches through here.
    Adapters read/write engine state via the ``engine`` argument passed to
    each method, rather than holding a reference -- this keeps them plain
    and testable in isolation.
    """

    #: Short lowercase name used in engine strings ("sqlite", "duckdb", ...).
    name: str = ""

    #: True only for the Oracle backend. Every rewrite in the engine exists to
    #: carry Oracle SQL onto a database that does not speak it; against Oracle
    #: they would translate the dialect into itself and corrupt valid
    #: statements, so the pipeline is skipped.
    native_oracle: bool = False

    #: Human-readable label for describe() output.
    label: str = ""

    #: Whether ``engine.database`` names a file.  describe() shows a file by
    #: its absolute path; a server's connection string is shown as given,
    #: because prefixing one with the working directory makes nonsense of it.
    file_backed: bool = True

    def typed_null(self, plsql_type):
        """How to bind a NULL whose PL/SQL declared type is known.

        None on every engine whose driver infers a bind's type from the
        surrounding SQL, which is all of them but Oracle -- see
        OracleAdapter, where an untyped NULL is a type clash rather than a
        value.
        """
        return None

    def describe_database(self, database: str) -> str:
        """How describe() should show what this is connected to.

        A connection string may carry a password, and this line is printed on
        a terminal and pasted into tickets, so a server adapter masks it.
        """
        import os
        if self.file_backed:
            return os.path.abspath(database)
        return mask_password(database)

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def open(self, engine: "SqlEngine") -> None:
        """Open a fresh connection to ``engine.database``.

        Sets ``engine.connection`` and ``engine.cursor``. Registers Oracle-
        mimicking SQL functions and adapters. Any driver-specific setup
        (function packs, type adapters, session settings) happens here.
        """
        raise NotImplementedError

    def adopt(self, engine: "SqlEngine", connection) -> None:
        """Install the Oracle function set into an existing connection.

        Called when the host application supplies its own driver
        connection; the engine sets state directly and this hook prepares
        the connection for sqlingpl use without opening a new one.
        """
        raise NotImplementedError

    def engine_version(self, engine: "SqlEngine") -> str:
        """The driver library's version string, or ``""`` when unavailable."""
        return ""

    def health_notes(self, engine: "SqlEngine") -> List[str]:
        """Warnings about this connection's capabilities.

        For example, DuckDB reports here when numpy is missing (which
        strips out the Oracle function overlay). The list is included in
        ``describe()`` and shown when a session starts.
        """
        return []

    # ------------------------------------------------------------------
    # Dialect capability flags & SQL rendering
    # ------------------------------------------------------------------
    #
    # The rewrite methods sit in ``sql_engine.py`` because they lean on a
    # pile of module-level regexes and text-scanning helpers there. Rather
    # than move all of that, the branch points call up here to ask two
    # kinds of questions:
    #
    #   * Should this rewrite fire at all? Declarative flags below.
    #   * What SQL should I emit for X? Small helpers below.

    #: Oracle pseudo-columns spelt as bare identifiers. SQLite reaches them
    #: only as function calls, DuckDB has native spellings, Postgres will
    #: have its own. Each adapter carries the mapping used to translate.
    bare_functions: dict = {}

    #: True when the engine's ``/`` is integer division of two integers
    #: (SQLite). Turn it off when the engine already matches Oracle (DuckDB).
    integer_division_needs_float_lift: bool = False

    #: True when the engine cannot ``CREATE OR REPLACE VIEW`` natively --
    #: the rewriter drops the view first and keeps a plain CREATE VIEW.
    needs_or_replace_view_workaround: bool = False

    #: True when the engine lacks Oracle's IDENTITY column shorthand --
    #: SQLite gets a rewrite to INTEGER PRIMARY KEY; DuckDB keeps its own
    #: syntax which is close enough.
    rewrites_identity: bool = False

    def truncate_table_sql(self, table: str, cascade: bool = False) -> str:
        """SQL for ``TRUNCATE TABLE foo [CASCADE]``. Default: ``DELETE FROM foo``
        (matches SQLite, whose ON DELETE CASCADE keys then take the children's
        rows). DuckDB overrides to keep the native TRUNCATE."""
        return "DELETE FROM %s" % table

    def day_offset_sql(self, term: str, sign: str, amount: str) -> str:
        """Render ``term ± amount days`` in the engine's SQL. Default emits
        SQLite's ``datetime(term, '+N days')`` form; DuckDB overrides to
        its ``INTERVAL '1 day'`` form."""
        offset = "(%s)" % amount if sign == "+" else "(-(%s))" % amount
        # midnight as the date alone, as types.date_text stores a DATE
        return "REPLACE(datetime(%s, %s || ' days'), ' 00:00:00', '')" % (term, offset)

    def day_diff_sql(self, later: str, earlier: str) -> str:
        """Render ``later - earlier`` for two dates: the days between, fractional."""
        return "(julianday(%s) - julianday(%s))" % (later, earlier)

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------
    #
    # Each of these methods runs a small dialect-specific query and shapes
    # the result. The engine argument is the ``SqlEngine`` -- adapters read
    # ``engine.connection`` for the driver and ``engine.SYSTEM_SCHEMA`` /
    # similar constants where relevant.

    def table_columns(self, engine: "SqlEngine", table: str) -> Set[str]:
        """Upper-cased column names for ``table`` (bare or qualified)."""
        raise NotImplementedError

    def table_column_list(self, engine: "SqlEngine", table: str):
        """Ordered ``[(name, declared_type)]`` pairs -- used to build %ROWTYPE.
        Preserves schema qualification: PURCH.MYTABLE and HR.MYTABLE are
        different tables."""
        raise NotImplementedError

    def sequence_exists(self, engine: "SqlEngine", name: str) -> bool:
        """True when the database has a sequence named ``name``."""
        raise NotImplementedError

    def object_kind(self, engine: "SqlEngine", name: str) -> Optional[str]:
        """``'TABLE'``, ``'VIEW'``, or None. A qualified name is only looked
        for in that schema; a bare name searches every schema except the
        interpreter's system schema."""
        raise NotImplementedError

    def table_description(self, engine: "SqlEngine", table: str):
        """Per-column detail for DESCRIBE.

        Returns ``[{name, type, nullable, primary_key, default}, ...]``.
        """
        raise NotImplementedError

    def table_constraints(self, engine: "SqlEngine", table: str):
        """``[(kind, columns), ...]`` for the table's constraints. NOT NULL
        is not returned here -- ``table_description`` carries the flag."""
        raise NotImplementedError

    def table_indexes(self, engine: "SqlEngine", table: str):
        """``[(name, unique, columns), ...]`` for each index on the table."""
        raise NotImplementedError

    def table_names(self, engine: "SqlEngine"):
        """Every user-visible table and view name in the current session."""
        raise NotImplementedError

    # ------------------------------------------------------------------
    # DDL introspection (rebuild support)
    # ------------------------------------------------------------------

    def table_ddl(self, engine: "SqlEngine", table: str) -> Optional[str]:
        """The CREATE TABLE text the engine holds for this table, or None."""
        raise NotImplementedError

    def table_column_names_ordered(self, engine: "SqlEngine", table: str):
        """Column names in declaration order -- used to build a rebuild copy."""
        raise NotImplementedError

    def table_extras(self, engine: "SqlEngine", table: str):
        """Indexes / triggers defined on the table, as ``[(name, ddl), ...]``.
        The rebuild path drops these before ALTER and puts them back."""
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    def raw(self, engine: "SqlEngine", statement: str) -> None:
        """Send one transaction-control statement (COMMIT, SAVEPOINT, ...).

        Most drivers here take ``connection.execute``; the Oracle driver
        wants a cursor, so the call goes through the adapter."""
        engine.connection.execute(statement)

    def explain_statement(self, engine: "SqlEngine", statement: str,
                          params: list) -> None:
        """Compile one statement without running it, for ``sqlingpl.check``.

        EXPLAIN is how most of these engines are asked, and it is the plan
        they build rather than any row that proves the statement's names and
        types. Oracle spells it another way entirely and wants a cursor, so
        this goes through the adapter -- the checker called
        ``connection.execute("EXPLAIN " + ...)`` directly, which on Oracle
        raised AttributeError and came back out as ORA-06512 against every
        block and every unit: 156 findings in 290 that said nothing about
        the forms.
        """
        engine.connection.execute("EXPLAIN " + statement, params)

    def already_exists(self, exc) -> bool:
        """True when the exception says the object is already there.

        Engines with CREATE ... IF NOT EXISTS never raise it; Oracle has no
        such clause before 23ai, so the interpreter asks and accepts the
        refusal."""
        return False

    def internal_ddl(self, sql: str) -> str:
        """sqlingpl's own bookkeeping DDL, in this backend's spelling.

        The catalog tables are written once, in generic SQL, and every engine
        here takes them as written. Oracle does not -- a bare ``VARCHAR`` has
        no length and ``TEXT`` is not a type -- so it translates them. Only
        statements the interpreter issues for itself pass through here; a
        user's DDL never does.
        """
        return sql

    def execute_statement(self, engine: "SqlEngine", sql: str, params: list,
                          fetch: bool):
        """Run one SQL statement. Returns ``(columns, rows, rowcount)``.
        ``columns`` and ``rows`` are populated only when ``fetch`` is True."""
        raise NotImplementedError

    def execute_many(self, engine: "SqlEngine", sql: str, rows: list) -> int:
        """Insert ``rows`` in one round trip. Returns row count."""
        raise NotImplementedError

    def open_cursor(self, engine: "SqlEngine", sql: str, params: list):
        """Start a streaming query. Returns ``(columns, row_iterator)``.
        SQLite streams lazily; DuckDB fetches eagerly."""
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Transactions
    # ------------------------------------------------------------------

    #: True when the engine supports SAVEPOINT / ROLLBACK TO SAVEPOINT.
    supports_savepoints: bool = True

    #: The SQL to begin an explicit transaction. Overridden per engine.
    begin_transaction_sql: str = "BEGIN"

    #: True when the engine has a native ALTER COLUMN (DuckDB) that the
    #: MODIFY handler tries before falling back to the rebuild.
    supports_native_alter_column: bool = False

    # ------------------------------------------------------------------
    # Schema / catalog
    # ------------------------------------------------------------------

    def attach_system(self, engine: "SqlEngine") -> None:
        """Attach the system database that holds the interpreter's own
        catalog tables. Called from _open and from _adopt."""
        raise NotImplementedError

    def attached_names(self, engine: "SqlEngine") -> list:
        """Every database / schema this connection can address by name."""
        raise NotImplementedError

    def create_schema(self, engine: "SqlEngine", name: str) -> bool:
        """Bring a schema into being the way the engine has one. Returns
        True on success. In Oracle a schema is simply there; SQLite makes
        it via ATTACH DATABASE, DuckDB via CREATE SCHEMA."""
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Error translation flags
    # ------------------------------------------------------------------

    #: True when a constraint violation leaves the whole transaction in an
    #: aborted state (DuckDB). Statement-level rollback engines (SQLite,
    #: Postgres) leave this False.
    aborts_transaction_on_constraint: bool = False

    def other_engine_hint(self, engine: "SqlEngine") -> str:
        """Short hint text pointing at the other engine when a file-format
        error suggests this one can't open the database. Returns "" when no
        useful other-engine advice applies."""
        return ""

    def translate_error(self, engine: "SqlEngine", exc, sql: str = ""):
        """The PL/SQL condition for a driver exception, when the driver says
        more precisely than its message text what went wrong (an error
        number).  None leaves it to ``SqlEngine.translate_error``'s rules."""
        return None

    def push_session_user(self, engine: "SqlEngine", name: str) -> None:
        """Tell the server who the session user now is, where SQL reads it
        from server-side state rather than a registered callback."""
        return None

    def missing_function_hint(self, engine: "SqlEngine") -> str:
        """Extra hint appended to "invalid identifier: X is not a function"
        for engines that need optional dependencies for the Oracle overlay
        (DuckDB needs numpy)."""
        return ""

    def create_schema_hint(self) -> str:
        """Extra hint appended to "no schema NAME" when the engine supports
        native CREATE SCHEMA (DuckDB does, SQLite doesn't)."""
        return ""

    # ------------------------------------------------------------------
    # Interpreter-side capability flags (DDL shape, param conversion)
    # ------------------------------------------------------------------

    #: True when the engine has native CREATE SEQUENCE. SQLite emulates
    #: sequences through UDFs in ``SequenceStore``.
    supports_native_sequences: bool = True

    #: True when CREATE OR REPLACE VIEW is a single native statement. On
    #: engines without it (SQLite), the interpreter DROPs first and CREATEs
    #: a plain view.
    supports_create_or_replace_view: bool = True

    #: True when an unqualified name in a view body is looked up only in
    #: the view's own schema (DuckDB). On engines that search every attached
    #: database for a bare name (SQLite), a view can live beside its target
    #: and still answer to a bare name -- which changes where the view is
    #: created.
    views_scope_lookup_to_schema: bool = True

    def unique_index_ddl(self, engine: "SqlEngine",
                         name: str, table: str, columns: str) -> str:
        """SQL for a schema-qualified unique index. SQLite puts the
        qualifier on the INDEX name; other engines put it on the TABLE."""
        # Default is the "qualifier on the table" form; SqliteAdapter
        # overrides to put it on the index instead.
        return "CREATE UNIQUE INDEX %s ON %s (%s)" % (name, table, columns)

    def to_datetime_param(self, value):
        """Convert a Python datetime for the driver. SQLite prefers a
        string; DuckDB takes the object directly."""
        return value

    def to_decimal_param(self, value):
        """Convert a Decimal for the driver. SQLite's registered adapter
        keeps precision; DuckDB expects a float."""
        return value

    #: True when the driver's ``create_function`` accepts a variadic (-1)
    #: arity registration. SQLite does; DuckDB needs the exact signature
    #: up front and rejects variadic UDFs.
    supports_variadic_udfs: bool = True

    #: True when the engine's DDL parser rejects Oracle-shaped sized
    #: types like ``VARCHAR2(30)`` or ``NUMBER(10,2)``. SQLite accepts
    #: any name, DuckDB and Postgres do not.
    needs_oracle_type_rewrite: bool = False

    #: True when ``col->>'$.a.b'`` (SQLite / DuckDB JSON-path shorthand)
    #: has to be rewritten to Postgres ``(col)::jsonb->>'a'`` /
    #: ``(col)::jsonb#>>'{a,b}''``.  Postgres and pgLite need this; the
    #: other engines run the shorthand directly.
    needs_jsonpath_rewrite: bool = False

    #: True when the engine accepts ``CREATE VIEW IF NOT EXISTS`` as
    #: written.  SQLite and DuckDB do; Postgres (and pgLite) do not --
    #: rewrite_view_ddl swaps the clause for CREATE OR REPLACE VIEW
    #: there, which is the substitute Postgres does support.
    supports_view_if_not_exists: bool = True

    #: True when the engine's ``CREATE VIEW`` grammar accepts Oracle's
    #: FORCE / NOFORCE modifiers.  Oracle uses FORCE so a view can be
    #: made before the base tables exist; the runtime here doesn't
    #: enforce base-table presence either way, so on engines that don't
    #: know the word ``rewrite_view_ddl`` strips it.  None of SQLite,
    #: Postgres or DuckDB have it -- kept as a flag so a future engine
    #: that does (a real Oracle client, most obviously) can opt back in.
    supports_force_view: bool = False

    #: True when the engine's ``WITH`` clause requires the explicit
    #: ``RECURSIVE`` keyword before a self-referencing CTE.  Oracle
    #: infers recursion from the body shape (``anchor UNION ALL step``
    #: where step reads the CTE's own name); SQLite does too; Postgres
    #: and DuckDB require ``WITH RECURSIVE`` and raise "there is a WITH
    #: item named X, but it cannot be referenced from this part of the
    #: query" without it.  ``rewrite_with_recursive`` inserts the
    #: keyword when needed.
    needs_explicit_recursive_with: bool = False

    #: True when the engine's grammar accepts a schema-qualified index
    #: name in ``CREATE [UNIQUE] INDEX schema.name ON table (col)``.
    #: SQLite does (and in fact requires it when the table is in an
    #: attached schema); Postgres and DuckDB don't -- an index belongs
    #: to the schema of the table it's on, and qualifying its name is
    #: a syntax error.  When False, the DDL rewrite strips ``schema.``
    #: from the index name before send; the table side is left alone.
    supports_schema_on_index_name: bool = True

    #: SQL expression naming each row's stable-across-a-statement
    #: identifier.  Used by the FOR EACH ROW dispatch for UPDATE and
    #: DELETE to fire per-row triggers against exactly the rows the
    #: single-statement DML would have touched.  SQLite and DuckDB both
    #: expose ``rowid``; Postgres uses ``ctid`` (not adapter-bindable in
    #: a straightforward way), so the postgres adapter sets this to
    #: None and the row-trigger replay declines rather than guess.
    row_identifier: Optional[str] = "rowid"

    #: True when the engine's native DATE is day-only, so an Oracle-shaped
    #: ``CREATE TABLE t (d DATE)`` must be rewritten to ``d TIMESTAMP``
    #: for the time component to survive, and ``TO_DATE(a, b)`` must be
    #: rewritten to ``TO_TIMESTAMP(a, b)::TIMESTAMP`` for the same reason.
    #: Postgres and pgLite set this; SQLite has no DATE at all and DuckDB
    #: handles the split via its own registered helpers.
    needs_date_to_timestamp: bool = False

    #: True when a bare ``OFFSET n`` (no accompanying ``LIMIT``) is a
    #: syntax error and needs ``LIMIT -1 OFFSET n`` instead.  SQLite is
    #: the only engine that does; Postgres and DuckDB accept the bare
    #: form and reject the negative limit in turn.
    bare_offset_needs_limit: bool = False

    #: True when the engine parses ANSI/Oracle typed-datetime literals
    #: like ``DATE '2024-01-15'`` and ``TIMESTAMP '2024-01-15 10:00:00'``
    #: natively.  Postgres and DuckDB do; SQLite reads the keyword as a
    #: column name and errors.  When False, the keyword is stripped
    #: before the SQL reaches the engine and the ISO string is left on
    #: its own -- our date UDFs on SQLite read an ISO string as the
    #: date it names, so the semantic is preserved.
    supports_typed_datetime_literal: bool = True

    #: True when the engine folds unquoted identifiers to a case that
    #: disagrees with what an Oracle export's double-quotes preserve.
    #: Oracle exports quote every name (``CREATE TABLE "EMP"``) so a
    #: re-import gets the same uppercase; Postgres takes the quotes
    #: literally and stores the name as ``EMP``, but sqlingpl's own
    #: introspection paths pass unquoted names -- which Postgres
    #: lowercases to ``emp`` and does not find.  When True, plain
    #: uppercase identifiers lose their quotes in the SQL text so
    #: Postgres folds them to lowercase like everything else.
    strip_oracle_quotes: bool = False

    # A global temporary table's rows belong to the session that wrote them
    # (Oracle). Each engine here has a per-connection temporary table that a
    # permanent one of the same name hides behind, so the shared table keeps
    # the definition and each session gets a private copy of it.
    #: How CREATE spells a per-connection table on this engine.
    temp_table_create = "CREATE TEMP TABLE"

    def session_temp_table(self, engine, owner, name):
        """``(ddl, reference)`` making this session's own copy of the global
        temporary table ``owner.name``, or None when there is nothing to copy
        (the database keeps the rows private itself, as Oracle does, or the
        table is not there).  ``reference`` is what a schema-qualified name is
        routed to, None when the qualified name finds the copy anyway."""
        return None

    def session_temp_drop(self, owner, name):
        """SQL dropping this session's copy of ``owner.name``."""
        return None

    # ------------------------------------------------------------------
    # More lifecycle & dialect methods land here in the follow-up phases.
    # Everything below this line is intentionally left as branchy code
    # in ``sql_engine.py`` until the corresponding phase migrates it:
    #
    #   Phase 1b -- rewrite_identity / rewrite_integer_division /
    #               rewrite_truncate / rewrite_view_ddl / _day_offset
    #   Phase 1c -- table_names / table_columns / table_column_list /
    #               table_description / table_constraints / table_indexes /
    #               _table_ddl / _table_extras / _table_column_names /
    #               object_kind / sequence_exists
    #   Phase 1d -- execute / execute_many / open_cursor / translate_error /
    #               _execute_alter_modify / _begin_if_needed / savepoint /
    #               _require_savepoints / attach_system / attached_names /
    #               create_schema
    # ------------------------------------------------------------------


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------

def _decimal_to_sqlite(value: Decimal):
    """PL/SQL NUMBER is Decimal; SQLite has no Decimal type. Round-trip
    through the nearest lossless numeric so precision survives the driver."""
    return int(value) if value == value.to_integral_value() else float(value)


class SqliteAdapter(EngineAdapter):
    """The default backend. Uses the stdlib ``sqlite3`` module.

    SQLite always works: no optional imports, no capability toggles.
    """

    name = "sqlite"

    def session_temp_table(self, engine, owner, name):
        # The temp schema is searched before main and every attached file, so
        # a bare name finds the copy; OWNER.NAME is routed to temp."NAME".
        connection = engine.connection
        databases = [row[1] for row in connection.execute("PRAGMA database_list").fetchall()
                     if row[1] != "temp"]
        if owner:
            databases = [d for d in databases if d.lower() == owner.lower()] or databases
        if connection.execute("SELECT 1 FROM sqlite_temp_master WHERE lower(name) = lower(?)",
                              (name,)).fetchone():
            return None                  # a temp object of that name already
        for database in databases:
            row = connection.execute(
                'SELECT sql FROM "%s".sqlite_master WHERE type = \'table\' '
                'AND lower(name) = lower(?)' % database.replace('"', ''), (name,)).fetchone()
            if row and row[0]:
                return (_session_copy_ddl(row[0], 'CREATE TEMP TABLE "%s" (' % name),
                        'temp."%s"' % name)
        return None

    def session_temp_drop(self, owner, name):
        return 'DROP TABLE IF EXISTS temp."%s"' % name
    label = "SQLite"

    # SQLite refuses a bare OFFSET; the rewrite adds LIMIT -1 before it.
    bare_offset_needs_limit = True

    # SQLite has no DATE / TIMESTAMP type, so ``DATE 'x'`` reads as a bare
    # column name; the keyword is stripped and the string left behind.
    supports_typed_datetime_literal = False

    # SQLite needs Oracle pseudo-columns rewritten to function calls.
    # CURRENT_DATE is a keyword literal (not a function), so it routes to
    # SYSDATE(); the two mean the same instant and both carry a time.
    bare_functions = {
        "SYSDATE": "SYSDATE()",
        "SYSTIMESTAMP": "SYSTIMESTAMP()",
        "CURRENT_DATE": "SYSDATE()",
        "USER": "USER()",
        "CURRENT_TIMESTAMP": "SYSTIMESTAMP()",
        "LOCALTIMESTAMP": "SYSTIMESTAMP()",
        "SYS_GUID": "SYS_GUID()",
    }

    integer_division_needs_float_lift = True
    needs_or_replace_view_workaround = True
    rewrites_identity = True

    def open(self, engine: "SqlEngine") -> None:
        connection = sqlite3.connect(engine.database, isolation_level=None)
        connection.execute("PRAGMA foreign_keys = ON")
        register_sqlite_functions(connection)
        engine._register_sequence_functions(connection)
        # NUMBER is Decimal inside PL/SQL; store it as SQLite REAL/INTEGER
        # and convert back on read so round-tripping does not lose the type.
        sqlite3.register_adapter(Decimal, _decimal_to_sqlite)
        engine.connection = connection
        engine.cursor = connection.cursor()
        engine.attach_system()

    def adopt(self, engine: "SqlEngine", connection) -> None:
        register_sqlite_functions(connection)
        engine._register_sequence_functions(connection)
        sqlite3.register_adapter(Decimal, _decimal_to_sqlite)
        engine.connection = connection
        engine.cursor = connection.cursor()
        engine.attach_system()

    def engine_version(self, engine: "SqlEngine") -> str:
        return sqlite3.sqlite_version

    # -- introspection (SQLite uses PRAGMA and sqlite_master) ---------

    def table_columns(self, engine, table):
        # A qualified name is asked of its own schema: LEDGER.LU_RECIPIENTS
        # was answered with STOCKS.LU_RECIPIENTS' columns, the first found.
        return {name.upper() for name, _ in self.table_column_list(engine, table)}

    def table_column_list(self, engine, table):
        schema, _, bare = table.rpartition(".")
        try:
            prefix = '"%s".' % schema.replace('"', "") if schema else ""
            rows = engine.connection.execute(
                'PRAGMA %stable_info("%s")'
                % (prefix, bare.replace('"', ""))).fetchall()
            return [(row[1], row[2]) for row in rows]
        except Exception:
            return []

    def sequence_exists(self, engine, name):
        # SQLite has no native sequences; the emulated store lives on the
        # engine.
        return engine.sequences is not None and engine.sequences.exists(name)

    def object_kind(self, engine, name):
        from .sql_engine import SYSTEM_SCHEMA
        schema, _, bare = name.rpartition(".")
        try:
            sql = ("SELECT type FROM pragma_table_list "
                   "WHERE upper(name) = ? AND type IN ('table','view')")
            params = [bare.upper()]
            if schema:
                sql += " AND upper(schema) = ?"
                params.append(schema.upper())
            else:
                sql += " AND schema <> ?"
                params.append(SYSTEM_SCHEMA)
            rows = engine.connection.execute(sql, params).fetchall()
            return rows[0][0].upper() if rows else None
        except Exception:
            return None

    def table_description(self, engine, table):
        try:
            rows = engine.connection.execute(
                'PRAGMA table_info("%s")'
                % table.replace('"', "")).fetchall()
        except Exception:
            return []
        described = []
        for _cid, name, declared, notnull, default, primary in rows:
            described.append({
                "name": name,
                "type": declared or "",
                # An INTEGER PRIMARY KEY is implicitly NOT NULL even though
                # SQLite reports notnull as 0.
                "nullable": not (notnull or primary),
                "primary_key": bool(primary),
                "default": default,
            })
        return described

    def table_constraints(self, engine, table):
        try:
            found = []
            quoted = table.replace('"', "")
            for row in engine.connection.execute(
                    'PRAGMA index_list("%s")' % quoted).fetchall():
                name, unique, origin = row[1], row[2], row[3]
                if origin == "c":
                    continue                # a plain index, not a constraint
                columns = [r[2] for r in engine.connection.execute(
                    'PRAGMA index_info("%s")' % name).fetchall()]
                kind = "PRIMARY KEY" if origin == "pk" else (
                    "UNIQUE" if unique else "INDEX")
                found.append((kind, ", ".join(columns)))
            if not any(kind == "PRIMARY KEY" for kind, _ in found):
                # An INTEGER PRIMARY KEY is the rowid alias and has no
                # index of its own, so index_list never mentions it.
                keys = [c["name"] for c in self.table_description(engine, table)
                        if c["primary_key"]]
                if keys:
                    found.insert(0, ("PRIMARY KEY", ", ".join(keys)))
            for row in engine.connection.execute(
                    'PRAGMA foreign_key_list("%s")' % quoted).fetchall():
                found.append(("FOREIGN KEY",
                              "%s -> %s(%s)" % (row[3], row[2], row[4])))
            return found
        except Exception:
            return []

    def table_indexes(self, engine, table):
        try:
            found = []
            for row in engine.connection.execute(
                    'PRAGMA index_list("%s")'
                    % table.replace('"', "")).fetchall():
                name, unique = row[1], bool(row[2])
                columns = [r[2] for r in engine.connection.execute(
                    'PRAGMA index_info("%s")' % name).fetchall()]
                found.append((name, unique, ", ".join(columns)))
            return found
        except Exception:
            return []

    def table_names(self, engine):
        try:
            rows = engine.connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type IN ('table','view')").fetchall()
            return [row[0] for row in rows]
        except Exception:
            return []

    # -- DDL introspection for rebuild ---------------------------------

    def table_ddl(self, engine, table):
        schema, bare = self._split_qualified(table)
        rows = engine.connection.execute(
            "SELECT sql FROM %s.sqlite_master WHERE type = 'table'"
            " AND lower(name) = lower(?)" % schema, [bare]).fetchall()
        return rows[0][0] if rows and rows[0][0] else None

    def table_column_names_ordered(self, engine, table):
        schema, bare = self._split_qualified(table)
        return [row[1] for row in engine.connection.execute(
            'PRAGMA %s.table_info("%s")' % (schema, bare)).fetchall()]

    def table_extras(self, engine, table):
        schema, bare = self._split_qualified(table)
        rows = engine.connection.execute(
            "SELECT name, sql FROM %s.sqlite_master"
            " WHERE type IN ('index', 'trigger') AND sql IS NOT NULL"
            " AND lower(tbl_name) = lower(?)" % schema, [bare]).fetchall()
        return [(row[0], row[1]) for row in rows]

    def _split_qualified(self, table):
        """``(schema, bare_name)`` from ``<schema>.<name>`` or
        ``<name>`` alone.  Missing schema defaults to ``main`` -- the
        adapter looks up in the caller's default database when the
        name is unqualified."""
        schema, _, bare = table.rpartition(".")
        return schema.replace('"', "") or "main", bare.replace('"', "")

    # -- execution -----------------------------------------------------

    def execute_statement(self, engine, sql, params, fetch):
        # SQLite: use a fresh cursor when nested (the shared one belongs to
        # a query that is still being fetched).
        cursor = engine.connection.cursor() if engine.nested else engine.cursor
        cursor.execute(sql, params)
        if fetch:
            from .sql_engine import _from_db
            columns = [d[0] for d in (cursor.description or [])]
            rows = [tuple(_from_db(v) for v in row)
                    for row in cursor.fetchall()]
            return columns, rows, len(rows)
        rowcount = cursor.rowcount if cursor.rowcount != -1 else 0
        return None, None, rowcount

    def execute_many(self, engine, sql, rows):
        engine.cursor.executemany(sql, [list(r) for r in rows])
        return len(rows)

    def open_cursor(self, engine, sql, params):
        from .sql_engine import _from_db
        cursor = engine.connection.cursor()
        cursor.execute(sql, params)
        columns = [d[0] for d in (cursor.description or [])]

        def rows():
            try:
                for row in cursor:
                    yield tuple(_from_db(v) for v in row)
            finally:
                cursor.close()

        return columns, rows()

    # -- transactions --------------------------------------------------
    #  SQLite: SAVEPOINT works, and "BEGIN" is the standard form.
    supports_savepoints = True
    begin_transaction_sql = "BEGIN"

    # -- catalog / schema ---------------------------------------------

    def attach_system(self, engine):
        """SQLite has no schemas; use ATTACH DATABASE so the interpreter's
        tables land beside the user's database. On failure -- typically a
        second Interpreter sharing an already-adopted connection -- treat
        an existing attachment as success, and only fall back to the main
        database when nothing at that qualifier is reachable."""
        from .sql_engine import SYSTEM_SCHEMA
        try:
            engine.connection.execute(
                "ATTACH DATABASE ? AS %s" % SYSTEM_SCHEMA,
                [engine.system_database])
        except Exception:
            if engine._is_attached(SYSTEM_SCHEMA):
                engine.system = SYSTEM_SCHEMA + "."
                engine._create_dual()
                return
            engine.system = ""
            return
        engine.system = SYSTEM_SCHEMA + "."
        engine._create_dual()

    def attached_names(self, engine):
        try:
            rows = engine.connection.execute(
                "SELECT name FROM pragma_database_list").fetchall()
            return [row[0] for row in rows]
        except Exception:
            return []

    def create_schema(self, engine, name):
        try:
            path = engine._schema_file(name)
            engine.connection.execute(
                "ATTACH DATABASE ? AS %s" % name, [path])
            engine.register_schema(name, path)
            engine._create_dual(where=name)
            engine.invalidate_schema_cache()
            engine.created_schemas.append(name.upper())
            return True
        except Exception:
            return False

    # -- error translation flags --------------------------------------

    #: SQLite does statement-level rollback -- a constraint violation does
    #: not abort the transaction, so this stays at the base-class default.
    aborts_transaction_on_constraint = False

    def other_engine_hint(self, engine):
        return "duckdb"

    # -- interpreter-side capabilities --------------------------------
    #  SQLite has no native sequences (emulated via UDFs), no
    #  CREATE OR REPLACE VIEW, and unqualified names in a view body are
    #  searched across every attached schema.
    supports_native_sequences = False
    supports_create_or_replace_view = False
    views_scope_lookup_to_schema = False

    def unique_index_ddl(self, engine, name, table, columns):
        # SQLite: qualifier goes on the INDEX name, and the index cannot
        # be created on a qualified table name at all.
        schema, _, bare = table.rpartition(".")
        if not schema:
            return "CREATE UNIQUE INDEX %s ON %s (%s)" % (name, table, columns)
        return "CREATE UNIQUE INDEX %s.%s ON %s (%s)" % (
            schema, name, bare, columns)

    def to_datetime_param(self, value):
        # SQLite stores as TEXT: one spelling per date (types.date_text), so
        # comparisons work across sessions and with DATE literals.
        from .types import date_text
        return date_text(value)

    def to_decimal_param(self, value):
        # A registered sqlite3.register_adapter(Decimal, ...) handles this
        # on the driver side -- pass the Decimal through.
        return value


# ---------------------------------------------------------------------------
# DuckDB
# ---------------------------------------------------------------------------

class DuckdbAdapter(EngineAdapter):
    """Optional DuckDB backend. Imports ``duckdb`` lazily so a missing
    package only affects sessions that ask for it.

    Sets ``engine.udfs_available`` = False when numpy isn't installed,
    which turns an "unknown function" error into a useful explanation
    in ``health_notes``.
    """

    name = "duckdb"

    def session_temp_table(self, engine, owner, name):
        # Temporary tables live in the temp catalog, searched first -- for a
        # name qualified main.NAME too; another schema's is routed.
        rows = engine.connection.execute(
            "SELECT schema_name, sql FROM duckdb_tables() "
            "WHERE NOT temporary AND lower(table_name) = lower(?)", [name]).fetchall()
        if owner:
            rows = [r for r in rows if r[0].lower() == owner.lower()] or rows
        if not rows or not rows[0][1]:
            return None
        return (_session_copy_ddl(rows[0][1], 'CREATE TEMP TABLE IF NOT EXISTS "%s" (' % name),
                'temp.main."%s"' % name)

    def session_temp_drop(self, owner, name):
        return 'DROP TABLE IF EXISTS temp.main."%s"' % name
    label = "DuckDB"

    needs_explicit_recursive_with = True

    # DuckDB has native spellings for most Oracle pseudo-columns. Overrides
    # here avoid two traps: current_timestamp is TZ-aware (pulls in pytz),
    # and current_date is a pure DATE (Oracle's carries a time). USER is
    # hard-coded because DuckDB's current_user answers "duckdb", which
    # matches no OWNER in the dictionary.
    def _bare_functions_for(self):
        from .sql_functions import session_user
        return {
            "SYSDATE": "sysdate()",
            "SYSTIMESTAMP": "systimestamp()",
            "CURRENT_DATE": "sysdate()",
            "CURRENT_TIMESTAMP": "current_localtimestamp()",
            "LOCALTIMESTAMP": "current_localtimestamp()",
            "USER": "'%s'" % session_user().replace("'", "''"),
            "SYS_GUID": "sys_guid()",          # 32 hex digits, as Oracle's; uuid() has hyphens
        }

    @property
    def bare_functions(self):
        # Late binding because session_user() reads the environment; a
        # class-level dict would freeze whatever the process env said at
        # import time.
        return self._bare_functions_for()

    # DuckDB's ``/`` already matches Oracle (float), it supports
    # CREATE OR REPLACE VIEW natively, and its IDENTITY syntax is close
    # enough to Oracle's to leave alone.
    integer_division_needs_float_lift = False
    needs_or_replace_view_workaround = False
    rewrites_identity = False

    def truncate_table_sql(self, table: str, cascade: bool = False) -> str:
        # DuckDB has native TRUNCATE.
        return "TRUNCATE TABLE %s" % table

    def day_offset_sql(self, term: str, sign: str, amount: str) -> str:
        # DuckDB spells date arithmetic with INTERVAL.
        return "(%s %s (%s) * INTERVAL 1 DAY)" % (term, sign, amount)

    def day_diff_sql(self, later, earlier):
        return ("((epoch(CAST(%s AS TIMESTAMP)) - epoch(CAST(%s AS TIMESTAMP))) / 86400.0)"
                % (later, earlier))

    def _import(self):
        try:
            import duckdb                    # noqa: F401
            return duckdb
        except ImportError as exc:
            raise errors.PlsqlError(
                -12154,
                "DuckDB engine requested but the 'duckdb' package is not "
                "installed (pip install duckdb)") from exc

    def open(self, engine: "SqlEngine") -> None:
        duckdb = self._import()
        connection = duckdb.connect(database=engine.database, read_only=False)
        engine.connection = connection
        engine.cursor = connection.cursor()
        engine.udfs_available = register_duckdb_functions(connection)
        engine.attach_system()

    def adopt(self, engine: "SqlEngine", connection) -> None:
        engine.connection = connection
        engine.cursor = connection.cursor()
        engine.udfs_available = register_duckdb_functions(connection)
        engine.attach_system()

    def engine_version(self, engine: "SqlEngine") -> str:
        try:
            duckdb = self._import()
            return duckdb.__version__
        except errors.PlsqlError:
            return ""

    def health_notes(self, engine: "SqlEngine") -> List[str]:
        if not engine.udfs_available:
            return ["numpy is not installed, so the Oracle function set "
                    "(TO_CHAR, DECODE, ...) is unavailable"]
        return []

    # -- introspection (DuckDB uses information_schema + duckdb_*) ------

    def table_columns(self, engine, table):
        return {name.upper() for name, _ in self.table_column_list(engine, table)}

    def table_column_list(self, engine, table):
        schema, _, bare = table.rpartition(".")
        try:
            sql = ("SELECT column_name, data_type"
                   " FROM information_schema.columns"
                   " WHERE upper(table_name) = ?")
            params = [bare.upper()]
            if schema:
                sql += " AND upper(table_schema) = ?"
                params.append(schema.upper())
            rows = engine.connection.execute(
                sql + " ORDER BY ordinal_position", params).fetchall()
            return [(row[0], row[1]) for row in rows]
        except Exception:
            return []

    def sequence_exists(self, engine, name):
        # DuckDB stores sequences in a real schema; the name comes back
        # bare, and the schema is matched separately.
        schema, _, bare = name.rpartition(".")
        try:
            sql = ("SELECT 1 FROM duckdb_sequences() "
                   "WHERE upper(sequence_name) = ?")
            params = [bare.upper()]
            if schema:
                sql += " AND upper(schema_name) = ?"
                params.append(schema.upper())
            return bool(engine.connection.execute(sql, params).fetchall())
        except Exception:
            return False

    def object_kind(self, engine, name):
        schema, _, bare = name.rpartition(".")
        try:
            sql = ("SELECT table_type FROM information_schema.tables "
                   "WHERE upper(table_name) = ?")
            params = [bare.upper()]
            if schema:
                sql += " AND upper(table_schema) = ?"
                params.append(schema.upper())
            rows = engine.connection.execute(sql, params).fetchall()
            if not rows:
                return None
            return "VIEW" if "VIEW" in rows[0][0].upper() else "TABLE"
        except Exception:
            return None

    def table_description(self, engine, table):
        try:
            rows = engine.connection.execute(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns WHERE upper(table_name) = ? "
                "ORDER BY ordinal_position",
                [table.upper()]).fetchall()
        except Exception:
            return []
        keys = set()
        try:
            for kind, columns in engine.connection.execute(
                    "SELECT constraint_type, constraint_column_names "
                    "FROM duckdb_constraints() WHERE upper(table_name) = ?",
                    [table.upper()]).fetchall():
                if kind.upper() == "PRIMARY KEY":
                    keys.update(c.upper() for c in columns)
        except Exception:
            pass
        return [{
            "name": name,
            "type": declared or "",
            "nullable": nullable.upper() == "YES" and name.upper() not in keys,
            "primary_key": name.upper() in keys,
            "default": default,
        } for name, declared, nullable, default in rows]

    def table_constraints(self, engine, table):
        try:
            rows = engine.connection.execute(
                "SELECT constraint_type, constraint_column_names "
                "FROM duckdb_constraints() WHERE upper(table_name) = ?",
                [table.upper()]).fetchall()
            return [(kind, ", ".join(columns)) for kind, columns in rows
                    if kind.upper() != "NOT NULL"]
        except Exception:
            return []

    def table_indexes(self, engine, table):
        try:
            rows = engine.connection.execute(
                "SELECT index_name, is_unique FROM duckdb_indexes() "
                "WHERE upper(table_name) = ?",
                [table.upper()]).fetchall()
            return [(name, bool(unique), "") for name, unique in rows]
        except Exception:
            return []

    def table_names(self, engine):
        try:
            rows = engine.connection.execute(
                "SELECT table_name "
                "FROM information_schema.tables").fetchall()
            return [row[0] for row in rows]
        except Exception:
            return []

    # -- DDL introspection for rebuild ---------------------------------

    def table_ddl(self, engine, table):
        bare = table.rpartition(".")[2].replace('"', "")
        rows = engine.connection.execute(
            "SELECT sql FROM duckdb_tables()"
            " WHERE lower(table_name) = lower(?)", [bare]).fetchall()
        return rows[0][0] if rows and rows[0][0] else None

    def table_column_names_ordered(self, engine, table):
        bare = table.rpartition(".")[2].replace('"', "")
        rows = engine.connection.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE lower(table_name) = lower(?) ORDER BY ordinal_position",
            [bare]).fetchall()
        return [row[0] for row in rows]

    def table_extras(self, engine, table):
        bare = table.rpartition(".")[2].replace('"', "")
        rows = engine.connection.execute(
            "SELECT index_name, sql FROM duckdb_indexes()"
            " WHERE lower(table_name) = lower(?)", [bare]).fetchall()
        return [(row[0], row[1]) for row in rows if row[1]]

    # -- execution -----------------------------------------------------

    def execute_statement(self, engine, sql, params, fetch):
        # DuckDB's Python API has no "cursor" per se -- connection.execute
        # returns a result. Params passed only when non-empty (positional
        # placeholder without args raises).
        result = engine.connection.execute(sql, params) if params \
            else engine.connection.execute(sql)
        if fetch:
            from .sql_engine import _from_db
            columns = [d[0] for d in (result.description or [])]
            rows = [tuple(_from_db(v) for v in row)
                    for row in result.fetchall()]
            return columns, rows, len(rows)
        from .sql_engine import _duckdb_rowcount
        return None, None, _duckdb_rowcount(result)

    def execute_many(self, engine, sql, rows):
        engine.connection.executemany(sql, [list(r) for r in rows])
        return len(rows)

    def open_cursor(self, engine, sql, params):
        # No streaming cursor: fetchall + iter. Large tables materialise,
        # which is a known DuckDB limitation.
        from .sql_engine import _from_db
        result = engine.connection.execute(sql, params) if params \
            else engine.connection.execute(sql)
        columns = [d[0] for d in (result.description or [])]
        rows = [tuple(_from_db(v) for v in row) for row in result.fetchall()]
        return columns, iter(rows)

    # -- transactions --------------------------------------------------
    # DuckDB has no SAVEPOINT and uses BEGIN TRANSACTION. It does have
    # native ALTER COLUMN, so the MODIFY handler tries that path first.
    supports_savepoints = False
    begin_transaction_sql = "BEGIN TRANSACTION"

    # DuckDB, like Postgres, doesn't qualify index names in CREATE
    # INDEX -- the index belongs to its table's schema and a prefix
    # on the index name is a syntax error.
    supports_schema_on_index_name = False
    supports_native_alter_column = True

    # -- catalog / schema ---------------------------------------------

    def attach_system(self, engine):
        """DuckDB: schemas inside the same file. Two attached databases
        can't be written to in one transaction, so a separate file would
        break the first statement that touched both."""
        from .sql_engine import SYSTEM_SCHEMA
        try:
            engine.connection.execute(
                "CREATE SCHEMA IF NOT EXISTS %s" % SYSTEM_SCHEMA)
            engine.connection.execute(
                "SET search_path = '%s,%s'"
                % (engine._current_catalog(), SYSTEM_SCHEMA))
        except Exception:
            engine.system = ""
            return
        engine.system = SYSTEM_SCHEMA + "."
        engine._create_dual()

    def attached_names(self, engine):
        try:
            rows = engine.connection.execute(
                "SELECT schema_name FROM information_schema.schemata "
                "WHERE schema_name NOT IN ('information_schema', 'pg_catalog')"
            ).fetchall()
            return [row[0] for row in rows]
        except Exception:
            return []

    def create_schema(self, engine, name):
        try:
            engine.connection.execute(
                "CREATE SCHEMA IF NOT EXISTS %s" % name)
            engine.register_schema(name, "")      # lives in this file
            # DuckDB resolves unqualified ``SELECT ... FROM dual`` through
            # its catalog search order, which already includes
            # sqlingpl_sys where attach_system put the one real DUAL.
            # Per-schema copies would just be catalog bloat.  SQLite,
            # which uses ATTACH as a namespace, still needs a DUAL per
            # attach (handled in that adapter).
            engine.invalidate_schema_cache()
            engine.created_schemas.append(name.upper())
            return True
        except Exception:
            return False

    def push_session_user(self, engine, name):
        """ALTER SESSION SET CURRENT_SCHEMA (and --user) on DuckDB: the schema goes
        first on DuckDB's search_path, where a name without a schema is created
        and looked for; the path the connection started with stays behind it, so
        DUAL and the Oracle functions still resolve.  A name with no schema of its
        own -- the login user -- puts the starting path back (objects in main)."""
        try:
            connection = engine.connection
            base = getattr(engine, "_duckdb_base_search_path", None)
            if base is None:
                base = connection.execute("SELECT current_setting('search_path')").fetchone()[0] or ""
                engine._duckdb_base_search_path = base
            schemas = {str(n).lower(): str(n) for n in self.attached_names(engine)}
            target = schemas.get((name or "").lower()) if name else None
            if target is None or target.lower() == "main":
                path = base
            else:
                rest = [p for p in base.split(",") if p.strip() and p.strip().strip('"').lower() != target.lower()]
                path = ",".join([target] + (rest or ["main"]))
            connection.execute("SET search_path = '%s'" % path.replace("'", "''"))
        except Exception:
            pass

    # -- error translation flags --------------------------------------

    aborts_transaction_on_constraint = True

    def other_engine_hint(self, engine):
        return "sqlite"

    def missing_function_hint(self, engine):
        if not engine.udfs_available:
            return ("; DuckDB needs numpy to install the Oracle function "
                    "set (pip install numpy)")
        return ""

    def create_schema_hint(self):
        return "; DuckDB also has CREATE SCHEMA"

    # -- interpreter-side capabilities --------------------------------
    #  DuckDB defaults line up with the base class: native sequences,
    #  CREATE OR REPLACE VIEW, and per-schema lookup in views. The only
    #  override is the Decimal conversion, which DuckDB wants as float.

    def to_decimal_param(self, value):
        # Pass a normalised Decimal to DuckDB: ``Decimal('1000.0000000000')``
        # from a DECIMAL(38,10) column renders as that same text in a
        # concat or JSON key, so a trigger that joins ``'was ' || :OLD.sal``
        # ships the trailing zeros through.  Normalising first collapses
        # it to Decimal('1000'); DuckDB preserves the intent as an
        # integer-shaped parameter and the cast-to-text is "1000".
        from .types import normalize_number
        normalized = normalize_number(value)
        if normalized == normalized.to_integral_value():
            try:
                return int(normalized)
            except (ValueError, OverflowError):
                return normalized
        return normalized

    # DuckDB's UDF registration wants a fixed arity, and its parser
    # rejects Oracle sized type spellings.
    supports_variadic_udfs = False
    needs_oracle_type_rewrite = True


# ---------------------------------------------------------------------------
# PostgreSQL (Phase 2)
# ---------------------------------------------------------------------------

_IS_NULL_AFTER = re.compile(r"\s*IS\s+(?:NOT\s+)?NULL\b", re.IGNORECASE)


class PostgresAdapter(EngineAdapter):
    """PostgreSQL via ``psycopg``. Phase 2 fills in the connection and
    introspection methods; the capability flags below are already the
    right answers for Postgres and let the SQL rewrites / DDL shape
    decisions run correctly the moment the driver is wired.
    """

    name = "postgres"

    def session_temp_table(self, engine, owner, name):
        # pg_temp is searched before every other schema; LIKE ... INCLUDING
        # ALL carries the defaults, keys and checks over.
        source = "%s.%s" % (owner, name) if owner else name
        return ("CREATE TEMP TABLE IF NOT EXISTS %s (LIKE %s INCLUDING ALL)" % (name, source),
                "pg_temp.%s" % name)

    def session_temp_drop(self, owner, name):
        return "DROP TABLE IF EXISTS pg_temp.%s" % name
    label = "PostgreSQL"
    file_backed = False

    # Capability flags -- Postgres is closer to Oracle than either
    # SQLite or DuckDB, so most defaults are the "engine already does
    # the right thing" answer.

    # SQL rewrites: Postgres divides two integers into an integer
    # (SELECT 7/2 -> 3), so lift to float the same way SQLite does.
    integer_division_needs_float_lift = True
    # CREATE OR REPLACE VIEW is native.
    needs_or_replace_view_workaround = False
    # GENERATED AS IDENTITY is native syntax; no rewrite needed.
    rewrites_identity = False
    # WITH <name> AS (anchor UNION ALL step) with step reading <name>
    # requires the explicit RECURSIVE keyword on Postgres.
    needs_explicit_recursive_with = True

    # ``ctid`` is Postgres' physical-row identifier but it's not a
    # plain column value we can bind through psycopg the way SQLite's
    # rowid is.  Row-trigger replay for UPDATE / DELETE stays disabled
    # here until a Postgres-shaped path lands (probably using RETURNING
    # OLD / NEW, which Postgres 18 supports).
    row_identifier = None

    # Postgres has native TRUNCATE.
    def truncate_table_sql(self, table, cascade=False):
        # Postgres's CASCADE empties every table whose foreign keys reach this
        # one -- Oracle's follows ON DELETE CASCADE keys, which is how a table
        # that is truncated with its parent's is declared
        return "TRUNCATE TABLE %s%s" % (table, " CASCADE" if cascade else "")

    # date + INTERVAL is the idiom.
    def day_offset_sql(self, term, sign, amount):
        return "(%s %s (%s) * INTERVAL '1 day')" % (term, sign, amount)

    def day_diff_sql(self, later, earlier):
        return ("(EXTRACT(EPOCH FROM (CAST(%s AS timestamp) - CAST(%s AS timestamp))) / 86400)"
                % (later, earlier))

    # Transactions & DDL:
    supports_savepoints = True
    begin_transaction_sql = "BEGIN"
    supports_native_alter_column = True

    # Catalog / interpreter capabilities:
    supports_native_sequences = True
    supports_create_or_replace_view = True
    views_scope_lookup_to_schema = True   # search_path picks the schema
    supports_variadic_udfs = True          # CREATE FUNCTION ... VARIADIC

    # Error translation: Postgres does statement-level rollback when a
    # SAVEPOINT surrounds the failing statement; otherwise a constraint
    # violation aborts the transaction. Report as "aborts" so a caller
    # sees the useful diagnostic and the runtime issues ROLLBACK to
    # bring the connection back to a usable state.
    aborts_transaction_on_constraint = True

    # Postgres also rejects Oracle sized types (VARCHAR2, NUMBER(p,s)).
    needs_oracle_type_rewrite = True

    # Postgres's CREATE INDEX grammar doesn't allow a schema qualifier
    # on the index name -- an index belongs to the schema of the table
    # it's on, and ``CREATE INDEX s.name ON s.table (...)`` is a
    # syntax error at the ``.``.  Oracle exports qualify both parts
    # (``CREATE INDEX "NORTHWIND"."IDX_X" ON "NORTHWIND"."TBL" (...)``),
    # so the rewrite strips the index-name qualifier before send.
    supports_schema_on_index_name = False

    # Postgres's ``->>`` is a JSON operator, not the SQLite JSON-path
    # shorthand a script wrote as ``col->>'$.a.b'``; rewrite for both.
    needs_jsonpath_rewrite = True

    # Postgres does not have CREATE VIEW IF NOT EXISTS; rewrite_view_ddl
    # turns it into CREATE OR REPLACE VIEW, same effect for an idempotent
    # script that just wants the view present.
    supports_view_if_not_exists = False

    # Postgres DATE is day-only; Oracle DATE keeps time.  DDL rewrites the
    # bare word to TIMESTAMP; the SqlEngine also rewrites TO_DATE(...) into
    # TO_TIMESTAMP(...)::TIMESTAMP so its return type matches.
    needs_date_to_timestamp = True

    # Postgres folds unquoted identifiers to lowercase.  An Oracle export's
    # ``CREATE TABLE "EMP"`` would land as ``EMP`` and go unfound by
    # sqlingpl's later lowercase-normalised queries; strip the quotes so
    # both sides fold the same way.
    strip_oracle_quotes = True

    # Bare functions: Postgres has native spellings for most Oracle
    # pseudo-columns; SYSDATE isn't one of them but the Oracle overlay
    # (sql_functions.py) will register it when Phase 2 wires it up.
    bare_functions = {
        "SYSDATE": "sysdate()",
        "SYSTIMESTAMP": "systimestamp()",
        "CURRENT_DATE": "sysdate()",
        # Postgres current_user is per-role and matches Oracle here.
        "USER": "current_user",
        "SYS_GUID": "gen_random_uuid()",
    }

    def other_engine_hint(self, engine):
        return "sqlite"

    def create_schema_hint(self):
        return "; Postgres uses CREATE SCHEMA <name>"

    # -- Connection ---------------------------------------------------

    def _import(self):
        try:
            import psycopg                              # noqa: F401
            return psycopg
        except ImportError as exc:
            raise errors.PlsqlError(
                -12154,
                "Postgres engine requested but the 'psycopg' package is "
                "not installed (pip install 'psycopg[binary]')") from exc

    def open(self, engine: "SqlEngine") -> None:
        psycopg = self._import()
        # psycopg accepts a DSN string ("host=... dbname=...") or a URL
        # ("postgresql://..."); a bare dbname is treated as one via
        # "dbname=<name>" so a caller can write engine.database = "mydb".
        conninfo = engine.database
        if conninfo == ":memory:":
            raise errors.PlsqlError(
                -12154,
                "Postgres has no in-memory database. Pass a DSN string, a "
                "postgresql:// URL, or a bare database name (which uses "
                "your libpq defaults for host and user).")
        if "=" not in conninfo and "://" not in conninfo:
            conninfo = "dbname=%s" % conninfo
        # autocommit=True at the driver level so no implicit transaction
        # is opened for us. SqlEngine._begin_if_needed emits explicit BEGIN
        # before the first DML statement, and DDL commits a pending one --
        # the same discipline SQLite runs under (isolation_level=None).
        # Anything less would end DDL statements inside a hidden psycopg
        # transaction, and a later ROLLBACK would surprise the caller by
        # undoing the CREATE TABLE too.
        connection = psycopg.connect(conninfo, autocommit=True)
        engine.connection = connection
        engine.cursor = connection.cursor()
        self._listen(engine, connection)
        engine.attach_system()

    def adopt(self, engine: "SqlEngine", connection) -> None:
        engine.connection = connection
        engine.cursor = connection.cursor()
        self._listen(engine, connection)
        engine.attach_system()

    @staticmethod
    def _listen(engine, connection):
        """DBMS_OUTPUT from code the database runs itself -- a native trigger
        or function's RAISE NOTICE (sqlingpl.native.postgres.put_line) -- into
        the session's DBMS_OUTPUT, as Oracle buffers it."""
        add = getattr(connection, "add_notice_handler", None)
        if add is None:
            return

        def notice(diagnostic):
            if getattr(diagnostic, "message_hint", None) != "dbms_output":
                return
            plsql = getattr(engine, "plsql", None)
            output = getattr(plsql, "output", None)
            if output is not None:
                output.put_line(diagnostic.message_primary or "")
        add(notice)

    def engine_version(self, engine: "SqlEngine") -> str:
        try:
            row = engine.connection.execute("SHOW server_version").fetchone()
            return row[0] if row else ""
        except Exception:
            try:
                import psycopg                          # noqa: F401
                return psycopg.__version__
            except ImportError:
                return ""

    # -- Placeholder rewrite ------------------------------------------
    #
    # sqlingpl builds SQL with ``?`` positional placeholders (SQLite/DuckDB
    # style). psycopg 3 uses ``%s`` -- and also treats a bare ``%`` inside
    # a string literal as a format token when parameters are supplied,
    # which would double-escape an Oracle LIKE clause. So the rewrite
    # steps over quoted regions and also escapes any surviving ``%`` in
    # them into ``%%``.

    @staticmethod
    def _translate_placeholders(sql: str, has_params: bool) -> str:
        out = []
        i = 0
        n = len(sql)
        while i < n:
            ch = sql[i]
            if ch == "'" or ch == '"':
                # Skip an entire quoted literal or identifier, doubling
                # any embedded % only when params are present (otherwise
                # psycopg does no formatting and %% would corrupt the
                # user's text).
                quote = ch
                out.append(ch)
                i += 1
                while i < n:
                    if sql[i] == quote:
                        # SQL doubles quotes to escape: '' inside '...'.
                        if i + 1 < n and sql[i + 1] == quote:
                            out.append(sql[i])
                            out.append(sql[i + 1])
                            i += 2
                            continue
                        out.append(sql[i])
                        i += 1
                        break
                    if sql[i] == "%" and has_params:
                        out.append("%%")
                    else:
                        out.append(sql[i])
                    i += 1
                continue
            if ch == "?":
                # ? IS [NOT] NULL gives Postgres nothing to type a NULL by
                # ("could not determine data type of parameter $3"): the
                # text cast does, and tests any value the same
                out.append("%s::text" if _IS_NULL_AFTER.match(sql, i + 1) else "%s")
                i += 1
                continue
            if ch == "%" and has_params:
                # A bare % outside quotes -- e.g. modulo. psycopg would
                # try to format it; double-escape so it reaches the server
                # as one % again.
                out.append("%%")
                i += 1
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    # -- Execution ----------------------------------------------------

    def execute_statement(self, engine, sql, params, fetch):
        from .sql_engine import _from_db
        translated = self._translate_placeholders(sql, bool(params))
        cursor = engine.connection.cursor() if engine.nested else engine.cursor
        cursor.execute(translated, params or None)
        if fetch:
            columns = [d.name for d in (cursor.description or [])]
            rows = [tuple(_from_db(v) for v in row)
                    for row in cursor.fetchall()]
            return columns, rows, len(rows)
        rowcount = cursor.rowcount if cursor.rowcount != -1 else 0
        return None, None, rowcount

    def execute_many(self, engine, sql, rows):
        translated = self._translate_placeholders(sql, True)
        engine.cursor.executemany(translated, [list(r) for r in rows])
        return len(rows)

    def open_cursor(self, engine, sql, params):
        from .sql_engine import _from_db
        translated = self._translate_placeholders(sql, bool(params))
        # A server-side cursor would stream large results without
        # materialising, but that requires an explicit named cursor and
        # complicates the ordinary path. The v1 lands with an eager
        # fetch matching what DuckdbAdapter does.
        cursor = engine.connection.cursor()
        cursor.execute(translated, params or None)
        columns = [d.name for d in (cursor.description or [])]
        rows = [tuple(_from_db(v) for v in row) for row in cursor.fetchall()]
        return columns, iter(rows)

    # -- Catalog ------------------------------------------------------

    # Oracle type names Postgres does not know.  Installed as DOMAINs in the
    # system schema so bare-name DDL ("sal NUMBER") works; parameterised
    # spellings ("VARCHAR2(30)") still need the text rewrite in
    # rewrite_ddl_types because a DOMAIN cannot take type parameters.
    _POSTGRES_DOMAINS = [
        ("number", "NUMERIC"),
        ("varchar2", "VARCHAR"),
        ("nvarchar2", "VARCHAR"),
        ("clob", "TEXT"),
        ("nclob", "TEXT"),
        ("long", "TEXT"),
        ("raw", "BYTEA"),
        ("blob", "BYTEA"),
        ("bfile", "TEXT"),                  # DIRECTORY/file (BFILENAME)
        ("pls_integer", "INTEGER"),
        ("binary_integer", "INTEGER"),
        ("binary_double", "DOUBLE PRECISION"),
        ("binary_float", "REAL"),
    ]

    # Oracle SQL functions Postgres lacks.  Installed as SQL functions in the
    # system schema; because search_path includes it, a call to sysdate()
    # (which is what bare_functions rewrites SYSDATE into) resolves here.
    # Kept small on purpose -- the ones a first-run demo trips over.  Add
    # entries as real scripts surface more.
    #
    # Format: (name, signature, returns, body, volatility)
    # signature includes the parameter names/types Postgres wants; returns is
    # the SQL return type; body is the SQL that follows AS (no dollar quotes
    # here -- the installer wraps them).
    _POSTGRES_FUNCTIONS = [
        # JSON as Oracle writes it, minified: every space outside a string goes
        # (json_build_object writes '{"a" : 1}', jsonb '{"a": 1}').
        ("sqlingpl_json_compact", "t text", "text",
         "SELECT regexp_replace(t, '(\"(?:[^\"\\\\]|\\\\.)*\")|\\s+', '\\1', 'g')", "IMMUTABLE"),
        # RAWTOHEX / HEXTORAW (Oracle 7): bytea as upper-case hex, and back
        ("rawtohex", "r bytea", "text", "SELECT upper(encode(r, 'hex'))", "IMMUTABLE"),
        ("rawtohex", "t text", "text", "SELECT upper(encode(convert_to(t, 'UTF8'), 'hex'))", "IMMUTABLE"),
        ("hextoraw", "t text", "bytea", "SELECT decode(CASE WHEN length(t) % 2 = 1 THEN '0' || t ELSE t END, 'hex')",
         "IMMUTABLE"),
        # JSON_MERGEPATCH: RFC 7396 -- a null in the patch removes the member,
        # an object merges into an object, anything else replaces
        ("sqlingpl_json_mergepatch", "target jsonb, patch jsonb", "jsonb",
         "DECLARE k text; v jsonb; out jsonb; BEGIN"
         " IF patch IS NULL OR jsonb_typeof(patch) <> 'object' THEN RETURN patch; END IF;"
         " out := CASE WHEN jsonb_typeof(target) = 'object' THEN target ELSE '{}'::jsonb END;"
         " FOR k, v IN SELECT * FROM jsonb_each(patch) LOOP"
         "   IF jsonb_typeof(v) = 'null' THEN out := out - k;"
         "   ELSE out := jsonb_set(out, ARRAY[k], sqlingpl_json_mergepatch(out -> k, v), true); END IF;"
         " END LOOP; RETURN out; END", "IMMUTABLE", "plpgsql"),
        # SYSDATE / SYSTIMESTAMP: Oracle DATE carries a time component, so
        # LOCALTIMESTAMP is the correct match rather than Postgres's own
        # date-only CURRENT_DATE.  bare_functions rewrites the parens on the
        # way in, so a script's plain "SYSDATE" reaches this here.
        ("sysdate",      "",           "timestamp",              "SELECT LOCALTIMESTAMP", "VOLATILE"),
        ("systimestamp", "",           "timestamp with time zone", "SELECT CURRENT_TIMESTAMP", "VOLATILE"),
        # NVL / NVL2 are handled by a text rewrite in the SqlEngine so mixed
        # argument types work -- NVL(sal, 0) with sal NUMERIC and 0 INTEGER
        # would fail a shared-anyelement signature here.  See rewrite_nvl.
        # INSTR: Oracle's 1-based position, 0 for "not found" (POSITION also
        # returns 0 for miss).  Two-argument form only for now.
        ("instr",        "str text, sub text", "integer",
         "SELECT POSITION(sub IN str)::integer", "IMMUTABLE"),
        # TO_NUMBER(text): Postgres has only to_number(text, format).  NULL and blank are
        # NULL; surrounding spaces allowed; anything else not a number is Oracle's
        # ORA-01722 (SQLSTATE 22018, which translate_error maps back).
        ("to_number",    "s text", "numeric",
         "BEGIN IF s IS NULL OR btrim(s) = '' THEN RETURN NULL; END IF; "
         "RETURN btrim(s)::numeric; "
         "EXCEPTION WHEN invalid_text_representation THEN "
         "RAISE EXCEPTION 'invalid number: unable to convert string value % to a number', "
         "quote_literal(s) USING ERRCODE = '22018'; END;", "IMMUTABLE", "plpgsql"),
        ("to_number",    "n numeric", "numeric", "SELECT n", "IMMUTABLE"),
        # VALIDATE_CONVERSION / DEFAULT ... ON CONVERSION ERROR (sql_engine.rewrite_conversion_errors):
        # 1 when the text converts the way TO_NUMBER / TO_DATE would take it, or is NULL.
        ("sqlingpl_valid_number", "s text, f text", "integer",
         "DECLARE c text := btrim(s); BEGIN "
         "IF c IS NULL OR c = '' THEN RETURN 1; END IF; "
         "IF f IS NOT NULL THEN "
         "IF f ~* '[,G]' THEN c := replace(c, ',', ''); END IF; "
         "IF f ~ '[$]' THEN c := replace(c, '$', ''); END IF; "
         "IF upper(rtrim(f)) LIKE '%MI' AND c LIKE '%-' THEN c := '-' || left(c, -1); END IF; "
         "IF c LIKE '<%>' THEN c := '-' || substr(c, 2, length(c) - 2); END IF; "
         "END IF; "
         "IF left(c, 1) = '+' THEN c := substr(c, 2); END IF; "
         "RETURN CASE WHEN c ~ '^-?([0-9]+[.]?[0-9]*|[.][0-9]+)([eE][-+]?[0-9]+)?$' THEN 1 ELSE 0 END; END;",
         "IMMUTABLE", "plpgsql"),
        ("sqlingpl_valid_date", "s text, f text", "integer",
         "BEGIN IF s IS NULL OR btrim(s) = '' THEN RETURN 1; END IF; "
         "IF f IS NULL THEN PERFORM CAST(s AS timestamp); ELSE PERFORM sqlingpl_to_timestamp(s, f); END IF; "
         "RETURN 1; EXCEPTION WHEN OTHERS THEN RETURN 0; END;",
         "STABLE", "plpgsql"),
        # TRUNC(date) / ROUND(date):
        # - Bare "TRUNC(SYSDATE)" reaches Postgres as trunc(timestamp), which
        #   the engine only defines for numeric.  The one-argument overload
        #   below fills that in.
        # - "TRUNC(SYSDATE, 'MM')" is rewritten by rewrite_round_date to
        #   trunc_date(sysdate(), 'MM') so the numeric TRUNC keeps working
        #   for its own signatures.  Provide both trunc_date arities so the
        #   rewritten call resolves.
        # Every Oracle format, by Oracle's rules (builtins.truncate_date and
        # round_date are the same rules in Python, checked against Oracle by
        # tests/oracle_diff/date_functions); an unknown one truncates to the day.
        ("trunc",        "d timestamp", "timestamp",
         "SELECT date_trunc('day', d)::timestamp", "IMMUTABLE"),
        ("trunc_date",   "d timestamp", "timestamp",
         "SELECT date_trunc('day', d)::timestamp", "IMMUTABLE"),
        ("trunc_date",   "d timestamp, fmt text", "timestamp",
         "DECLARE f text := upper(coalesce(fmt, 'DD')); jan4 date; first date; "
         "BEGIN "
         "IF f IN ('CC', 'SCC') THEN "
         "  RETURN make_timestamp((extract(year FROM d)::int - 1) / 100 * 100 + 1, 1, 1, 0, 0, 0); "
         "ELSIF f IN ('SYYYY', 'YYYY', 'YEAR', 'SYEAR', 'YYY', 'YY', 'Y') THEN "
         "  RETURN date_trunc('year', d); "
         "ELSIF f IN ('IYYY', 'IYY', 'IY', 'I') THEN "
         "  jan4 := make_date(extract(isoyear FROM d)::int, 1, 4); "
         "  RETURN (jan4 - (extract(isodow FROM jan4)::int - 1))::timestamp; "
         "ELSIF f = 'Q' THEN RETURN date_trunc('quarter', d); "
         "ELSIF f IN ('MONTH', 'MON', 'MM', 'RM') THEN RETURN date_trunc('month', d); "
         "ELSIF f = 'IW' THEN RETURN date_trunc('week', d); "
         "ELSIF f IN ('WW', 'W') THEN "
         "  first := CASE f WHEN 'WW' THEN date_trunc('year', d)::date ELSE date_trunc('month', d)::date END; "
         "  RETURN date_trunc('day', d) - ((extract(isodow FROM d)::int - extract(isodow FROM first)::int + 7) % 7)"
         "         * interval '1 day'; "
         "ELSIF f IN ('DAY', 'DY', 'D') THEN "
         "  RETURN date_trunc('day', d) - extract(dow FROM d)::int * interval '1 day'; "
         "ELSIF f IN ('HH', 'HH12', 'HH24') THEN RETURN date_trunc('hour', d); "
         "ELSIF f = 'MI' THEN RETURN date_trunc('minute', d); "
         "END IF; "
         "RETURN date_trunc('day', d); "
         "END",
         "IMMUTABLE", "plpgsql"),
        # ROUND(date) has no built-in Postgres timestamp meaning either.  A
        # bare ROUND(SYSDATE) rounds to the nearest midnight; the two-arg
        # form goes through the round_date rewrite the same as TRUNC.
        ("round",        "d timestamp", "timestamp",
         "SELECT date_trunc('day', d + interval '12 hours')::timestamp",
         "IMMUTABLE"),
        ("round_date",   "d timestamp", "timestamp",
         "SELECT date_trunc('day', d + interval '12 hours')::timestamp",
         "IMMUTABLE"),
        ("round_date",   "d timestamp, fmt text", "timestamp",
         "DECLARE f text := upper(coalesce(fmt, 'DD')); s timestamp := trunc_date(d, fmt); up timestamp; "
         "BEGIN "
         "IF f IN ('CC', 'SCC') THEN "
         "  RETURN CASE WHEN extract(year FROM d) - extract(year FROM s) >= 50 THEN s + interval '100 years' ELSE s END; "
         "ELSIF f IN ('SYYYY', 'YYYY', 'YEAR', 'SYEAR', 'YYY', 'YY', 'Y') THEN "
         "  RETURN CASE WHEN extract(month FROM d) >= 7 THEN s + interval '1 year' ELSE s END; "
         "ELSIF f IN ('IYYY', 'IYY', 'IY', 'I') THEN "
         "  RETURN CASE WHEN extract(month FROM d) >= 7 THEN trunc_date(d + interval '12 months', f) ELSE s END; "
         "ELSIF f = 'Q' THEN "
         "  RETURN CASE WHEN d >= s + interval '1 month 15 days' THEN s + interval '3 months' ELSE s END; "
         "ELSIF f IN ('MONTH', 'MON', 'MM', 'RM') THEN "
         "  RETURN CASE WHEN extract(day FROM d) >= 16 THEN s + interval '1 month' ELSE s END; "
         "ELSIF f IN ('WW', 'IW', 'W', 'DAY', 'DY', 'D') THEN "
         # the next week from half way through this one -- but IW not into the next year
         "  up := s + interval '7 days'; "
         "  RETURN CASE WHEN d - s >= interval '3 days 12 hours' "
         "               AND NOT (f = 'IW' AND extract(year FROM up) <> extract(year FROM d)) "
         "              THEN up ELSE s END; "
         "ELSIF f IN ('HH', 'HH12', 'HH24') THEN RETURN date_trunc('hour', d + interval '30 minutes'); "
         "ELSIF f = 'MI' THEN RETURN date_trunc('minute', d + interval '30 seconds'); "
         "END IF; "
         "RETURN date_trunc('day', d + interval '12 hours'); "
         "END",
         "IMMUTABLE", "plpgsql"),
        # Numbers in words for TO_CHAR's SP / SPTH and YEAR, as Oracle says
        # them (formats._spell, _ordinal_word, _spell_year); see
        # rewrite_to_char_masks.
        ("sqlingpl_spell", "n bigint", "text",
         "DECLARE ones text[] := ARRAY['ZERO', 'ONE', 'TWO', 'THREE', 'FOUR', 'FIVE', 'SIX', 'SEVEN',"
         " 'EIGHT', 'NINE', 'TEN', 'ELEVEN', 'TWELVE', 'THIRTEEN', 'FOURTEEN', 'FIFTEEN', 'SIXTEEN',"
         " 'SEVENTEEN', 'EIGHTEEN', 'NINETEEN'];"
         " tens text[] := ARRAY['', '', 'TWENTY', 'THIRTY', 'FORTY', 'FIFTY', 'SIXTY', 'SEVENTY',"
         " 'EIGHTY', 'NINETY']; size bigint; word text; "
         "BEGIN "
         " IF n IS NULL THEN RETURN NULL; END IF; "
         " IF n < 20 THEN RETURN ones[n + 1]; END IF; "
         " IF n < 100 THEN RETURN tens[n / 10 + 1] || CASE WHEN n % 10 > 0 THEN '-' || ones[n % 10 + 1] ELSE '' END; END IF; "
         " IF n >= 1000000 THEN size := 1000000; word := 'MILLION'; "
         " ELSIF n >= 1000 THEN size := 1000; word := 'THOUSAND'; "
         " ELSE size := 100; word := 'HUNDRED'; END IF; "
         " RETURN sqlingpl_spell(n / size) || ' ' || word"
         "  || CASE WHEN n % size > 0 THEN ' ' || sqlingpl_spell(n % size) ELSE '' END; "
         "END",
         "IMMUTABLE", "plpgsql"),
        ("sqlingpl_spell_ordinal", "n bigint", "text",
         "DECLARE w text := sqlingpl_spell(n); last text := substring(w FROM '([A-Z]+)$'); "
         "BEGIN "
         " RETURN left(w, length(w) - length(last)) || CASE last "
         "  WHEN 'ONE' THEN 'FIRST' WHEN 'TWO' THEN 'SECOND' WHEN 'THREE' THEN 'THIRD' "
         "  WHEN 'FIVE' THEN 'FIFTH' WHEN 'EIGHT' THEN 'EIGHTH' WHEN 'NINE' THEN 'NINTH' "
         "  WHEN 'TWELVE' THEN 'TWELFTH' "
         "  ELSE CASE WHEN right(last, 1) = 'Y' THEN left(last, -1) || 'IETH' ELSE last || 'TH' END END; "
         "END",
         "IMMUTABLE", "plpgsql"),
        # YEAR: two halves (NINETEEN FIFTY), unless the last two digits are
        # under 10 (TWO THOUSAND ONE).
        ("sqlingpl_spell_year", "y integer", "text",
         "SELECT CASE WHEN y % 100 >= 10 AND y >= 100"
         " THEN sqlingpl_spell(y / 100) || ' ' || sqlingpl_spell(y % 100) ELSE sqlingpl_spell(y) END",
         "IMMUTABLE"),
        # BAR_CHART (Oracle 26ai, 23.26.4): sql_functions._bar_chart is the
        # same rules in Python, checked against Oracle.  One body; the
        # overloads give Oracle's defaults -- 100, 0, 10 for a number, 1, 0, 1
        # for a BOOLEAN -- and tell an omitted symbol (the block characters)
        # from a NULL one (an error).
        ("sqlingpl_bar_chart", "v numeric, mx numeric, mn numeric, w numeric, sym text, has_sym boolean", "text",
         "DECLARE units numeric; full_ integer; e numeric; part integer; bar text; "
         "BEGIN "
         " IF w IS NULL THEN RAISE EXCEPTION 'ORA-60712: WIDTH value in BAR_CHART cannot be NULL.'; END IF; "
         " IF w < 1 OR w > 1000 THEN "
         "  RAISE EXCEPTION 'ORA-60714: WIDTH value in BAR_CHART function not between 1 and 1000.'; END IF; "
         " IF has_sym THEN "
         "  IF sym IS NULL OR sym = '' THEN "
         "   RAISE EXCEPTION 'ORA-60711: SYMBOL parameter in BAR_CHART function cannot be NULL'; END IF; "
         "  IF btrim(sym) = '' THEN "
         "   RAISE EXCEPTION 'ORA-60713: SYMBOL parameter in BAR_CHART function cannot be an empty string'; END IF; "
         "  IF char_length(sym) <> 1 THEN "
         "   RAISE EXCEPTION 'ORA-60708: SYMBOL parameter in BAR_CHART not a single character'; END IF; "
         " END IF; "
         " IF v IS NULL OR mx IS NULL OR mn IS NULL OR mx <= mn THEN RETURN NULL; END IF; "
         " units := greatest(0, least(1, (v - mn) / (mx - mn))) * w; "
         " IF has_sym THEN "
         "  bar := repeat(sym, floor(units + 0.5)::integer); "
         " ELSE "
         # whole blocks, then the rest to the nearest eighth -- none under one eighth
         "  full_ := floor(units)::integer; e := (units - full_) * 8; "
         "  part := CASE WHEN e >= 1 THEN floor(e + 0.5)::integer ELSE 0 END; "
         "  IF part = 8 THEN full_ := full_ + 1; part := 0; END IF; "
         "  bar := repeat(chr(9608), full_) || CASE WHEN part > 0 THEN chr(9616 - part) ELSE '' END; "
         " END IF; "
         " RETURN rpad(bar, greatest(char_length(bar), floor(w)::integer)); "
         "END",
         "IMMUTABLE", "plpgsql"),
        # LPAD / RPAD with Oracle's width: any number, truncated -- 10 - LEVEL is
        # numeric here, and Postgres's own take an integer ("function lpad(unknown,
        # numeric) does not exist").  A number as the string too: LPAD(id, 6, '0').
        # An integer width still goes to pg_catalog's.  0 or less is NULL, as in Oracle.
        ("lpad", "s text, n numeric", "text",
         "SELECT NULLIF(pg_catalog.lpad(s, trunc(n)::integer), '')", "IMMUTABLE"),
        ("lpad", "s text, n numeric, f text", "text",
         "SELECT NULLIF(pg_catalog.lpad(s, trunc(n)::integer, f), '')", "IMMUTABLE"),
        ("lpad", "s numeric, n numeric, f text DEFAULT ' '", "text",
         "SELECT NULLIF(pg_catalog.lpad(s::text, trunc(n)::integer, f), '')", "IMMUTABLE"),
        ("rpad", "s text, n numeric", "text",
         "SELECT NULLIF(pg_catalog.rpad(s, trunc(n)::integer), '')", "IMMUTABLE"),
        ("rpad", "s text, n numeric, f text", "text",
         "SELECT NULLIF(pg_catalog.rpad(s, trunc(n)::integer, f), '')", "IMMUTABLE"),
        ("rpad", "s numeric, n numeric, f text DEFAULT ' '", "text",
         "SELECT NULLIF(pg_catalog.rpad(s::text, trunc(n)::integer, f), '')", "IMMUTABLE"),
        ("bar_chart", "v numeric, mx numeric DEFAULT 100, mn numeric DEFAULT 0, w numeric DEFAULT 10", "text",
         "SELECT sqlingpl_bar_chart(v, mx, mn, w, NULL, false)", "IMMUTABLE"),
        ("bar_chart", "v numeric, mx numeric, mn numeric, w numeric, sym text", "text",
         "SELECT sqlingpl_bar_chart(v, mx, mn, w, sym, true)", "IMMUTABLE"),
        # BAR_CHART(NULL) and BAR_CHART('42') were ambiguous between the number
        # and BOOLEAN forms; an untyped literal takes text first, read as Oracle
        # reads it, as a number
        ("bar_chart", "v text, mx numeric DEFAULT 100, mn numeric DEFAULT 0, w numeric DEFAULT 10", "text",
         "SELECT sqlingpl_bar_chart(v::numeric, mx, mn, w, NULL, false)", "IMMUTABLE"),
        ("bar_chart", "v text, mx numeric, mn numeric, w numeric, sym text", "text",
         "SELECT sqlingpl_bar_chart(v::numeric, mx, mn, w, sym, true)", "IMMUTABLE"),
        ("bar_chart", "v boolean, mx numeric DEFAULT 1, mn numeric DEFAULT 0, w numeric DEFAULT 1", "text",
         "SELECT sqlingpl_bar_chart(v::integer, mx, mn, w, NULL, false)", "IMMUTABLE"),
        ("bar_chart", "v boolean, mx numeric, mn numeric, w numeric, sym text", "text",
         "SELECT sqlingpl_bar_chart(v::integer, mx, mn, w, sym, true)", "IMMUTABLE"),
        # DATEDIFF / DATEADD (Oracle 26ai, 23.26.1) -- modern_sql writes them as
        # these, the unit as a string; sql_functions._datediff / _dateadd are the
        # same rules in Python, checked against Oracle.  DATEDIFF counts the
        # unit's boundaries crossed (weeks start on Sunday); DATEADD rounds n
        # half away from zero, and + interval ends a month on its last day.
        ("sqlingpl_datediff", "unit text, a timestamp, b timestamp", "bigint",
         "DECLARE u text := upper(btrim(unit)); "
         "BEGIN "
         " IF unit IS NULL OR a IS NULL OR b IS NULL THEN RETURN NULL; END IF; "
         " IF u NOT IN ('YEAR', 'QUARTER', 'MONTH', 'WEEK', 'DAY', 'HOUR', 'MINUTE', 'SECOND', 'MILLISECOND', 'MICROSECOND', 'NANOSECOND') THEN "
         "  RAISE EXCEPTION 'ORA-03410: The time unit for DATEDIFF/TIMESTAMPDIFF or DATEADD is invalid.'; END IF; "
         " RETURN CASE u "
         "  WHEN 'YEAR' THEN extract(year FROM b) - extract(year FROM a) "
         "  WHEN 'QUARTER' THEN (extract(year FROM b) * 4 + extract(quarter FROM b)) "
         "   - (extract(year FROM a) * 4 + extract(quarter FROM a)) "
         "  WHEN 'MONTH' THEN (extract(year FROM b) * 12 + extract(month FROM b)) "
         "   - (extract(year FROM a) * 12 + extract(month FROM a)) "
         "  WHEN 'WEEK' THEN ((b::date - extract(dow FROM b)::integer) - (a::date - extract(dow FROM a)::integer)) / 7 "
         "  WHEN 'DAY' THEN b::date - a::date "
         "  WHEN 'HOUR' THEN floor(extract(epoch FROM b) / 3600) - floor(extract(epoch FROM a) / 3600) "
         "  WHEN 'MINUTE' THEN floor(extract(epoch FROM b) / 60) - floor(extract(epoch FROM a) / 60) "
         "  WHEN 'SECOND' THEN floor(extract(epoch FROM b)) - floor(extract(epoch FROM a)) "
         "  WHEN 'MILLISECOND' THEN floor(extract(epoch FROM b) * 1000) - floor(extract(epoch FROM a) * 1000) "
         "  WHEN 'MICROSECOND' THEN floor(extract(epoch FROM b) * 1000000) - floor(extract(epoch FROM a) * 1000000) "
         "  ELSE (extract(epoch FROM b) - extract(epoch FROM a)) * 1000000000 END; "
         "END",
         "IMMUTABLE", "plpgsql"),
        ("sqlingpl_dateadd", "unit text, n numeric, d timestamp", "timestamp",
         "DECLARE u text := upper(btrim(unit)); k bigint; "
         "BEGIN "
         " IF unit IS NULL OR n IS NULL OR d IS NULL THEN RETURN NULL; END IF; "
         " IF u NOT IN ('YEAR', 'QUARTER', 'MONTH', 'WEEK', 'DAY', 'HOUR', 'MINUTE', 'SECOND', 'MILLISECOND', 'MICROSECOND', 'NANOSECOND') THEN "
         "  RAISE EXCEPTION 'ORA-03410: The time unit for DATEDIFF/TIMESTAMPDIFF or DATEADD is invalid.'; END IF; "
         " k := round(n); "
         " RETURN CASE u "
         "  WHEN 'YEAR' THEN d + make_interval(months => (k * 12)::integer) "
         "  WHEN 'QUARTER' THEN d + make_interval(months => (k * 3)::integer) "
         "  WHEN 'MONTH' THEN d + make_interval(months => k::integer) "
         "  WHEN 'WEEK' THEN d + k * interval '7 days' "
         "  WHEN 'DAY' THEN d + k * interval '1 day' "
         "  WHEN 'HOUR' THEN d + k * interval '1 hour' "
         "  WHEN 'MINUTE' THEN d + k * interval '1 minute' "
         "  WHEN 'SECOND' THEN d + k * interval '1 second' "
         "  WHEN 'MILLISECOND' THEN d + k * interval '1 millisecond' "
         "  WHEN 'MICROSECOND' THEN d + k * interval '1 microsecond' "
         "  ELSE d + trunc(k / 1000.0) * interval '1 microsecond' END; "
         "END",
         "IMMUTABLE", "plpgsql"),
        # IS_UUID / UUID_TO_RAW / RAW_TO_UUID (23.9): 8-4-4-4-12 or 32 hex
        # digits, in braces or not; nil, max, or version 4/5/7 with the RFC
        # variant (sql_functions._uuid_digits)
        ("is_uuid", "s text", "boolean",
         "DECLARE h text; "
         "BEGIN "
         " IF s IS NULL THEN RETURN NULL; END IF; "
         " IF s !~ '^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{32})$' "
         "  AND s !~ '^[{]([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{32})[}]$' "
         " THEN RETURN false; END IF; "
         " h := lower(replace(btrim(s, '{}'), '-', '')); "
         " RETURN h = repeat('0', 32) OR h = repeat('f', 32) "
         "  OR (substr(h, 13, 1) IN ('4', '5', '7') AND substr(h, 17, 1) IN ('8', '9', 'a', 'b')); "
         "END",
         "IMMUTABLE", "plpgsql"),
        ("uuid_to_raw", "s text", "bytea",
         "BEGIN "
         " IF s IS NULL THEN RETURN NULL; END IF; "
         " IF NOT is_uuid(s) THEN RAISE EXCEPTION 'ORA-62432: % is not a valid UUID value.', s; END IF; "
         " RETURN decode(lower(replace(btrim(s, '{}'), '-', '')), 'hex'); "
         "END",
         "IMMUTABLE", "plpgsql"),
        ("raw_to_uuid", "r bytea", "text",
         "DECLARE h text := encode(r, 'hex'); "
         "BEGIN "
         " IF r IS NULL THEN RETURN NULL; END IF; "
         " IF length(r) <> 16 OR NOT is_uuid(h) THEN "
         "  RAISE EXCEPTION 'ORA-62432: % is not a valid UUID value.', upper(h); END IF; "
         " RETURN substr(h, 1, 8) || '-' || substr(h, 9, 4) || '-' || substr(h, 13, 4) || '-' "
         "  || substr(h, 17, 4) || '-' || substr(h, 21, 12); "
         "END",
         "IMMUTABLE", "plpgsql"),
        # CEIL / FLOOR of a date (23ai): the next midnight unless it is one; its midnight
        ("ceil", "d timestamp", "timestamp",
         "SELECT CASE WHEN d = date_trunc('day', d) THEN d ELSE date_trunc('day', d) + interval '1 day' END",
         "IMMUTABLE"),
        ("floor", "d timestamp", "timestamp",
         "SELECT date_trunc('day', d)", "IMMUTABLE"),
        # MONTHS_BETWEEN: Oracle's formula -- year and month diffs, a whole
        # number when the days of the month are the same or both are the
        # last day of their month (28-FEB-07 and 30-NOV-06 are 3), else the
        # remainder over a 31-day month, time of day included.
        ("months_between", "d1 timestamp, d2 timestamp", "numeric",
         "SELECT (EXTRACT(YEAR FROM d1) - EXTRACT(YEAR FROM d2)) * 12"
         " + (EXTRACT(MONTH FROM d1) - EXTRACT(MONTH FROM d2))"
         " + CASE WHEN EXTRACT(DAY FROM d1) = EXTRACT(DAY FROM d2)"
         " OR (d1::date = (date_trunc('month', d1) + interval '1 month - 1 day')::date"
         " AND d2::date = (date_trunc('month', d2) + interval '1 month - 1 day')::date)"
         " THEN 0"
         " ELSE ((EXTRACT(DAY FROM d1) - EXTRACT(DAY FROM d2)) * 86400"
         " + EXTRACT(EPOCH FROM d1::time) - EXTRACT(EPOCH FROM d2::time)) / (31.0 * 86400) END",
         "IMMUTABLE"),
        # LAST_DAY(d): last day of d's month, at d's time of day, as Oracle
        # keeps it.  ``month + 1 - 1 day`` is the standard idiom.
        ("last_day",       "d timestamp", "timestamp",
         "SELECT (date_trunc('month', d) + interval '1 month - 1 day'"
         " + (d - date_trunc('day', d)))::timestamp",
         "IMMUTABLE"),
        # ADD_MONTHS(d, n): shift d by n months.  + interval clamps Jan 31 +
        # 1 month to Feb 29; Oracle also takes a month's last day to the
        # last day of the target month (Feb 29 + 1 month is Mar 31).
        ("add_months",     "d timestamp, n integer", "timestamp",
         "SELECT CASE WHEN date_trunc('day', d) = date_trunc('month', d) + interval '1 month - 1 day'"
         " THEN (date_trunc('month', d + n * interval '1 month') + interval '1 month - 1 day'"
         " + (d - date_trunc('day', d)))::timestamp"
         " ELSE (d + n * interval '1 month')::timestamp END",
         "IMMUTABLE"),
        # NEXT_DAY(d, day): the next occurrence of the named day, strictly
        # after d.  ``day`` accepts a day name (MON, MONDAY, ...) or its
        # first three letters, case-insensitive.  ISO conventions:
        # Postgres's dow is 0=Sun, and Oracle's NEXT_DAY is strictly
        # ``> d`` so the formula adds 1..7 days rather than 0..6.
        ("next_day",       "d timestamp, day text", "timestamp",
         "SELECT (d + ("
         "  ((CASE upper(substring(day for 3)) "
         "      WHEN 'SUN' THEN 0 WHEN 'MON' THEN 1 WHEN 'TUE' THEN 2 "
         "      WHEN 'WED' THEN 3 WHEN 'THU' THEN 4 WHEN 'FRI' THEN 5 "
         "      WHEN 'SAT' THEN 6 ELSE 0 END) "
         "   - EXTRACT(DOW FROM d)::int + 6) % 7 + 1"
         ") * interval '1 day')::timestamp",
         "IMMUTABLE"),
        # Numeric overload: Oracle's day numbering is 1=Sunday .. 7=Saturday,
        # so ``target_dow = day_num - 1`` maps into Postgres's 0..6.  Same
        # ``strictly after'' rule as the named overload -- add 1..7 days.
        ("next_day",       "d timestamp, day_num integer", "timestamp",
         "SELECT (d + ("
         "  (((day_num - 1) - EXTRACT(DOW FROM d)::int + 6) % 7 + 1)"
         ") * interval '1 day')::timestamp",
         "IMMUTABLE"),

        # ------------------------------------------------------------------
        # Scalar, string and regex helpers Postgres lacks
        # ------------------------------------------------------------------

        # BITAND(a, b): Postgres has the ``&`` operator on integers but no
        # function of that name.  Casting to bigint matches Oracle's rule
        # that BITAND returns a signed integer of the machine's width.
        ("bitand",         "a bigint, b bigint", "bigint",
         "SELECT a & b", "IMMUTABLE"),

        # NANVL(a, b): when a is NaN, substitute b; otherwise return a.
        # Distinct from NVL / COALESCE (which only substitute for NULL).
        # Postgres NUMERIC does carry a NaN value; the compare is direct.
        ("nanvl",          "a numeric, b numeric", "numeric",
         "SELECT CASE WHEN a = 'NaN'::numeric THEN b ELSE a END",
         "IMMUTABLE"),

        # SYS_GUID(): a fresh identifier.  ``bare_functions`` already
        # rewrites the parenthesis-less spelling to gen_random_uuid();
        # this entry catches the parenthesised form callers write when
        # they want it to look like a normal call.
        ("sys_guid",       "", "text",
         "SELECT replace(gen_random_uuid()::text, '-', '')", "VOLATILE"),

        # LENGTHB(s): byte length of a string.  Postgres has octet_length
        # under the hood -- this just gives it the Oracle name.
        ("lengthb",        "s text", "integer",
         "SELECT octet_length(s)", "IMMUTABLE"),

        # LENGTH(n numeric): Oracle silently coerces LENGTH's argument
        # from NUMBER to TEXT so ``LENGTH(HomePhone)`` on a NUMBER(10)
        # column returns the digit count.  Postgres has LENGTH(text)
        # natively but not LENGTH(numeric), and a CHECK constraint of
        # the shape ``CHECK (LENGTH(HomePhone) = 10)`` fails to compile
        # on a numeric column.  The overload gives the same answer
        # Oracle does, taking the number's text spelling.
        ("length",         "n numeric", "integer",
         "SELECT length(n::text)", "IMMUTABLE"),

        # SUBSTRB(s, from[, count]): byte-indexed substring, decoded back
        # to text.  A cut landing mid-character keeps whatever whole
        # characters fit -- convert_from with ``ignore`` for the tail.
        # 1-based like Oracle; a negative start counts from the end.
        ("substrb",        "s text, p integer", "text",
         "SELECT convert_from(substring(convert_to(s, 'UTF8') "
         "FROM (CASE WHEN p < 0 THEN octet_length(s) + p + 1 "
         "           WHEN p = 0 THEN 1 ELSE p END)), 'UTF8')",
         "IMMUTABLE"),
        ("substrb",        "s text, p integer, n integer", "text",
         "SELECT convert_from(substring(convert_to(s, 'UTF8') "
         "FROM (CASE WHEN p < 0 THEN octet_length(s) + p + 1 "
         "           WHEN p = 0 THEN 1 ELSE p END) FOR n), 'UTF8')",
         "IMMUTABLE"),

        # VSIZE(v): an approximate storage size; for the SQL surface, byte
        # length of the text form matches what Oracle returns most often.
        ("vsize",          "v text", "integer",
         "SELECT octet_length(v)", "IMMUTABLE"),

        # INSTR extended overloads: (str, sub, start) and (str, sub, start,
        # occurrence).  The two-arg form was already installed above.
        # Written in PL/pgSQL so the loop for the ``occurrence`` argument
        # stays legible; a pure-SQL version would use recursive CTEs and
        # be much harder to change.
        ("instr",          "str text, sub text, start_pos integer",
         "integer",
         "DECLARE p integer; s integer; "
         "BEGIN "
         "  IF start_pos = 0 THEN start_pos := 1; END IF; "
         "  IF start_pos < 0 THEN "
         "    s := length(str) + start_pos + 1; "
         "    IF s < 1 THEN RETURN 0; END IF; "
         "    p := 0; "
         "    FOR i IN REVERSE s..1 LOOP "
         "      IF substring(str from i for length(sub)) = sub THEN "
         "        RETURN i; "
         "      END IF; "
         "    END LOOP; "
         "    RETURN 0; "
         "  END IF; "
         "  p := strpos(substring(str from start_pos), sub); "
         "  IF p = 0 THEN RETURN 0; END IF; "
         "  RETURN p + start_pos - 1; "
         "END",
         "IMMUTABLE", "plpgsql"),
        ("instr",          "str text, sub text, start_pos integer, "
         "occurrence integer", "integer",
         "DECLARE p integer := start_pos; found integer := 0; "
         "BEGIN "
         "  FOR i IN 1..occurrence LOOP "
         "    IF p > length(str) THEN RETURN 0; END IF; "
         "    found := strpos(substring(str from p), sub); "
         "    IF found = 0 THEN RETURN 0; END IF; "
         "    IF i = occurrence THEN RETURN found + p - 1; END IF; "
         "    p := found + p; "
         "  END LOOP; "
         "  RETURN 0; "
         "END",
         "IMMUTABLE", "plpgsql"),

        # A CLOB is text: TO_CLOB / TO_NCLOB only say so.
        ("to_clob",      "v text", "text", "SELECT v", "IMMUTABLE"),
        # BFILENAME: a BFILE here is the text DIRECTORY/file
        ("bfilename",    "d text, f text", "text", "SELECT d || '/' || f", "IMMUTABLE"),
        ("to_nclob",     "v text", "text", "SELECT v", "IMMUTABLE"),
        # TO_DATE / TO_TIMESTAMP with an Oracle mask.  Postgres's own parser
        # ignores RR -- '01-NOV-25' under 'DD-MON-RR' came out as 1 BC, with
        # no error, for every dated row of an export -- and has no X (the
        # radix character) or FF7-FF9.  Those become YY, '.' and US (six
        # digits, the most Postgres holds; extra fraction digits are cut).
        # RR then gets Oracle's century: a two-digit year falls in the
        # century that puts it within fifty years of today.
        # TO_TIMESTAMP_TZ: Postgres's to_timestamp reads TZH:TZM itself;
        # only the fraction (FF, at most six digits) needs Postgres's US.  A
        # region (TZR, 'America/New_York', a TZD after it) it does not read:
        # the date and time are read as UTC's wall clock, then placed in the
        # region with AT TIME ZONE.
        ("to_timestamp_tz", "v text, fmt text", "timestamptz",
         "DECLARE s text := v; m text := fmt; z text; "
         "BEGIN "
         "  IF v IS NULL OR fmt IS NULL THEN RETURN NULL; END IF; "
         "  s := regexp_replace(s, '([.,][0-9]{6})[0-9]+', '\\1'); "
         "  m := regexp_replace(regexp_replace(m, 'X(FF[0-9]?)', '.\\1', 'gi'), 'FF[0-9]?', 'US', 'gi'); "
         "  IF m ~* 'TZR' THEN "
         "    z := substring(s from '([A-Za-z][A-Za-z0-9_/+-]*)(\\s+[A-Z]{3,5})?\\s*$'); "
         "    s := regexp_replace(s, '\\s*[A-Za-z][A-Za-z0-9_/+-]*(\\s+[A-Z]{3,5})?\\s*$', ''); "
         "    m := regexp_replace(m, '\\s*TZR(\\s+TZD)?\\s*$', '', 'i'); "
         "    RETURN (pg_catalog.to_timestamp(s || ' +00', m || ' TZH') AT TIME ZONE 'UTC') AT TIME ZONE z; "
         "  END IF; "
         "  RETURN pg_catalog.to_timestamp(s, m); "
         "END", "STABLE", "plpgsql"),
        ("sqlingpl_to_timestamp", "v text, fmt text", "timestamp",
         "DECLARE m text := fmt; s text := v; r timestamp; rr boolean := false; rrrr boolean := false; "
         "  yy integer; now_year integer; century integer; "
         "BEGIN "
         "  IF v IS NULL OR fmt IS NULL THEN RETURN NULL; END IF; "
         "  m := regexp_replace(m, 'X(FF[0-9]?)', '.\\1', 'gi'); "
         "  IF m ~* 'FF[0-9]?' THEN "
         "    m := regexp_replace(m, 'FF[0-9]?', 'US', 'gi'); "
         "    s := regexp_replace(s, '([.,][0-9]{6})[0-9]+', '\\1'); "
         "  END IF; "
         "  IF m ~* 'RRRR' THEN m := regexp_replace(m, 'RRRR', 'YYYY', 'gi'); rrrr := true; "
         "  ELSIF m ~* 'RR' THEN m := regexp_replace(m, 'RR', 'YY', 'gi'); rr := true; "
         "  END IF; "
         "  r := pg_catalog.to_timestamp(s, m)::timestamp; "
         # RRRR given two digits reads them as RR does: '15-01-49' is 2049
         "  IF rrrr AND extract(year FROM r) < 100 THEN rr := true; END IF; "
         "  IF rr THEN "
         "    yy := extract(year FROM r)::integer % 100; "
         "    now_year := extract(year FROM current_date)::integer; "
         "    century := now_year / 100; "
         "    IF now_year % 100 < 50 AND yy >= 50 THEN century := century - 1; "
         "    ELSIF now_year % 100 >= 50 AND yy < 50 THEN century := century + 1; END IF; "
         "    r := r + make_interval(years => century * 100 + yy - extract(year FROM r)::integer); "
         "  END IF; "
         "  RETURN r; "
         "END",
         "STABLE", "plpgsql"),

        # Oracle Text's CONTAINS, as rewritten by oracle_text.rewrite_contains.
        ("sqlingpl_contains", "doc text, q text", "integer",
         _oracle_text.POSTGRES_BODY, "IMMUTABLE", "plpgsql"),

        # REGEXP_LIKE(str, pat[, flags]): Postgres has ``~`` for
        # case-sensitive and ``~*`` for case-insensitive.  Oracle's flags
        # string carries 'i' for case-insensitive; anything else falls
        # through to the case-sensitive branch.
        ("regexp_like",    "str text, pat text", "boolean",
         "SELECT str ~ pat", "IMMUTABLE"),
        ("regexp_like",    "str text, pat text, flags text", "boolean",
         "SELECT CASE WHEN position('i' in flags) > 0 THEN str ~* pat "
         "ELSE str ~ pat END", "IMMUTABLE"),

        # REGEXP_INSTR(str, pat): 1-based position of the first match, 0
        # when none.
        ("regexp_instr",   "str text, pat text", "integer",
         "SELECT COALESCE(position((regexp_match(str, pat))[1] IN str), 0)",
         "IMMUTABLE"),

        # REGEXP_COUNT(str, pat): how many times ``pat`` matches ``str``.
        ("regexp_count",   "str text, pat text", "integer",
         "SELECT (SELECT count(*)::integer "
         " FROM regexp_matches(str, pat, 'g'))", "IMMUTABLE"),

        # REGEXP_SUBSTR: Postgres has this natively as of 15.  Not
        # re-declared here so a caller reaches the engine's own version.

        # REMAINDER(a, b): Oracle's IEEE remainder -- half-to-even rounding
        # of the quotient rather than the truncation MOD does.
        ("remainder",      "a numeric, b numeric", "numeric",
         "SELECT a - round(a / b) * b", "IMMUTABLE"),

        # ORA_HASH(v[, buckets]): a stable hash of the value, bucketed.
        # Reproduces Oracle's contract (same input -> same bucket) rather
        # than its exact numbers, which are not documented and not
        # portable to any other engine either.
        ("ora_hash",       "v text", "bigint",
         "SELECT (('x' || substring(md5(coalesce(v, '')) FOR 8))"
         "::bit(32)::bigint & 4294967295)", "IMMUTABLE"),
        ("ora_hash",       "v text, buckets bigint", "bigint",
         "SELECT (('x' || substring(md5(coalesce(v, '')) FOR 8))"
         "::bit(32)::bigint & 4294967295) % (buckets + 1)", "IMMUTABLE"),

        # UTL_RAW.CAST_TO_RAW(text) -> bytea: Oracle's convert-string-to-RAW,
        # universal in BLOB-populating INSERTs on export dumps.  Postgres has
        # no implicit text-to-bytea; convert_to with UTF-8 keeps the bytes
        # intact.  The dot-form is folded into this flat spelling by the
        # ``utl_raw`` rewrite in SqlEngine.
        ("utl_raw_cast_to_raw", "s text", "bytea",
         "SELECT convert_to(s, 'UTF8')", "IMMUTABLE"),

        # sqlingpl_session_user(): the schema name sqlingpl treats as the
        # current user.  On SQLite this is a Python callback that reads
        # live state; Postgres has no such hook, so it reads a session-
        # local custom GUC that sqlingpl SET at connect time and after
        # every ALTER SESSION SET CURRENT_SCHEMA.  Fallback to
        # ``WEB_USER`` is a known literal so the dictionary views that
        # use this expression still install on a fresh session before
        # anyone has configured the user.
        ("sqlingpl_session_user", "", "text",
         "SELECT UPPER(COALESCE("
         "current_setting('sqlingpl.session_user', true), 'WEB_USER'))",
         "STABLE"),

        # TO_CHAR(x) with no format.  Postgres has only the two-argument
        # forms, so TO_CHAR(n) failed with "function to_char(numeric) does
        # not exist".  One overload per type, as Oracle decides by the
        # argument: a number as its shortest text (12.50 -> 12.5), a date in
        # the default YYYY-MM-DD (formats.DEFAULT_DATE_FORMAT), text as is --
        # the same answers sqlingpl gives on SQLite.  Postgres's own two-
        # argument to_char is untouched: these are one-argument only.
        ("to_char", "n numeric", "text",
         "SELECT CASE WHEN position('.' in n::text) > 0 "
         "THEN rtrim(rtrim(n::text, '0'), '.') ELSE n::text END", "IMMUTABLE"),
        ("to_char", "n double precision", "text",
         "SELECT to_char(n::numeric)", "IMMUTABLE"),
        ("to_char", "n real", "text",
         "SELECT to_char(n::numeric)", "IMMUTABLE"),
        ("to_char", "d date", "text",
         "SELECT to_char(d, 'YYYY-MM-DD')", "IMMUTABLE"),
        ("to_char", "t timestamp", "text",
         "SELECT to_char(t, 'YYYY-MM-DD')", "IMMUTABLE"),
        ("to_char", "t timestamptz", "text",
         "SELECT to_char(t, 'YYYY-MM-DD')", "STABLE"),
        ("to_char", "s text", "text", "SELECT s", "IMMUTABLE"),

        # SYS_CONTEXT(namespace, attribute): the few USERENV attributes
        # that carry over to a single-user session on any engine.
        ("sys_context",    "ns text, attr text", "text",
         "SELECT CASE WHEN upper(ns) = 'USERENV' THEN "
         "  CASE upper(attr) "
         "    WHEN 'SESSION_USER' THEN current_user "
         "    WHEN 'CURRENT_USER' THEN current_user "
         "    WHEN 'CURRENT_SCHEMA' THEN current_schema() "
         "    WHEN 'SESSION_SCHEMA' THEN current_schema() "
         "    WHEN 'DB_NAME' THEN current_database() "
         "    WHEN 'DB_UNIQUE_NAME' THEN current_database() "
         "    WHEN 'SERVER_HOST' THEN coalesce(inet_server_addr()::text, '') "
         "    WHEN 'LANGUAGE' THEN 'AMERICAN_AMERICA.AL32UTF8' "
         "    ELSE NULL END "
         "  ELSE NULL END", "STABLE"),
    ]

    #: Postgres' own default search_path, which means the session has not
    #: been told where to put anything.
    DEFAULT_SEARCH_PATH = ('"$user", public', '$user, public')

    @classmethod
    def system_search_path(cls, connection, system):
        """What the search_path should be once the system schema is on it.

        An adopted connection may arrive with a schema of its own -- a host
        application isolating one tenant, or one visitor, from another -- and
        that schema has to stay first or every table the host then creates
        lands in whatever is. Overwriting the path with ``public, sqlingpl_sys``
        is why formsrt's per-workspace schemas were silently ignored: two
        sessions on one database both wrote into public.

        A session still on Postgres' own default has said nothing, so it keeps
        what this always did.
        """
        try:
            current = str(connection.execute(
                "SHOW search_path").fetchone()[0]).strip()
        except Exception:
            current = ""
        if not current or current in cls.DEFAULT_SEARCH_PATH:
            return "public, %s" % system
        parts = [p.strip() for p in current.split(",") if p.strip()]
        bare = [p.strip('"') for p in parts]
        if "public" not in bare:
            parts.append("public")
        if system not in bare:
            parts.append(system)
        return ", ".join(parts)

    def attach_system(self, engine):
        """No ATTACH DATABASE on Postgres; the interpreter's tables live
        in a dedicated schema (``sqlingpl_sys``) accessible via search_path.
        Same shape as DuckDB.

        The system schema is added to the session's search_path rather than
        replacing it: where the host's tables go is the host's business.
        """
        from .sql_engine import SYSTEM_SCHEMA
        try:
            engine.connection.execute(
                "CREATE SCHEMA IF NOT EXISTS %s" % SYSTEM_SCHEMA)
            engine.connection.execute(
                "SET search_path = %s" % self.system_search_path(
                    engine.connection, SYSTEM_SCHEMA))
            engine.connection.commit()
        except Exception:
            engine.system = ""
            return
        engine.system = SYSTEM_SCHEMA + "."
        self._install_domains(engine, SYSTEM_SCHEMA)
        self._install_functions(engine, SYSTEM_SCHEMA)
        engine._create_dual()

    def _install_functions(self, engine, schema):
        """Install the Oracle SQL functions Postgres lacks.

        CREATE OR REPLACE FUNCTION is idempotent -- calling attach_system on
        a database that already has them just re-declares the same body.
        Each installs on its own so a single failure (a missing extension,
        a Postgres version that shifted a signature) does not skip the rest.

        An entry with five fields uses LANGUAGE SQL; a six-field entry
        names its own language ('plpgsql' for the branchy ones that need
        DECLARE / IF / RETURN).
        """
        for entry in self._POSTGRES_FUNCTIONS:
            if len(entry) == 6:
                name, signature, returns, body, volatility, language = entry
            else:
                name, signature, returns, body, volatility = entry
                language = "SQL"
            sql = ("CREATE OR REPLACE FUNCTION %s.%s(%s) RETURNS %s "
                   "LANGUAGE %s %s AS $body$ %s $body$"
                   % (schema, name, signature, returns, language,
                      volatility, body))
            try:
                engine.connection.execute(sql)
            except Exception:
                try:
                    engine.connection.rollback()
                except Exception:
                    pass

    def _install_domains(self, engine, schema):
        """Idempotent CREATE DOMAIN pass for every Oracle scalar Postgres
        does not know natively.  Failures are silent -- a reconnect to a
        database where the domain already exists is the usual case, and
        a genuine error will surface at the CREATE TABLE that names the
        type anyway."""
        for name, target in self._POSTGRES_DOMAINS:
            try:
                engine.connection.execute(
                    "CREATE DOMAIN %s.%s AS %s" % (schema, name, target))
            except Exception:
                # Already defined, permission denied, or the base type is
                # missing.  Same fallback as DuckDB's alias installer: the
                # calling DDL will complain if the domain really is absent.
                try:
                    engine.connection.rollback()
                except Exception:
                    pass

    def attached_names(self, engine):
        try:
            rows = engine.connection.execute(
                "SELECT schema_name FROM information_schema.schemata "
                "WHERE schema_name NOT IN "
                "  ('information_schema', 'pg_catalog', 'pg_toast')"
            ).fetchall()
            return [row[0] for row in rows]
        except Exception:
            return []

    def create_schema(self, engine, name):
        try:
            engine.connection.execute(
                "CREATE SCHEMA IF NOT EXISTS %s" % name)
            engine.register_schema(name, "")
            # Postgres's search_path has sqlingpl_sys on it (where
            # attach_system put the one DUAL), so unqualified
            # ``SELECT ... FROM dual`` already resolves there from any
            # schema -- including the new one we just created.  A
            # per-schema DUAL would duplicate that for no gain beyond
            # supporting the odd ``hr.dual`` qualified read, which is
            # not Oracle-idiomatic anyway.
            engine.invalidate_schema_cache()
            engine.created_schemas.append(name.upper())
            return True
        except Exception:
            return False

    # -- Introspection ------------------------------------------------

    @staticmethod
    def _which_table(table):
        """WHERE text and binds picking out one table's rows in
        information_schema: its own schema when the name is qualified, else
        the schema Postgres itself would find it in through search_path.

        Matching on the bare name alone took every schema's table of that name
        at once -- once two schemas had APP_CLASS (the table, and a synonym's
        view), an INSERT rebuilt from the column list named each column twice.
        """
        schema, _, bare = table.rpartition(".")
        bare = bare.strip('"')
        if schema:
            return ("lower(table_name) = lower(%s) AND lower(table_schema) = lower(%s)",
                    [bare, schema.strip('"')])
        quoted = '"%s"' % bare.lower().replace('"', '""')
        return ("lower(table_name) = lower(%s) AND table_schema = "
                "(SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE c.oid = to_regclass(%s))", [bare, quoted])

    @staticmethod
    def _table_schema(engine, table):
        """The schema a table name means: its qualifier, else the one Postgres
        finds it in through search_path; None when there is no such table."""
        schema, _, bare = table.rpartition(".")
        if schema:
            return schema.strip('"').lower()
        try:
            row = engine.connection.execute(
                "SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE c.oid = to_regclass(%s)",
                ['"%s"' % bare.strip('"').lower().replace('"', '""')]).fetchone()
            return row[0] if row else None
        except Exception:
            return None

    def table_columns(self, engine, table):
        where, params = self._which_table(table)
        try:
            rows = engine.connection.execute(
                "SELECT column_name FROM information_schema.columns WHERE " + where,
                params).fetchall()
            return {row[0].upper() for row in rows}
        except Exception:
            return set()

    def table_column_list(self, engine, table):
        where, params = self._which_table(table)
        try:
            sql = ("SELECT column_name, data_type"
                   " FROM information_schema.columns WHERE " + where)
            rows = engine.connection.execute(
                sql + " ORDER BY ordinal_position", params).fetchall()
            return [(row[0], row[1]) for row in rows]
        except Exception:
            return []

    def sequence_exists(self, engine, name):
        schema, _, bare = name.rpartition(".")
        try:
            sql = ("SELECT 1 FROM information_schema.sequences "
                   "WHERE lower(sequence_name) = lower(%s)")
            params = [bare]
            if schema:
                sql += " AND lower(sequence_schema) = lower(%s)"
                params.append(schema)
            return bool(engine.connection.execute(sql, params).fetchall())
        except Exception:
            return False

    def object_kind(self, engine, name):
        where, params = self._which_table(name)
        try:
            sql = "SELECT table_type FROM information_schema.tables WHERE " + where
            rows = engine.connection.execute(sql, params).fetchall()
            if not rows:
                return None
            return "VIEW" if "VIEW" in rows[0][0].upper() else "TABLE"
        except Exception:
            return None

    def table_description(self, engine, table):
        where, params = self._which_table(table)
        bare = table.rpartition(".")[2].strip('"')
        try:
            sql = ("SELECT column_name, data_type, is_nullable, column_default"
                   " FROM information_schema.columns WHERE " + where)
            rows = engine.connection.execute(
                sql + " ORDER BY ordinal_position", params).fetchall()
        except Exception:
            return []
        keys = set()
        schema = self._table_schema(engine, table)
        try:
            for row in engine.connection.execute(
                    "SELECT column_name FROM information_schema.key_column_usage"
                    " WHERE lower(table_name) = lower(%s) AND table_schema = %s"
                    " AND constraint_name IN ("
                    "  SELECT constraint_name FROM"
                    "   information_schema.table_constraints"
                    "   WHERE constraint_type = 'PRIMARY KEY'"
                    "   AND lower(table_name) = lower(%s) AND table_schema = %s)",
                    (bare, schema, bare, schema)).fetchall():
                keys.add(row[0].upper())
        except Exception:
            pass
        return [{
            "name": name,
            "type": declared or "",
            "nullable": (nullable or "").upper() == "YES"
                        and name.upper() not in keys,
            "primary_key": name.upper() in keys,
            "default": default,
        } for name, declared, nullable, default in rows]

    def table_constraints(self, engine, table):
        bare = table.rpartition(".")[2].strip('"')
        schema = self._table_schema(engine, table)
        try:
            rows = engine.connection.execute(
                "SELECT tc.constraint_type, "
                "       string_agg(kcu.column_name, ',' "
                "                  ORDER BY kcu.ordinal_position) "
                "FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu "
                "  ON tc.constraint_name = kcu.constraint_name "
                " AND tc.constraint_schema = kcu.constraint_schema "
                " AND tc.table_name = kcu.table_name "
                " AND tc.table_schema = kcu.table_schema "
                "WHERE lower(tc.table_name) = lower(%s) AND tc.table_schema = %s "
                "  AND tc.constraint_type <> 'CHECK' "
                "GROUP BY tc.constraint_type, tc.constraint_name",
                (bare, schema)).fetchall()
            return [(kind, ", ".join(cols.split(","))) for kind, cols in rows]
        except Exception:
            return []

    def table_indexes(self, engine, table):
        bare = table.rpartition(".")[2].strip('"')
        schema = self._table_schema(engine, table)
        try:
            rows = engine.connection.execute(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE lower(tablename) = lower(%s) AND schemaname = %s",
                (bare, schema)).fetchall()
            out = []
            for name, ddl in rows:
                unique = "UNIQUE" in (ddl or "").upper()
                # Column list: strip everything before/after the parens.
                cols = ""
                if ddl and "(" in ddl and ")" in ddl:
                    cols = ddl[ddl.index("(") + 1: ddl.rindex(")")].strip()
                out.append((name, unique, cols))
            return out
        except Exception:
            return []

    def table_names(self, engine):
        try:
            rows = engine.connection.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema NOT IN "
                "  ('information_schema', 'pg_catalog', 'pg_toast')"
            ).fetchall()
            return [row[0] for row in rows]
        except Exception:
            return []

    # -- DDL introspection for rebuild --------------------------------

    def table_ddl(self, engine, table):
        # Postgres doesn't keep raw CREATE TABLE text -- it has to be
        # reconstructed. pg_get_tabledef isn't standard; we synthesise
        # from information_schema for the MODIFY rebuild path.
        bare = table.rpartition(".")[2]
        cols = self.table_column_list(engine, table)
        if not cols:
            return None
        parts = ['"%s" %s' % (name, declared) for name, declared in cols]
        return 'CREATE TABLE "%s" (%s)' % (bare, ", ".join(parts))

    def table_column_names_ordered(self, engine, table):
        where, params = self._which_table(table)
        try:
            rows = engine.connection.execute(
                "SELECT column_name FROM information_schema.columns WHERE " + where +
                " ORDER BY ordinal_position", params).fetchall()
            return [row[0] for row in rows]
        except Exception:
            return []

    def table_extras(self, engine, table):
        # Indexes to drop before an ALTER MODIFY and restore after.
        # Must skip any index that backs a constraint (PK, UNIQUE):
        # Postgres won't let DROP INDEX touch one, and the constraint
        # keeps enforcing the row shape through the modify anyway, so
        # there's nothing to drop and put back.  The NOT EXISTS
        # subselect reads pg_constraint.conindid -- the backing index
        # of every constraint -- and filters each match out.
        bare = table.rpartition(".")[2].strip('"')
        schema = self._table_schema(engine, table)
        try:
            rows = engine.connection.execute(
                "SELECT i.indexname, i.indexdef FROM pg_indexes i "
                "WHERE lower(i.tablename) = lower(%s) AND i.schemaname = %s "
                "  AND NOT EXISTS ("
                "    SELECT 1 FROM pg_constraint c "
                "    JOIN pg_class ic ON ic.oid = c.conindid "
                "    WHERE ic.relname = i.indexname "
                "      AND ic.relnamespace = i.schemaname::regnamespace"
                "  )",
                (bare, schema)).fetchall()
            return [(name, ddl) for name, ddl in rows if ddl]
        except Exception:
            return []


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# pgLite (browser via Pyodide)
# ---------------------------------------------------------------------------

class PgLiteAdapter(PostgresAdapter):
    """PostgreSQL semantics via pgLite -- Postgres compiled to WASM.

    pgLite is a WASM build of Postgres for browsers and Node. It talks
    the same SQL, so every capability flag and rewrite from
    ``PostgresAdapter`` carries over. What differs is the driver:
    pgLite's JS API is asynchronous (``db.query`` returns a Promise),
    and sqlingpl's engine methods are synchronous. This adapter routes
    every call through a ``bridge`` object whose contract is "give me
    sync results from these pgLite calls."

    Two bridge implementations ship (see ``sqlingpl.pglite_bridge``):

    - ``MockBridge`` -- an in-Python fake used by the unit tests, so the
      adapter can be exercised without a browser.
    - ``PyodideBridge`` -- wraps a live JS pgLite instance via Pyodide's
      ``pyodide.ffi.run_sync``. Used by the playground page; requires
      the calling Python code to run in a Pyodide Web Worker set up to
      block on Promises.

    The bridge is passed in as ``engine.database`` (a Python object,
    not a string). ``open()`` recognises it and stashes it on the
    connection slot.

    Placeholders: sqlingpl builds SQL with ``?``. Postgres wants ``$1,
    $2, ...`` (its native positional syntax). This adapter overrides the
    ``PostgresAdapter`` translator to emit those instead of ``%s``, so
    the bridge can pass the SQL straight into pgLite without further
    rewriting.
    """

    name = "pglite"
    label = "PGlite"
    file_backed = False

    def to_decimal_param(self, value):
        """pgLite's JS driver has no Decimal type: a Python ``Decimal``
        crossing the Pyodide bridge arrives at pgLite as a stringified
        proxy, and Postgres then infers the bind as ``text`` -- an
        ``INSERT`` into an ``integer`` column then fails with
        ``column is of type integer but expression is of type text``.
        Collapse integer-valued Decimals to ``int`` and the rest to
        ``float`` before the bridge serialises them, so pgLite sees
        numeric parameters it can infer.
        """
        from .types import normalize_number
        normalized = normalize_number(value)
        if normalized == normalized.to_integral_value():
            try:
                return int(normalized)
            except (ValueError, OverflowError):
                return float(normalized)
        try:
            return float(normalized)
        except (ValueError, OverflowError):
            return str(normalized)

    def _import(self):
        # No driver to import -- the bridge is what talks to pgLite.
        # The caller supplies it; we never reach a real ``psycopg`` here.
        raise errors.PlsqlError(
            -12154,
            "pglite has no client driver -- pass a bridge object as the "
            "database argument. See sqlingpl.pglite_bridge for details.")

    def open(self, engine: "SqlEngine") -> None:
        bridge = engine.database
        if bridge is None or isinstance(bridge, str):
            raise errors.PlsqlError(
                -12154,
                "pglite engine expects a bridge object as ``database``; "
                "got %r" % (bridge,))
        # The bridge stands in for the driver connection. Everything else
        # on the engine reads it as ``engine.connection``; the cursor is
        # unused because pgLite has no cursor concept in its JS API.
        engine.connection = bridge
        engine.cursor = None
        engine.attach_system()

    def adopt(self, engine: "SqlEngine", connection) -> None:
        # "Adopt" is the same as open: the bridge object is the connection.
        engine.connection = connection
        engine.cursor = None
        engine.attach_system()

    def engine_version(self, engine: "SqlEngine") -> str:
        try:
            result = engine.connection.query("SHOW server_version", [])
            if result and result.get("rows"):
                return str(result["rows"][0][0])
        except Exception:
            pass
        return "pglite"

    # -- Placeholder rewrite -----------------------------------------
    #
    # Override PostgresAdapter's ``?`` -> ``%s`` pass. pgLite is
    # Postgres, so it wants native ``$1, $2, ...`` positional
    # parameters. No % escaping is needed because pgLite's JS API
    # takes params separately -- there's no format-string layer.

    @staticmethod
    def _translate_placeholders(sql: str, has_params: bool) -> str:
        out = []
        i = 0
        n = len(sql)
        position = 0
        while i < n:
            ch = sql[i]
            if ch == "'" or ch == '"':
                quote = ch
                out.append(ch)
                i += 1
                while i < n:
                    if sql[i] == quote:
                        if i + 1 < n and sql[i + 1] == quote:
                            out.append(sql[i]); out.append(sql[i + 1])
                            i += 2
                            continue
                        out.append(sql[i])
                        i += 1
                        break
                    out.append(sql[i])
                    i += 1
                continue
            if ch == "?":
                position += 1
                out.append("$%d" % position)
                i += 1
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    # -- Execution ---------------------------------------------------

    @staticmethod
    def _inline_scalar_binds(sql, params):
        """Replace ``?`` placeholders whose value is a plain scalar
        (None, bool, int, float, Decimal, or a short str) with the
        literal in SQL, and drop that value from the params list.
        pgLite's JS driver has no channel for parameter type OIDs, so
        a ``COALESCE($int, $null)`` reaches the server with both
        sides as unknown and the whole expression collapses to
        ``text`` -- which then conflicts with an integer column.
        Inlining short literals steps around pgLite's weak inference
        without losing precision on strings long enough to warrant a
        bind (e.g. a JSON document); anything untyped or large stays
        in the parameter list.
        """
        if not params:
            return sql, params
        out = []
        kept = []
        i = 0
        n = len(sql)
        idx = 0
        plist = list(params)
        while i < n:
            ch = sql[i]
            if ch == "'" or ch == '"':
                quote = ch
                out.append(ch)
                i += 1
                while i < n:
                    if sql[i] == quote:
                        if i + 1 < n and sql[i + 1] == quote:
                            out.append(sql[i]); out.append(sql[i + 1])
                            i += 2
                            continue
                        out.append(sql[i])
                        i += 1
                        break
                    out.append(sql[i])
                    i += 1
                continue
            if ch == "?":
                if idx < len(plist):
                    v = plist[idx]
                    literal = _as_sql_literal(v)
                    if literal is not None:
                        out.append(literal)
                    else:
                        out.append("?")
                        kept.append(v)
                else:
                    out.append("?")
                idx += 1
                i += 1
                continue
            out.append(ch)
            i += 1
        while idx < len(plist):
            kept.append(plist[idx])
            idx += 1
        return "".join(out), kept

    # Back-compat alias; one old caller may still reference the old name.
    _inline_null_binds = _inline_scalar_binds

    def execute_statement(self, engine, sql, params, fetch):
        sql, params = self._inline_scalar_binds(sql, params)
        translated = self._translate_placeholders(sql, bool(params))
        result = engine.connection.query(translated, list(params or []))
        if fetch:
            columns, rows = self._result_rows(result)
            return columns, rows, len(rows)
        rowcount = int(result.get("affectedRows") or 0)
        return None, None, rowcount

    def execute_many(self, engine, sql, rows):
        # pgLite has no native executemany yet; loop one row at a time.
        # Wrapped in a transaction by the caller (SqlEngine._begin_if_needed).
        # Each row can carry a different NULL mask, so inline + translate
        # per row rather than once outside the loop.
        for row in rows:
            per_sql, per_params = self._inline_scalar_binds(sql, row)
            translated = self._translate_placeholders(per_sql, True)
            engine.connection.query(translated, list(per_params))
        return len(rows)

    def open_cursor(self, engine, sql, params):
        sql, params = self._inline_scalar_binds(sql, params)
        translated = self._translate_placeholders(sql, bool(params))
        result = engine.connection.query(translated, list(params or []))
        columns, rows = self._result_rows(result)
        return columns, iter(rows)

    # pgLite hands NUMERIC (and so every NUMBER column, a domain over it) back
    # as text -- '99.5' -- where psycopg gives a Decimal. A string in a record
    # field then behaves as one: TO_CHAR(p.price, 'FM$9,990.00') returned
    # '99.5', since TO_CHAR of a character value is the value itself. The
    # field's type says which strings are numbers.
    _NUMERIC_OIDS = {1700: Decimal, 20: int, 21: int, 23: int}

    def _result_rows(self, result):
        from .sql_engine import _from_db
        fields = result.get("fields") or []
        columns = [f.get("name") if isinstance(f, dict) else str(f)
                   for f in fields]
        kinds = [self._NUMERIC_OIDS.get(f.get("dataTypeID")) if isinstance(f, dict) else None
                 for f in fields]

        def value(v, kind):
            if kind is not None and isinstance(v, str):
                try:
                    v = kind(v)
                except (ValueError, ArithmeticError):
                    pass
            return _from_db(v)

        rows = [tuple(value(v, kinds[i] if i < len(kinds) else None)
                      for i, v in enumerate(row))
                for row in (result.get("rows") or [])]
        return columns, rows

    # -- Catalog / introspection -------------------------------------
    #
    # Everything below reuses PostgresAdapter's SQL against
    # information_schema and pg_indexes -- pgLite carries them intact.
    # The only override needed is attach_system, because pgLite does
    # not persist connection settings the same way (each ``query()``
    # is effectively its own session); ``search_path`` set via ``SET``
    # is remembered for the life of the JS PGlite instance, so the
    # PostgresAdapter version works fine.
    #
    # No additional overrides needed for the introspection methods.

    def attach_system(self, engine):
        """Use pgLite's ``exec()`` (multi-statement, no params) for the
        setup DDL so a driver that keeps parameters strictly separate
        from statement text does not stumble on our schema-name string
        interpolation."""
        from .sql_engine import SYSTEM_SCHEMA
        try:
            engine.connection.exec(
                "CREATE SCHEMA IF NOT EXISTS %s;"
                "SET search_path = public, %s"
                % (SYSTEM_SCHEMA, SYSTEM_SCHEMA))
        except Exception:
            engine.system = ""
            return
        engine.system = SYSTEM_SCHEMA + "."
        # Bare Oracle type names -- see PostgresAdapter._install_domains.
        # Overridden attach_system needs to call this too, or a browser
        # session starts without the domains and CREATE TABLE t (x NUMBER)
        # fails with "type number does not exist".
        self._install_domains(engine, SYSTEM_SCHEMA)
        self._install_functions(engine, SYSTEM_SCHEMA)
        engine._create_dual()


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_ADAPTERS = {
    "sqlite": SqliteAdapter,
    "duckdb": DuckdbAdapter,
    "postgres": PostgresAdapter,
    # Common aliases -- one adapter with two names lets a caller write
    # engine="postgresql" and reach the same implementation.
    "postgresql": PostgresAdapter,
    "pg": PostgresAdapter,
    "pglite": PgLiteAdapter,
}

from .mariadb import MariaDbAdapter                     # noqa: E402

_ADAPTERS["mariadb"] = MariaDbAdapter
_ADAPTERS["mysql"] = MariaDbAdapter

from .oracle import OracleAdapter                      # noqa: E402

_ADAPTERS["oracle"] = OracleAdapter
_ADAPTERS["ora"] = OracleAdapter


def for_name(name: str) -> EngineAdapter:
    """Return an adapter instance for the engine string.

    Unknown names fall back to SqliteAdapter -- SQLite is the default and
    always works. A caller that spelt the engine wrong sees SQLite behaviour
    rather than a hard error, matching how ``SqlEngine`` used to swallow the
    condition when its ``engine`` attribute was set from a stray string.
    """
    cls = _ADAPTERS.get((name or "").lower(), SqliteAdapter)
    return cls()


def register_adapter(name: str, adapter_cls) -> None:
    """Add a custom adapter class under ``name``. Used by tests and by
    hosts that want to plug in their own dialect."""
    _ADAPTERS[name.lower()] = adapter_cls


_SESSION_COPY_HEAD = re.compile(
    r'^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[^(]+\(', re.IGNORECASE)


def _session_copy_ddl(create_sql, head):
    """A table's own CREATE TABLE text, made to create ``head``'s table."""
    return _SESSION_COPY_HEAD.sub(lambda m: head, create_sql, count=1).rstrip().rstrip(";")
