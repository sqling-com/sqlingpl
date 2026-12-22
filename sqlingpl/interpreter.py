"""The tree-walking evaluator.

Unlike DbBasic -- which parses and executes in one pass over a token list,
jumping a cursor index around for control flow -- this walks an AST and uses
Python's own call stack and exceptions.  That choice is what makes PL/SQL's
harder features fall out naturally:

* an ``EXCEPTION`` block is a ``try/except`` around a statement list, so a
  condition raised three subprograms deep propagates to the right handler
  without any unwinding bookkeeping;
* a recursive function is a recursive Python call, with a real frame per
  invocation instead of DbBasic's save-and-restore-globals scheme;
* a package compiles once and is invoked many times from any scope.

Name resolution is done here rather than in the parser, because PL/SQL is
genuinely ambiguous until the symbol table is known: ``t(1)`` is a function call
or a collection subscript depending on what ``t`` was declared as.
"""

from __future__ import annotations

import datetime
import io
import os
import re
import sys
import time
from decimal import Decimal

from . import ast_nodes as ast
from . import builtins as bi
from . import errors, packages
from . import formats as _formats
from . import conditional
from .catalog import Catalog
from .cursors import CursorValue, ImplicitCursor, make_row_type
from .errors import (
    ContinueSignal, ControlSignal, ExitSignal, GotoSignal, PlsqlError,
    ReturnSignal, UserDefinedError,
)
from .packages import OutputBuffer
from .errors import PlsqlSyntaxError
from . import describe as describe_module
from . import loader
from . import dictionary
from . import object_types
from . import multitable
from . import object_methods
from .object_methods import ObjectValue
from . import json_types
from .json_types import JsonElement
from . import triggers
from . import trigger_dispatch
from .sql_functions import session_user, set_session_user
from . import sequences as sequences_module
from . import report as report_module
from . import renderers
from .parser import Parser, parse
from .scope import Scope, Variable
from .settings import Settings
from .substitution import Substitutor
from .sql_engine import COMPOSITE, QueryResult, SqlEngine
from .types import _STRING_TYPES
from .types import (
    AnyType, BooleanType, CollectionType, CollectionValue, DateType,
    IntegerType, NumberType, RecordType, RecordValue, RefCursorType,
    ORACLE_NUMBER, StringType, infer_type, is_number, normalize_number,
    scalar_type, to_decimal, to_plsql,
)

# Names that are collection methods rather than record fields.
_COLLECTION_METHODS = {"COUNT", "FIRST", "LAST", "NEXT", "PRIOR", "EXISTS",
                       "DELETE", "EXTEND", "TRIM", "LIMIT"}



# A type name, not a subtype: what _formal_type leaves without a length.
_BUILTIN_STRING_TYPES = frozenset(_STRING_TYPES) | {"CHARACTER", "NATIONAL CHARACTER"}

class Subprogram:
    """A procedure or function bound to the scope it was declared in.

    Holding the defining scope is what gives PL/SQL lexical scoping: a nested
    function sees its enclosing block's variables, not the caller's.
    """

    __slots__ = ("decl", "scope", "package", "owner")

    def __init__(self, decl, scope, package=None, owner=None):
        self.decl = decl
        self.scope = scope
        self.package = package
        # The schema a standalone unit stored under its bare name belongs to
        # (catalog owner column); None when its name says, or nobody knows.
        self.owner = owner

    @property
    def name(self):
        return self.decl.name

    @property
    def params(self):
        return self.decl.params

    @property
    def body(self):
        return self.decl.body

    @property
    def is_function(self):
        return self.decl.is_function


class PackageInstance:
    """A loaded package: its own scope, plus whether its body has initialised.

    Package state is session-scoped, matching Oracle: a package variable keeps
    its value between calls for the life of the session.
    """

    __slots__ = ("name", "scope", "spec_loaded", "body_loaded", "initialised", "accessible_by")

    def __init__(self, name, scope):
        self.name = name
        self.scope = scope
        self.accessible_by = None            # ACCESSIBLE BY: [(kind or None, NAME)]
        self.spec_loaded = False
        self.body_loaded = False
        self.initialised = False


class Binding:
    """A settable location -- what an OUT parameter or an INTO target needs.

    ``ensure`` is ``get`` for a plain variable, but for a collection element it
    is get-for-update: it materialises a missing element of an associative
    array so that ``t(1).field := x`` works the way ``t(1) := rec`` already
    does.  A nested table or VARRAY still refuses, because those genuinely
    require EXTEND first.
    """

    __slots__ = ("get", "set", "describe", "ensure")

    def __init__(self, get, set_, describe="", ensure=None):
        self.get = get
        self.set = set_
        self.describe = describe
        self.ensure = ensure or get


_CHAR_TYPES = {"VARCHAR2", "VARCHAR", "NVARCHAR2", "CHAR", "NCHAR", "CLOB", "NCLOB",
               "LONG", "STRING", "ROWID", "UROWID"}
_NUMBER_TYPES = {"NUMBER", "NUMERIC", "DECIMAL", "DEC", "INTEGER", "INT", "SMALLINT",
                 "FLOAT", "REAL", "PLS_INTEGER", "BINARY_INTEGER", "SIMPLE_INTEGER",
                 "NATURAL", "NATURALN", "POSITIVE", "POSITIVEN", "SIGNTYPE",
                 "BINARY_DOUBLE", "BINARY_FLOAT"}


def _declared_kind(datatype):
    """'char', 'number', 'date' or None for a parameter's declared type."""
    name = (getattr(datatype, "name", None) or "").upper()
    if name in _CHAR_TYPES:
        return "char"
    if name in _NUMBER_TYPES:
        return "number"
    if name in ("DATE", "TIMESTAMP"):
        return "date"
    return None



def _composite_kind(datatype):
    """'composite:NAME' for a parameter declared as a type that is not a scalar,
    to match the kind a record or collection argument gives (_argument_kind)."""
    parts = getattr(datatype, "parts", None)
    name = (parts[-1] if parts else getattr(datatype, "name", None) or "").upper()
    if not name or "%" in name or name in _CHAR_TYPES or name in _NUMBER_TYPES:
        return None
    return "composite:" + name.split(".")[-1]


def qualified_name(shape):
    """The INSERT's target as it was written: OWNER.TABLE or TABLE."""
    return ("%s.%s" % (shape.table_owner, shape.table_name)
            if shape.table_owner else shape.table_name)

# RETURNING OLD x / NEW x (23ai)
_RETURNING_OLD_NEW = re.compile(r"(?i)(?:^|(?<=,))\s*(?:OLD|NEW)\s+(?=[A-Za-z_(\"])")


def _declared_type_of(variable, parts):
    """The PL/SQL type of what ``parts`` named, starting from ``variable``.

    ``parts`` is the dotted name as SQL wrote it, so its tail may have walked
    into a record's fields -- ``rec.hired`` is the field's DATE, not the
    record. None when the walk cannot be followed, which leaves the caller
    where it was before it asked.
    """
    declared = getattr(variable, "type", None)
    for field in parts[1:]:
        # RecordType keeps [(name, type, default)] with an upper-case index.
        index = getattr(declared, "index", None)
        fields = getattr(declared, "fields", None)
        if not index or not fields:
            return None
        position = index.get(field.upper())
        if position is None:
            return None
        declared = fields[position][1]
    return declared


_NOT_IN_DATABASE = object()


class Interpreter:
    def __init__(self, database=":memory:", db_engine="sqlite",
                 output_enabled=True, stream=None, source_name="<stdin>",
                 connection=None, capture_output=False, attach=None,
                 system=None, schema_map=None):
        """
        database        path to a SQLite/DuckDB file, or ":memory:"
        db_engine       "sqlite" or "duckdb"
        attach          schemas to make available for the life of the session,
                        as {"hr": "/data/hr.db"} or ["hr=/data/hr.db"].  An
                        ATTACH lasts only as long as its connection, so a
                        pooled application would otherwise have to replay
                        them on every checkout
        connection      adopt a live driver connection instead of opening one;
                        it is never closed here, and ``db_engine`` is detected
                        from it when not given
        capture_output  send all output to an internal buffer, readable with
                        ``take_output()`` -- for embedding, where printing to
                        stdout is rarely wanted
        stream          an explicit file-like destination for output
        schema_map      {LOGICAL: physical} schema names of an application
                        instance (sqlingpl.application); MariaDB only
        """
        if capture_output and stream is None:
            stream = io.StringIO()
        self._captured = stream if capture_output else None
        self.in_script = False      # SET ECHO shows a script, not the prompt
        self.directories = {}       # CREATE DIRECTORY: alias -> path
        self._temp_tables_exist = False
        # PRIVATE temporary tables (ORA$PTT_) this session made: NAME -> the
        # commit rule. Kept here, not in the shared catalog -- in Oracle the
        # definition itself is the session's.
        self._private_temp = {}
        # Simple-view mappings, recorded at CREATE VIEW time.  Set up
        # before the engine is opened because install_dictionary() runs
        # a batch of CREATE VIEW during init, and each of those lands
        # in _record_view_text_if_ddl which reads this attribute.
        self.updatable_views = {}
        # Object-column mappings, recorded at CREATE TABLE time when a
        # column was declared with a known schema-level object type.
        # ``object_columns[table_name_upper]`` is a dict mapping each
        # flattened column name (upper) to its ``[(attr, type)]`` list.
        # INSERT / UPDATE rewriting uses this to unpack constructor
        # calls into the flattened columns.
        self.object_columns = {}
        # Schema-level types by name -> source, None for "asked and not
        # there". See schema_type_source. Made here, before the engine opens:
        # opening restores object_columns, which reads the types.
        self._schema_types = {}
        self._type_methods = {}            # TYPE name -> object_methods.TypeMethods or None
        self._loading_schema_type = False
        # Indexes we've already created this session, keyed by
        # (owner_upper, name_upper) -> (table_upper, cols_normalized).
        # Written to in two places:
        #   * enforce_as_index -- the synthetic unique index that backs
        #     a PRIMARY / UNIQUE constraint on engines that can't
        #     ALTER-ADD it.
        #   * st_sql_passthrough -- every successful user-issued CREATE
        #     [UNIQUE] INDEX.
        # A subsequent CREATE INDEX naming the same (owner, name, table,
        # columns) is treated as a no-op.  Oracle exports and Designer
        # DDL commonly list the same index twice (once in a per-table
        # block, again as a standalone "Index" block, or alongside an
        # ``ADD CONSTRAINT ... USING INDEX``), and Oracle would ORA-00955
        # on the second -- not what the author meant, and it stops the
        # script dead.  A mismatched redeclaration (same name, different
        # columns) still errors as before.
        self._known_indexes = {}
        self.engine = SqlEngine(database, db_engine, connection=connection,
                                system=system, schema_map=schema_map)
        # So a SQL statement can call this session's own functions.
        self.engine.plsql = self
        self.attachments = _attachment_list(attach)
        self.attach_schemas()
        self.catalog = Catalog(self.engine)
        self.install_dictionary()
        self.output = OutputBuffer(output_enabled, stream)
        self.stream = stream or sys.stdout
        self.source_name = source_name

        self.globals = Scope(kind="global")
        self.packages = {}                  # NAME -> PackageInstance
        # Names already looked up in the catalog and not found.  Without this,
        # every mention of an undeclared identifier costs a database query.
        self._catalog_misses = set()
        # The schema whose code is running: a trigger's owner, a stored unit's
        # or package's schema.  Oracle resolves an unqualified name there first
        # (definer's rights), so PURCH's triggers find PURCH.GET_USER_ID as
        # plain get_user_id whoever is inserting.
        self._definer_schemas = []
        # The schema named by ALTER SESSION SET CURRENT_SCHEMA or CONNECT: units
        # created without a schema in their name belong to it (catalog owner).
        self._explicit_schema = None
        # FUNCTION name -> None (the database has its own copy) or why not;
        # filled on engines that need native copies (see _native_function).
        self.native_functions = {}
        # PACKAGE -> {FUNCTION: None or why not}, the same for package members.
        self.native_packages = {}
        # TRIGGER name -> None (the database runs it) or why not.
        self.native_triggers = {}
        # The DML whose triggers are firing, innermost last (UPDATING('COL')).
        self._dml_texts = []
        # Errors WHENEVER SQLERROR CONTINUE carried past (see run_program).
        self.continued_errors = 0
        self.continued_error_samples = []
        # Units refused because something they call had no copy yet, kept to
        # try again when it arrives: NAME -> the parsed unit.
        self._native_waiting = {}
        self._owners = None               # see _owns
        self._owners_loading = False
        # Set while a bare zero-argument function is being evaluated for SQL,
        # so its own statements do not recurse into the same probe.
        self._in_zero_arg_probe = False
        # Trigger dispatch index, built lazily from the catalog on the first
        # DML that needs it.  Invalidated on any CREATE / ALTER / DROP TRIGGER
        # so the next DML sees the change.  The actual firing wiring lives in
        # subsequent phases; today the attribute is enough for those code
        # paths to hook into.
        self._trigger_index = None
        self.implicit_cursor = ImplicitCursor()
        self.current_exception = None
        self.call_depth = 0
        self.max_call_depth = 200
        # DBMS_UTILITY.FORMAT_CALL_STACK: [name, line, offset] per running
        # subprogram, the newest last, above the block that started them
        # (_base_frame). A line counts from its unit's first line, as Oracle's:
        # offset is what to take off a line of the script to get that.
        self.call_stack = []
        self._base_frame = _anonymous_frame(0)
        # COMPOUND triggers' shared state, name -> [Scope] (one per statement running)
        self._compound_states = {}
        # A FORALL ... INSERT ... VALUES running as one array insert, as Oracle
        # runs it: {"table": (owner, table), "pending": [AFTER ROW firings] or
        # None under SAVE EXCEPTIONS}; see st_forall.
        self._array_insert = None
        # One PL/SQL call costs roughly 15-20 Python frames (evaluate -> call ->
        # run_protected -> exec_statements -> ...).  Without headroom, Python's
        # own limit trips first and surfaces as a RecursionError instead of a
        # PL/SQL storage error.
        wanted = self.max_call_depth * 40
        if sys.getrecursionlimit() < wanted:
            sys.setrecursionlimit(wanted)
        self.should_exit = False
        self.exit_code = 0
        # Views set aside because something they read did not exist yet --
        # see _defer.  [{"item", "name", "text", "source", "error"}]
        self.deferred = []
        self._retrying = False
        self.settings = Settings()
        self.settings.values["SERVEROUTPUT"] = bool(output_enabled)
        self.script_dir = "."

        # Transaction control.  Nothing is committed until COMMIT, AUTOCOMMIT,
        # or a clean end of session; a session ending because of an error rolls
        # back instead, because committing half a failed script is worse than
        # doing nothing.
        self._base_stream = self.stream
        self.spool_path = None
        self._spool_file = None
        self.substitutor = Substitutor(self)
        # Remembered for the "insert" SQLFORMAT, which has to name a table.
        self.last_query_table = None
        # COLUMN / BREAK / COMPUTE definitions for this session.  Named
        # report_state, not report, because report() is how everything here
        # writes a line.
        self.report_state = report_module.ReportState()
        self.exit_action = "COMMIT"
        # WHENEVER SQLERROR: (action, transaction) where action is EXIT or
        # CONTINUE and transaction is COMMIT, ROLLBACK or NONE.
        self.on_sqlerror = ("EXIT", "ROLLBACK")
        # A host running scripts somewhere other than a terminal -- a form's
        # HOST('sqlplus @report ...') -- supplies these, so nothing touches the
        # server's own disk or shell:
        #   script_loader(path) -> the script's text, or None to look on disk
        #   spool_opener(path, mode) -> a writable file object for SPOOL
        #   host_handler(command) -> True when it dealt with a HOST command
        self.script_loader = None
        self.spool_opener = None
        self.host_handler = None
        # A host's answer for a bare ``:NAME`` nothing in scope declares -- a form
        # resolving it to an item, as SQL*Forms 3 code writes them.  Called with
        # the name; returns a variable-like object (``value``, ``assign``) or None.
        self.bind_fallback = None
        # Names the host declares as constants in the global scope (Forms'
        # TITLE, LABEL, HIDE, ...).  A colon reference is never one of those
        # in Forms -- ``:title`` is the item -- so for these names the host's
        # item is tried before the scope.
        self.bind_constants = set()
        # When True, SQL*Plus directives that have no place inside a PL/SQL
        # block (SET, SPOOL, WHENEVER, COLUMN, @file, PROMPT, SHOW, DDL, ...)
        # raise PLS-00103 rather than being honoured.  A host that runs
        # untrusted PL/SQL -- Oracle Forms trigger bodies, for one -- can
        # flip this on around a run_source() call to match Oracle's own
        # strictness: those directives are a SQL*Plus wrapper, not language
        # constructs, and real Oracle rejects them at compile.  Default is
        # permissive so the Playground / CLI see no change; formsrt opts in
        # via Runtime.execute_plsql.
        self.strict_plsql = False
        # ALTER SESSION SET NLS_DATE_FORMAT; None keeps sqlingpl's YYYY-MM-DD.
        self.nls_date_format = None
        # ALTER SESSION SET PLSQL_CCFLAGS, for conditional compilation's $$name.
        self.plsql_ccflags = {}
        self._autocommit_pending = 0
        # Optional callback for the ``COMMIT`` statement. Bare CLI /
        # server use commits the SQL connection (via engine.commit).
        # A host application that treats ``commit`` as an application-
        # level action -- Oracle Forms is the driving case: ``commit;``
        # inside a trigger runs COMMIT_FORM, which walks the block
        # records and issues INSERT / UPDATE / DELETE per row rather
        # than closing the outer transaction -- registers a hook here
        # and st_commit delegates to it. The hook is expected to reach
        # engine.commit itself once its block-level work is done.
        self.commit_hook = None
        # Views that read another schema live as temp views on SQLite and
        # end with the connection; bring back any this database recorded.
        # Last, once the session can resolve the functions a view calls
        # (``purch.get_budget_year`` needs globals and the catalog misses).
        try:
            self.engine.restore_temp_views()
        except Exception:
            pass

    # ==================================================================
    # Entry points
    # ==================================================================

    def parse_source(self, source, source_name=None, first_line=1,
                     recover=False):
        """Substitution, then parsing.  The only way source should be parsed.

        ``&name`` is not valid PL/SQL, so expansion has to happen before the
        lexer sees the text -- which means every entry point has to come
        through here, not call ``parse`` directly.
        """
        source = self.substitutor.preprocess(source)
        name = source_name or self.source_name
        try:
            program = parse(source, name, first_line)
        except PlsqlSyntaxError as exc:
            # One bad statement normally rejects the script, nothing run.
            # Under WHENEVER SQLERROR CONTINUE -- already in force, or set
            # by the script ahead of the error -- SQL*Plus would report it
            # and carry on, so parse again keeping the bad statement as an
            # item that fails when reached.  A LEDGER export lost all 167
            # tables to one column-level GRANT.
            line = None if exc.line is None else exc.line - first_line + 1
            # ``recover``: the caller runs the script a piece at a time
            # (the CLI streaming a big file), where SQL*Plus semantics are
            # the only sensible ones -- what comes before the bad statement
            # runs, and WHENEVER decides at the bad statement itself.
            if not recover and not self._continues_past(source, line):
                raise
            program = Parser(source, name, first_line).parse_program(recover=True)
        program.first_line = first_line
        # Kept here rather than by the caller: every path into the
        # interpreter parses, but only some go through run_source.
        program.source = source
        program.source_name = name
        return program

    def run_source(self, source, source_name=None):
        """Run a whole source: a script, a pasted block, one statement.

        An EXIT or QUIT in it stops *this* source, not everything the
        interpreter is ever given afterwards. Whether the session ends is
        the caller's to decide, and it decides on ``should_exit``, which is
        still set -- the CLI ends its loop on it. A caller that goes on to
        hand over another script is seeding a database from an installer's
        worth of files, and nearly every SQL*Plus script written ends with
        EXIT: the flag staying set made each of those a silent no-op that
        reported success, so a build that ran 33 scripts kept the twelve
        tables from before the first EXIT and lost the rest without a word.
        """
        self.should_exit = False
        self.sync_session_temp_tables()
        code = self.run_program(self.parse_source(source, source_name))
        self.retry_deferred()
        return code

    _WHENEVER = re.compile(
        r"^[ \t]*WHENEVER[ \t]+SQLERROR[ \t]+(CONTINUE|EXIT)\b",
        re.IGNORECASE | re.MULTILINE)

    def _continues_past(self, source, line):
        """Would a syntax error at ``line`` be carried past?  The last
        WHENEVER SQLERROR ahead of it decides; without one, the policy
        already in force."""
        action = self.on_sqlerror[0]
        head = source if line is None else "\n".join(source.split("\n")[:line - 1])
        for match in self._WHENEVER.finditer(head):
            action = match.group(1).upper()
        return action == "CONTINUE"

    def run_program(self, program):
        for position, item in enumerate(program.items):
            if self.should_exit:
                break
            if self.settings.echo and self.in_script:
                self.echo_statement(program, position)
            outer_frame = self._base_frame
            try:
                if not self.call_stack:
                    self._base_frame = _anonymous_frame((item.line or 1) - 1)
                self.execute_item(item)
                if self.deferred and not self._retrying:
                    # what waits for this is made now, not at the end of the script:
                    # a query in between would not find it
                    created = self._created_name(item)
                    if created:
                        self.retry_deferred(only={created})
            except PlsqlError as exc:
                # A bare SQL statement is an item rather than a statement, so
                # nothing inside will have said where it was.
                if exc.line is None:
                    exc.line = item.line
                if self._defer(item, exc, program):
                    continue
                if self.handle_sqlerror():
                    # CONTINUE means go on, not say nothing: SQL*Plus prints
                    # the error and then runs the next statement.  Silent,
                    # a seed that lost whole tables reported no problem.
                    # one line: what reads these back (a loader's error list, the
                    # workbench) takes a line per error -- ORA-06550's own two joined
                    self.report("ERROR at line %s: %s" % (exc.line or "?", str(exc).replace("\n", " ")))
                    # Counted too, for a loader to say how a script went
                    # (sqlingpl.application); the first few kept whole.
                    self.continued_errors += 1
                    if len(self.continued_error_samples) < 20:
                        self.continued_error_samples.append(
                            (exc.line, str(exc).splitlines()[0][:300]))
                    continue
                raise
            finally:
                self._base_frame = outer_frame
        return self.exit_code

    # -- views whose tables come later ------------------------------------

    _VIEW_HEAD = re.compile(
        r"\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NO)?FORCE\s+|(?:NON)?EDITIONABLE\s+)*"
        r"(?:MATERIALIZED\s+)?VIEW\s+((?:\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?)",
        re.IGNORECASE)
    _MISSING = re.compile(r"does not exist|invalid identifier|no such (?:table|column)", re.IGNORECASE)
    _TABLE_MISSING = re.compile(r"ORA-00942|no such table|table or view .*does not exist", re.IGNORECASE)
    _ON_TABLE_LATER = re.compile(
        r"\s*(?:CREATE\s+(?:UNIQUE\s+|BITMAP\s+)?INDEX\s+((?:\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?)"
        r"|ALTER\s+TABLE\s+((?:\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?)"
        r"|COMMENT\s+ON\s+(?:TABLE|COLUMN)\s+((?:\"[^\"]+\"|[\w$#.]+))"
        r"|GRANT\s+.+?\s+ON\s+((?:\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?))",
        re.IGNORECASE | re.DOTALL)

    def _defer(self, item, exc, program):
        """Set a view aside when something it reads does not exist yet.

        An export lists its views alphabetically, and its files in whatever
        order they were saved, so a view often comes before the view or table
        it selects from.  SQLite takes such a view and checks it when it is
        used; Postgres checks at CREATE and refuses.  On Postgres the view
        waits instead, and is created again at the end of the script -- by
        then, usually, what it needed is there.  A COMMENT on a waiting view
        waits with it.  What still fails at the very end is reported, and
        resubmit_text() gives it back as a script to run once the missing
        objects exist.
        """
        if self._retrying:
            return False
        if not self._MISSING.search(str(exc)) or getattr(exc, "code", None) == -932:
            return False          # "operator does not exist": wrong types, nothing to wait for
        kind = type(item).__name__
        # anything but a view waits only for a table the script makes later --
        # never for a column (a MODIFY of one that is not there is an error)
        table_missing = self._TABLE_MISSING.search(str(exc)) is not None
        if kind == "SqlPassthrough":
            m = self._VIEW_HEAD.match(item.sql or "")
            if m is not None:
                if getattr(self.engine.adapter, "name", "") == "sqlite":
                    return False          # SQLite takes a view over what is not there yet;
                                          # Postgres, DuckDB and MariaDB check at CREATE
                name = m.group(1)
            else:
                # an index, ALTER TABLE, COMMENT or GRANT on a table the script
                # creates later on: an export in name order puts index
                # ORDERS_IDX before table T_ORDERS
                m = self._ON_TABLE_LATER.match(item.sql or "")
                if m is None or not table_missing:
                    return False
                name = next(g for g in m.groups() if g)
        elif kind == "CreateMaterializedView":
            name = item.name
        elif kind in ("AddConstraint", "CreateSynonym"):
            if not table_missing:
                return False
            name = item.name or item.table
        elif kind == "CommentOn":
            waiting = {d["name"] for d in self.deferred}
            name = item.name
            if self._object_key(name) not in waiting:
                return False
            name = None
        else:
            return False
        if getattr(self.engine.adapter, "aborts_transaction_on_constraint", False):
            # Postgres has given the transaction up; SQLite has not, and a
            # rollback there would throw away the script's work so far
            try:
                self.engine.rollback()
            except Exception:
                pass
        text = self._statement_text(program, item)
        if name:
            # the same view again -- a resubmit file run in the session that wrote
            # it: one entry, the latest
            key = self._object_key(name)
            self.deferred[:] = [d for d in self.deferred if d["name"] != key]
        entry = {"item": item, "name": self._object_key(name) if name else None,
                 "text": text, "source": getattr(program, "source_name", None),
                 "error": str(exc),
                 # tried again in the schema it was written for, not whichever
                 # is current at the end (an application's later scripts)
                 "schema": getattr(self, "_explicit_schema", None)}
        self.deferred.append(entry)
        if name:
            self.report("-- WARNING: %s waits: %s -- tried again when what it reads exists"
                        % (self._object_key(name), exc))
        return True

    def set_current_schema(self, schema, quiet=False):
        """ALTER SESSION SET CURRENT_SCHEMA, and the CLI's --user: names written
        without a schema are this one's; a qualified name keeps its own."""
        set_session_user(schema)
        self._explicit_schema = schema
        # Attach the schema up front so a later
        # ``SELECT * FROM SCOTT.foo`` finds it without the
        # error-driven "no such database" retry printing an
        # apologetic "Schema SCOTT created." beside the query
        # result.  Drop the schema from created_schemas
        # afterwards -- the ``Session altered.`` line already
        # tells the visitor which schema is current; a
        # follow-up "Schema SCOTT created" is redundant noise.
        # Also: on Postgres, this has to run BEFORE the
        # search_path push below, or Postgres silently accepts
        # the SET pointing at a missing schema and unqualified
        # CREATE TABLE still lands in public (what Dan saw).
        try:
            if not self.engine._is_attached(schema):
                self.engine.create_schema(schema)
                try:
                    self.engine.created_schemas.remove(schema)
                except ValueError:
                    pass
        except Exception:
            pass
        self._push_pg_session_user(schema)
        if self.settings.feedback and not quiet:
            self.report("Session altered.  CURRENT_SCHEMA is now %s."
                        % schema)

    _CREATED = re.compile(
        r"\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NO)?FORCE\s+|(?:NON)?EDITIONABLE\s+|GLOBAL\s+TEMPORARY\s+"
        r"|PRIVATE\s+TEMPORARY\s+|PUBLIC\s+)*(?:TABLE|VIEW|MATERIALIZED\s+VIEW|SYNONYM)\s+(?:IF\s+NOT\s+EXISTS\s+)?"
        r"((?:\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?)", re.IGNORECASE)

    def _created_name(self, item):
        """The bare name of the table, view or synonym ``item`` created, or None."""
        kind = type(item).__name__
        if kind == "SqlPassthrough":
            m = self._CREATED.match(item.sql or "")
            name = m.group(1) if m else None
        elif kind in ("CreateMaterializedView", "CreateSynonym", "CreateTemporaryTable"):
            name = getattr(item, "name", None)
        else:
            name = None
        return self._object_key(name).split(".")[-1] if name else None

    @staticmethod
    def _object_key(name):
        return ".".join(p.strip().strip('"').upper() for p in name.split("."))

    @staticmethod
    def _statement_text(program, item):
        """The statement as the script wrote it, for the resubmit file."""
        source = getattr(program, "source", None)
        if source and item.line:
            lines = source.split("\n")
            first = getattr(program, "first_line", 1)
            start = item.line - first
            end = len(lines)
            items = program.items
            try:
                position = next(i for i, x in enumerate(items) if x is item)
            except StopIteration:
                position = None
            if position is not None:
                for later in items[position + 1:]:
                    if later.line:
                        end = later.line - first
                        break
            text = "\n".join(lines[start:end]).rstrip()
            if text:
                return text
        return (getattr(item, "sql", None) or "").rstrip()

    def _in_schema(self, schema, run):
        """``run()`` with ``schema`` as the current schema, as ALTER SESSION SET
        CURRENT_SCHEMA makes it, then back to the one that was current."""
        current = getattr(self, "_explicit_schema", None)
        if not schema or schema == current:
            return run()
        before = session_user()
        set_session_user(schema)
        self._explicit_schema = schema
        self._push_pg_session_user(schema)
        try:
            return run()
        finally:
            set_session_user(before)
            self._explicit_schema = current
            if current:
                self._push_pg_session_user(current)

    def retry_deferred(self, only=None):
        """Create the waiting views whose dependencies now exist, over and
        over until a pass creates nothing (a view may wait on another).
        ``only``: the names just created -- try just what mentions one of
        them, and what mentions a view that then got made.
        Returns how many are still waiting."""
        names = None if only is None else {n.upper() for n in only}
        if not self.deferred or self._retrying:
            return len(self.deferred)
        self._retrying = True
        try:
            progress = True
            while progress and self.deferred:
                progress = False
                for entry in list(self.deferred):
                    if names is not None and not any(
                            re.search(r'(?i)(?<![\w$#])"?%s"?(?![\w$#])' % re.escape(n), entry["text"] or "")
                            for n in names):
                        continue                  # nothing it reads was just made
                    if entry["name"] is None and getattr(entry["item"], "name", None) and any(
                            d["name"] for d in self.deferred if d is not entry
                            and d["name"] == self._object_key(entry["item"].name)):
                        continue                  # its view is still waiting
                    try:
                        self._in_schema(entry.get("schema"), lambda: self.execute_item(entry["item"]))
                    except PlsqlError as exc:
                        entry["error"] = str(exc)
                        try:
                            self.engine.rollback()
                        except Exception:
                            pass
                        continue
                    self.deferred.remove(entry)
                    if names is not None and entry["name"]:
                        names.add(entry["name"].split(".")[-1])      # a view over it may be next
                    progress = True
                    if entry["name"]:
                        self.report("-- %s created after waiting." % entry["name"])
        finally:
            self._retrying = False
        if self.deferred and only is None:          # the end of the script, not a retry on the way
            waiting = [d["name"] for d in self.deferred if d["name"]]
            self.report("-- WARNING: %d statement(s) still waiting: %s"
                        % (len(waiting), ", ".join(waiting[:10]) + (" ..." if len(waiting) > 10 else "")))
        return len(self.deferred)

    def resubmit_text(self):
        """The statements still waiting, as a script, each with the error
        that stopped it -- to run again once the missing objects exist."""
        if not self.deferred:
            return ""
        out = ["-- Statements that could not be created: each reads a table, view or",
               "-- column that did not exist.  Run this again once those exist.",
               "WHENEVER SQLERROR CONTINUE", ""]
        for entry in self.deferred:
            if entry["source"]:
                out.append("-- from %s" % entry["source"])
            out.append("-- %s" % entry["error"].replace("\n", " ")[:300])
            text = entry["text"]
            out.append(text)
            if not text.rstrip().endswith((";", "/")):
                out.append(";")
            out.append("")
        return "\n".join(out) + "\n"

    def echo_statement(self, program, position):
        """Show a script's statement before running it -- ``SET ECHO ON``.

        Taken from the source rather than rebuilt from the parse tree, so
        what appears is what was written, comments and layout included.  Only
        scripts are echoed: at the prompt the statement is already on screen,
        which is why SQL*Plus does the same.
        """
        source = program.source
        if not source:
            return
        lines = source.split("\n")
        item = program.items[position]
        first = getattr(program, "first_line", 1)
        start = (item.line or first) - first
        following = program.items[position + 1:]
        end = len(lines)
        for later in following:
            if later.line:
                end = later.line - first
                break
        shown = [line for line in lines[start:end]]
        while shown and not shown[-1].strip():
            shown.pop()
        for line in shown:
            self.report(line)

    def handle_sqlerror(self):
        """Apply the WHENEVER SQLERROR policy.  True means carry on.

        The transaction part runs either way: the point of
        ``WHENEVER SQLERROR ... ROLLBACK`` is that the failure discards work
        even when the script continues.
        """
        action, transaction = self.on_sqlerror
        if transaction == "COMMIT":
            self.engine.commit()
        elif transaction == "ROLLBACK":
            self.engine.rollback()
        if action == "EXIT":
            # close() will honour this rather than committing on the way out.
            self.exit_action = transaction if transaction != "NONE" else "NONE"
            return False
        return True

    def _late_substitution(self, item):
        """Expand what preprocess left for a NEW_VALUE variable, now that the
        query defining it has run (Substitutor.expand_late)."""
        late = self.substitutor.expand_late
        kind = type(item).__name__
        if kind == "SqlPassthrough" and "&" in (item.sql or ""):
            item.sql = late(item.sql)
        elif kind == "HostCommand" and item.text and "&" in item.text:
            text = late(item.text)
            if text != item.text:
                item.text = text
                if item.name in ("COLUMN", "COL", "BREAK", "BRE", "COMPUTE", "COMP",
                                 "CLEAR", "CL", "TTITLE", "TTI", "BTITLE", "BTI",
                                 "REPHEADER", "REPH", "REPFOOTER", "REPF"):
                    import shlex
                    try:
                        item.args = shlex.split(text)
                    except ValueError:
                        item.args = text.split()
                else:
                    item.args = [late(a) for a in item.args]
        return item

    def execute_item(self, item):
        """Run one top-level item and flush whatever output it produced."""
        self._result_sets = 0                 # DBMS_SQL.RETURN_RESULT numbers its own
        if self.substitutor.deferred:
            item = self._late_substitution(item)
        started = time.monotonic() if self.settings.timing else None
        try:
            kind = type(item).__name__
            # A DROP whose target does not exist is a warning, not a
            # stop-the-script error.  Installer scripts commonly open
            # with ``DROP TABLE foo; CREATE TABLE foo (...)`` so a
            # first-time install is one command away from a reinstall;
            # real Oracle authors put ``WHENEVER SQLERROR CONTINUE`` at
            # the top for exactly this.  Scoped to "target missing":
            # other DROP failures (permission denied, dependency
            # blocked, aborted transaction) still surface, since those
            # want the operator's attention.
            _drop_swallow = (kind in ("DropUser", "DropRole", "DropObject",
                                        "DropConstraint", "DropContext")
                              or (kind == "SqlPassthrough"
                                  and _is_drop(getattr(item, "sql", ""))))
            if getattr(item, "if_not_exists", False) and self._already_exists(item, kind):
                pass                    # 23ai's CREATE ... IF NOT EXISTS: there already, so nothing
            elif kind == "Block":
                try:
                    self.exec_block(item, self.globals)
                except ReturnSignal:
                    # RETURN in an anonymous block ends the block -- Forms
                    # triggers leave early this way (FIS0051_P's
                    # WHEN-NEW-RECORD-INSTANCE: IF ... IS NULL THEN RETURN).
                    pass
            elif kind == "CreateSubprogram":
                self.create_subprogram(item)
            elif kind == "CreatePackage":
                self.create_package(item)
            elif kind == "DropObject":
                self.drop_object(item)
            elif kind == "CommentOn":
                self.comment_on(item)
            elif kind == "CreateSequence":
                self.create_sequence(item)
            elif kind == "AlterSequence":
                self.alter_sequence(item)
            elif kind == "AddConstraint":
                for one in [item] + list(item.more):
                    self.add_constraint(one)
            elif kind == "DropConstraint":
                self.drop_constraint(item)
            elif kind == "CreateTrigger":
                self.create_trigger(item)
            elif kind == "AlterTrigger":
                self.alter_trigger(item)
            elif kind == "CreateTemporaryTable":
                self.create_temporary_table(item)
            elif kind == "CreateMaterializedView":
                self.create_materialized_view(item)
            elif kind == "CreateType":
                self.create_type(item)
            elif kind == "CreateDirectory":
                self.create_directory(item)
            elif kind == "IgnoredStatement":
                self.ignore_statement(item)
            elif kind == "UnparsedStatement":
                raise PlsqlError(None, item.message, line=item.line)
            elif kind == "CreateSynonym":
                self.create_synonym(item)
            elif kind == "DropSynonym":
                self.drop_synonym(item)
            elif kind == "CreateUser":
                self.create_user(item)
            elif kind == "DropUser":
                self.drop_user(item)
            elif kind == "CreateContext":
                self.create_context(item)
            elif kind == "DropContext":
                self.drop_context(item)
            elif kind == "CreateRole":
                self.create_role(item)
            elif kind == "DropRole":
                self.drop_role(item)
            elif kind == "AlterRole":
                self.alter_role(item)
            elif kind == "GrantStmt":
                self.grant(item)
            elif kind == "RevokeStmt":
                self.revoke(item)
            elif kind == "SqlPassthrough":
                self.st_sql_passthrough(item, self.globals)
                if not item.is_query:
                    self.report_dml_feedback(item.sql)
            elif kind == "HostCommand":
                self.exec_host_command(item)
            else:
                raise PlsqlError(-6550, "cannot execute a %s at the top level" % kind)
            if self.engine.created_schemas:
                # Worth a word: on SQLite this made a file on disk.
                for schema in self.engine.created_schemas:
                    if self.settings.feedback:
                        self.report("Schema %s created." % schema)
                del self.engine.created_schemas[:]
            if self.engine.sequences is not None:
                # NEXTVAL moved a counter in memory during the statement;
                # persist it now that no cursor is open over the table.
                self.engine.sequences.flush()
            # Only on success: a statement that raised has nothing to commit.
            self.apply_autocommit()
            self.apply_autoprint(item)
        except PlsqlError as exc:
            # See _drop_swallow above.  Scoped: only "missing target"
            # errors are swallowed (recognised by ORA code or by the
            # driver message reading ``does not exist`` / ``no such``).
            # Every other DROP failure -- permission denied, dependency
            # blocked, aborted transaction -- still stops the script.
            msg = (exc.message or "").lower()
            missing = (exc.code in _NOT_EXIST_CODES
                        or "does not exist" in msg
                        or "no such" in msg)
            if _drop_swallow and missing:
                label = _first_words(getattr(item, "sql", "")) \
                         or type(item).__name__.replace("Drop", "DROP ").upper()
                self.report("-- WARNING: %s (%s -- continuing past DROP)"
                             % (exc.message, label))
            else:
                raise
        finally:
            self.output.flush()
            if started is not None:
                self.report("Elapsed: %s" % _elapsed(time.monotonic() - started))

    def apply_autoprint(self, item):
        """Show the bind variables after a statement -- ``SET AUTOPRINT ON``.

        SQL*Plus prints them after a PL/SQL block or a DML statement but not
        after a query: the point is to see what the block left in them, and a
        query has not touched them.
        """
        if not self.settings.autoprint:
            return
        kind = type(item).__name__
        if kind == "Block" or (kind == "SqlPassthrough" and not item.is_query):
            self.print_host_variables([])

    def apply_autocommit(self):
        """Commit after a successful statement when AUTOCOMMIT asks for it.

        SQL*Plus counts whole statements and blocks, not the DML inside them,
        so this runs once per top-level item.
        """
        threshold = self.settings.autocommit
        if not threshold or not self.engine.in_transaction:
            return
        self._autocommit_pending += 1
        if self._autocommit_pending >= threshold:
            self.engine.commit()
            self._autocommit_pending = 0

    def close(self):
        """End the session, resolving whatever transaction is still open.

        A clean finish commits, as SQL*Plus does on EXIT.  A session ending
        because of an error rolls back -- see ``exit_action``.

        Each shutdown step runs under its own guard: ``close`` is often
        reached during Python's own teardown (via ``main``'s ``finally``
        on Ctrl-D), where the stream can already be gone -- a bare
        exception out of here would print a stack over an already-torn-
        down terminal.
        """
        try:
            self.output.flush()
        except Exception:
            pass
        try:
            self.spool_stop()
        except Exception:
            pass
        # No temporary table is emptied here: each session's rows are in its
        # own copy, which ends with the connection. Emptying the shared table
        # took every other session's rows with it.
        try:
            self.engine.close(commit=self.exit_action != "ROLLBACK")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Embedding API
    #
    # Everything below is for calling sqlingpl *from* Python.  Values cross the
    # boundary converted: Python floats and ints become NUMBER (Decimal) going
    # in, and come back as Decimal rather than float, so a caller never has to
    # reason about the interpreter's internal representation.
    # ------------------------------------------------------------------

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def take_output(self):
        """Everything printed since the last call, as a list of lines.

        Only meaningful with ``capture_output=True``; otherwise output has
        already gone to the stream and this returns an empty list.
        """
        self.output.flush()
        if self._captured is None:
            return []
        text = self._captured.getvalue()
        self._captured.seek(0)
        self._captured.truncate(0)
        return text.splitlines()

    def call(self, name, /, *args, **kwargs):
        """Invoke a PL/SQL procedure or function from Python.

        ``name`` is positional-only, so a PL/SQL parameter called NAME can be
        passed by keyword like any other.

        Positional arguments map to the formals in order; keyword arguments use
        named notation.  A function returns its value.  A procedure returns a
        dict of its OUT and IN OUT parameters -- empty when it has none --
        because that is the only way a procedure communicates a result.

            interp.call("fact", 10)                 -> Decimal("3628800")
            interp.call("divmod_", 17, 5)           -> {"Q": 3, "R": 2}
        """
        subprogram = self._find_subprogram(name)
        scope = Scope(parent=self.globals, kind="block")

        # OUT parameters need real variables to be written back into, so each
        # argument gets a scratch slot and the call refers to those by name.
        call_args = []
        slots = {}
        positional = list(args)
        for index, param in enumerate(subprogram.params):
            key = param.name.upper()
            if index < len(positional):
                value = positional[index]
            elif key in {k.upper() for k in kwargs}:
                value = next(v for k, v in kwargs.items() if k.upper() == key)
            elif param.default is not None:
                continue                       # let PL/SQL apply the default
            elif param.mode == "IN":
                raise PlsqlError(
                    -6553, "no value supplied for parameter '%s' of '%s'"
                    % (param.name, name))
            else:
                value = None
            slot = "\x00arg%d" % index
            variable = scope.declare_variable(
                slot, self.resolve_type(param.datatype, subprogram.scope))
            if param.mode in ("IN", "IN OUT"):
                if isinstance(value, (list, tuple)) \
                        and isinstance(variable.type, CollectionType):
                    # A Python list for a collection parameter: the declared
                    # type supplies the element type a bare list lacks.
                    # mod_plsql hands repeated form fields over this way.
                    element = variable.type.element_type
                    variable.value = variable.type.instantiate(
                        [element.coerce(to_plsql(v)) for v in value])
                else:
                    variable.value = variable.type.coerce(to_plsql(value))
            slots[param.name] = (slot, param.mode)
            # Named notation: a parameter left out for its DEFAULT must not
            # shift the ones after it into the wrong places, which passing
            # them by position did -- emp_form(deptno => 20) arrived as
            # emp_form(20), an empno.
            call_args.append(ast.NamedArg(name=param.name,
                                          expr=ast.Ident(parts=[slot], line=0), line=0))

        result = self.call_subprogram(
            subprogram, call_args, scope, line=None,
            as_statement=not subprogram.is_function)

        if subprogram.is_function:
            return result
        return {name_: scope.lookup_variable(slot).value
                for name_, (slot, mode) in slots.items() if mode != "IN"}

    def _find_subprogram(self, name):
        """FUNC, PKG.FUNC, SCHEMA.FUNC or SCHEMA.PKG.FUNC -> its subprogram.

        Each dotted form is tried as written and, where it makes sense, with
        the schema dropped: a package stored as PURCH.PKG_CONTRACTS is found
        from PKG_CONTRACTS.F (owner / session schema, see get_package) and
        from PURCH.PKG_CONTRACTS.F; a standalone function is stored under its
        full name, PURCH.GET_USER_ID.  SQL's calls into PL/SQL come through
        here, and read PURCH.GET_USER_ID as package PURCH until this did.
        """
        parts = [p.strip().strip('"') for p in name.split(".")]
        overloads = []
        if len(parts) == 1:
            overloads = self.lookup_unqualified_subprogram(self.globals, parts[0])
        else:
            member = parts[-1].upper()
            for package_name in (".".join(parts[:-1]),) + (
                    (parts[1],) if len(parts) == 3 else ()):
                package = self.get_package(package_name, required=False)
                if package is not None:
                    overloads = package.scope.subprograms.get(member, [])
                    if overloads:
                        break
            if not overloads and len(parts) == 2:
                full = ".".join(p.upper() for p in parts)
                overloads = (self.globals.lookup_subprograms(full)
                             or self.load_stored_subprogram(full))
                # SCHEMA.PROC where SCHEMA is the session's own: a unit created
                # without a schema belongs to the current schema, and is stored
                # under its bare name.  mod_plsql applications post to
                # app_www.app_login while running as APP_WWW.
                # And SCHEMA.PROC from anywhere, when SCHEMA owns the bare unit
                # (created after ALTER SESSION SET CURRENT_SCHEMA = SCHEMA).
                if not overloads and self._owns(parts[0], parts[1]):
                    bare = parts[1].upper()        # that schema's own, stored bare
                    overloads = (self.globals.subprograms.get(bare)
                                 or self.load_stored_subprogram(bare))
                if not overloads and (parts[0].upper() == self._current_user_upper()
                                      or self._owns(parts[0], parts[1])):
                    overloads = self.lookup_unqualified_subprogram(self.globals, parts[1])
        chosen = next((s for s in overloads if s.body is not None), None)
        if chosen is None:
            raise PlsqlError(-6550, "'%s' is not a callable program unit"
                             % name.upper())
        return chosen

    def get(self, name):
        """Read a session-level PL/SQL variable."""
        variable = self.globals.lookup_variable(name)
        if variable is None:
            raise PlsqlError(-6550, "identifier '%s' must be declared"
                             % name.upper())
        return variable.value

    def set(self, name, value):
        """Create or update a session-level PL/SQL variable.

        Declared on first use, with a type inferred from the Python value, so
        a host application can seed inputs without writing a DECLARE section.
        """
        converted = to_plsql(value)
        variable = self.globals.lookup_variable(name)
        if variable is None:
            self.globals.declare_variable(name, infer_type(converted), converted)
        else:
            variable.assign(converted)
        return converted

    def evaluate_expression(self, source):
        """Evaluate one PL/SQL expression and return its value.

            interp.evaluate_expression("TO_CHAR(SYSDATE,'YYYY')")
        """
        from .parser import Parser
        parser = Parser(source, "<expression>")
        node = parser.parse_expression()
        if not parser.at_eof():
            parser.error("unexpected text after the expression")
        return self.evaluate(node, self.globals)

    def query(self, sql, params=None):
        """Run a query and return (columns, rows) without printing anything.

        PL/SQL variables set with ``set`` are visible to the SQL, as they are
        inside a block.
        """
        prepared, bound = self.engine.prepare(sql, self.make_resolver(self.globals))
        result = self.engine.execute(prepared, bound + list(params or []), fetch=True)
        return result.columns, result.rows

    # ==================================================================
    # Stored program units
    # ==================================================================

    def create_subprogram(self, item):
        decl = item.subprogram
        object_type = "FUNCTION" if decl.is_function else "PROCEDURE"
        shown = decl.name
        decl.name = self._storage_name(decl.name, object_type)
        self._reject_name_clash(decl.name, object_type, item.or_replace)
        owner = self._owner_for_new(decl.name)
        self.catalog.save(decl.name, object_type, item.source, owner)
        self._owners = None
        self._catalog_misses.discard(decl.name.upper())
        # A standalone unit cannot be overloaded in Oracle, so CREATE OR REPLACE
        # replaces it outright rather than registering a second version.
        self.globals.subprograms.pop(decl.name.upper(), None)
        self.globals.declare_subprogram(Subprogram(decl, self.globals, owner=owner))
        self.commit_ddl()
        # On Oracle the database is what compiles it, and what the database
        # says about the result is the only honest message -- so hold ours
        # until it has spoken.  A procedure goes too, not only a function:
        # elsewhere a native copy exists so that SQL can call it, and only a
        # function is callable from SQL.
        if self.engine.adapter.native_oracle:
            if self._native_oracle_unit(decl.name, object_type, item.source) is None:
                self.report("%s %s compiled." % (object_type, shown.upper()))
            if decl.call_spec:
                self._report_call_spec(decl)
            return
        self.report("%s %s compiled." % (object_type, shown.upper()))
        if decl.call_spec:
            self._report_call_spec(decl)
            return
        if decl.is_function:
            self._native_function(decl)

    def _report_call_spec(self, decl, package=None):
        """Stored, as Oracle stores it, but said plainly: nothing behind it will run."""
        name = "%s.%s" % (package.upper(), decl.name.upper()) if package else decl.name.upper()
        self.report("Warning: %s -- stored, but not implemented in sqling: calling it raises "
                    "%s." % (ast.call_spec_description(decl).replace(decl.name.upper(), name, 1),
                             "ORA-29538" if decl.call_spec == "JAVA" else "PLS-00999"))

    def _native_oracle_unit(self, name, object_type, source):
        """Send a stored unit to a database that is already Oracle.

        There is nothing to translate.  The other backends get a native copy
        of a PL/SQL unit only after it has been rewritten into their own
        language, and refuse what will not rewrite; here the source the script
        wrote is the source the database compiles, so it goes as written --
        and then the database owns it, which is the whole point of pointing a
        form at the customer's own Oracle.

        Oracle does not raise on a unit that compiles with errors, any more
        than SQL*Plus does, so USER_ERRORS is read back and the first error
        reported.  An install that produced a broken package should say so
        once, at the CREATE, rather than at the first call.

        Returns None when the database took it, or the reason it did not.
        """
        key = (name or "").upper()
        # The recorded source of a PL/SQL unit stops at its final END: the
        # terminating semicolon belonged to the script, not to the unit, and
        # Oracle will not compile a package body that ends there.  Put it
        # back, and only there -- CREATE TYPE ... AS OBJECT is an ordinary
        # SQL statement, which a trailing semicolon would break.
        text = (source or "").strip()
        while text.endswith("/"):
            text = text[:-1].rstrip()
        if re.search(r'\bEND\b\s*(\w+|"[^"]+")?\s*$', text, re.IGNORECASE):
            text += ";"
        try:
            self.engine.adapter.raw(self.engine, text)
        except Exception as exc:
            reason = "the database refused it: %s" % str(exc).splitlines()[0]
            self.report("%s %s was not created on %s: %s"
                        % (object_type, key, self.engine.adapter.label, reason))
            return reason
        for line, position, text in self._oracle_unit_errors(key, object_type):
            self.report("%s %s compiled with errors: line %s, column %s: %s"
                        % (object_type, key, line, position, text))
            return text
        return None

    def _oracle_unit_errors(self, name, object_type):
        """``[(line, position, text)]`` from the database's own USER_ERRORS."""
        # The unqualified name, in the case the dictionary holds: OWNER.PKG is
        # the owner's PKG there, and the errors of a unit in another schema are
        # not in USER_ERRORS at all.
        bare = name.replace('"', "").rpartition(".")[2]
        try:
            rows = self.engine.adapter._rows(
                self.engine,
                "SELECT line, position, text FROM user_errors "
                "WHERE name = :1 AND type = :2 ORDER BY sequence", [bare, object_type])
        except Exception:
            return []
        return [(r[0], r[1], (r[2] or "").strip()) for r in rows]

    def _native_function(self, decl):
        """Give a database that cannot call back into this process its own copy.

        Postgres runs on a server: SELECT get_name(id) FROM emp found no
        function there, and every SQL use of a PL/SQL function failed.  The
        function is translated (sqlingpl.native) and created in the database,
        so SELECT lists, WHERE, DML and other clients can all call it.  One
        that cannot be translated still runs inside PL/SQL, and says why it
        cannot be called from SQL here.  SQLite and DuckDB need nothing:
        their SQL calls the interpreter directly.
        """
        from . import native
        if getattr(decl, "pipelined", False):
            # SQL reaches it only through TABLE(...), which runs it here and
            # hands the database its rows; there is nothing to translate.
            return
        sql, reason = native.compile_function(self.engine, decl, self._native_callee(decl.name),
                                              self._native_externals)
        if sql is None and reason is None:
            return
        name = decl.name.upper()
        if sql is not None:
            try:
                # one CREATE, or (a function that calls itself, on MariaDB) the
                # procedure that recurses and the function that calls it
                for statement in (sql if isinstance(sql, list) else [sql]):
                    self.engine.connection.execute(statement)
                self.engine.__dict__.pop("_native_overloads", None)
                self.native_functions[name] = None
                self._native_waiting.pop(name, None)
                self._native_retry(name)
                return
            except Exception as exc:
                reason = "the database refused it: %s" % str(exc).splitlines()[0]
                self._native_rollback()
        self.native_functions[name] = reason
        if reason.startswith("it calls"):
            self._native_waiting[name] = decl
        self._drop_native(decl.name)
        self._native_recheck_callers(name.split(".")[-1])
        self.report("FUNCTION %s works in PL/SQL but cannot be called from SQL on %s: %s"
                    % (name, self.engine.adapter.name, reason))

    def _native_callee(self, own_name):
        """For the translator: can the database call this name?  None when it
        can -- a SQL built-in, a function with its own copy there, or one this
        session knows nothing against -- else the reason it cannot."""
        from . import native
        own = (own_name or "").upper()

        def check(parts):
            name = ".".join(parts).upper()
            if name == own or name.split(".")[-1] == own.split(".")[-1] and len(parts) == 1:
                return None                      # recursion
            if len(parts) >= 2:
                package = parts[-2].upper()
                member = parts[-1].upper()
                if package in self.native_packages:
                    why = self.native_packages[package].get(member, "it is not a function of it")
                    if why is None:
                        return None
                    return "it calls %s, which has no %s copy (%s)" % (
                        name, self.engine.adapter.name, why)
                qualified = ".".join(parts[:-1])
                if self.catalog.load(qualified, "PACKAGE") is not None \
                        or qualified.upper() in self.packages:
                    return ("it calls %s, and package %s has no %s copy yet (its body has "
                            "not been created)" % (name, package, self.engine.adapter.name))
            if len(parts) == 2 and parts[0].upper() not in self.native_packages:
                # schema.function: the database must have that schema -- a name
                # it has never heard of is a package that has not arrived yet.
                backend = native.backend_for(self.engine)
                if backend is not None and hasattr(backend, "schema_exists") \
                        and self.catalog.load(name, "FUNCTION") is None \
                        and not backend.schema_exists(parts[0]):
                    return ("it calls %s, and the database has no schema %s -- most likely a "
                            "package function, and packages have no %s copy yet"
                            % (name, parts[0].upper(), self.engine.adapter.name))
            why = self.native_functions.get(name)
            if why is None and "." not in name:
                # get_user_id may be recorded as PURCH.GET_USER_ID: a bare call
                # reaches the one in a schema it resolves through.
                for schema in [own.split(".")[0]] * ("." in own) + self._resolution_schemas():
                    why = self.native_functions.get("%s.%s" % (schema.upper(), name))
                    if why is not None:
                        break
                if why is None:
                    refused = [r for k, r in self.native_functions.items()
                               if r and k.split(".")[-1] == name]
                    known = [k for k in self.native_functions if k.split(".")[-1] == name]
                    if refused and len(refused) == len(known):
                        why = refused[0]
            if why:
                return "it calls %s, which has no %s copy (%s)" % (
                    name, self.engine.adapter.name, why)
            return None
        return check

    def _native_externals(self, parts):
        """PKG.NAME (or OWNER.PKG.NAME) when NAME is an item of package PKG's
        spec: ("constant", its value) to inline -- a constants package is a
        common Oracle pattern -- or ("variable", why not), since a database
        function keeps no state.  None when it is no such thing."""
        if len(parts) == 1:
            # A standalone function called without brackets (get_user_id).
            name = parts[0]
            if self.catalog.load(name, "FUNCTION") is not None or \
                    any(self.catalog.load("%s.%s" % (schema, name), "FUNCTION") is not None
                        for schema in self._resolution_schemas()):
                return ("call", None)
            return None
        package = ".".join(parts[:-1])
        member = parts[-1].upper()
        items = self._spec_items(package)
        if items is None and len(parts) == 3:
            items = self._spec_items(parts[1])
        if items is None:
            return None
        constants, variables, functions = items
        if member in constants:
            return ("constant", constants[member])
        if member in functions:
            return ("call", None)
        if member in variables:
            return ("variable", "it uses the package variable %s.%s, and a database function "
                                "keeps no state between calls" % (parts[-2].upper(), member))
        return None

    def _spec_items(self, package):
        """({CONSTANT: default node}, {VARIABLE}) from a package spec, or None."""
        cache = self.__dict__.setdefault("_spec_items_cache", {})
        key = package.upper()
        if key in cache:
            return cache[key]
        found = None
        source = self.catalog.load(package, "PACKAGE")
        if source:
            try:
                spec = next((x for x in parse(source, "package %s" % package).items
                             if isinstance(x, ast.CreatePackage)), None)
            except Exception:
                spec = None
            if spec is not None:
                constants, variables, functions = {}, set(), set()
                for d in spec.declarations:
                    if isinstance(d, ast.VarDecl):
                        if d.constant and d.default is not None:
                            constants[d.name.upper()] = d.default
                        else:
                            variables.add(d.name.upper())
                    elif isinstance(d, ast.SubprogramDecl) and d.is_function:
                        functions.add(d.name.upper())
                found = (constants, variables, functions)
        cache[key] = found
        return found

    def _native_recheck_callers(self, name):
        """A function turned out to have no database copy: anything already
        given one that calls it would fail when it ran.  Translate those again
        -- the callee check now refuses them, and they go back to running in
        the engine, which can call the PL/SQL function."""
        pattern = re.compile(r"(?i)(?<![\w$#.]){}(?![\w$#])".format(re.escape(name)))
        for trigger, why in list(self.native_triggers.items()):
            if why is not None:
                continue
            source = self.catalog.load(trigger, "TRIGGER")
            if source and pattern.search(source):
                class _Item:
                    pass
                item = _Item()
                item.name, item.source = trigger, source
                self._native_trigger(item)
        for function, why in list(self.native_functions.items()):
            if why is not None or function.split(".")[-1] == name.upper():
                continue
            source = self.catalog.load(function, "FUNCTION")
            if source and pattern.search(source):
                try:
                    unit = next(x for x in parse(source, "function %s" % function).items
                                if isinstance(x, ast.CreateSubprogram))
                except Exception:
                    continue
                self._native_function(unit.subprogram)

    def _native_retry(self, arrived):
        """Try again the functions refused because they called ``arrived``
        before it had a copy -- load order is the script's, not ours."""
        arrived = arrived.upper()
        for name, unit in list(self._native_waiting.items()):
            if name.startswith("PACKAGE "):
                package = name[len("PACKAGE "):]
                reasons = " ".join(r for r in self.native_packages.get(package, {}).values() if r)
                if package != arrived and arrived in reasons.upper():
                    self._native_waiting.pop(name, None)
                    self._native_package(unit)
                continue
            reason = self.native_functions.get(name) or ""
            if arrived in reason.upper() and name != arrived:
                self._native_waiting.pop(name, None)
                self._native_function(unit)

    def _drop_native(self, name):
        """Remove a database copy left by an earlier, translatable version."""
        from . import native
        if native.backend_for(self.engine) is None:
            return
        try:
            self.engine.connection.execute("DROP FUNCTION IF EXISTS %s" % name)
            if self.engine.adapter.name == "mariadb" and "." not in name:
                # and the procedure a function that called itself ran in
                self.engine.connection.execute("DROP PROCEDURE IF EXISTS %s$rec" % name)
        except Exception:
            self._native_rollback()
        self.engine.__dict__.pop("_native_overloads", None)

    def _native_rollback(self):
        try:
            self.engine.connection.rollback()
        except Exception:
            pass

    def create_package(self, item):
        object_type = "PACKAGE BODY" if item.is_body else "PACKAGE"
        shown = item.name
        item.name = self._storage_name(item.name, object_type)
        self._reject_name_clash(item.name, object_type, item.or_replace)
        self.catalog.save(item.name, object_type, item.source, self._owner_for_new(item.name))
        self._owners = None
        # Drop any cached instance so the next reference reloads the new source.
        self.packages.pop(item.name.upper(), None)
        self._catalog_misses.discard(item.name.upper())
        self.__dict__.get("_spec_items_cache", {}).clear()
        self.commit_ddl()
        # Spec and body both go to an Oracle database, in the order the script
        # wrote them -- Oracle needs the spec before it will compile the body
        # -- and its verdict is the message, as for a standalone unit.
        if self.engine.adapter.native_oracle:
            if self._native_oracle_unit(item.name, object_type, item.source) is None:
                self.report("%s %s compiled." % (object_type, shown.upper()))
        else:
            self.report("%s %s compiled." % (object_type, shown.upper()))
        for d in item.declarations or []:
            if isinstance(d, ast.SubprogramDecl) and d.call_spec:
                self._report_call_spec(d, item.name)
        if item.is_body and not self.engine.adapter.native_oracle:
            self._native_package(item)

    def _native_package(self, body):
        """A package's FUNCTIONs get native copies too, in a schema named for
        the package, so SQL's pkg.f(x) runs in the database (see
        _native_function).  Those that cannot be translated say why."""
        from . import native
        spec = None
        spec_source = self.catalog.load(body.name, "PACKAGE")
        if spec_source:
            try:
                spec = next((x for x in parse(spec_source, "package %s" % body.name).items
                             if isinstance(x, ast.CreatePackage)), None)
            except Exception:
                spec = None
        results = native.compile_package(self.engine, body, spec, self._native_callee(body.name),
                                         self._native_externals)
        if results is None:
            return
        package = body.name.upper().split(".")[-1]
        backend = native.backend_for(self.engine)
        callable_before = sum(1 for r in (self.native_packages.get(package) or {}).values() if not r)
        members = {}
        try:
            backend.create_package_schema(package)
        except Exception as exc:
            self._native_rollback()
            reason = "the database refused its schema: %s" % str(exc).splitlines()[0]
            members = {d.name.upper(): reason for d, _sql, _why in results}
            results = []
        if results and hasattr(backend, "install_package"):
            # The database takes a package whole (MariaDB): the backend builds
            # its spec and body from the translations.
            public = [d.name for d in (spec.declarations if spec is not None else [])
                      if isinstance(d, ast.SubprogramDecl) and d.is_function]
            members = backend.install_package(package, results, public)
            results = []
        for decl, sql, reason in results:
            if sql is not None:
                try:
                    self.engine.connection.execute(sql)
                    members.setdefault(decl.name.upper(), None)
                    continue
                except Exception as exc:
                    self._native_rollback()
                    reason = "the database refused it: %s" % str(exc).splitlines()[0]
            if members.get(decl.name.upper()) is None and decl.name.upper() not in members:
                members[decl.name.upper()] = reason
        self.native_packages[package] = members
        self.engine.__dict__.pop("_native_overloads", None)
        missing = {n: r for n, r in members.items() if r}
        if missing:
            self.report("PACKAGE BODY %s: %d of %d functions callable from SQL on %s; not: %s"
                        % (package, len(members) - len(missing), len(members),
                           self.engine.adapter.name,
                           "; ".join("%s (%s)" % (n, r) for n, r in sorted(missing.items()))))
        if any(r.startswith("it calls") for r in missing.values()):
            self._native_waiting["PACKAGE " + package] = body
        else:
            self._native_waiting.pop("PACKAGE " + package, None)
        # Retry those waiting on this package only when it gained a callable
        # function: two packages that call each other otherwise retried each
        # other, unchanged, for ever (the App Builder's on Postgres)
        if len(members) - len(missing) > callable_before:
            self._native_retry(package)

    def _storage_name(self, name, object_type):
        """The name a new unit is kept under.  Its own, bare, as a rule -- found
        from every schema -- but when another schema already has a unit of
        that name (an application's APP and WWW each with a package AGENCY,
        as Oracle allows), this schema's is kept as SCHEMA.NAME: its own code
        finds it first (_resolution_schemas), the other schema's keeps the bare
        one, and APP.AGENCY still means APP's."""
        schema = (self._explicit_schema or "").upper()
        if "." in (name or "") or not schema:
            return name
        bare = name.strip('"').upper()
        qualified = "%s.%s" % (schema, bare)
        if object_type == "PACKAGE BODY":
            if self.catalog.load(qualified, "PACKAGE") is not None:
                return qualified
            kinds = ("PACKAGE BODY",)
        else:
            if self.catalog.load_any(qualified)[0] in ("PROCEDURE", "FUNCTION", "PACKAGE"):
                return qualified
            kinds = ("PROCEDURE", "FUNCTION", "PACKAGE")
        for kind in kinds:
            if self.catalog.load(bare, kind) is None:
                continue
            owner = self._owner_of(bare, "PACKAGE" if kind == "PACKAGE BODY" else kind)
            if owner is not None and owner != schema:
                return qualified
        return name

    def _owner_for_new(self, name):
        """CREATE f after ALTER SESSION SET CURRENT_SCHEMA = APP: APP owns f, as
        it would own app.f -- Oracle makes no difference.  Recorded beside the
        bare name so APP.F finds it from any schema and it runs as APP."""
        if "." in (name or "") or not self._explicit_schema:
            return None
        return self._explicit_schema

    def _owns(self, schema, name):
        """Does SCHEMA own the unit stored under the bare NAME (catalog owner)?

        From a map read once and dropped whenever a unit is created or dropped:
        SQL's call resolution asks this on the way past every dotted name, and
        the catalog read is itself SQL with a dotted table name in it -- so the
        read must not ask again while it runs.
        """
        schema = (schema or "").strip('"').upper()
        return any(self._owner_of(name, t) == schema
                   for t in ("FUNCTION", "PROCEDURE", "PACKAGE"))

    def _owner_of(self, name, object_type):
        """The recorded owner of the unit stored under the bare NAME, or None."""
        if self._owners is None:
            if self._owners_loading:
                return None
            self._owners_loading = True
            try:
                self._owners = self.catalog.owners()
            except Exception:
                self._owners = {}
            finally:
                self._owners_loading = False
        return self._owners.get(((name or "").strip('"').upper(), object_type))

    def _reject_name_clash(self, name, object_type, or_replace):
        """ORA-00955 for a CREATE over something that already exists.

        Overwriting is what OR REPLACE is for, so a CREATE without it that
        silently replaced working code would lose the one signal the clause
        carries.  Procedures, functions and packages share a namespace, so any
        of them collides with any other; a package body collides only with
        another body, since a body and its spec are meant to share a name.
        """
        if object_type == "PACKAGE BODY":
            clash = not or_replace and self.catalog.load(name, "PACKAGE BODY") is not None
        else:
            existing, _ = self.catalog.load_any(name)
            # OR REPLACE replaces a unit of its own kind only: CREATE OR
            # REPLACE PACKAGE p over a procedure p is ORA-00955 too
            clash = existing in ("PROCEDURE", "FUNCTION", "PACKAGE") and (
                not or_replace or existing != object_type)
        if clash:
            raise PlsqlError(
                -955, "name is already used by an existing object")

    _DROPPED = re.compile(
        r"^\s*DROP\s+(?:TABLE|VIEW)\s+(?:IF\s+EXISTS\s+)?"
        r'("?[A-Za-z_][\w$#]*"?)', re.IGNORECASE)

    def _forget_comments_of(self, sql):
        """A dropped table's comments and object grants go with it, as
        they do in Oracle."""
        match = self._DROPPED.match(sql)
        if match:
            name = match.group(1).strip('"')
            self.catalog.drop_comments(name)
            # Object grants against this table are unreachable once the
            # table is gone; drop them under whichever schema owned it.
            self.catalog.revoke_all_object(
                self._current_user_upper() or "", name)

    def attach_schemas(self):
        """Make the session's other schemas available.

        Run before anything else touches the database, and again after a
        CONNECT, since an attachment belongs to a connection rather than to a
        file and does not survive one being replaced.
        """
        self.engine.attach_registered_schemas()
        for name, path in self.attachments:
            # A file that is not there yet is made, rather than refused:
            # naming a schema is how one is brought into being everywhere
            # else, and onboarding a new schema should not need a separate
            # step to create an empty file first.
            fresh = path != ":memory:" and not os.path.exists(path)
            # The caller's path wins over the register's: a bundle unpacked
            # somewhere new still registers each schema at the path it was
            # saved from, and attach_registered_schemas() above has already
            # put that one under the name -- so ATTACH would refuse it as
            # "already in use" (owart opening a two-schema bundle did).
            if self.engine._is_attached(name):
                self.engine.execute("DETACH DATABASE %s" % name, internal=True)
            try:
                self.engine.execute(
                    "ATTACH DATABASE '%s' AS %s"
                    % (path.replace("'", "''"), name), internal=True)
            except PlsqlError as exc:
                raise PlsqlError(
                    -12154, "cannot attach %r as %s: %s"
                    % (path, name.upper(), exc.message)) from None
            self.engine.register_schema(name, path)
            self.engine._create_dual(where=name)
            if fresh:
                self.engine.created_schemas.append(name.upper())
        self.engine.ensure_dual_everywhere()
        if self.attachments:
            self.engine.invalidate_schema_cache()

    def install_dictionary(self):
        """Create Oracle's dictionary views over this connection.

        The tables they read are created first: DuckDB checks a view's body
        when the view is made, so a dictionary built before the catalog would
        simply not appear.  All of it is internal, so none of it disturbs a
        transaction the script has open.
        """
        try:
            self.catalog.ensure()
            self.catalog.ensure_comments()
            # DuckDB checks a view's body when the view is made, so every
            # table the dictionary reads has to exist by now.
            self.catalog.ensure_constraints()
            self.catalog.ensure_triggers()
            self.catalog.ensure_links()
            self.catalog.ensure_users()
            self.catalog.ensure_views()
            # DuckDB verifies each view's body at CREATE VIEW time; the role
            # and grant tables have to exist before DBA_ROLES et al. can be
            # defined against them.
            self.catalog.ensure_roles()
            self.catalog.ensure_grants()
            # Same reason: DBA_CONTEXT and ALL_CONTEXT are defined over the
            # context table, and a session that reads them before any CREATE
            # CONTEXT has to find it there.
            self.catalog.ensure_contexts()
            # And USER_SYNONYMS / ALL_SYNONYMS read this one.
            self.catalog.ensure_synonyms()
            # Postgres reads the session's user from a setting that was set on
            # CONNECT and ALTER SESSION only: until then every OWNER in the
            # dictionary, USER_SYNONYMS' filter among them, said WEB_USER.
            self._seed_pg_session_user()
            self.catalog.backfill_triggers(triggers.parse, session_user())
            self._temp_tables_exist = bool(self.catalog.temp_tables())
            self.sync_session_temp_tables()
            self.engine.restore_object_columns()
        except PlsqlError:
            return                     # read-only, or another engine's file
        if self.engine.sequences is not None:
            # Eagerly: the first load would otherwise happen inside NEXTVAL,
            # in the middle of the query that called it, and SQLite will not
            # run a statement from within a function on the same connection.
            try:
                self.engine.sequences.ensure()
            except PlsqlError:
                pass
        # Dictionary views are per-engine: SQLite reads pragma_table_list,
        # DuckDB reads its own catalogs, Postgres / pgLite read
        # information_schema and pg_indexes.  dictionary.definitions()
        # picks the right shape; install() writes them.
        dictionary.install(
            self.engine.engine,
            lambda sql: self.engine.execute(sql, internal=True),
            lambda sql: self.engine.execute(sql, fetch=True,
                                            internal=True).rows,
            system=self.engine.system, schema_map=self.engine.schema_map)
        self.engine.invalidate_schema_cache()

    def clear_temp_tables(self, on_commit):
        """Dispose of session-data tables at commit.

        ``DELETE``  -- empty the rows (Oracle GLOBAL default).
        ``DROP``    -- drop the whole table (Oracle 18c PRIVATE
                       ``ON COMMIT DROP DEFINITION``); the catalog
                       row goes with it so the shape doesn't survive.
        ``PRESERVE`` is not handed to this method -- rows stay.

        Run before the commit so the disposal is part of the same
        transaction, matching Oracle.
        """
        names = [n for n, rule in self._private_temp.items() if rule == on_commit]
        if self._temp_tables_exist:
            names += [n for n in self.catalog.temp_tables(on_commit)
                      if not self._is_private_temp(n)]
        for name in names:
            try:
                if on_commit == "DROP":
                    self.engine.execute("DROP TABLE IF EXISTS %s" % name)
                    if self._private_temp.pop(name.upper(), None) is None:
                        self.catalog.forget_temp_table(name)
                else:
                    # This session's copy: the database finds it first.
                    self.engine.execute("DELETE FROM %s" % name)
            except PlsqlError:
                continue

    def sync_session_temp_tables(self):
        """A copy, on this connection, of each global temporary table -- the
        ones made by other sessions since this one opened included."""
        try:
            names = self.catalog.temp_tables()
        except Exception:
            return
        if names:
            self._temp_tables_exist = True
        for name in names:
            if not self._is_private_temp(name):
                self.engine.make_session_temp(name)

    def _is_private_temp(self, name):
        return str(name).rpartition(".")[2].strip('"').upper().startswith(self._PRIVATE_TEMP_PREFIX)

    _PRIVATE_TEMP_PREFIX = "ORA$PTT_"

    def create_temporary_table(self, item):
        """Make the table and remember what the next COMMIT should do
        to it.

        Three commit policies:
          * ``DELETE``   -- clear the rows (Oracle GLOBAL default).
          * ``PRESERVE`` -- leave the rows (shows up on both GLOBAL and
            PRIVATE forms).
          * ``DROP``     -- drop the definition itself (Oracle 18c
            PRIVATE default).  The row stays in the catalog with
            the DROP marker; the COMMIT handler issues ``DROP TABLE
            IF EXISTS`` and removes the catalog row.

        PRIVATE temporary tables must carry the Oracle-standard
        ``ORA$PTT_`` name prefix.  Reporting a mismatch rather than
        silently permitting matches Oracle's own ORA-14451, so a
        ported script fails here the way it would fail there.
        """
        scope = getattr(item, "scope", "GLOBAL").upper()
        on_commit = (item.on_commit or "DELETE").upper()
        if scope == "PRIVATE":
            bare = item.name.rpartition(".")[2].strip('"')
            if not bare.upper().startswith(self._PRIVATE_TEMP_PREFIX):
                raise PlsqlError(
                    -14451,
                    "ORA-14451: private temporary table name %s does "
                    "not start with the required prefix %s"
                    % (item.name, self._PRIVATE_TEMP_PREFIX))
        if scope == "PRIVATE":
            # The session's alone, definition and rows: a temporary table of
            # this connection, gone at its end.
            self.engine.execute("%s %s (%s)" % (self.engine.adapter.temp_table_create,
                                                item.name, item.body))
            self.engine.invalidate_schema_cache()
            self._private_temp[item.name.upper()] = on_commit
            self.report("Table created.")
            return
        self.engine.execute("CREATE TABLE %s (%s)" % (item.name, item.body))
        self.engine.invalidate_schema_cache()
        self.catalog.record_temp_table(item.name, on_commit)
        self._temp_tables_exist = True
        self.commit_ddl()
        self.engine.make_session_temp(item.name)
        self.report("Table created.")

    def create_materialized_view(self, item):
        """Made as a plain view: the rows are the same and never stale."""
        verb = "CREATE VIEW"
        if item.or_replace and not self.engine.adapter.supports_create_or_replace_view:
            self.engine.execute("DROP VIEW IF EXISTS %s" % item.name)
        elif item.or_replace:
            verb = "CREATE OR REPLACE VIEW"
        # Through prepare, like any other statement: SYSDATE, USER and the
        # rest are rewritten there, and a view stored without that fails
        # every query ("no such column: SYSDATE").
        prepared, params = self.engine.prepare(
            "%s %s AS %s" % (verb, item.name, item.query),
            self.make_resolver(self.globals))
        self.engine.execute(prepared, params)
        self.engine.invalidate_schema_cache()
        self.commit_ddl()
        self.report("Materialized view %s created as a view." % item.name.upper())

    def schema_type_source(self, name):
        """The recorded source of a schema-level type, or None.

        Cached both ways: a hit, because expanding an object table asks for
        the same type once per statement, and a miss, because every ordinary
        `v NUMBER` declaration would otherwise cost a catalog query.
        """
        key = str(name).upper().strip('"')
        if key in self._schema_types:
            return self._schema_types[key]
        # Asking the catalog runs a statement, and that statement passes the
        # very checks that call this -- including the CREATE TABLE the catalog
        # issues to bring itself into being. Without this the lookup calls
        # itself until the stack gives out, which it does as a segfault
        # rather than an error.
        if self._loading_schema_type:
            return None
        self._loading_schema_type = True
        try:
            source = self.catalog.load(key, "TYPE")
        except Exception:
            source = None
        finally:
            self._loading_schema_type = False
        if source is None:
            from . import object_types
            source = object_types.builtin_source(key)      # SDO_GEOMETRY and its parts
        self._schema_types[key] = source
        return source

    def create_type(self, item):
        """Keep a schema-level type's source.

        Nothing here can declare a variable of one yet, so it is stored
        rather than compiled -- visible in USER_OBJECTS, and not lost.

        Spec and body are separate catalog entries: an Oracle export
        emits them back-to-back, both named the same, and without the
        split the body would clobber the spec and ``_expand_object_table``
        would be handed a procedural block in place of the attribute
        list, with no object attributes to find.
        """
        object_type = "TYPE BODY" if item.is_body else "TYPE"
        self.catalog.save(item.name, object_type, item.source)
        self._catalog_misses.discard(item.name.upper())
        self._type_methods.pop(item.name.upper(), None)
        # Only the spec goes in the attribute-lookup cache -- the body
        # has procedural source, not an ``AS OBJECT`` list, and would
        # make ``attributes()`` return None if read back.
        if not item.is_body:
            key = item.name.upper()
            self._schema_types[key] = item.source
            # Also cache under the bare name so a nested attribute like
            # ``LOC loc_type`` (unqualified, inside a schema-qualified
            # type's body) resolves back to this entry.  Only populate
            # when there's no existing bare-name entry pointing elsewhere.
            if "." in key:
                bare = key.rpartition(".")[2]
                self._schema_types.setdefault(bare, item.source)
        self.commit_ddl()
        if self.engine.adapter.native_oracle:
            if self._native_oracle_unit(item.name, object_type, item.source) is None:
                self.report("%s %s compiled." % (object_type, item.name.upper()))
            return
        self.report("%s %s recorded." % (object_type, item.name.upper()))

    def create_directory(self, item):
        """``CREATE DIRECTORY`` -- the alias UTL_FILE opens a file through."""
        self.directories[item.name.upper()] = item.path
        self.report("Directory %s created." % item.name.upper())

    # Ceiling on how deep a chain of trigger firings can go before we assume
    # a cycle (A fires DML on B, B fires DML on A, ...) and stop.  Oracle has
    # no fixed limit; 32 is generous for real triggers and small enough to
    # stop a mistake from filling the recursion stack.
    _MAX_TRIGGER_DEPTH = 32

    def _invalidate_trigger_index(self):
        """Force the next DML that consults the index to rebuild it.

        Kept on the interpreter (rather than on the catalog) because the
        index carries parsed body ASTs, which are an interpreter concern --
        the catalog only knows the text.
        """
        self._trigger_index = None

    def _get_trigger_index(self):
        """The current index, building it from the catalog if invalidated."""
        if self._trigger_index is None:
            try:
                rows = self.catalog.all_triggers()
            except Exception:
                # A brand-new database where ensure_triggers has never run
                # has no rows and no table.  Empty index; try again next time.
                rows = []
            # Triggers the database runs itself (sqlingpl.native) are not fired
            # here as well: that would run each of them twice.  Asked of the
            # database, so a copy made in an earlier session counts too.
            from . import native
            if self.engine.adapter.native_oracle:
                # Oracle fires all of them.  Each one recorded here was
                # created there as well, and the ones that were already in the
                # schema when the form was pointed at it were never recorded
                # here at all -- so firing any of them here is a second fire.
                # What is left is one the database refused, which keeps firing
                # in the engine as it does on the other backends.
                rows = [r for r in rows
                        if self.native_triggers.get((r[1] or "").upper())]
            backend = native.backend_for(self.engine)
            if backend is not None and hasattr(backend, "native_trigger_names"):
                in_database = backend.native_trigger_names()
                rows = [r for r in rows if (r[1] or "").upper() not in in_database]
            try:
                orders = self.catalog.trigger_orders() if rows else {}
            except Exception:
                orders = {}
            self._trigger_index = trigger_dispatch.TriggerIndex(
                rows, session_user(), orders)
        return self._trigger_index

    def _fire_statement_triggers(self, event, owner, table, timing, line):
        """Fire every enabled statement-level trigger matching a DML.

        Called twice per DML -- once with ``timing='BEFORE'``, once with
        ``timing='AFTER'``.  A trigger body that raises stops the sequence,
        matching Oracle's rule: an unhandled exception in a trigger aborts
        the statement.
        """
        array = self._array_insert
        if array is not None and event == "INSERT" and array["table"] == (owner, table) \
                and not array.get("firing"):
            return                     # the FORALL fires them once, around all of it
        index = self._get_trigger_index()
        compounds = index.compounds_for(owner, table, event)
        if timing == "BEFORE":
            # a COMPOUND trigger's state lasts one statement: made before it runs
            for whole in compounds:
                self._compound_states.setdefault(whole.name, []).append(
                    self._compound_scope(whole, line))
        entries = index.for_dml(owner, table, event, timing, "STATEMENT")
        try:
            for entry in entries:
                self._run_trigger_body(entry, event, line)
        finally:
            if timing == "AFTER":
                for whole in compounds:
                    stack = self._compound_states.get(whole.name)
                    if stack:
                        stack.pop()

    def _compound_scope(self, whole, line):
        """The declarations a COMPOUND trigger's sections share, made fresh."""
        scope = Scope(parent=self.globals, kind="block", label="__COMPOUND__%s" % whole.name)
        if whole.compound_declarations:
            program = parse("DECLARE %s BEGIN NULL; END;" % whole.compound_declarations,
                            "<trigger %s>" % whole.name)
            block = next((x for x in program.items if isinstance(x, ast.Block)), None)
            if block is not None:
                self.process_declarations(block.declarations, scope)
        return scope

    def _trigger_parent_scope(self, entry, line):
        """Where a trigger body's scope hangs: a COMPOUND trigger's section under
        the state its statement made (made now if none was), any other under the
        globals."""
        if entry.compound_declarations is None:
            return self.globals
        stack = self._compound_states.setdefault(entry.name, [])
        if not stack:
            whole = type("Whole", (), {"name": entry.name,
                                       "compound_declarations": entry.compound_declarations})
            stack.append(self._compound_scope(whole, line))
        return stack[-1]

    def _rewrite_where_current_of(self, sql, scope, line):
        """Rewrite ``UPDATE t SET ... WHERE CURRENT OF c`` /
        ``DELETE FROM t WHERE CURRENT OF c`` to a rowid predicate.

        Oracle's CURRENT OF resolves to "the row that cursor c is parked
        on."  No engine underneath has the clause.  SQLite and DuckDB
        expose a stable per-row identifier (``rowid``), and where there is
        none (MariaDB, Postgres) the table's primary key names the row; the
        cursor captured it on its last FETCH -- _open_cursor_with_for_update
        injects it when the SELECT is FOR UPDATE.  Replace the clause with
        ``WHERE rowid = <value>`` or ``WHERE (k1, k2) = (<v1>, <v2>)``,
        inlined; the values came from our own driver, so there is no
        injection concern.

        Fails with a clear message if (a) the cursor isn't declared or
        isn't open, (b) the cursor's SELECT was not FOR UPDATE on a
        single table (so no rowid was captured), (c) the cursor is
        parked between rows or past the last row, or (d) the engine
        has no rowid and the table no primary key.  Returns the SQL
        unchanged when the pattern isn't present.
        """
        from .sql_engine import _sub_outside_string_literals
        if not _CURRENT_OF.search(sql):
            return sql

        def replace(match):
            name = match.group(1)
            cursor = self.resolve_cursor_variable([name], scope, line)
            if not cursor.is_open:
                raise errors.predefined("INVALID_CURSOR", line=line)
            if cursor.base_table is None or cursor.rowid_column is None:
                raise PlsqlError(
                    -1002, "fetch out of sequence: cursor '%s' is not a"
                    " single-table FOR UPDATE cursor" % name, line=line)
            rowid = cursor.current_rowid
            if rowid is None:
                raise PlsqlError(
                    -1002, "fetch out of sequence: cursor '%s' has no"
                    " current row" % name, line=line)
            return "WHERE %s = %s" % (cursor.rowid_column,
                                      self._format_rowid_literal(rowid))

        return _sub_outside_string_literals(_CURRENT_OF, replace, sql)

    @staticmethod
    def _format_rowid_literal(value):
        """A rowid rendered as a SQL literal.  SQLite and DuckDB rowids
        are integers; a non-integer value from a future adapter is
        quoted as a string.  The value came from the driver, so no
        caller input flows through here."""
        if isinstance(value, tuple):
            # A composite primary key, for (k1, k2) = (v1, v2).
            return "(%s)" % ", ".join(Interpreter._format_rowid_literal(v) for v in value)
        if isinstance(value, bool):
            return "1" if value else "0"
        if isinstance(value, int):
            return str(value)
        if isinstance(value, Decimal):
            return format(value, "f")
        if isinstance(value, float):
            return repr(value)
        if isinstance(value, datetime.datetime):
            return "TIMESTAMP '%s'" % value.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(value, datetime.date):
            return "DATE '%s'" % value.isoformat()
        return "'%s'" % str(value).replace("'", "''")

    def _seed_pg_session_user(self):
        """The session's user, as the Postgres dictionary functions read it --
        the setting alone: the search_path is CONNECT's and ALTER SESSION's to
        move, and a session that has done neither keeps its own."""
        from . import adapters as _adapters
        if not isinstance(self.engine.adapter, _adapters.PostgresAdapter):
            return
        name = self._current_user_upper()
        if not name:
            return
        try:
            self.engine.connection.execute(
                "SET \"sqlingpl.session_user\" = '%s'" % name.replace("'", "''"))
        except Exception:
            self._pg_recover()

    def _push_pg_session_user(self, name):
        """Mirror the Python-side session_user to Postgres session state.

        SQLite registers sqlingpl_session_user() as a Python callback
        that reads live state, so a change picks itself up at the next
        query.  Postgres has no such hook: the function reads from
        ``current_setting('sqlingpl.session_user', true)`` and that
        value only changes if someone issues SET.  Called wherever
        set_session_user() is called, so dictionary views keep
        reporting the right OWNER.

        Also updates ``search_path`` so unqualified DDL / DML resolves
        against the new schema first.  Dan hit this on the Playground:
        after ``ALTER SESSION SET CURRENT_SCHEMA = SUMMIT`` a bare
        ``CREATE TABLE foo`` was landing in ``public`` while
        ``CREATE TABLE SUMMIT.bar`` landed in SUMMIT, which is not what
        Oracle's CURRENT_SCHEMA means.  Putting the chosen schema at
        the head of ``search_path`` is Postgres's equivalent of what
        Oracle does implicitly.  ``public`` and the sqlingpl_sys
        schema stay on the path behind it so built-ins keep resolving.
        """
        from . import adapters as _adapters
        from .sql_engine import SYSTEM_SCHEMA
        if not isinstance(self.engine.adapter, _adapters.PostgresAdapter):
            self.engine.adapter.push_session_user(self.engine, name)
            return
        # Two settings, each on its own: one failing must not stop the other.
        # SESSION_USER is a reserved word in Postgres, so the setting's name is
        # quoted -- unquoted, the SET was a syntax error, and because the
        # search_path change sat in the same try it never ran either: after
        # ALTER SESSION SET CURRENT_SCHEMA every new table went to public.
        escaped = str(name or "").replace("'", "''")
        try:
            self.engine.connection.execute(
                "SET \"sqlingpl.session_user\" = '%s'" % escaped)
        except Exception:
            self._pg_recover()
        schema = str(name or "").strip().lower()
        # SUMMIT, SUMMIT.foo, "Mixed Case" are all legal Oracle
        # identifiers; Postgres folds unquoted names to lower,
        # which is what the ALTER SESSION target becomes once
        # created via create_schema (lowercased unless quoted).
        if schema:
            safe = schema.replace('"', '""')
            try:
                self.engine.connection.execute(
                    'SET search_path = "%s", public, %s'
                    % (safe, SYSTEM_SCHEMA))
            except Exception:
                self._pg_recover()

    def _pg_recover(self):
        """A failed statement inside a transaction aborts it on Postgres."""
        try:
            if getattr(self.engine.connection, "info", None) is not None \
                    and self.engine.connection.info.transaction_status == 3:
                self.engine.connection.rollback()
        except Exception:
            pass

    def _rewrite_view_dml(self, event, table, prepared):
        """Rewrite a DML onto the view's base table, if the target name is
        a view sqlingpl recognised as a simple projection.

        Returns the rewritten SQL, or None if nothing applied.  A
        VirtualColumnError raised by the rewrite -- a non-NULL value for
        a column that projects out as NULL / a literal -- is surfaced
        as ORA-01733, matching Oracle's wording.
        """
        from . import view_dml
        key = table.upper().strip('"')
        mapping = self.updatable_views.get(key)
        if mapping is None:
            mapping = self._stored_view_mapping(key)
        if mapping is None:
            return None
        # A RETURNING clause is set aside for the rewrite and put back after,
        # its view columns named as the base table's.
        m = re.search(r"\s+RETURNING\s+(.*)$", prepared, re.IGNORECASE | re.DOTALL)
        body = prepared[:m.start()] if m else prepared
        try:
            if event == "INSERT":
                rewritten = view_dml.rewrite_insert(body, mapping)
            elif event == "UPDATE":
                rewritten = view_dml.rewrite_update(body, mapping)
            elif event == "DELETE":
                rewritten = view_dml.rewrite_delete(body, mapping)
            else:
                rewritten = None
            if rewritten is None or m is None:
                return rewritten
            columns = []
            for part in m.group(1).split(","):
                name = part.strip().strip('"').upper()
                columns.append(mapping.columns.get(name) or part.strip())
            return "%s RETURNING %s" % (rewritten, ", ".join(columns))
        except view_dml.VirtualColumnError as exc:
            raise PlsqlError(-1733, "virtual column not allowed here: "
                             + str(exc)) from None
        return None

    def _stored_view_mapping(self, name):
        """The updatable-view mapping for a view made in an earlier session.

        updatable_views is filled at CREATE VIEW time and lives with the
        session, so a database opened again -- a bundle, a .db -- had none,
        and every write through a simple view (Forms code deletes from
        PURCH.TBLPWF_PROCESS_LOCK_V) was refused as DML on a view.  The view's
        text is still in the catalog: parsed once here, and a name that is
        not a simple view is remembered so a table costs one lookup.
        """
        from . import view_dml
        misses = self.__dict__.setdefault("_view_dml_misses", set())
        if name in misses:
            return None
        texts = []
        for query in ("SELECT text FROM %s WHERE upper(view_name) = ?"
                      % self.engine.system_table(self.engine.XVIEW_TABLE),
                      "SELECT text FROM %s WHERE upper(view_name) = ?"
                      % self.catalog.table("sqlingpl_view")):
            texts += [r[0] for r in self.engine.probe(query, (name,)) or []]
        for text in texts:
            try:
                parsed = view_dml.parse_simple_view(text)
            except Exception:
                parsed = None
            if parsed is not None and parsed[0] == name:
                self.updatable_views[name] = parsed[1]
                return parsed[1]
        misses.add(name)
        return None

    def _execute_dml_with_triggers(self, prepared, params, line):
        self._dml_texts.append(prepared)
        depths = {name: len(stack) for name, stack in self._compound_states.items()}
        try:
            return self._execute_dml_with_triggers_body(prepared, params, line)
        finally:
            self._dml_texts.pop()
            # a statement that failed between BEFORE and AFTER leaves no COMPOUND state behind
            for name, stack in self._compound_states.items():
                del stack[depths.get(name, 0):]

    def _updating_columns(self):
        """Upper-case names of the columns the UPDATE being fired sets, for
        UPDATING('COL'); None when the statement's SET list cannot be read."""
        texts = self.__dict__.get("_dml_texts") or []
        if not texts:
            return None
        from .mariadb import set_assignments
        shape = trigger_dispatch.parse_update(texts[-1])
        if shape is not None:
            return {column.upper() for column, _ in shape.assignments}
        assigned = set_assignments(texts[-1])
        return {column.upper() for column in assigned} if assigned else None

    def _declare_trigger_predicates(self, scope, event):
        scope.declare_variable("INSERTING", BooleanType(),
                               value=(event == "INSERT"))
        scope.declare_variable("UPDATING", BooleanType(),
                               value=(event == "UPDATE"))
        scope.declare_variable("DELETING", BooleanType(),
                               value=(event == "DELETE"))
        # UPDATING('COL') reads this (see index_or_method).
        scope.declare_variable("\x00UPDATING_COLUMNS", AnyType(),
                               value=self._updating_columns() if event == "UPDATE"
                               else None)

    def _execute_dml_with_triggers_body(self, prepared, params, line):
        """Run a user DML with statement + row + INSTEAD OF triggers.

        Called from st_sql_passthrough (top-level DML) and st_dml (DML
        inside a PL/SQL block, without RETURNING INTO -- see st_dml for
        the RETURNING-INTO branch).  DDL and queries are handled by their
        own paths.
        """
        # ``SET TRIGGERS OFF`` short-circuits every trigger during a bulk
        # load: no classify, no index build, no row-trigger replay, so the
        # engine just runs the raw DML.  Oracle's own impdp emits per-table
        # DISABLE / ENABLE around a load for the same reason; the session
        # switch is the sqling convenience for the whole script.
        if not self.settings.triggers:
            self.engine.execute(prepared, params)
            self.implicit_cursor.record(self.engine.rowcount)
            return
        if multitable.MULTITABLE_HEAD.match(prepared):
            if self._multitable_with_triggers(prepared, params, line):
                return
            # INSERT ALL / INSERT FIRST without triggers on its targets: an
            # INSERT ... SELECT per INTO (sqlingpl.multitable)
            def fetch(sql, values):
                result = self.engine.execute(sql, values, fetch=True)
                return result.columns, result.rows

            def insert(sql, values):
                self._execute_dml_with_triggers(sql, values, line)
                return self.implicit_cursor.rowcount

            self.implicit_cursor.record(multitable.run(prepared, params, fetch, insert))
            return
        event, table_owner, table = trigger_dispatch.classify_dml(prepared)
        if event == "MERGE" and table is not None:
            return self._execute_merge_with_triggers(prepared, params, table_owner, table, line)
        # Updatable-view routing: if the target is a view sqlingpl parsed
        # as a flat projection off one base table, rewrite the statement
        # onto the base before anything else runs.  Oracle routes these
        # key-preserved writes silently; our rewrite keeps that promise
        # on backends that have no such automatic rule.
        if event is not None and table is not None:
            prepared = self._rewrite_view_dml(event, table, prepared) or prepared
            event, table_owner, table = trigger_dispatch.classify_dml(prepared)
        row_before = ()
        row_after = ()
        instead_of = ()
        if event is not None and table is not None:
            self._fire_statement_triggers(event, table_owner, table,
                                            "BEFORE", line)
            index = self._get_trigger_index()
            row_before = index.for_dml(table_owner, table, event,
                                        "BEFORE", "ROW")
            row_after = index.for_dml(table_owner, table, event,
                                        "AFTER", "ROW")
            if event == "INSERT":
                instead_of = index.for_dml(table_owner, table, event,
                                             "INSTEAD OF", "ROW")

        if instead_of:
            handled = self._run_instead_of_insert(
                prepared, params, table_owner, table, instead_of, line)
            if handled:
                if event is not None and table is not None:
                    self._fire_statement_triggers(event, table_owner, table,
                                                    "AFTER", line)
                return

        replayed = False
        if event == "INSERT" and row_before and not _has_returning(prepared):
            replayed = self._run_insert_with_row_triggers(
                prepared, params, table_owner, table, row_before, row_after,
                line)
        elif event == "UPDATE" and (row_before or row_after) \
                and not _has_returning(prepared):
            replayed = self._run_update_with_row_triggers(
                prepared, params, table_owner, table, row_before, row_after,
                line)
        elif event == "DELETE" and row_before and not _has_returning(prepared):
            replayed = self._run_delete_with_row_triggers(
                prepared, params, table_owner, table, row_before, row_after,
                line)

        if replayed:
            pass
        elif row_after and event in ("INSERT", "DELETE") \
                and not _has_returning(prepared):
            # RETURNING * gives us :NEW (INSERT) or :OLD (DELETE) with the
            # actual columns Oracle applied.
            result = self.engine.execute(prepared + " RETURNING *", params,
                                          fetch=True)
            self._fire_row_triggers(row_after, result.columns, result.rows,
                                     event, line)
        else:
            self.engine.execute(prepared, params)

        # the statement's own count, before an AFTER statement trigger runs
        # SQL of its own and the engine's count is that trigger's
        count = self.engine.rowcount
        if event is not None and table is not None:
            self._fire_statement_triggers(event, table_owner, table,
                                            "AFTER", line)
        if not replayed:
            self.implicit_cursor.record(count)

    def _multitable_with_triggers(self, prepared, params, line):
        """INSERT ALL / FIRST whose targets have triggers, fired as Oracle 26ai
        fires them: each INTO's BEFORE statement triggers, in order (twice for
        a table two INTOs name); then source row by source row, each INTO it
        takes, BEFORE ROW as the row is written; then the AFTER ROWs INTO by
        INTO; then each INTO's AFTER statement triggers.  False when no target
        has a trigger -- the plain path is quicker."""
        kind, branches, subquery, first = multitable.parse(prepared)
        intos = multitable.flat_intos(branches)
        index = self._get_trigger_index()
        targets = []
        for _branch, into in intos:
            _event, owner, table = trigger_dispatch.classify_dml("INSERT INTO %s VALUES (1)" % into.table)
            targets.append((owner, table))
        def has_triggers(owner, table):
            return any(index.for_dml(owner, table, "INSERT", timing, level)
                       for timing in ("BEFORE", "AFTER") for level in ("ROW", "STATEMENT")) \
                or index.compounds_for(owner, table, "INSERT")
        if not any(has_triggers(o, t) for o, t in targets):
            return False
        params = list(params or [])
        for owner, table in targets:
            self._fire_statement_triggers("INSERT", owner, table, "BEFORE", line)
        result = self.engine.execute(subquery, params[first:], fetch=True)
        names = [multitable._name(c, k) for k, c in enumerate(result.columns)]
        pending = [[] for _ in intos]
        total = 0
        array, saved = {"table": None, "pending": None, "firing": False}, self._array_insert
        try:
            for row in result.rows:
                flags_sql, flag_params, count = multitable.flags_query(branches, names, params)
                flags = list(self.engine.execute(flags_sql, flag_params + list(row),
                                                 fetch=True).rows[0])[:count] if count else []
                taken = multitable.chosen(kind, branches, [bool(f) for f in flags])
                for k, (branch, into) in enumerate(intos):
                    if branch not in taken:
                        continue
                    owner, table = targets[k]
                    sql, values = multitable.into_insert(into, names, params)
                    before = index.for_dml(owner, table, "INSERT", "BEFORE", "ROW")
                    after = index.for_dml(owner, table, "INSERT", "AFTER", "ROW")
                    if before or after:
                        # statement triggers are fired above and below; AFTER ROWs wait
                        array["table"], array["pending"] = (owner, table), pending[k]
                        self._array_insert = array
                        replayed = self._run_insert_with_row_triggers(
                            sql, values + list(row), owner, table, before or [], after, line)
                        self._array_insert = saved
                        if replayed:
                            total += self.implicit_cursor.rowcount or 0
                            continue
                    self.engine.execute(sql, values + list(row))
                    total += self.engine.rowcount or 0
        finally:
            self._array_insert = saved
        for k, (owner, table) in enumerate(targets):
            after = index.for_dml(owner, table, "INSERT", "AFTER", "ROW")
            for columns, rows in pending[k]:
                self._fire_row_triggers(after, columns, rows, "INSERT", line)
        for owner, table in targets:
            self._fire_statement_triggers("INSERT", owner, table, "AFTER", line)
        self.implicit_cursor.record(total)
        return True

    def _execute_merge_with_triggers(self, prepared, params, owner, table, line):
        """A MERGE, with its target's triggers fired as Oracle 26ai fires them:
        BEFORE INSERT and BEFORE UPDATE statement triggers (for the clauses it
        has), the updated rows' BEFORE / AFTER ROW one row at a time, the
        inserted rows' in batches as any INSERT's, then AFTER INSERT and AFTER
        UPDATE.  Without triggers it runs as before (SqlEngine._execute_merge)."""
        from . import merge as merge_sql
        index = self._get_trigger_index()
        rows = {(event, timing): index.for_dml(owner, table, event, timing, "ROW")
                for event in ("INSERT", "UPDATE") for timing in ("BEFORE", "AFTER")}
        statements = {(event, timing): index.for_dml(owner, table, event, timing, "STATEMENT")
                      for event in ("INSERT", "UPDATE") for timing in ("BEFORE", "AFTER")}
        if not any(rows.values()) and not any(statements.values()) \
                and not index.compounds_for(owner, table, "INSERT") \
                and not index.compounds_for(owner, table, "UPDATE"):
            self.engine.execute(prepared, params)
            self.implicit_cursor.record(self.engine.rowcount)
            return
        try:
            plan = merge_sql.plan(prepared)
            parsed = merge_sql.parse(prepared)
        except merge_sql.MergeUnsupported as exc:
            raise merge_sql.unsupported(exc) from None
        params = list(params or [])
        events = [e for e in ("INSERT", "UPDATE")
                  if (parsed.insert if e == "INSERT" else parsed.update) is not None]
        for event in events:
            self._fire_statement_triggers(event, owner, table, "BEFORE", line)
        total = 0
        for statement, indices in plan:
            values = [params[i] for i in indices]
            if statement.lstrip()[:6].upper() == "UPDATE":
                before, after = rows[("UPDATE", "BEFORE")], rows[("UPDATE", "AFTER")]
                if before or after:
                    total += self._run_merge_update(parsed, params, before, after, line)
                    continue
            else:
                before, after = rows[("INSERT", "BEFORE")], rows[("INSERT", "AFTER")]
                if before or after:
                    if self._run_insert_with_row_triggers(statement, values, owner, table,
                                                          before or [], after, line):
                        total += self.implicit_cursor.rowcount or 0
                        continue
            self.engine.execute(statement, values)
            total += self.engine.rowcount or 0
        for event in events:
            self._fire_statement_triggers(event, owner, table, "AFTER", line)
        self.implicit_cursor.record(total)

    def _run_merge_update(self, merge, params, row_before, row_after, line):
        """A MERGE's WHEN MATCHED rows, one at a time: what each becomes, from
        one query over the target joined to the source, then BEFORE ROW (which
        may change :NEW), the row's own UPDATE, and AFTER ROW."""
        from .sql_engine import _split_arguments
        target = merge.target
        alias = merge.target_alias or target
        table_columns = self.engine.table_column_list(target)
        all_cols = [name.upper() for name, _ in table_columns] if table_columns else []
        found = self._row_key(target, "UPDATE", all_cols)
        if not table_columns or found is None:
            raise PlsqlError(-6550, "MERGE: the row triggers of %s need a way to tell its rows "
                             "apart (a primary key)" % target.upper(), line=line)
        key, key_where, _exact = found
        record_type = _row_record_type(all_cols)
        assignments = merge.update["assignments"]
        at = assignments.base
        own = {}
        for part in _split_arguments(assignments.text):
            column, _, expr = part.partition("=")
            count = trigger_dispatch.count_placeholders(expr)
            own[column.strip().split(".")[-1].strip('"').upper()] = (expr.strip(), list(range(at, at + count)))
            at += count
        new_exprs, binds = [], []
        for col in all_cols:
            if col in own:
                new_exprs.append(own[col][0])
                binds += own[col][1]
            else:
                new_exprs.append("%s.%s" % (alias, col))
        where = [merge.on] + list(merge.update["where"])
        binds += merge.source.params + [i for piece in where for i in piece.params]
        select = "SELECT %s, %s, %s FROM %s %s, %s AS %s WHERE %s" % (
            ", ".join("%s.%s" % (alias, k) for k in key), ", ".join(new_exprs),
            ", ".join("%s.%s" % (alias, c) for c in all_cols), target, alias,
            merge.source.text, merge.source_alias, " AND ".join("(%s)" % p.text for p in where))
        evaluated = self.engine.execute(select, [params[i] for i in binds], fetch=True)
        k, n = len(key), len(all_cols)
        update = "UPDATE %s SET %s WHERE %s" % (target, ", ".join("%s = ?" % c for c in all_cols),
                                                 key_where)
        total = 0
        for row in evaluated.rows:
            row_id = list(row[:k])
            new_record = RecordValue(record_type, list(row[k:k + n]))
            old_record = RecordValue(record_type, list(row[k + n:k + 2 * n]))
            for entry in row_before:
                self._run_row_trigger_body(entry, "UPDATE", new_record, old_record, line)
            self.engine.execute(update, list(new_record.values) + row_id)
            total += 1
            for entry in row_after:
                self._run_row_trigger_body(entry, "UPDATE", RecordValue(record_type, list(new_record.values)),
                                           old_record, line)
        return total

    def _run_instead_of_insert(self, prepared, params, table_owner, table,
                                 entries, line):
        """Fire INSTEAD OF INSERT triggers per row and skip the DML.

        Returns True when the replay ran; False when the INSERT shape could
        not be parsed (the caller then runs the DML as-is, which for a view
        without a real INSTEAD OF handler in the engine is the correct
        eventual error message)."""
        shape = trigger_dispatch.parse_insert(prepared)
        if shape is None:
            return False

        # Column names: the INSERT's explicit list, else the view's columns
        # in declared order.  A view we cannot describe (unlikely, since it
        # was named in a DML the engine would have parsed too) declines.
        if shape.columns:
            column_names = [c.upper() for c in shape.columns]
        else:
            qualified = ("%s.%s" % (shape.table_owner, shape.table_name)
                         if shape.table_owner else shape.table_name)
            columns = self.engine.table_column_list(qualified)
            if not columns:
                return False
            column_names = [name.upper() for name, _ in columns]

        try:
            evaluated = self.engine.execute(shape.source, params, fetch=True)
        except Exception:
            return False

        record_type = _row_record_type(column_names)
        empty = _empty_record(record_type)
        total = 0
        for row in evaluated.rows:
            values = list(row) + [None] * (len(column_names) - len(row))
            new_record = RecordValue(record_type, values[:len(column_names)])
            for entry in entries:
                self._run_row_trigger_body(entry, "INSERT", new_record, empty,
                                            line)
            total += 1
        self.implicit_cursor.record(total)
        return True

    def _run_insert_with_row_triggers(self, prepared, params, table_owner,
                                       table, row_before, row_after, line,
                                       user_returning_cols=None):
        """Replay an INSERT one row at a time so BEFORE ROW can mutate :NEW.

        Returns True when the replay ran (and the original DML must not
        run).  False when the INSERT shape wasn't recognised -- the caller
        then executes the DML as-is (row triggers won't fire in that case).

        Strategy: run the INSERT's data source (VALUES clause or SELECT)
        as its own query to get evaluated rows.  For each row: build a
        :NEW record aligned to the target's full column list, fire BEFORE
        ROW (which may mutate :NEW.col via record.set), then INSERT that
        one row -- with RETURNING * when AFTER ROW triggers also exist --
        and fire AFTER ROW on the returned values.
        """
        shape = trigger_dispatch.parse_insert(prepared)
        if shape is None:
            return False

        # Column order: what the user named, else the table's whole list.
        table_columns = self.engine.table_column_list(
            shape.table_name if not shape.table_owner
            else "%s.%s" % (shape.table_owner, shape.table_name))
        if not table_columns:
            return False
        all_cols = [name.upper() for name, _ in table_columns]
        source_cols = shape.columns or all_cols

        # Run the data source as a query.  This evaluates sequences, function
        # calls and subqueries exactly once, which matches Oracle's rule --
        # a single-row NEXTVAL in VALUES does not become one per replayed row.
        try:
            evaluated = self.engine.execute(shape.source, params, fetch=True)
        except Exception:
            # Recognised the shape but the engine could not evaluate the
            # source on its own (a rare form that only works inside an
            # INSERT).  Fall back to running the DML unchanged.
            return False

        if evaluated.rows and len(evaluated.rows[0]) != len(source_cols):
            # The count differs from what we expected -- the user's INSERT
            # is malformed; let the engine error out with its own message.
            return False

        record_type = _row_record_type(all_cols)
        empty = _empty_record(record_type)
        qualified = qualified_name(shape)
        placeholders = ", ".join(["?"] * len(all_cols))
        col_list = ", ".join(all_cols)
        # Pick which RETURNING shape we need: the user's clause takes
        # priority (the caller is collecting it); otherwise RETURNING *
        # when AFTER ROW triggers also fire; otherwise none.
        if user_returning_cols is not None:
            tail = " RETURNING " + user_returning_cols
        elif row_after:
            tail = " RETURNING *"
        else:
            tail = ""
        insert_stmt = "INSERT INTO %s (%s) VALUES (%s)%s" % (
            qualified, col_list, placeholders, tail)

        # :NEW starts with the column defaults, as Oracle's does: a column the
        # INSERT leaves out has its default before BEFORE ROW runs -- and a
        # DEFAULT ON NULL column has it for an explicit NULL too. Each row
        # evaluates its own, so a sequence default numbers every row.
        defaults = self.engine.column_defaults(qualified_name(shape))
        named = set(source_cols)

        total = 0
        user_rows = []
        user_columns = None
        # Oracle inserts rows in batches of 256: each row's BEFORE ROW as it is
        # written, then the batch's AFTER ROWs (checked against 26ai). A
        # FORALL's array insert shares one queue across its elements.
        array = self._array_insert
        if array is not None and array["table"] == (table_owner, table) and array["pending"] is not None:
            pending = array["pending"]
        else:
            pending = []

        def flush():
            while pending:
                columns, rows = pending.pop(0)
                self._fire_row_triggers(row_after, columns, rows, "INSERT", line)

        for row in evaluated.rows:
            values = [None] * len(all_cols)
            for i, col in enumerate(source_cols):
                if col in all_cols:
                    values[all_cols.index(col)] = row[i]
            for k, col in enumerate(all_cols):
                default = defaults.get(col)
                if default is not None and (col not in named or (values[k] is None and default[1])):
                    values[k] = self.engine.default_value(default[0])
            new_record = RecordValue(record_type, list(values))

            for entry in row_before:
                self._run_row_trigger_body(entry, "INSERT", new_record, empty,
                                            line)

            final_values = list(new_record.values)
            if user_returning_cols is not None or row_after:
                result = self.engine.execute(insert_stmt, final_values,
                                              fetch=True)
                total += len(result.rows) or 1
                if row_after:
                    # AFTER ROW sees the row the engine actually wrote;
                    # when the user also asked for RETURNING, the
                    # returned shape is their column list, not RETURNING
                    # *, so we rebuild a RETURNING * row for the trigger
                    # by taking the mutated :NEW record.
                    if user_returning_cols is None:
                        pending.append((result.columns, result.rows))
                    else:
                        pending.append((all_cols, [tuple(final_values)]))
                    if len(pending) >= _INSERT_BATCH:
                        flush()
                if user_returning_cols is not None:
                    if user_columns is None:
                        user_columns = result.columns
                    user_rows.extend(result.rows)
            else:
                self.engine.execute(insert_stmt, final_values)
                total += 1

        if array is None or pending is not array["pending"]:
            flush()
        # The implicit cursor's rowcount should reflect what the replayed
        # inserts landed, not what the engine's own single-statement counter
        # would say (which is zero on the last single-row insert if we ran
        # AFTER-ROW too).
        self.implicit_cursor.record(total)
        if user_returning_cols is not None:
            return QueryResult(user_columns or [], user_rows)
        return True

    def _row_key(self, qualified, event, all_cols=None):
        """``(columns, WHERE text, exact)`` that pick out one row of
        ``qualified`` while a statement is replayed row by row: the engine's
        row identifier where it has one (SQLite and DuckDB rowid), else the
        table's primary key, else Postgres's ctid (stable within the
        statement), else -- MariaDB, which has neither -- the row's values
        themselves with LIMIT 1 (``exact`` False): rows that are equal in every
        column cannot be told apart in Oracle either, so changing one of them
        each time comes to the same.  None when there is no way at all --
        reported once per table, since the statement then runs without its
        row-level triggers."""
        rid = self.engine.adapter.row_identifier
        if rid is not None:
            return [rid], "%s = ?" % rid, True
        try:
            constraints = self.engine.table_constraints(qualified)
        except Exception:
            constraints = []
        for kind, columns in constraints:
            if (kind or "").upper().startswith("PRIMARY") or (kind or "").upper() == "P":
                key = [c.strip() for c in (columns or "").split(",") if c.strip()]
                if key:
                    return key, " AND ".join("%s = ?" % c for c in key), True
        if self.engine.adapter.name in ("postgres", "pglite"):
            return ["ctid"], "ctid = CAST(? AS tid)", True
        if self.engine.adapter.name == "mariadb" and all_cols:
            return list(all_cols), " AND ".join("%s <=> ?" % c for c in all_cols) + " LIMIT 1", False
        noted = self.__dict__.setdefault("_no_row_key_noted", set())
        if qualified.upper() not in noted:
            noted.add(qualified.upper())
            self.report("Row-level %s triggers on %s did not fire: the table has no "
                        "primary key, and %s has no ROWID to tell its rows apart."
                        % (event, qualified.upper(), self.engine.adapter.label))
        return None

    def _run_update_with_row_triggers(self, prepared, params, table_owner,
                                        table, row_before, row_after, line,
                                        user_returning_cols=None):
        """Replay an UPDATE one row at a time so BEFORE ROW sees :OLD /
        :NEW correctly and may mutate :NEW before the row lands.

        Strategy: a single "what-if" query builds both records in one
        pass -- rowid, the SET expressions (as :NEW), and every column
        of the current row (as :OLD).  For each row: fire BEFORE ROW
        (may mutate :NEW), issue a single-row UPDATE by rowid with the
        possibly-mutated values, then fire AFTER ROW with the final
        :OLD / :NEW pair.

        Declines (returns False) when the UPDATE shape is not the
        common one -- alias, tuple-target, subquery target -- or when
        there is no way to name one row (no rowid, no primary key; see
        _row_key).  The caller then runs the DML unchanged; no row-level
        triggers fire.
        """
        shape = trigger_dispatch.parse_update(prepared)
        if shape is None:
            return False

        qualified = ("%s.%s" % (shape.table_owner, shape.table_name)
                     if shape.table_owner else shape.table_name)
        table_columns = self.engine.table_column_list(qualified)
        if not table_columns:
            return False
        all_cols = [name.upper() for name, _ in table_columns]
        assigned = {col: expr for col, expr in shape.assignments}
        if not all(col in all_cols for col in assigned):
            return False
        record_type = _row_record_type(all_cols)

        # WHAT-IF: the row's key, then per-column NEW (assignment expr or
        # the existing value), then per-column OLD.  Two aligned halves.
        found = self._row_key(qualified, "UPDATE", all_cols)
        if found is None:
            return False
        key, key_where, exact = found
        if not exact and user_returning_cols is not None:
            return False                      # one of equal rows: nothing to RETURN by
        k = len(key)
        new_exprs = [assigned.get(col, col) for col in all_cols]
        old_exprs = list(all_cols)
        # The SET expressions are listed here in the table's column order, not the
        # statement's, so their binds move with them: each assignment's parameters,
        # in table order, then the WHERE's.  Bound in statement order instead, a
        # value landed in another column whenever the two orders differed
        # (a student-edit page: test_score got the email address, sex went NULL).
        params = list(params or ())
        own, at = {}, 0
        for col, expr in shape.assignments:
            count = trigger_dispatch.count_placeholders(expr)
            own[col] = params[at:at + count]
            at += count
        where_params = params[at:]
        if trigger_dispatch.count_placeholders(shape.where_text or "") != len(where_params):
            return False                      # binds outside the SET list and WHERE: not this shape
        params = [v for col in all_cols for v in own.get(col, ())] + where_params
        select_sql = "SELECT %s, %s, %s FROM %s%s" % (
            ", ".join(key),
            ", ".join(new_exprs),
            ", ".join(old_exprs),
            qualified,
            (" WHERE " + shape.where_text) if shape.where_text else "")
        try:
            evaluated = self.engine.execute(select_sql, params, fetch=True)
        except Exception:
            return False

        n = len(all_cols)
        placeholders = ", ".join("%s = ?" % c for c in all_cols)
        if user_returning_cols is not None:
            tail = " RETURNING " + user_returning_cols
        elif row_after and exact:
            tail = " RETURNING *"
        else:
            tail = ""
        update_stmt = "UPDATE %s SET %s WHERE %s%s" % (
            qualified, placeholders, key_where, tail)

        total = 0
        user_rows = []
        user_columns = None
        for row in evaluated.rows:
            row_id = list(row[:k])
            new_values = list(row[k:k + n])
            old_values = list(row[k + n:k + 2 * n])
            new_record = RecordValue(record_type, new_values)
            old_record = RecordValue(record_type, old_values)

            for entry in row_before:
                self._run_row_trigger_body(entry, "UPDATE", new_record,
                                            old_record, line)

            final_new = list(new_record.values)
            bind = final_new + row_id
            if user_returning_cols is not None or (row_after and exact):
                result = self.engine.execute(update_stmt, bind, fetch=True)
                total += len(result.rows) or 1
                if row_after:
                    # AFTER-ROW sees :NEW as the mutated record (the
                    # engine's RETURNING * form) regardless of what the
                    # user chose to RETURNING; rebuild from final_new
                    # when the user shortened the clause.
                    if user_returning_cols is None:
                        after_type = _row_record_type(result.columns)
                        for r_row in result.rows:
                            after_new = RecordValue(after_type, list(r_row))
                            for entry in row_after:
                                self._run_row_trigger_body(entry, "UPDATE",
                                                            after_new,
                                                            old_record, line)
                    else:
                        after_type = _row_record_type(all_cols)
                        after_new = RecordValue(after_type, list(final_new))
                        for entry in row_after:
                            self._run_row_trigger_body(entry, "UPDATE",
                                                        after_new, old_record,
                                                        line)
                if user_returning_cols is not None:
                    if user_columns is None:
                        user_columns = result.columns
                    user_rows.extend(result.rows)
            else:
                self.engine.execute(update_stmt, bind)
                total += 1
                # matched by its values (_row_key): :NEW is what was written
                for entry in row_after:
                    self._run_row_trigger_body(entry, "UPDATE",
                                                RecordValue(record_type, list(final_new)),
                                                old_record, line)

        self.implicit_cursor.record(total)
        if user_returning_cols is not None:
            return QueryResult(user_columns or [], user_rows)
        return True

    def _run_delete_with_row_triggers(self, prepared, params, table_owner,
                                        table, row_before, row_after, line,
                                        user_returning_cols=None):
        """Replay a DELETE one row at a time so BEFORE ROW sees :OLD.

        Same shape as _run_update_with_row_triggers: fetch the affected
        rows by key (_row_key), fire BEFORE ROW per row, DELETE each by
        key, fire AFTER ROW.
        """
        shape = trigger_dispatch.parse_delete(prepared)
        if shape is None:
            return False

        qualified = ("%s.%s" % (shape.table_owner, shape.table_name)
                     if shape.table_owner else shape.table_name)
        table_columns = self.engine.table_column_list(qualified)
        if not table_columns:
            return False
        all_cols = [name.upper() for name, _ in table_columns]
        record_type = _row_record_type(all_cols)
        empty = _empty_record(record_type)

        found = self._row_key(qualified, "DELETE", all_cols)
        if found is None:
            return False
        key, key_where, exact = found
        if not exact and user_returning_cols is not None:
            return False
        k = len(key)
        select_sql = "SELECT %s, %s FROM %s%s" % (
            ", ".join(key), ", ".join(all_cols), qualified,
            (" WHERE " + shape.where_text) if shape.where_text else "")
        try:
            evaluated = self.engine.execute(select_sql, params, fetch=True)
        except Exception:
            return False

        if user_returning_cols is not None:
            delete_stmt = "DELETE FROM %s WHERE %s RETURNING %s" % (
                qualified, key_where, user_returning_cols)
        else:
            delete_stmt = "DELETE FROM %s WHERE %s" % (qualified, key_where)

        total = 0
        user_rows = []
        user_columns = None
        for row in evaluated.rows:
            row_id = list(row[:k])
            old_values = list(row[k:])
            old_record = RecordValue(record_type, old_values)

            for entry in row_before:
                self._run_row_trigger_body(entry, "DELETE", empty,
                                            old_record, line)

            if user_returning_cols is not None:
                result = self.engine.execute(delete_stmt, row_id, fetch=True)
                if user_columns is None:
                    user_columns = result.columns
                user_rows.extend(result.rows)
            else:
                self.engine.execute(delete_stmt, row_id)
            total += 1

            for entry in row_after:
                self._run_row_trigger_body(entry, "DELETE", empty,
                                            old_record, line)

        self.implicit_cursor.record(total)
        if user_returning_cols is not None:
            return QueryResult(user_columns or [], user_rows)
        return True

    def _fire_row_triggers(self, entries, columns, rows, event, line):
        """Fire AFTER-ROW triggers for every affected row.

        ``rows`` comes from RETURNING *; ``columns`` names each position.
        For INSERT the row is :NEW (and :OLD is null); for DELETE the row
        is :OLD (and :NEW is null).  A body that raises stops iteration --
        Oracle applies the exception to the whole statement, and we do the
        same (the DML already ran, so a caller who needs rollback catches
        the exception and does it).
        """
        record_type = _row_record_type(columns)
        # Oracle's rule: :NEW / :OLD outside their event carry NULL for every
        # column rather than raising on field access.  An empty record with
        # all-null fields keeps :OLD.column-style reads uniform in an audit
        # trigger that runs on both INSERT and DELETE.
        empty = _empty_record(record_type)
        for row in rows:
            record = _row_record(record_type, row)
            if event == "INSERT":
                new_value, old_value = record, empty
            elif event == "DELETE":
                new_value, old_value = empty, record
            else:
                # UPDATE is not routed through here yet; the classifier
                # would not have set row_after in the caller.  Defensive.
                new_value, old_value = record, empty
            for entry in entries:
                self._run_row_trigger_body(entry, event, new_value,
                                           old_value, line)

    def _run_row_trigger_body(self, entry, event, new_value, old_value, line):
        """Run one row trigger with :NEW / :OLD bound."""
        if self.call_depth >= self._MAX_TRIGGER_DEPTH:
            raise PlsqlError(
                -4088,
                "trigger firing depth exceeded %d -- likely a cycle "
                "involving %s" % (self._MAX_TRIGGER_DEPTH, entry.name),
                line=line)
        block = self._parsed_trigger_body(entry, line)
        if block is None:
            return
        scope = Scope(parent=self._trigger_parent_scope(entry, line), kind="block",
                      label="__TRIGGER__%s" % entry.name)
        self._declare_trigger_predicates(scope, event)
        # Store as the row's own RecordType: :NEW.column and :OLD.column go
        # through read_member on the record, and the fields are AnyType so
        # nothing gets coerced away from what the engine returned.
        scope.declare_variable("NEW", new_value.type, value=new_value)
        scope.declare_variable("OLD", old_value.type, value=old_value)
        # A WHEN clause uses bare correlation names (``new.col``, not
        # ``:new.col``).  Both spellings resolve through scope.lookup, so
        # one declaration serves the WHEN evaluation and the body.
        if entry.when_clause and not self._when_clause_true(
                entry, scope, line):
            return
        self.call_depth += 1
        # Runs as the trigger's owner, like a statement trigger (see there).
        self._definer_schemas.append(
            (entry.owner or entry.table_owner or "").upper() or None)
        try:
            self.exec_block(block, scope)
        except ReturnSignal:
            pass                    # RETURN ends a trigger body, as in Oracle
        finally:
            self._definer_schemas.pop()
            self.call_depth -= 1

    def _when_clause_true(self, entry, scope, line):
        """Evaluate the WHEN condition; ``None`` and errors read as FALSE.

        A trigger whose WHEN cannot be parsed does not fire on that row --
        the row still lands (Oracle's rule: an unfireable WHEN is not a DML
        error) and the interpreter reports the problem once."""
        try:
            from .parser import Parser
            parser = Parser(entry.when_clause, "<trigger %s WHEN>" % entry.name)
            node = parser.parse_expression()
            if not parser.at_eof():
                raise PlsqlError(-6550, "unexpected text in WHEN", line=line)
            value = self.evaluate(node, scope)
        except Exception as exc:
            if not getattr(entry, "_when_reported", False):
                self.report("Trigger %s: WHEN clause could not be evaluated"
                            " (%s); the trigger will not fire."
                            % (entry.name, exc))
                entry._when_reported = True
            return False
        return bool(value)

    def _run_trigger_body(self, entry, event, line):
        """Execute one trigger's body under a scope holding the predicates."""
        if self.call_depth >= self._MAX_TRIGGER_DEPTH:
            raise PlsqlError(
                -4088,
                "trigger firing depth exceeded %d -- likely a cycle "
                "involving %s" % (self._MAX_TRIGGER_DEPTH, entry.name),
                line=line)
        block = self._parsed_trigger_body(entry, line)
        if block is None:
            return                              # unparseable body, reported once
        scope = Scope(parent=self._trigger_parent_scope(entry, line), kind="block",
                      label="__TRIGGER__%s" % entry.name)
        self._declare_trigger_predicates(scope, event)
        # WHEN on a statement trigger has no :NEW / :OLD to look at, but it
        # can still reference the predicates.  Skip firing on FALSE / NULL.
        if entry.when_clause and not self._when_clause_true(
                entry, scope, line):
            return
        self.call_depth += 1
        self._definer_schemas.append(
            (entry.owner or entry.table_owner or "").upper() or None)
        try:
            self.exec_block(block, scope)
        except ReturnSignal:
            pass                    # RETURN ends a trigger body, as in Oracle
        finally:
            self._definer_schemas.pop()
            self.call_depth -= 1

    def _parsed_trigger_body(self, entry, line):
        """Cache the parsed AST on the entry.  ``None`` if the body will not
        parse -- with a report emitted the first time so a bad trigger is
        not silent every fire."""
        if entry.body_ast is not None:
            return entry.body_ast
        if entry.parse_error is not None:
            return None
        try:
            program = parse(entry.body_source, "<trigger %s>" % entry.name)
        except Exception as exc:
            entry.parse_error = str(exc)
            self.report("Trigger %s could not be parsed: %s"
                        % (entry.name, exc))
            return None
        # A trigger body is exactly one PL/SQL block.  The parser wraps it in
        # a program whose first item is the Block.  A CALL trigger (rare, and
        # a Phase-4-later concern) has a different shape and is skipped.
        for item in program.items:
            if type(item).__name__ == "Block":
                entry.body_ast = item
                return item
        entry.parse_error = "no PL/SQL block in body"
        self.report("Trigger %s has no PL/SQL block to fire." % entry.name)
        return None

    def create_trigger(self, item):
        """Keep a trigger's source, and say plainly that it will not fire.

        Refusing would stop a schema script, and silently dropping it would
        be worse: a trigger is code, and code that quietly stopped running is
        the hardest kind of difference to notice.  Recorded, it stays visible
        in USER_OBJECTS and USER_SOURCE for whoever has to port it -- and its
        header is pulled apart into USER_TRIGGERS, so "what fires on EMP" has
        an answer without reading the source back.
        """
        header = triggers.parse(item.source)
        if header.precedes and not re.search(r"\bCROSSEDITION\b", item.source[:400], re.IGNORECASE):
            # Oracle allows PRECEDES only on a reverse crossedition trigger
            raise PlsqlError(-25025, "cannot specify PRECEDES clause", line=item.line)
        self.catalog.save(item.name, "TRIGGER", item.source)
        try:
            self.catalog.record_trigger(triggers.parse(item.source),
                                        session_user())
        except PlsqlError:
            # An unreadable header costs the dictionary row, not the trigger:
            # the source is already saved by now.
            pass
        self._catalog_misses.discard(item.name.upper())
        self._invalidate_trigger_index()
        self.commit_ddl()
        # "recorded" is the honest word only where the trigger will not fire
        # by itself.  On Oracle it is created, and the database fires it.
        if self.engine.adapter.native_oracle:
            if self._native_trigger(item):
                self.report("TRIGGER %s compiled." % item.name.upper())
            return
        self.report("TRIGGER %s recorded." % item.name.upper())
        self._native_trigger(item)

    def _native_trigger(self, item):
        """On a database that runs its own code (Postgres), the trigger is
        created there too: then an INSERT from psql, a report tool or another
        application fires it, not only statements run through sqlingpl.  The
        engine stops firing its own copy of any trigger the database runs
        (_get_trigger_index), so nothing fires twice.  One that cannot be
        translated keeps firing in the engine, and says why."""
        from . import native
        name = item.name.upper()
        if not self.engine.adapter.native_oracle \
                and not native.makes_triggers(native.backend_for(self.engine)):
            return
        if self.engine.adapter.native_oracle:
            # Oracle's own language, sent as written.  And then the engine
            # must stop firing its copy: the database fires this trigger for
            # every statement that reaches the table, including the ones the
            # form sends, and a trigger that ran twice per row would double
            # every total it maintains.
            reason = self._native_oracle_unit(name, "TRIGGER", item.source)
            self.native_triggers[name] = reason
            self._invalidate_trigger_index()
            return reason is None
        try:
            header = triggers.parse(item.source)
        except PlsqlError as exc:
            self.native_triggers[name] = "its header could not be read: %s" % exc
            return
        statements, reason = native.compile_trigger(
            self.engine, header, self._native_callee(item.name), self._native_externals)
        if statements is not None:
            try:
                for sql in statements:
                    self.engine.connection.execute(sql)
                self.native_triggers[name] = None
                if not self.settings.triggers:
                    self._native_trigger_switch(False, only=[name])
                self._order_native_triggers(header)
                self._invalidate_trigger_index()
                return
            except Exception as exc:
                self._native_rollback()
                reason = "the database refused it: %s" % str(exc).splitlines()[0]
        self.native_triggers[name] = reason
        self._drop_native_trigger(item.name)
        self._invalidate_trigger_index()
        self.report("TRIGGER %s fires only for statements run through sqlingpl on %s: %s"
                    % (name, self.engine.adapter.name, reason))

    def _order_native_triggers(self, header):
        """FOLLOWS / PRECEDES among the database's own triggers on a table: the
        backend is told the firing order of each timing point's triggers there
        (Postgres renames them, as it fires by name)."""
        from . import native
        backend = native.backend_for(self.engine)
        if not hasattr(backend, "order_triggers"):
            return
        try:
            in_database = backend.native_trigger_names()
            table = (header.table_name or "").replace('"', "").rpartition(".")[2].upper()
            groups = {}
            for row in self.catalog.all_triggers():
                if (row[1] or "").upper() not in in_database \
                        or (row[6] or "").replace('"', "").rpartition(".")[2].upper() != table:
                    continue
                groups.setdefault(row[2], []).append((row[1] or "").upper())
            orders = self.catalog.trigger_orders()
            for names in groups.values():
                if len(names) < 2:
                    continue
                order = triggers.firing_order([(n,) + tuple(orders.get(n, ((), ()))) for n in names])
                pg_table = backend.trigger_table(order[0])
                if pg_table is not None:
                    backend.order_triggers(pg_table, order)
        except Exception:
            self._native_rollback()

    def _drop_native_trigger(self, name):
        from . import native
        backend = native.backend_for(self.engine)
        if not native.makes_triggers(backend):
            return
        table = backend.trigger_table(name)
        if table is None:
            return
        if hasattr(backend, "drop_trigger_sql"):
            drops = backend.drop_trigger_sql(name, table)
        else:
            # Postgres names a trigger without a schema; it belongs to its table.
            drops = "DROP TRIGGER IF EXISTS %s ON %s" % (
                name.replace('"', "").rpartition(".")[2].lower(), table)
        for drop in ([drops] if isinstance(drops, str) else drops):
            try:
                self.engine.connection.execute(drop)
            except Exception:
                self._native_rollback()

    def _native_trigger_switch(self, enabled, only=None):
        """ENABLE / DISABLE the database's own copies -- for SET TRIGGERS OFF
        around a bulk load, and ALTER TRIGGER.  A disabled trigger in the
        catalog stays disabled when the rest come back on."""
        from . import native
        backend = native.backend_for(self.engine)
        if not native.makes_triggers(backend):
            return
        names = only if only is not None else [n for n, why in self.native_triggers.items()
                                              if why is None]
        if only is None:
            names = sorted(set(names) | backend.native_trigger_names())
        if not getattr(backend, "toggles_triggers", True):
            # MariaDB cannot switch a trigger off: a disabled one is dropped
            # from the database, and made again from the catalog's source
            # when it comes back on.
            for name in names:
                if not enabled:
                    self._drop_native_trigger(name)
                elif (only is not None or self._trigger_enabled_in_catalog(name)) \
                        and backend.trigger_table(name) is None:
                    source = self.catalog.load(name, "TRIGGER")
                    if source:
                        class _Item:
                            pass
                        item = _Item()
                        item.name, item.source = name, source
                        self._native_trigger(item)
            self._invalidate_trigger_index()
            return
        for name in names:
            if enabled and only is None and not self._trigger_enabled_in_catalog(name):
                continue
            table = backend.trigger_table(name)
            if table is None:
                continue
            try:
                actual = (backend.pg_trigger_name(name) if hasattr(backend, "pg_trigger_name")
                          else None) or name.replace('"', "").rpartition(".")[2].lower()
                self.engine.connection.execute('ALTER TABLE %s %s TRIGGER "%s"' % (
                    table, "ENABLE" if enabled else "DISABLE", actual))
            except Exception:
                self._native_rollback()

    def _trigger_enabled_in_catalog(self, name):
        try:
            for row in self.catalog.all_triggers():
                if (row[1] or "").upper() == name.upper():
                    return (row[10] or "ENABLED").upper() == "ENABLED"
        except Exception:
            pass
        return True

    def alter_trigger(self, item):
        """``ALTER TRIGGER ... ENABLE|DISABLE|COMPILE|RENAME TO ...``.

        ENABLE / DISABLE now moves real state: a disabled trigger will not
        fire.  COMPILE and RENAME stay accepted-with-no-effect -- COMPILE
        because sqlingpl parses lazily and has nothing to compile, RENAME
        because the schema scripts that use it want the object present under
        the new name for later DDL and no dependent code has been ported
        that would notice a stale header.
        """
        action = (item.action or "").upper().strip()
        first = action.split()[0] if action else ""
        if first in ("ENABLE", "DISABLE"):
            enabled = first == "ENABLE"
            self.catalog.set_trigger_status(item.name, enabled, session_user())
            if self.settings.triggers or not enabled:
                self._native_trigger_switch(enabled, only=[item.name.upper()])
            self._invalidate_trigger_index()
            self.commit_ddl()
            self.report("Trigger altered (%s)." % first.lower())
            return
        self.report("Trigger altered.")

    _CONSTRAINT_NAMES = {"P": "PK", "U": "UK", "R": "FK", "C": "CHK"}

    def add_constraint(self, item):
        """``ALTER TABLE ... ADD CONSTRAINT``: enforced if it can be, else kept.

        Oracle exports declare every key this way, and neither engine will
        add a constraint to a table that already exists.  Refusing would stop
        the script; ignoring would leave a schema that looks as though it has
        no keys.  So there are three attempts, in order of how much they buy:

        1. the statement as written, in case the engine takes it;
        2. for a primary or unique key, a real unique index -- which *both*
           engines will create on an existing table, and enforce;
        3. failing those, a row in the catalog, so USER_CONSTRAINTS can still
           report the key even where nothing polices it.

        The second is what keeps a uniqueness bug from surviving here and
        surfacing only once the application reaches real Oracle.
        """
        # SQLite can't add a FOREIGN KEY to an existing table at all --
        # the entire ``ALTER TABLE ADD CONSTRAINT ... REFERENCES`` form
        # is reserved only for CREATE TABLE and the engine would reject
        # the attempt noisily (one failed row per FK in the SQL log,
        # one for every FK in the dump).  Record in the catalog so
        # USER_CONSTRAINTS still names it, skip the driver round-trip,
        # keep the log clean.  Postgres and DuckDB take the real ALTER
        # fine and go through the standard try below.
        adapter_name = (getattr(self.engine, "adapter", None)
                        and getattr(self.engine.adapter, "name", "")) or ""
        if _declared_disabled(item.sql):
            # ... DISABLE: Oracle keeps the constraint and does not enforce it
            # -- an export often follows it with the unique index that does
            owner, _, table = item.table.rpartition(".")
            owner = owner or session_user()
            name = item.name or "%s_%s" % (
                table.upper(), self._CONSTRAINT_NAMES.get(item.constraint_type, "C"))
            self.catalog.record_constraint(owner, table, name, item.constraint_type,
                                           item.columns, item.references, status="DISABLED")
            self.commit_ddl()
            self.report("Table altered.")
            return
        if adapter_name.lower() == "sqlite" and item.constraint_type == "R":
            owner, _, table = item.table.rpartition(".")
            owner = owner or session_user()
            name = item.name or "%s_FK" % table.upper()
            self.catalog.record_constraint(
                owner, table, name, "R",
                item.columns, item.references)
            self.commit_ddl()
            self.report("Table altered.")
            return

        try:
            self.engine.execute(item.sql)
            self.engine.invalidate_schema_cache()
            self.commit_ddl()
            self.report("Table altered.")
            # Postgres auto-creates a backing index named after the
            # PRIMARY / UNIQUE constraint.  Record it so a later
            # explicit ``CREATE UNIQUE INDEX <same_name>`` -- a very
            # common Oracle-export shape -- is absorbed as a duplicate
            # instead of failing with "relation already exists".
            if item.constraint_type in ("P", "U") and item.name \
                    and item.columns.strip():
                self._remember_synthetic_index(item, item.name)
            if adapter_name.lower() == "mariadb" and item.constraint_type == "P" and item.name:
                self._drop_index_the_key_replaces(item)
            return
        except PlsqlError as exc:
            if item.constraint_type == "R" and "cannot be implemented" in str(exc) \
                    and self._match_key_types(item):
                # NUMBER(5) and NUMBER are one type to Oracle; here integer and
                # numeric, and Postgres keys neither to the other.  The foreign
                # key's columns take the referenced key's type (they can hold
                # only its values), and the constraint is added after all.
                try:
                    self.engine.execute(item.sql)
                    self.engine.invalidate_schema_cache()
                    self.commit_ddl()
                    self.report("Table altered.")
                    return
                except PlsqlError:
                    pass

        owner, _, table = item.table.rpartition(".")
        owner = owner or session_user()
        name = item.name or "%s_%s" % (
            table.upper(), self._CONSTRAINT_NAMES.get(item.constraint_type, "C"))

        # Oracle export pattern: CREATE UNIQUE INDEX x_pk ... then ALTER
        # TABLE ADD CONSTRAINT x_pk PRIMARY KEY (col).  On Postgres the two
        # collide on the shared name; the fix is to promote the existing
        # index into a PK via ``USING INDEX <name>`` -- Postgres's
        # explicit form for "back this constraint with that index".  Only
        # tried for the exact primary/unique promotion case; other
        # ADD CONSTRAINT failures fall through to the enforce_as_index
        # fallback as before.
        if item.constraint_type in ("P", "U") \
                and item.name \
                and self._index_exists(owner, item.name):
            promoted = self._promote_via_index(item, owner)
            if promoted is not None:
                try:
                    # Postgres's own statement, sent as is: the Oracle
                    # rewrites take USING INDEX for a storage clause and
                    # strip it, which left "PRIMARY KEY PK_X" -- a syntax
                    # error, swallowed below, so no exported key was ever
                    # promoted.
                    self._execute_native(promoted)
                    self.engine.invalidate_schema_cache()
                    self.commit_ddl()
                    self.report("Table altered.")
                    self.warn_about_nullable_key(item, name)
                    return
                except PlsqlError:
                    pass

        if item.constraint_type == "C" and adapter_name.lower() == "sqlite" \
                and item.columns.strip() and not re.search(r"\bNOVALIDATE\b", item.sql or "", re.I) \
                and not re.search(r"\bDISABLE\b", item.sql or "", re.I):
            # SQLite cannot add a CHECK to a table that exists: rebuilt with it
            if self.engine.add_check_by_rebuild(item.table, name, item.columns.strip()):
                self.catalog.record_constraint(owner, table, name, "C", item.columns,
                                               item.references, status="ENABLED")
                self.engine.invalidate_schema_cache()
                self.commit_ddl()
                self.report("Table altered.")
                return
        if item.constraint_type in ("P", "U") and item.columns.strip():
            reason = self.enforce_as_index(item, name)
            if reason is None:
                self.catalog.record_constraint(
                    owner, table, name, item.constraint_type,
                    item.columns, item.references, status="ENABLED")
                self.commit_ddl()
                self.report("Table altered.")
                self.warn_about_nullable_key(item, name)
                return
        else:
            reason = "this engine cannot add one to an existing table"

        self.catalog.record_constraint(
            owner, table, name, item.constraint_type,
            item.columns, item.references)
        self.commit_ddl()
        if self.settings.feedback:
            self.report("Constraint %s recorded; %s, so it is not enforced."
                        % (name.upper(), reason))

    def drop_constraint(self, item):
        """``ALTER TABLE ... DROP CONSTRAINT``.

        A key enforced here is a unique index, so dropping the constraint has
        to drop that too -- otherwise the rule outlives the constraint that
        declared it, and an insert fails for a key the dictionary says is
        gone.
        """
        owner, _, table = item.table.rpartition(".")
        owner = owner or session_user()
        existed = self.catalog.drop_constraint(owner, table, item.name)
        if self.engine.adapter.name == "sqlite":
            # a CHECK SQLite enforces lives in the table's DDL: rebuilt without it
            try:
                if self.engine.drop_check_by_rebuild(item.table, item.name):
                    existed = True
                    self.engine.invalidate_schema_cache()
            except PlsqlError:
                pass
        schema, _, _ = item.table.rpartition(".")
        qualified = "%s.%s" % (schema, item.name) if schema else item.name
        try:
            self.engine.execute("DROP INDEX %s" % qualified)
            self.engine.invalidate_schema_cache()
            existed = True
        except PlsqlError:
            pass                       # never enforced, or the engine's own
        if not existed and not item.if_exists:
            raise PlsqlError(-2443, "cannot drop constraint - nonexistent "
                                    "constraint %s" % item.name.upper())
        self.commit_ddl()
        self.report("Table altered.")

    def enforce_as_index(self, item, name):
        """Back a primary or unique key with a unique index, as Oracle does.

        Returns None if the key is now enforced, or why it could not be.
        Duplicate rows are not one of those reasons: Oracle raises ORA-02437
        there rather than quietly declaring a key its data breaks, so the
        error is passed on rather than turned into a recorded row.

        An Oracle object table carries a hidden row-OID column named
        ``SYS_NC_OID$`` that we don't model in the flattened form (an exp
        dump ends every object-table DDL with
        ``ALTER TABLE ... ADD UNIQUE ("SYS_NC_OID$") RELY``, which is a
        hint for the optimizer, not real enforcement).  Without the column
        in the table, SQLite accepts the double-quoted identifier as a
        string literal and the UNIQUE index collides on the first duplicate
        -- a false positive that aborts the whole seed.  Guard that: if
        every column named by the constraint is unknown to the table, the
        constraint is recorded as unenforced and we move on.
        """
        if self._all_constraint_columns_missing(item):
            return ("the index that would enforce it cannot be made"
                    " (no such column %s on %s)"
                    % (item.columns.strip(), item.table))
        try:
            self.engine.execute(self.unique_index_ddl(item, name))
            self.engine.invalidate_schema_cache()
            self._remember_synthetic_index(item, name)
            return None
        except PlsqlError as exc:
            if self.has_duplicates(item):
                raise PlsqlError(
                    -2437, "cannot validate (%s) - primary key violated"
                           % name.upper()) from exc
            if self._unique_index_on(item):
                # CREATE UNIQUE INDEX t_pk ON t (id), then ADD CONSTRAINT t_pk
                # PRIMARY KEY (id): Oracle's key takes the index there already
                # (an export writes them in that order), which enforces it
                return None
            return "the index that would enforce it cannot be made (%s)" % exc

    def _match_key_types(self, item):
        """Postgres: give a foreign key's columns the types of the columns it
        references.  False when that cannot be worked out or done."""
        if self.engine.adapter.name not in ("postgres", "pglite"):
            return False
        m = re.match(r'\s*("?[\w$#.]+"?)\s*\(([^)]*)\)', item.references or "")
        if not m:
            return False
        parent = m.group(1)
        mine = [c.strip() for c in (item.columns or "").split(",") if c.strip()]
        theirs = [c.strip() for c in m.group(2).split(",") if c.strip()]
        if len(mine) != len(theirs):
            return False

        def column_type(table, column):
            owner, _, bare = table.replace('"', "").rpartition(".")
            rows = self.engine.execute(
                "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a"
                " JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE lower(c.relname) = lower(?) AND lower(a.attname) = lower(?)"
                " AND a.attnum > 0 AND NOT a.attisdropped"
                + (" AND lower(n.nspname) = lower(?)" if owner else
                   " AND n.nspname = ANY (current_schemas(false))"),
                [bare, column.strip('"')] + ([owner] if owner else []), fetch=True, internal=True).rows
            return rows[0][0] if rows else None
        try:
            changed = False
            for child, key in zip(mine, theirs):
                wanted, have = column_type(parent, key), column_type(item.table, child)
                if not wanted or not have:
                    return False
                if wanted != have:
                    self.engine.execute("ALTER TABLE %s ALTER COLUMN %s TYPE %s USING %s::%s"
                                        % (item.table, child, wanted, child, wanted), internal=True)
                    changed = True
            return changed
        except PlsqlError:
            return False

    def _drop_index_the_key_replaces(self, item):
        """MariaDB: CREATE UNIQUE INDEX t_pk ON t (id), then ADD CONSTRAINT
        t_pk PRIMARY KEY (id).  Oracle's key takes that index; MariaDB's makes
        its own (PRIMARY), and the first is left over -- a second index on the
        key, and one USER_INDEXES lists that Oracle does not."""
        wanted = [c.strip().strip('"').upper() for c in (item.columns or "").split(",") if c.strip()]
        try:
            indexes = self.engine.table_indexes(item.table)
        except Exception:
            return
        for name, unique, columns in indexes or ():
            listed = columns if isinstance(columns, (list, tuple)) else str(columns or "").split(",")
            if str(name).upper() == item.name.strip('"').upper() and unique \
                    and [str(c).strip().strip('"').upper() for c in listed] == wanted:
                try:
                    self.engine.execute("DROP INDEX %s ON %s" % (name, item.table), internal=True)
                    self.engine.invalidate_schema_cache()
                except PlsqlError:
                    pass
                return

    def _unique_index_on(self, item):
        """Whether a unique index on exactly the key's columns is on the table."""
        wanted = [c.strip().strip('"').upper() for c in (item.columns or "").split(",") if c.strip()]
        try:
            indexes = self.engine.table_indexes(item.table)
        except Exception:
            return False
        for _name, unique, columns in indexes or ():
            listed = columns if isinstance(columns, (list, tuple)) else str(columns or "").split(",")
            if unique and [str(c).strip().strip('"').upper() for c in listed] == wanted:
                return True
        return False

    def _all_constraint_columns_missing(self, item):
        """True when every column the constraint names is absent from the
        table.  Used to spot ``ADD UNIQUE ("SYS_NC_OID$")`` on an object
        table whose hidden row-OID was flattened away -- SQLite would
        otherwise read the quoted identifier as a string literal and
        pretend every row shares it."""
        try:
            actual = {c.upper() for c
                      in self.engine.table_columns(item.table)}
        except Exception:
            return False
        if not actual:
            return False
        wanted = [c.strip().strip('"').upper()
                  for c in item.columns.split(",") if c.strip()]
        if not wanted:
            return False
        return all(col not in actual for col in wanted)

    def _index_exists(self, owner, name):
        """Whether an index of ``name`` exists in ``owner``'s schema.

        Used by add_constraint to detect the Oracle-export CREATE UNIQUE
        INDEX + ALTER TABLE ADD PRIMARY KEY pattern where both statements
        share a name -- Postgres rejects the second because the first
        already took the identifier.

        Not on SQLite: it has no information_schema, and the failed query
        made the auto-schema rule create an empty INFORMATION_SCHEMA schema
        -- an attached database in every bundle loaded from an Oracle export
        (SQLite allows ten).  SQLite also has no such clash to detect.
        """
        if self.engine.adapter.name == "sqlite":
            return False
        try:
            result = self.engine.execute(
                "SELECT 1 FROM information_schema.table_constraints "
                "WHERE constraint_name = ?", [name.upper()],
                fetch=True, internal=True)
            if result.rows:
                return True
        except Exception:
            pass
        try:
            result = self.engine.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE lower(table_name) = lower(?)"
                " UNION ALL "
                "SELECT 1 FROM information_schema.columns "
                "WHERE lower(column_name) = lower(?) LIMIT 1",
                [name.lower(), name.lower()],
                fetch=True, internal=True)
        except Exception:
            return False
        # Fallback: pg_indexes for Postgres.
        try:
            result = self.engine.execute(
                "SELECT 1 FROM pg_indexes WHERE lower(indexname) = lower(?)",
                [name.lower()], fetch=True, internal=True)
            return bool(result.rows)
        except Exception:
            return False

    def _execute_native(self, sql):
        """Run a statement already in the engine's own SQL, past the Oracle
        rewrites."""
        try:
            self.engine.connection.execute(sql)
        except Exception as exc:
            try:
                self.engine.connection.rollback()
            except Exception:
                pass
            raise PlsqlError(-900, str(exc)) from exc

    def _promote_via_index(self, item, owner):
        """Rewrite ``ADD CONSTRAINT x PRIMARY KEY (cols) ...`` into
        ``ADD CONSTRAINT x PRIMARY KEY USING INDEX x`` -- Postgres's
        explicit form for promoting an existing unique index.  Columns
        come from the index; the ``USING INDEX <name>`` clause is what
        Postgres wants there (not "USING INDEX <cols>...").
        """
        constraint = "PRIMARY KEY" if item.constraint_type == "P" else "UNIQUE"

        def plain(name):
            # "NORTHWIND"."CATEGORIES" is NORTHWIND.CATEGORIES: an upper-case
            # quoted name is the unquoted one.  Left quoted, Postgres looked
            # for a schema literally named NORTHWIND, the promotion failed,
            # and every exported primary key was recorded unenforced.
            return re.sub(r'"([A-Z_][A-Z0-9_$#]*)"', r"\1", name)
        return ("ALTER TABLE %s ADD CONSTRAINT %s %s USING INDEX %s"
                % (plain(item.table), plain(item.name), constraint, plain(item.name)))

    def unique_index_ddl(self, item, name):
        """``CREATE UNIQUE INDEX``, with the schema where the engine wants it.

        The two disagree about which name carries the qualifier: SQLite puts
        it on the *index* and will not take a qualified table there at all,
        DuckDB puts it on the table.
        """
        return self.engine.adapter.unique_index_ddl(
            self.engine, name, item.table, item.columns)

    @staticmethod
    def _normalize_index_cols(columns):
        """Normalise a comma-separated column list for synthetic-index
        matching: strip whitespace and quoting, upper-case, join with
        a single comma.  ``"id_business_area"`` and ``ID_BUSINESS_AREA``
        collapse to the same key.
        """
        parts = []
        for raw in columns.split(","):
            token = raw.strip()
            if token.startswith('"') and token.endswith('"'):
                token = token[1:-1]
            parts.append(token.upper())
        return ",".join(parts)

    def _remember_synthetic_index(self, item, name):
        """Record that we auto-created ``name`` to back ``item``'s PK/UK
        constraint, so a later explicit ``CREATE [UNIQUE] INDEX`` naming
        the same (owner, name, table, columns) can be treated as a no-op.
        """
        owner, _, table = item.table.rpartition(".")
        owner = (owner or session_user()).upper()
        self._known_indexes[(owner, name.upper())] = (
            table.upper(), self._normalize_index_cols(item.columns))

    def _remember_user_index(self, sql):
        """Record a successful user-issued ``CREATE [UNIQUE] INDEX`` so
        a second occurrence of the same shape (Designer DDL commonly
        emits each index twice) is absorbed instead of failing.
        """
        match = self._CREATE_INDEX_RE.match(sql)
        if not match:
            return

        def unquote(token):
            if token is None:
                return None
            return token[1:-1] if token.startswith('"') and token.endswith('"') \
                else token

        owner = (unquote(match.group(1)) or session_user()).upper()
        name = unquote(match.group(2)).upper()
        table = unquote(match.group(4)).upper()
        cols = self._normalize_index_cols(match.group(5))
        self._known_indexes[(owner, name)] = (table, cols)

    _CREATE_INDEX_RE = re.compile(
        r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+"
        r"(?:(\"[^\"]+\"|[\w$#]+)\s*\.\s*)?"
        r"(\"[^\"]+\"|[\w$#]+)\s+"
        r"ON\s+"
        r"(?:(\"[^\"]+\"|[\w$#]+)\s*\.\s*)?"
        r"(\"[^\"]+\"|[\w$#]+)\s*"
        r"\(\s*([^)]+?)\s*\)",
        re.IGNORECASE | re.DOTALL)

    def _is_known_index_dup(self, sql):
        """True when ``sql`` is a ``CREATE [UNIQUE] INDEX`` whose
        (owner, name, table, columns) match one we've already created
        this session -- synthetic (``enforce_as_index``) or user-issued.
        Oracle exports and Designer DDL commonly list the same index
        twice; a repeat is a no-op here instead of ``index already
        exists``.
        """
        if not self._known_indexes:
            return False
        match = self._CREATE_INDEX_RE.match(sql)
        if not match:
            return False

        def unquote(token):
            if token is None:
                return None
            return token[1:-1] if token.startswith('"') and token.endswith('"') \
                else token

        idx_schema = unquote(match.group(1)) or session_user()
        idx_name = unquote(match.group(2))
        tbl_schema = unquote(match.group(3))
        tbl_name = unquote(match.group(4))
        cols = self._normalize_index_cols(match.group(5))
        key = (idx_schema.upper(), idx_name.upper())
        remembered = self._known_indexes.get(key)
        if remembered is None:
            return False
        remembered_table, remembered_cols = remembered
        # Table name must match; the schema qualifier on the table side
        # is optional (SQLite rejects it there) so we match on bare name.
        if tbl_name.upper() != remembered_table.upper():
            return False
        if tbl_schema is not None \
                and tbl_schema.upper() != idx_schema.upper():
            return False
        return cols == remembered_cols

    def has_duplicates(self, item):
        """Whether the table already holds rows the key would forbid."""
        try:
            result = self.engine.execute(
                "SELECT 1 FROM %s GROUP BY %s HAVING COUNT(*) > 1"
                % (item.table, item.columns), fetch=True, internal=True)
            return bool(result.rows)
        except PlsqlError:
            return False                   # a question that cannot be asked

    def warn_about_nullable_key(self, item, name):
        """Say so when a primary key's columns can still be null.

        Oracle's PRIMARY KEY is UNIQUE *and* NOT NULL, and a unique index is
        only the first half.  DuckDB will add the second to an existing
        column; SQLite will not, and a key silently admitting nulls is worth
        a line of output.
        """
        if item.constraint_type != "P":
            return
        nullable = self.nullable_columns(item)
        for column in list(nullable):
            try:
                self.engine.execute("ALTER TABLE %s ALTER COLUMN %s SET NOT NULL"
                                    % (item.table, column))
                nullable.remove(column)
            except PlsqlError:
                pass
        if nullable:
            self.engine.invalidate_schema_cache()
            self.report(
                "Constraint %s enforces uniqueness; %s can still be null,"
                " which this engine cannot change on an existing table."
                % (name.upper(), ", ".join(nullable)))

    def nullable_columns(self, item):
        """Which of the key's columns the table still admits nulls in."""
        wanted = [part.strip().strip('"').upper()
                  for part in item.columns.split(",") if part.strip()]
        _, _, table = item.table.rpartition(".")
        try:
            result = self.engine.execute(
                "SELECT column_name FROM user_tab_columns "
                "WHERE table_name = ? AND nullable = 'Y'",
                [table.upper()], fetch=True, internal=True)
        except PlsqlError:
            return []
        found = {row[0].upper() for row in result.rows}
        return [column for column in wanted if column in found]

    def ignore_statement(self, item):
        """Accept an Oracle statement there is nothing here to do about.

        Said out loud rather than passed over in silence: a migration log
        should show what was skipped.  These are only the statements that
        cannot change what a later one means -- privileges, tablespaces,
        optimiser statistics -- never anything a subsequent query depends on.
        """
        text = (item.text or "").upper()
        # ALTER SESSION SET CURRENT_SCHEMA = FOO -- Oracle's way to tell
        # subsequent DDL / dictionary queries which user this session
        # answers to.  Not ignorable: session_user() feeds owner columns
        # and every USER read.  Bind it and say so.
        if item.kind == "ALTER SESSION":
            match = re.search(
                r"\bSET\s+CURRENT_SCHEMA\s*=\s*"
                r'("[^"]+"|[A-Za-z_][\w$#]*)',
                text)
            if match:
                self.set_current_schema(match.group(1).strip('"').upper())
                return
        ccflags = re.search(r"\bPLSQL_CCFLAGS\s*=\s*'((?:[^']|'')*)'", item.text or "",
                            re.IGNORECASE) if item.kind == "ALTER SESSION" else None
        if ccflags:
            self.plsql_ccflags = conditional.parse_ccflags(ccflags.group(1).replace("''", "'"))
            conditional.set_session(self.plsql_ccflags, self._current_user_upper, self._package_spec_source)
            if self.settings.feedback:
                self.report("Session altered.")
            return
        nls = re.search(r"\bNLS_DATE_FORMAT\s*=\s*'((?:[^']|'')*)'", item.text or "",
                        re.IGNORECASE) if item.kind == "ALTER SESSION" else None
        if nls:
            # The session's default date format: TO_CHAR(d), d || '', and
            # TO_DATE(text) without a mask all follow it, as in Oracle.
            self.nls_date_format = nls.group(1).replace("''", "'")
            _formats.set_nls_date_format(self.nls_date_format)
            others = re.findall(r"\b(NLS_\w+)\s*=", text)
            others = [o for o in others if o != "NLS_DATE_FORMAT"]
            if self.settings.feedback:
                self.report("Session altered." + (
                    "  %s not applied." % ", ".join(others) if others else ""))
            return
        note = "%s ignored." % item.kind
        if item.kind == "ALTER SESSION" and "NLS_" in text:
            note += "  NLS settings other than NLS_DATE_FORMAT are not applied."
        if self.settings.feedback:
            self.report(note)

    def _unit_synonym(self, name):
        """The target of a synonym for a PL/SQL unit, or None."""
        key = str(name).strip('"').upper()
        if "." in key or ("syn:" + key) in self._catalog_misses:
            return None
        try:
            target = self.catalog.load(key, "SYNONYM")
        except Exception:
            target = None
        if not target or target.upper() == key:
            self._catalog_misses.add("syn:" + key)
            return None
        return target.upper()

    def _is_plsql_unit(self, name, written=None):
        """Whether ``name`` is a PL/SQL package or subprogram this session can
        call: supplied (HTP, OWA_UTIL, DBMS_OUTPUT ... whatever schema an old
        server installed them in) or stored -- by the schema ``written``
        names, when it names one: DMS_DEPT.EMAIL is not this database's EMAIL."""
        from .plsql_library import SOURCES
        prefix = name + "."
        if name in SOURCES or any(key.startswith(prefix) for key in packages.SUPPLIED):
            return True
        schema = (written or "").rpartition(".")[0].strip('"').upper()
        units = ("PROCEDURE", "FUNCTION", "PACKAGE")
        try:
            if schema and self.catalog.load_any("%s.%s" % (schema, name))[0] in units:
                return True
            if schema:
                return self._owns(schema, name)
            return self.catalog.load_any(name)[0] in units
        except Exception:
            return False

    def create_synonym(self, item):
        """``CREATE SYNONYM``, and its row in USER_SYNONYMS / ALL_SYNONYMS:
        recorded once it is made, by whichever way it was made."""
        if self._create_synonym(item) == "kept":
            return                          # IF NOT EXISTS: the one there stays
        own_schema, _dot, own_name = item.name.rpartition(".")
        target_schema, _dot, target_name = item.target.rpartition(".")
        owner = "PUBLIC" if item.public else (own_schema.strip('"') or self._current_user_upper() or "")
        try:
            self.catalog.record_synonym(owner, own_name.strip('"'),
                                        target_schema.strip('"') or self._current_user_upper(),
                                        target_name.strip('"'), getattr(item, "db_link", None))
        except PlsqlError:
            pass                            # a read-only catalog: the synonym still works

    def _create_synonym(self, item):
        """``CREATE SYNONYM`` -- a second name for a table, made as a view.

        Not ignorable: every later reference to the synonym would fail.  A
        view is what a synonym amounts to for reading, and both engines have
        views.
        """
        own_bare = item.name.rpartition(".")[2].strip('"').upper()
        target_bare = item.target.rpartition(".")[2].strip('"').upper()
        if item.if_not_exists and self._synonym_exists(item.name, item.public):
            # IF NOT EXISTS (Oracle 23ai): the synonym there already stays as
            # it is, whatever it names; SQL*Plus reports success either way.
            self.report("Synonym created.")
            return "kept"
        if getattr(item, "public", False) and own_bare == target_bare \
                and (self.engine.object_kind(item.target) is not None
                     or self._is_plsql_unit(target_bare, item.target)):
            # CREATE PUBLIC SYNONYM t FOR apps.t: public synonyms have a namespace
            # of their own in Oracle, and the name already reaches apps.t here
            self.__dict__.setdefault("_public_synonyms", set()).add(own_bare)
            self.report("Synonym created.")
            return
        if own_bare != target_bare and self.engine.object_kind(item.target) is None \
                and self._is_plsql_unit(target_bare, item.target):
            # CREATE SYNONYM app_orders FOR sales_app.orders -- another
            # name for a package or subprogram: kept, and followed when the
            # name is called (get_package, try_call_by_name)
            target = ".".join(p.strip('"').upper() for p in item.target.split("."))
            self.catalog.save(own_bare, "SYNONYM", target, getattr(self, "_explicit_schema", None))
            self._catalog_misses.discard("pkg:" + own_bare)
            self._catalog_misses.discard("syn:" + own_bare)
            self.report("Synonym created.")
            return
        if own_bare == target_bare and self.engine.object_kind(item.target) is None \
                and self._is_plsql_unit(target_bare, item.target):
            # CREATE SYNONYM htp FOR oas_public.htp -- the Web Toolkit as an old
            # application server installed it, or a package in another schema
            # under its own name: that name already reaches it here.
            self.report("Synonym created.")
            return
        if self.engine.object_kind(item.target) is None:
            # A synonym for a sequence -- CREATE SYNONYM app_class_seq FOR
            # app_data.app_class_seq.  Sequences here are known by their
            # bare name from every schema, so one under its own name needs
            # nothing; another name would, and is said plainly.
            seq = item.target.rpartition(".")[2].strip('"').upper()
            store = self.engine.sequences
            if store is not None and store.exists(seq):
                if item.name.rpartition(".")[2].strip('"').upper() == seq:
                    self.report("Synonym created.")
                    return
                raise PlsqlError(
                    -980, "a synonym naming sequence %s by another name is not "
                    "supported; use the sequence's own name" % seq)
            raise PlsqlError(-942, "table or view %s does not exist"
                             % item.target.upper())
        # Where the view goes differs by engine, and each rule follows from
        # what that engine will not do.  SQLite forbids a view in one
        # database from reading another, but finds an unqualified name in
        # any attached database -- so the view is made beside its target and
        # still answers to its bare name.  DuckDB is the other way round: a
        # view may read across schemas, but an unqualified name is looked for
        # only in the current one, so the view belongs where it was named.
        target_schema, _, target_name = item.target.rpartition(".")
        own_schema, _, own_name = item.name.rpartition(".")
        if self.engine.adapter.views_scope_lookup_to_schema:
            # DuckDB: views resolve unqualified names only in their own
            # schema, so put the view where the caller named it and read
            # the target with its full qualification.
            view = item.name
            body = item.target
        else:
            # SQLite: unqualified names are searched across every attached
            # database, so a view can live beside its target and answer to
            # its bare name.
            schema = own_schema or target_schema
            if not target_schema and not own_schema \
                    and own_name.strip('"').upper() == target_name.strip('"').upper():
                # A synonym with its own target's name, in the same schema --
                # CREATE PUBLIC SYNONYM empstatus FOR empstatus, after every CREATE
                # TABLE in a 1992 install script.  The name already answers;
                # a view of that name would be the table itself.
                self.report("Synonym created.")
                return
            if target_schema and own_name.strip('"').upper() == target_name.strip('"').upper() \
                    and (own_schema or self._current_user_upper() or "").strip('"').upper() \
                    != target_schema.strip('"').upper():
                # A synonym with its target's own name, in another schema --
                # CREATE SYNONYM app_class FOR app_data.app_class, the
                # usual way an application schema reaches a data schema.  The
                # view would go beside the target and *be* the table's name;
                # and it is not needed: SQLite finds the bare name in every
                # attached database already.
                self.report("Synonym created.")
                return
            view = "%s.%s" % (schema, own_name) if schema else own_name
            body = target_name if schema == target_schema else item.target
            if target_schema and (target_schema.strip('"').upper(),
                                  target_name.strip('"').upper()) \
                    in getattr(self.engine, "temp_views", {}):
                # The target is a cross-schema view, kept in temp: name it
                # in full so the reference is routed there, which makes the
                # synonym a temp view too (sql_engine._cross_schema_view).
                body = item.target
        try:
            if item.or_replace and \
                    not self.engine.adapter.supports_create_or_replace_view:
                self.engine.execute("DROP VIEW IF EXISTS %s" % view)
                self.engine.execute("CREATE VIEW %s AS SELECT * FROM %s"
                                    % (view, body))
            else:
                verb = ("CREATE OR REPLACE VIEW" if item.or_replace
                        else "CREATE VIEW")
                self.engine.execute("%s %s AS SELECT * FROM %s"
                                    % (verb, view, body))
        except PlsqlError as exc:
            # The view's text and its updatable-view mapping are recorded as the
            # statement goes in; one that failed must not leave them behind, or
            # the table of that name is taken for the view -- every INSERT into
            # it then failed (near "*").
            bare = view.rpartition(".")[2].strip('"')
            try:
                self.catalog.drop_view_text(bare)
            except Exception:
                pass
            self.updatable_views.pop(bare.upper(), None)
            if "already" in str(exc).lower() or "exists" in str(exc).lower():
                raise PlsqlError(
                    -955, "name is already used by an existing object") from None
            raise
        self.engine.invalidate_schema_cache()
        self.commit_ddl()
        self.report("Synonym created.")

    _SYNONYM_VIEW = re.compile(
        r'(?is)^\s*CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+\S+\s+AS\s+SELECT\s+\*\s+FROM\s+[\w$#."]+\s*$')

    def _synonym_exists(self, name, public=False):
        """Is there a synonym of this name: one kept in the catalog (for a
        package or subprogram), the view one for a table was made as, or a
        public one that only named its target?"""
        bare = name.rpartition(".")[2].strip('"').upper()
        if self.catalog.load(bare, "SYNONYM") is not None:
            return True
        if public and bare in self.__dict__.get("_public_synonyms", set()):
            return True
        if self.engine.object_kind(name) == "VIEW":
            rows = self.engine.probe("SELECT text FROM %s WHERE view_name = ?"
                                     % self.catalog.table("sqlingpl_view"), (bare,)) or []
            return bool(self._SYNONYM_VIEW.match(rows[0][0] if rows else ""))
        return False

    def drop_synonym(self, item):
        """``DROP [PUBLIC] SYNONYM``, and its row in USER_SYNONYMS goes too."""
        self._drop_synonym(item)
        own_schema, _dot, own_name = item.name.rpartition(".")
        owner = "PUBLIC" if item.public else (own_schema.strip('"') or self._current_user_upper() or "")
        try:
            self.catalog.forget_synonym(owner, own_name.strip('"'))
        except PlsqlError:
            pass

    def _drop_synonym(self, item):
        """``DROP [PUBLIC] SYNONYM``: the synonym for a package or procedure
        (kept in the catalog), or the view a synonym for a table was made as;
        ORA-01432 / ORA-01434 when there is none, as in Oracle."""
        bare = item.name.rpartition(".")[2].strip('"').upper()
        if self.catalog.load(bare, "SYNONYM") is not None:
            self.catalog.drop(bare, "SYNONYM")
            self._catalog_misses.discard("syn:" + bare)
            self.packages.pop(bare, None)
            self.commit_ddl()
            self.report("Synonym dropped.")
            return
        if self.engine.object_kind(item.name) == "VIEW":
            rows = self.engine.probe("SELECT text FROM %s WHERE view_name = ?"
                                     % self.catalog.table("sqlingpl_view"), (bare,)) or []
            text = rows[0][0] if rows else ""
            if re.match(r'(?is)^\s*CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+\S+\s+AS\s+SELECT\s+\*\s+FROM\s+[\w$#."]+\s*$',
                        text or ""):
                self.engine.execute("DROP VIEW %s" % item.name)
                self.catalog.drop_view_text(bare)
                self.engine.invalidate_schema_cache()
                self.commit_ddl()
                self.report("Synonym dropped.")
                return
        made = self.__dict__.get("_public_synonyms", set())
        if item.public and bare in made:
            made.discard(bare)                 # one that only named its target
            self.report("Synonym dropped.")
            return
        if item.if_exists:
            # IF EXISTS (Oracle 23ai): no synonym of that name is not an error;
            # SQL*Plus reports the drop either way.
            self.report("Synonym dropped.")
            return
        if item.public:
            raise PlsqlError(-1432, "public synonym to be dropped does not exist")
        raise PlsqlError(-1434, "private synonym to be dropped does not exist")

    def create_user(self, item):
        """``CREATE USER`` -- in Oracle a user is a schema, so make one.

        The schema and the user are separate ideas even though a user owns a
        schema of the same name: the schema is where the tables live (attached
        via SQLite ATTACH or a DuckDB catalog), and the user is a row in the
        catalog so ALL_USERS and its siblings can list it. IDENTIFIED BY is
        parsed and discarded -- nothing here validates a password.
        """
        if self.engine.create_schema(item.name):
            self.commit_ddl()
        # One notice, not two: the schema being made *is* the user.
        del self.engine.created_schemas[:]
        self.catalog.record_user(item.name)
        self.report("User %s created." % item.name.upper())

    def drop_user(self, item):
        """``DROP USER`` -- forget the user in the catalog.

        Modelling Oracle's rule that a user with objects needs CASCADE would
        mean walking the attached schema for tables. sqlingpl does not, so the
        honest interpretation for both forms is the same: the user is removed
        from ALL_USERS and friends. Objects in the schema are left where they
        are -- SQLite ATTACH does not offer a matching DETACH story here --
        and are reachable by qualified name; the parsed CASCADE is accepted
        without being acted on.
        """
        name = item.name.upper()
        if not self.catalog.drop_user(name):
            raise PlsqlError(
                -1918, "user '%s' does not exist" % name)
        self.commit_ddl()
        self.report("User %s dropped." % name)

    def create_context(self, item):
        """``CREATE [OR REPLACE] CONTEXT ns USING pkg`` -- record the
        namespace and the package it is bound to.

        Oracle lets only that package call DBMS_SESSION.SET_CONTEXT on the
        namespace. We record the binding and do not enforce it: SET_CONTEXT
        here is deliberately open so a form can exercise its VPD function
        without the package ceremony, and that decision predates this
        statement. Declaring the namespace is what a script needs; the
        binding is what DBA_CONTEXT reports.
        """
        name = item.name.upper()
        if not item.or_replace and self.catalog.context_exists(name):
            raise PlsqlError(
                -955, "name is already used by an existing object: context %s"
                % name, line=getattr(item, "line", None))
        self.catalog.add_context(name, item.package, schema=item.schema,
                                 context_type=item.context_type,
                                 replace=bool(item.or_replace))
        self.commit_ddl()
        self.report("Context %s created." % name)

    def drop_context(self, item):
        """``DROP CONTEXT ns`` -- forget the namespace. Values a session has
        already set stay set, as they do in Oracle until the session ends."""
        name = item.name.upper()
        if not self.catalog.drop_context(name):
            raise PlsqlError(-4043, "object %s does not exist" % name,
                             line=getattr(item, "line", None))
        self.commit_ddl()
        self.report("Context %s dropped." % name)

    def create_role(self, item):
        """``CREATE ROLE`` -- record the role.

        Oracle raises ORA-01921 when the name is already a role or a user;
        sqlingpl matches on the role side and lets the user side through
        (Oracle's own error) because collapsing users and roles into one
        namespace would surprise a script that ``CREATE USER app; CREATE
        ROLE app_role;`` -- the two live in disjoint tables here and no
        confusion follows.
        """
        name = item.name.upper()
        if self.catalog.role_exists(name):
            raise PlsqlError(
                -1921, "role name '%s' conflicts with another user or role name"
                % name)
        self.catalog.record_role(name)
        self.commit_ddl()
        self.report("Role %s created." % name)

    def drop_role(self, item):
        """``DROP ROLE`` -- forget the role and every grant it took part in.

        Grants of privileges *to* the role and grants *of* the role to any
        user or other role are removed in one pass, matching Oracle's
        automatic cleanup.
        """
        name = item.name.upper()
        if not self.catalog.drop_role(name):
            raise PlsqlError(
                -1919, "role '%s' does not exist" % name)
        self.commit_ddl()
        self.report("Role %s dropped." % name)

    def alter_role(self, item):
        """``ALTER ROLE`` -- authentication clauses are parsed and ignored;
        the only real effect here is verifying the role still exists so a
        typo does not slide through silently."""
        name = item.name.upper()
        if not self.catalog.role_exists(name):
            raise PlsqlError(
                -1919, "role '%s' does not exist" % name)
        self.report("Role %s altered." % name)

    def grant(self, item):
        """``GRANT ...`` -- dispatch by the parser's ``kind`` and by the
        role registry.

        Object grants (``GRANT SELECT ON emp TO scott``) go straight in.
        Non-object grants come in as ``kind='PRIVILEGE'``: if the first
        privilege name is a known role, the whole statement is treated as
        a role grant; otherwise it is a system-privilege grant. This is how
        Oracle disambiguates too -- there is no keyword to say which one
        the author meant.
        """
        kind = item.kind
        privs = list(item.privileges or [])
        grantees = list(item.grantees or [])
        if not privs or not grantees:
            return
        if kind == "OBJECT":
            self._grant_object(item, privs, grantees)
            return
        # Non-object: role vs system. We test the first privilege only;
        # Oracle would refuse a mixed list (some roles, some sys privs)
        # so a valid script always has one kind per statement.
        if self.catalog.role_exists(privs[0]):
            self._grant_role(item, privs, grantees)
        else:
            self._grant_system(item, privs, grantees)

    def _grant_object(self, item, privs, grantees):
        by = self._current_user_upper()
        # An unqualified object -- GRANT SELECT ON emp -- lives in the
        # running user's schema. Recording it under that owner matches
        # Oracle's own storage and makes DBA_TAB_PRIVS.owner honest.
        owner = item.owner or by
        for grantee in grantees:
            g_type = self._grantee_type(grantee)
            for priv in privs:
                self.catalog.record_grant(
                    grantee=grantee, grantee_type=g_type, grant_type="OBJECT",
                    privilege=priv, owner=owner,
                    object_name=item.object_name,
                    grantable=item.grant_option, granted_by=by)
        self.commit_ddl()
        target = ("%s.%s" % (owner, item.object_name)) \
            if owner else item.object_name
        self.report("Grant succeeded (%d privilege(s) on %s to %d grantee(s))."
                    % (len(privs), target, len(grantees)))

    def _grant_system(self, item, privs, grantees):
        by = self._current_user_upper()
        for grantee in grantees:
            g_type = self._grantee_type(grantee)
            for priv in privs:
                self.catalog.record_grant(
                    grantee=grantee, grantee_type=g_type, grant_type="SYSTEM",
                    privilege=priv, admin_option=item.admin_option,
                    granted_by=by)
        self.commit_ddl()
        self.report("Grant succeeded (%d system priv(s) to %d grantee(s))."
                    % (len(privs), len(grantees)))

    def _grant_role(self, item, privs, grantees):
        by = self._current_user_upper()
        for grantee in grantees:
            g_type = self._grantee_type(grantee)
            for role in privs:
                if not self.catalog.role_exists(role):
                    raise PlsqlError(
                        -1919, "role '%s' does not exist" % role)
                # Refuse a role granting itself, directly or via one hop --
                # Oracle raises ORA-01934. Full cycle detection is more work
                # and this catches the common typo case.
                if grantee == role:
                    raise PlsqlError(
                        -1934, "circular role grant detected (%s)" % role)
                self.catalog.record_grant(
                    grantee=grantee, grantee_type=g_type, grant_type="ROLE",
                    privilege=role, admin_option=item.admin_option,
                    granted_by=by)
        self.commit_ddl()
        self.report("Grant succeeded (%d role(s) to %d grantee(s))."
                    % (len(privs), len(grantees)))

    def revoke(self, item):
        """``REVOKE ...`` -- symmetric with grant().

        Missing grants are silently accepted; a warning is reported when
        feedback is on so the operator sees that nothing changed."""
        kind = item.kind
        privs = list(item.privileges or [])
        grantees = list(item.grantees or [])
        if not privs or not grantees:
            return
        by = self._current_user_upper()
        object_owner = item.owner or by
        removed = 0
        for grantee in grantees:
            for priv in privs:
                if kind == "OBJECT":
                    if self.catalog.revoke_grant(
                            grantee=grantee, grant_type="OBJECT",
                            privilege=priv, owner=object_owner,
                            object_name=item.object_name):
                        removed += 1
                elif self.catalog.role_exists(priv):
                    if self.catalog.revoke_grant(
                            grantee=grantee, grant_type="ROLE",
                            privilege=priv):
                        removed += 1
                else:
                    if self.catalog.revoke_grant(
                            grantee=grantee, grant_type="SYSTEM",
                            privilege=priv):
                        removed += 1
        self.commit_ddl()
        if removed:
            self.report("Revoke succeeded (%d grant(s) removed)." % removed)
        else:
            self.report("Revoke succeeded (no matching grants).")

    def _package_spec_source(self, name):
        """A stored package spec's source, for conditional compilation's
        $IF pkg.constant; the supplied packages' own as well."""
        source = self.catalog.load(name, "PACKAGE")
        if source is None:
            from .plsql_library import SOURCES
            source = (SOURCES.get(name.upper()) or (None,))[0]
        return source

    def _current_user_upper(self):
        try:
            return (session_user() or "").upper() or None
        except Exception:
            return None

    def _grantee_type(self, name):
        """USER, ROLE, or NONE for PUBLIC. PUBLIC is a pseudo-role -- Oracle
        stores grants against it in DBA_ROLE_PRIVS, and sqlingpl matches
        that by tagging it ROLE here."""
        upper = (name or "").upper()
        if upper == "PUBLIC":
            return "ROLE"
        if self.catalog.role_exists(upper):
            return "ROLE"
        return "USER"

    def _already_exists(self, item, kind):
        """Whether CREATE ... IF NOT EXISTS has its object already."""
        try:
            if kind == "CreateSequence":
                return bool(self.engine.sequence_exists(item.name)) if \
                    self.engine.adapter.supports_native_sequences else self.engine.sequences.exists(item.name)
            if kind == "CreateSubprogram":
                decl = item.subprogram
                return self.catalog.load(decl.name, "FUNCTION" if decl.is_function else "PROCEDURE") is not None
            object_type = {"CreatePackage": "PACKAGE BODY" if getattr(item, "is_body", False) else "PACKAGE",
                           "CreateTrigger": "TRIGGER", "CreateSynonym": "SYNONYM",
                           "CreateType": "TYPE BODY" if getattr(item, "is_body", False) else "TYPE"}.get(kind)
            return object_type is not None and self.catalog.load(item.name, object_type) is not None
        except Exception:
            return False

    def create_sequence(self, item):
        """``CREATE SEQUENCE`` -- native where the engine supports it,
        emulated on the SequenceStore otherwise (SQLite)."""
        if self.engine.adapter.supports_native_sequences:
            if not item.or_replace and self.engine.sequence_exists(item.name):
                raise PlsqlError(
                    -955, "name is already used by an existing object")
            # Oracle has sequences of its own and its own spelling for them
            # -- NOCYCLE is one word there, and CACHE has no DuckDB
            # equivalent to have been dropped.
            self.engine.execute(
                sequences_module.oracle_create(item)
                if self.engine.adapter.native_oracle
                else sequences_module.duckdb_create(item))
        else:
            self.engine.sequences.create(item, replace=item.or_replace,
                                         schema=getattr(self, "_explicit_schema", None))
        self.commit_ddl()
        self.report("Sequence created.")

    def alter_sequence(self, item):
        """``ALTER SEQUENCE`` -- change / restart a sequence counter.

        The common use is the post-seed resync: an exp dump loads rows
        with explicit IDs, and the caller then issues ``ALTER SEQUENCE
        s_customer_id RESTART START WITH 212`` so the next NEXTVAL
        doesn't collide with the data.  On engines that have native
        sequences (DuckDB, Postgres), hand the statement over.  On
        SQLite the sequence lives in sqlingpl's own store; apply the
        change in Python and persist via SequenceStore.alter.
        """
        if self.engine.adapter.supports_native_sequences:
            if not self.engine.sequence_exists(item.name):
                raise PlsqlError(
                    -2289, "sequence %s does not exist" % item.name.upper())
            for stmt in sequences_module.native_alter_statements(
                    item, dialect=getattr(self.engine.adapter, "name", None)):
                self.engine.execute(stmt)
        else:
            self.engine.sequences.alter(item)
        self.commit_ddl()
        self.report("Sequence altered.")

    def drop_sequence(self, name, if_exists=False):
        if self.engine.adapter.supports_native_sequences:
            existed = self.engine.sequence_exists(name)
            if existed or if_exists:
                self.engine.execute("DROP SEQUENCE IF EXISTS %s" % name)
        else:
            existed = self.engine.sequences.drop(name)
        if not existed and not if_exists:
            raise PlsqlError(-2289, "sequence %s does not exist" % name.upper())
        self.commit_ddl()
        self.report("Sequence dropped.")

    def comment_on(self, item):
        """``COMMENT ON ... IS ...`` -- emulated, and identically on both.

        SQLite has no COMMENT statement; DuckDB has one but keeps the text
        where Oracle's dictionary views cannot reach it.  Storing it here
        makes USER_TAB_COMMENTS and USER_COL_COMMENTS work on either engine.
        """
        if self.engine.object_kind(item.name) is None:
            raise PlsqlError(-942, "table or view %s does not exist"
                             % item.name.upper())
        if item.column is not None:
            columns = self.engine.table_columns(item.name)
            if columns and item.column.upper() not in columns:
                raise PlsqlError(
                    -904, "invalid identifier %s.%s"
                    % (item.name.upper(), item.column.upper()))
        self.catalog.set_comment(item.object_type, item.name, item.column,
                                 item.text)
        self.commit_ddl()
        self.report("Comment created.")

    def drop_object(self, item):
        if item.object_type == "SEQUENCE":
            self.drop_sequence(item.name, item.if_exists)
            return
        existed = self.catalog.drop(item.name, item.object_type)
        self._owners = None
        if item.object_type == "TRIGGER":
            self.native_triggers.pop(item.name.upper(), None)
            self._drop_native_trigger(item.name)
            # Its dictionary row goes with it, or USER_TRIGGERS would keep
            # answering for a trigger that is no longer there.
            self.catalog.drop_trigger(item.name, session_user())
            self._invalidate_trigger_index()
        key = item.name.upper()
        if item.object_type in ("PACKAGE", "PACKAGE BODY"):
            self._catalog_misses.add(key)
            self.packages.pop(key, None)
        elif item.object_type != "TRIGGER":       # a trigger's name is its own namespace's
            self._catalog_misses.add(key)
            self.globals.subprograms.pop(key, None)
        if item.object_type == "FUNCTION":
            self.native_functions.pop(key, None)
            self._drop_native(item.name)
        if not existed and not item.if_exists:
            raise PlsqlError(-4043, "object %s does not exist" % item.name.upper())
        self.commit_ddl()
        self.report("%s %s dropped." % (item.object_type, item.name.upper()))

    def commit_ddl(self):
        """Commit after creating or dropping a program unit.

        Oracle's CREATE/DROP PROCEDURE is DDL, and DDL commits.  Here a program
        unit is stored as a *row*, which would otherwise quietly join the
        user's transaction and be undone by a later ROLLBACK -- so the commit
        is explicit, to keep the visible behaviour the one Oracle users expect.
        """
        self.engine.commit()

    # What SQL*Plus calls each statement's effect.
    _DML_FEEDBACK = {
        "INSERT": "created", "UPDATE": "updated",
        "DELETE": "deleted", "MERGE": "merged",
    }

    # DDL feedback -- one line per statement, same shape SQL*Plus
    # emits with FEEDBACK ON (its default).  First-word → (second-word
    # match → "Noun verbed.") so ``CREATE TABLE t ...`` becomes
    # ``Table created.``, ``DROP INDEX i`` becomes ``Index dropped.``,
    # ``ALTER TABLE t`` becomes ``Table altered.``, etc.
    _DDL_FEEDBACK = {
        "CREATE":   ("created",
                     ["TABLE", "INDEX", "VIEW", "SEQUENCE", "TRIGGER",
                      "SYNONYM", "USER", "ROLE", "DATABASE", "DIRECTORY",
                      "SCHEMA", "TABLESPACE"]),
        "DROP":     ("dropped",
                     ["TABLE", "INDEX", "VIEW", "SEQUENCE", "TRIGGER",
                      "SYNONYM", "USER", "ROLE", "DATABASE", "DIRECTORY",
                      "SCHEMA", "TABLESPACE"]),
        "ALTER":    ("altered",
                     ["TABLE", "INDEX", "VIEW", "SEQUENCE", "TRIGGER",
                      "USER", "SESSION", "SYSTEM", "DATABASE"]),
        "TRUNCATE": ("truncated", ["TABLE"]),
        "RENAME":   ("renamed",   ["TABLE", "VIEW", "INDEX", "SEQUENCE"]),
        "COMMENT":  ("commented", ["ON"]),
    }

    def report_dml_feedback(self, sql):
        """Print SQL*Plus-style feedback after a top-level statement.

        Three families, all gated on ``SET FEEDBACK`` (on by default):
          * DML (INSERT/UPDATE/DELETE/MERGE) -> "3 rows created."
          * DDL (CREATE/DROP/ALTER/TRUNCATE/...) -> "Table created."
          * Nothing for queries -- the grid already shows the row count.

        Only runs at the top level: SQL*Plus reports per statement you
        issue, not for each DML inside a block, and a loop that updates
        a row at a time would otherwise bury its own output.
        """
        if not self.settings.feedback:
            return
        words = sql.lstrip().split(None, 2)
        if not words:
            return
        first = words[0].upper()
        effect = self._DML_FEEDBACK.get(first)
        if effect is not None:
            count = self.implicit_cursor.rowcount
            self.report("%d row%s %s." % (count, "" if count == 1 else "s", effect))
            return
        ddl = self._DDL_FEEDBACK.get(first)
        if ddl is None:
            return
        verb, objects = ddl
        second = words[1].upper() if len(words) > 1 else ""
        # ``CREATE OR REPLACE PROCEDURE`` et al. don't come through this
        # path -- those compile elsewhere.  Here we only see plain DDL.
        # Expand ``second`` to the real noun once Oracle modifiers are
        # in the way: ``CREATE OR REPLACE [FORCE] [EDITIONABLE] VIEW`` /
        # ``CREATE GLOBAL TEMPORARY TABLE`` etc.  ``words`` was built
        # with ``split(None, 2)`` so the third element is the whole
        # tail glued together; re-tokenise it to walk word by word.
        _skippable = {"OR", "REPLACE", "FORCE", "NOFORCE",
                      "EDITIONABLE", "NONEDITIONABLE",
                      "GLOBAL", "TEMPORARY", "TEMP",
                      "PUBLIC", "PRIVATE", "SHARED"}
        if second in _skippable:
            tokens = sql.lstrip().split()
            # Skip the first token (CREATE / DROP / ALTER / ...) and
            # every modifier word above; the next word is the noun.
            for word in tokens[1:]:
                upper = word.upper()
                if upper in _skippable:
                    continue
                second = upper
                break
        if second not in objects:
            return
        noun = second.title()
        if second == "DATABASE" and re.search(r"(?i)\bDATABASE\s+LINK\b", sql):
            noun = "Database link"                  # not "Database created."
        self.report("%s %s." % (noun, verb))

    def report(self, message):
        self.flush_pending_output()
        print(message, file=self.stream)

    def flush_pending_output(self):
        """Write buffered DBMS_OUTPUT before anything that prints directly.

        DBMS_OUTPUT is buffered to the end of a statement, the way SQL*Plus
        shows it; result grids and status lines print straight to the stream.
        Without draining the buffer first, a bare SELECT inside a block would
        appear *before* the PUT_LINE calls that preceded it.
        """
        self.output.flush()

    def connection_banner(self):
        """Lines identifying the database and engine currently in use."""
        engine, database, notes = self.engine.describe()
        lines = ["Engine:   %s" % engine, "Database: %s" % database]
        lines.extend("Note:     %s" % note for note in notes)
        return lines

    def show_connection(self):
        for line in self.connection_banner():
            self.report(line)

    # ==================================================================
    # Host commands
    # ==================================================================

    # Compiled patterns for the CONN heuristic. Kept at class scope so
    # they aren't rebuilt per statement.
    _ORACLE_IDENT = re.compile(r"^[A-Za-z][A-Za-z0-9_$#]*$")

    def _looks_like_oracle_connect(self, raw, upper):
        """True when a CONN/CONNECT target names an Oracle-shape login.

        Positive cases:
          - empty (``CONN`` on its own)
          - bare ``/`` (SYSDBA short form)
          - anything with ``AS SYSDBA`` / ``AS SYSOPER``
          - anything containing ``@`` (``user@service``,
            ``user/pass@service``)
          - ``user/pass`` where both sides are Oracle identifiers
            (letters/digits/_$#, no path separators) -- matches
            ``shop/shop`` without matching ``/tmp/x.db``.

        A filesystem path starting with ``/`` or ``.`` falls through as a
        real database target and takes the reconnect path.
        """
        if not raw:
            return True
        if raw == "/":
            return True
        if "://" in raw.split()[0]:
            # postgresql://user@host/db, mariadb://... -- a URL, whatever
            # @ and / it holds, is a database to open
            return False
        if "AS SYSDBA" in upper or "AS SYSOPER" in upper:
            return True
        if "@" in raw:
            return True
        if "/" in raw:
            left, sep, right = raw.partition("/")
            # ``shop/shop`` -- two idents; ``/tmp/x.db`` -- empty left.
            if left and self._ORACLE_IDENT.match(left) \
                    and self._ORACLE_IDENT.match(right):
                return True
        return False

    # SQL*Plus directives that have no place inside a PL/SQL block.  A real
    # Oracle Forms trigger body is parsed by the PL/SQL compiler, which does
    # not know these keywords -- they are a SQL*Plus wrapper, not a language
    # construct.  See strict_plsql.
    _PLSQL_FORBIDDEN_DIRECTIVES = frozenset({
        "SET", "SPOOL", "SPO", "WHENEVER", "COLUMN", "COL", "BREAK", "BRE",
        "COMPUTE", "COMP", "CLEAR", "CL", "TTITLE", "TTI", "BTITLE", "BTI",
        "REPHEADER", "REPH", "REPFOOTER", "REPF",
        "DEFINE", "DEF", "UNDEFINE", "UNDEF", "ACCEPT", "ACC",
        "PROMPT", "PRO", "START", "STA", "AT", "@", "@@",
        "CONNECT", "CONN", "DISCONNECT", "DISC",
        "VARIABLE", "VAR", "PRINT",
        "SHOW", "SHO", "DDL", "DESCRIBE", "DESC", "INFO", "INFORMATION",
        "HOST", "EDIT", "ED",
        "LOAD", "IMPORT",
        "EXIT", "QUIT",
    })

    def exec_host_command(self, item):
        name = item.name.upper()
        args = [a.upper() for a in item.args]

        if self.strict_plsql and name in self._PLSQL_FORBIDDEN_DIRECTIVES:
            # Match Oracle's own error for an unknown keyword in a block.
            raise PlsqlError(
                -6550,
                "PLS-00103: encountered '%s' -- SQL*Plus directives are not "
                "valid inside a PL/SQL block" % name,
                line=getattr(item, "line", None))

        if name == "SET":
            if not args:
                raise PlsqlError(-2000, "SET needs an option name")
            # SQL*Plus accepts multiple options on one SET line --
            # ``SET LINESIZE 200 PAGESIZE 50 FEEDBACK OFF``.  Split
            # the arg list at known option boundaries (via
            # ``settings.canonical`` so SQL*Plus-style abbreviations
            # like ``HEAD`` for HEADING are honoured) and apply
            # each pair separately.  Common value tokens -- ON,
            # OFF, DEFAULT, numbers, a quoted character -- never
            # resolve to an option name, so a boundary heuristic
            # that defers to ``canonical`` is safe.
            def _is_option_boundary(word):
                return self.settings.canonical(word) is not None
            groups = []
            cur_opt = args[0]
            cur_vals = []
            for raw in item.args[1:]:
                if _is_option_boundary(raw):
                    groups.append((cur_opt, cur_vals))
                    cur_opt = raw.upper()
                    cur_vals = []
                else:
                    cur_vals.append(raw)
            groups.append((cur_opt, cur_vals))
            triggers_before = self.settings.triggers
            for opt, vals in groups:
                self.settings.apply(opt, vals)
            if self.settings.triggers != triggers_before:
                # The database's own triggers (sqlingpl.native) follow, so a
                # bulk load of rows with their own keys is not re-keyed by them.
                self._native_trigger_switch(self.settings.triggers)
            # SERVEROUTPUT reaches into the output buffer rather than being
            # consulted at print time, so keep the two in step.
            self.output.enabled = self.settings.serveroutput
            # AUTOSCHEMA is acted on by the engine, where a missing schema
            # surfaces, rather than consulted here.
            self.engine.autoschema = self.settings.autoschema
            return

        if name in ("EXIT", "QUIT"):
            self.should_exit = True
            for word in args:
                if word.isdigit():
                    self.exit_code = int(word)
                elif word in ("COMMIT", "ROLLBACK"):
                    self.exit_action = word
            return

        if name == "WHENEVER":
            self.set_whenever(args)
            return

        if name == "PROMPT":
            if self.in_script and not self.settings.termout:
                # TERMOUT OFF in a script: the spool file still gets it, the
                # screen does not -- a report script's closing PROMPTs are
                # blank lines in its report.
                if self._spool_file is not None:
                    print(" ".join(item.args), file=self._spool_file)
                return
            print(" ".join(item.args), file=self.stream)
            return

        if name in ("CONNECT", "CONN"):
            # Oracle-shaped connect strings -- ``CONN / AS SYSDBA``, ``CONN
            # scott/tiger@orcl``, plain ``/``, ``CONN shop/shop`` --
            # describe a database this interpreter cannot open: there is no
            # service name to route to, and no local file behind SYSDBA.
            # Real Oracle scripts open with exactly these idioms (the Zasim
            # a vendor's DDL starts with ``conn / as sysdba;``), and
            # refusing the whole file over line 1 is a worse answer than
            # acknowledging the intent and running against whatever
            # database the interpreter is already on.
            #
            # A filesystem path starting with ``/`` -- ``CONNECT /tmp/x.db``
            # -- is NOT Oracle-shaped; the heuristic below has to keep those
            # on the reconnect path or the CLI can no longer switch files.
            raw = " ".join(item.args or ()).strip()
            upper = raw.upper()
            oracle_shape = self._looks_like_oracle_connect(raw, upper)
            if oracle_shape:
                # user/password@service or user@service -- pull the login out
                # so the acknowledgement is specific.
                head = raw.split("@", 1)[0].split("/", 1)[0].strip('" ')
                user = head or ("SYS" if "AS SYS" in upper else None)
                if user:
                    # Bind the connected user to session_user() so
                    # subsequent USER / owner queries and the owner
                    # column on catalog inserts see the right name --
                    # a real Oracle script that runs CONNECT expects
                    # the following DDL to be owned by the account it
                    # named, not by whichever OS user launched the
                    # runtime (in a browser: "WEB_USER").
                    set_session_user(user)
                    self._explicit_schema = user.upper()
                    self._push_pg_session_user(user)
                    self.report("Connected as %s. Database unchanged: this "
                                "interpreter runs against one engine per "
                                "session." % user.upper())
                else:
                    self.report("Connect ignored. This interpreter runs against "
                                "one engine per session.")
                return
            target = item.args[0] if item.args else ":memory:"
            # CONNECT target [engine]: an engine named, or the one a URL names
            # (postgresql://, mariadb://), or else the session's own.
            scheme = target.split("://", 1)[0].lower() if "://" in target else ""
            if len(args) > 1 and args[1] in ("SQLITE", "DUCKDB", "POSTGRES", "MARIADB"):
                engine = args[1].lower()
            elif scheme in ("postgresql", "postgres"):
                engine = "postgres"
            elif scheme == "mariadb":
                engine = "mariadb"
            else:
                engine = self.engine.engine
            self.engine.reconnect(target, engine)
            # An attachment belongs to the connection that made it, so the
            # session's schemas have to be put back on the new one.
            self.attach_schemas()
            self.catalog = Catalog(self.engine)
            self.packages.clear()
            self._catalog_misses.clear()
            self.globals = Scope(kind="global")     # host variables do not follow
            self.install_dictionary()
            try:
                self.engine.restore_temp_views()
            except Exception:
                pass
            self.show_connection()
            return

        if name in ("@", "@@", "START"):
            # "@report.sql 10 SALES" passes 10 and SALES as &1 and &2.
            words = item.args
            self.run_script_file(words[0] if words else "", words[1:],
                                 relative_to_script=(name == "@@"))
            return

        if name == "VARIABLE":
            self.declare_host_variable(item)
            return

        if name == "PRINT":
            self.print_host_variables(item.args)
            return

        if name in ("DESCRIBE", "DESC", "INFO", "INFORMATION"):
            if not args:
                raise PlsqlError(-2000, "%s needs an object name" % name)
            # A dotted name arrives as separate tokens -- "hr", ".",
            # "double" -- and only the first was being used, so a
            # schema-qualified unit could not be described at all.
            target = "".join(item.args).strip('"') if len(item.args) > 1 \
                else item.args[0].strip('"')
            describe_module.describe(self, target,
                                     verbose=name.startswith("INFO"))
            return

        if name == "DDL":
            if not args:
                raise PlsqlError(-2000, "DDL needs an object name")
            target = ("".join(item.args) if len(item.args) > 1
                      else item.args[0]).strip('"')
            self.exec_ddl(target)
            return

        if name in ("COLUMN", "COL"):
            report_module.apply_column(self.report_state, item.args, self.report)
            return

        if name in ("BREAK", "BRE"):
            report_module.apply_break(self.report_state, item.args, self.report)
            return

        if name in ("COMPUTE", "COMP"):
            report_module.apply_compute(self.report_state, item.args, self.report)
            return

        if name in ("TTITLE", "TTI", "BTITLE", "BTI",
                    "REPHEADER", "REPH", "REPFOOTER", "REPF"):
            kind = {"TT": "TTITLE", "BT": "BTITLE",
                    "REPH": "REPHEADER", "REPF": "REPFOOTER"}[
                        "REPH" if name.startswith("REPH")
                        else "REPF" if name.startswith("REPF")
                        else name[:2]]
            report_module.apply_title(self.report_state, kind, item.args,
                                      item.text or "", self.report)
            return

        if name in ("CLEAR", "CL"):
            self.exec_clear(args)
            return

        if name == "LOAD":
            self.exec_load(item.args)
            return

        if name == "SPOOL":
            self.exec_spool(item.args)
            return

        if name == "SHOW":
            self.exec_show(args)
            return

        if name == "HOST" and self.host_handler is not None \
                and self.host_handler(item.text or " ".join(item.args)):
            return

        if name in ("HOST", "EDIT", "ED"):
            # Refused rather than ignored.  Silently succeeding would tell a
            # script its command ran, which is worse than not having it: the
            # script goes on to depend on work that never happened.
            raise PlsqlError(
                -2000, "%s is not supported: sqlingpl does not run host "
                "operating-system commands" % name.upper())

        # WHENEVER and friends are accepted silently so that existing
        # SQL*Plus scripts run rather than stopping on line 1.

    def _resolve_script(self, path, relative_to_script):
        """Find a script, trying the ".sql" suffix as SQL*Plus does."""
        if os.path.isabs(path):
            candidates = [path]
        elif relative_to_script:
            candidates = [os.path.join(self.script_dir, path)]
        else:
            candidates = [path, os.path.join(self.script_dir, path)]
        for candidate in list(candidates):
            if not candidate.endswith(".sql"):
                candidates.append(candidate + ".sql")
        for candidate in candidates:
            if os.path.exists(candidate):
                return candidate
        for candidate in candidates:
            found = self._script_ignoring_case(candidate)
            if found is not None:
                return found
        return None

    @staticmethod
    def _script_ignoring_case(candidate):
        """The same name with different capitals, if that is what is there.

        An installer written on a case-insensitive system says ``@exptype``
        for a file called EXPTYPE.SQL, and ran for thirty years. On Linux --
        where the server runs -- that is a missing file, so the directory
        decides rather than the spelling. Only consulted once the exact name
        has already failed, and an exact match always wins.
        """
        folder = os.path.dirname(candidate) or "."
        wanted = os.path.basename(candidate).lower()
        try:
            names = os.listdir(folder)
        except OSError:
            return None
        for name in sorted(names):
            if name.lower() == wanted:
                return os.path.join(folder, name)
        return None

    def exec_clear(self, args):
        """``CLEAR SCREEN | COLUMNS | BREAKS | COMPUTES | BUFFER | SQL``.

        SQL*Plus accepts several targets in one command --
        ``CLEAR COLUMNS BREAKS COMPUTES`` is the canonical "put the
        formatting away" line at the end of a report script -- so every
        token after CLEAR is dispatched, not just the first one.
        """
        if not args:
            raise PlsqlError(
                -2000, "CLEAR needs SCREEN, COLUMNS, BREAKS, COMPUTES, "
                       "BUFFER, SQL or TIMING")
        for what in args:
            if what.startswith("COL"):
                self.report_state.clear_columns()
            elif what.startswith("BRE"):
                self.report_state.clear_breaks()
            elif what.startswith("COMP"):
                self.report_state.clear_computes()
            elif what.startswith("SCR"):
                # The terminal's own clear; harmless when output is redirected.
                print("\033[2J\033[H", end="", file=self.stream)
            elif what.startswith("BUF") or what == "SQL":
                pass                   # no statement buffer to clear
            elif what.startswith("TIMI"):
                self.settings.values["TIMING"] = False
            else:
                raise PlsqlError(-2000, "cannot CLEAR %s" % what)

    def exec_load(self, args):
        """``LOAD|IMPORT <file> INTO <table> [options]``.

        The older ``LOAD [TABLE] <table> <file>`` spelling still works; the
        presence of INTO is what tells the two apart.
        """
        words = list(args)
        if words and words[0].upper() == "TABLE":
            words = words[1:]

        upper = [w.upper() for w in words]
        if "INTO" in upper:
            position = upper.index("INTO")
            if position != 1 or len(words) < 3:
                raise PlsqlError(
                    -2000, "LOAD expects <file> INTO <table> [options]")
            path, table, rest = words[0], words[2], words[3:]
        else:
            if len(words) < 2:
                raise PlsqlError(
                    -2000, "LOAD expects <file> INTO <table> [options]")
            table, path, rest = words[0], words[1], words[2:]

        loader.load(self, table.strip('"'), path.strip("'\""), rest)

    # ------------------------------------------------------------------
    # DDL
    # ------------------------------------------------------------------

    def exec_ddl(self, target):
        """``DDL <object>`` -- SQLcl's "show me how it was created".

        PL/SQL units (procedures, functions, packages, triggers, types)
        are stored in sqlingpl_source with the full CREATE text; print
        that back verbatim.  Tables / views / indexes live on the
        engine, so take the ``sql`` column from sqlite_master (or
        ``pg_catalog`` on Postgres) and prepend a terminating ``;`` so
        the output can be re-run as a script.
        """
        name = target.upper()
        schema, _, bare = name.rpartition(".")
        # 1. PL/SQL stored unit?
        for kind in ("PACKAGE BODY", "TYPE BODY", "PACKAGE", "TYPE",
                     "PROCEDURE", "FUNCTION", "TRIGGER"):
            source = self.catalog.load(bare, kind)
            if source is not None:
                self.report(source.rstrip())
                self.report("/")
                return
        # 2. Table / view / index on the engine.
        extracted = self._engine_ddl(bare, schema or None)
        if extracted:
            for statement in extracted:
                text = statement.rstrip(";").rstrip()
                self.report("  " + text + ";")
                self.report("")
            return
        raise PlsqlError(
            -4043, "object %s does not exist" % target)

    def _engine_ddl(self, bare, schema):
        """DDL statements the backing engine has for a name, in order."""
        try:
            if self.engine.adapter.name == "sqlite":
                qualified = "%s." % schema if schema else ""
                sql = ("SELECT sql FROM %ssqlite_master "
                       "WHERE sql IS NOT NULL "
                       "AND (upper(name) = ? OR upper(tbl_name) = ?) "
                       "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'view' "
                       " THEN 1 WHEN 'index' THEN 2 ELSE 3 END"
                       % qualified)
                result = self.engine.execute(sql, [bare, bare],
                                             fetch=True, internal=True)
                return [row[0] for row in (result.rows if result else [])
                        if row[0]]
            if self.engine.adapter.name == "postgres":
                # pg_get_viewdef / pg_get_indexdef / pg_get_tabledef are the
                # standard introspection route.  Not every column uses them,
                # so a NULL means "not a view/index"; filter.
                owner = (schema or self.engine.adapter.schema
                         or "public").lower()
                rows = self.engine.execute(
                    "SELECT 'TABLE', 'CREATE TABLE ' || "
                    "       quote_ident(schemaname) || '.' || "
                    "       quote_ident(tablename) FROM pg_tables "
                    "WHERE lower(tablename) = lower(?) AND schemaname = ? "
                    "UNION ALL "
                    "SELECT 'VIEW', pg_get_viewdef(c.oid, true) "
                    "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE c.relkind='v' AND lower(c.relname)=lower(?) "
                    "AND n.nspname=?",
                    [bare, owner, bare, owner],
                    fetch=True, internal=True)
                return [r[1] for r in rows.rows if r[1]]
        except Exception:
            return []
        return []

    # ------------------------------------------------------------------
    # SPOOL
    # ------------------------------------------------------------------

    def exec_spool(self, args):
        """``SPOOL file [APPEND|REPLACE|CREATE]`` / ``SPOOL OFF``.

        SQL*Plus writes to the file *and* the screen, so this tees rather than
        redirects -- a spooled script still shows you what it is doing.
        """
        if not args or args[0].upper() in ("OFF", "OUT"):
            self.spool_stop()
            return
        path = args[0]
        mode = args[1].upper() if len(args) > 1 else "REPLACE"
        if "." not in os.path.basename(path):
            path += ".lst"              # SQL*Plus's default extension
        self.spool_stop()
        try:
            if self.spool_opener is not None:
                self._spool_file = self.spool_opener(path, mode)
                self.spool_path = path
                self._retarget_output()
                return
            self._spool_file = open(
                path, "a" if mode == "APPEND" else "w", encoding="utf-8")
        except OSError as exc:
            raise PlsqlError(-29283, "cannot spool to %r: %s" % (path, exc)) from exc
        self.spool_path = os.path.abspath(path)
        self._retarget_output()

    def spool_stop(self):
        if self._spool_file is not None:
            try:
                self._spool_file.close()
            finally:
                self._spool_file = None
                self.spool_path = None
                self._retarget_output()

    def _retarget_output(self):
        """Point every output path at the current destination.

        Result grids and status lines go through ``self.stream``; DBMS_OUTPUT
        goes through its own buffer's stream.  Both have to move together or a
        spool file would capture only half the session.
        """
        target = self._base_stream
        if self._spool_file is not None:
            target = TeeStream(self._base_stream, self._spool_file)
        self.stream = target
        self.output.stream = target

    def set_whenever(self, args):
        """``WHENEVER SQLERROR {EXIT|CONTINUE} [COMMIT|ROLLBACK|NONE]``.

        ``WHENEVER OSERROR`` is accepted and ignored: there is no host-command
        layer here for it to govern.
        """
        if not args or args[0] not in ("SQLERROR", "OSERROR"):
            raise PlsqlError(-2000, "WHENEVER expects SQLERROR or OSERROR")
        if args[0] == "OSERROR":
            return
        rest = args[1:]
        action = "EXIT"
        transaction = "ROLLBACK"
        for word in rest:
            if word in ("EXIT", "CONTINUE"):
                action = word
            elif word in ("COMMIT", "ROLLBACK", "NONE"):
                transaction = word
        if action == "CONTINUE" and not any(
                w in ("COMMIT", "ROLLBACK", "NONE") for w in rest):
            transaction = "NONE"        # SQL*Plus's default for CONTINUE
        self.on_sqlerror = (action, transaction)

    def declare_host_variable(self, item):
        """``VARIABLE name [datatype]`` -- a SQL*Plus host variable.

        It lives in the global scope, which is what makes ``:name`` resolvable
        from top-level SQL, from ``EXEC``, and from any block run afterwards --
        exactly the reach a SQL*Plus bind variable has.  SQL*Plus defaults an
        untyped one to VARCHAR2.
        """
        name = item.args[0]
        datatype = (self.resolve_type(item.datatype, self.globals)
                    if item.datatype is not None
                    else StringType(None, name="VARCHAR2"))
        self.globals.declare_variable(name, datatype)

    def print_host_variables(self, names):
        """``PRINT [name]`` -- show one host variable, or all of them.

        As an extension, ``PRINT SQL%ROWCOUNT`` (and the other implicit-cursor
        attributes) also works.  SQL*Plus restricts PRINT to bind variables,
        but this is the obvious thing to type after a DML statement.
        """
        joined = "".join(names).upper()
        if joined.startswith("SQL%"):
            attribute = joined[4:]
            value = self.implicit_cursor.attribute(attribute)
            self.print_grid(["SQL%" + attribute], [(value,)], footer=False,
                            use_format=False)
            return
        if names:
            wanted = [(n, self.globals.lookup_variable(n)) for n in names]
            missing = [n for n, v in wanted if v is None]
            if missing:
                raise PlsqlError(-6550, "identifier '%s' must be declared"
                                 % missing[0].upper())
        else:
            wanted = [(v.name, v) for v in self.globals.variables.values()
                      if not v.name.startswith("\x00")]
        if not wanted:
            return
        for label, variable in wanted:
            self.print_grid([label.upper()], [(variable.value,)], footer=False,
                            use_format=False)

    def exec_show(self, args):
        what = args[0] if args else ""
        if what in ("CONNECTION", "DATABASE", "ENGINE"):
            self.show_connection()
            return
        if what == "USER":
            # SQL*Plus's own wording: ``USER is "<name>"`` -- the quoted
            # form is what every tutorial writes, and a script that
            # greps the output for ``USER is`` already expects it.
            name = self._current_user_upper() or ""
            self.report('USER is "%s"' % name)
            return
        if what in ("RELEASE", "SQLCODE", "SPPARAMETERS", "RECYC",
                    "RECYCLEBIN", "PNO", "LNO"):
            # SQLcl / SQL*Plus "reports from the engine" variants that
            # don't apply here (no instance, no retention policy, no
            # page/line counter in a captured stream).  Report an
            # honest answer rather than a made-up one -- 0 or empty is
            # the right non-committal value for every one of them.
            answers = {"RELEASE":     "release 1.0.0",
                       "SQLCODE":     "sqlcode 0",
                       "SPPARAMETERS": "no server parameters here",
                       "RECYC":        "recyclebin is empty",
                       "RECYCLEBIN":   "recyclebin is empty",
                       "PNO":          "pno 1",
                       "LNO":          "lno 0"}
            self.report(answers[what])
            return
        if what in ("JDBC", "SQLCL", "VERSION"):
            # Both are "which client am I?" questions.  There's one answer.
            self.report("sqlingpl 1.0.0 (SQL*Plus-compatible, no JDBC bridge)")
            return
        if what == "ERRORS":
            return
        if what in ("OBJECTS", "SOURCE", "USER_OBJECTS"):
            rows = self.catalog.list_objects()
            self.print_grid(["NAME", "TYPE", "LAST_DDL"], rows, use_format=False)
            return
        if what == "TABLES":
            names = self.engine.table_names()
            self.print_grid(["TABLE_NAME"], [(n,) for n in names],
                            use_format=False)
            return
        if what in ("TTITLE", "TTI", "BTITLE", "BTI"):
            title = (self.report_state.ttitle if what.startswith("TT")
                     else self.report_state.btitle)
            self.report(title.describe())
            return

        if what == "SPOOL":
            self.report("spooling to %s" % self.spool_path
                        if self.spool_path else "not spooling")
            return
        if what == "ALL":
            for line in self.settings.describe_all():
                self.report(line)
            return
        described = self.settings.describe(what) if what else None
        if described is not None:
            self.report(described)
            return
        if what:
            raise PlsqlError(
                -2000, 'unknown SHOW option "%s" (try SHOW ALL)' % what)

    def run_script_file(self, path, args=(), relative_to_script=False):
        """Run another script.  ``@@`` resolves against the calling script.

        A plain ``@`` tries the working directory first and then the calling
        script's directory, which is forgiving about where you started from --
        SQL*Plus consults SQLPATH for the same reason.
        """
        import os
        if self.script_loader is not None:
            text = self.script_loader(path)
            if text is not None:
                return self._run_loaded_script(text, path, args)
        full = self._resolve_script(path, relative_to_script)
        if full is None:
            raise PlsqlError(-29283, "cannot open script %r" % path)
        from . import script_stream
        try:
            streamed = os.path.getsize(full) > script_stream.STREAM_ABOVE
            source = None
            if not streamed:
                with script_stream.open_script(full) as handle:
                    source = handle.read()
        except OSError as exc:
            raise PlsqlError(-29283, "cannot open script %r: %s" % (path, exc)) from exc
        previous = self.script_dir
        was_in_script = self.in_script
        self.in_script = True
        previous_positional = {k: v for k, v in self.substitutor.values.items()
                               if k.isdigit()}
        self.script_dir = os.path.dirname(os.path.abspath(full)) or "."
        if args:
            self.substitutor.set_positional(args)
        try:
            if streamed:
                # Too big to parse whole: a piece at a time, as the CLI does
                # for a script named on its command line.
                with script_stream.open_script(full, newline="") as handle:
                    for first_line, text in script_stream.script_pieces(handle):
                        self.run_program(self.parse_source(
                            text, full, first_line, recover=True))
                        if self.should_exit:
                            break
            else:
                try:
                    program = self.parse_source(source, full)
                except PlsqlSyntaxError as exc:
                    # Reported like any error in the calling script -- WHENEVER
                    # decides what follows -- not raised past the session.
                    raise PlsqlError(None, str(exc)) from None
                self.run_program(program)
        finally:
            self.in_script = was_in_script
            self.script_dir = previous
            # A nested script's parameters do not leak back to the caller's.
            if args:
                for key in [k for k in self.substitutor.values if k.isdigit()]:
                    del self.substitutor.values[key]
                self.substitutor.values.update(previous_positional)

    def _run_loaded_script(self, text, path, args):
        """A script a script_loader supplied: run as @path would, with its own
        positional parameters."""
        was_in_script = self.in_script
        self.in_script = True
        previous_positional = {k: v for k, v in self.substitutor.values.items() if k.isdigit()}
        if args:
            self.substitutor.set_positional(args)
        try:
            try:
                program = self.parse_source(text, path)
            except PlsqlSyntaxError as exc:
                raise PlsqlError(None, str(exc)) from None
            self.run_program(program)
        finally:
            self.in_script = was_in_script
            if args:
                for key in [k for k in self.substitutor.values if k.isdigit()]:
                    del self.substitutor.values[key]
                self.substitutor.values.update(previous_positional)

    # ==================================================================
    # Blocks and declarations
    # ==================================================================

    def exec_block(self, node, parent_scope):
        scope = Scope(parent=parent_scope, label=node.label, kind="block")
        self.process_declarations(node.declarations, scope)
        self.run_protected(node.body, node.handlers, scope)

    def run_protected(self, body, handlers, scope):
        """Run a statement list under its exception handlers.

        Control signals pass straight through -- an EXIT inside a block must
        reach the loop that encloses it, and ``WHEN OTHERS`` must not eat it.
        """
        try:
            self.exec_statements(body, scope)
        except ControlSignal:
            raise
        except PlsqlError as exc:
            handler = self.find_handler(handlers, exc, scope)
            if handler is None:
                raise
            previous = self.current_exception
            self.current_exception = exc
            try:
                self.exec_statements(handler.body, scope)
            finally:
                self.current_exception = previous

    def find_handler(self, handlers, exc, scope):
        for handler in handlers:
            for parts in handler.names:
                if self.handler_matches(parts, exc, scope):
                    return handler
        return None

    def handler_matches(self, parts, exc, scope):
        name = parts[-1].upper()
        if name == "OTHERS":
            return True

        # A user-declared exception matches by the identity of its declaration,
        # so two blocks each declaring "e_bad" stay distinct.
        definition = self.lookup_exception(parts, scope)
        if definition is not None:
            if isinstance(exc, UserDefinedError) and exc.decl_id == id(definition):
                return True
            if definition.error_code is not None and exc.code == definition.error_code:
                return True
            return False

        if len(parts) == 1 and name in errors.PREDEFINED:
            return exc.code == errors.PREDEFINED[name]
        qualified = ".".join(p.upper() for p in parts[-2:])
        if qualified in errors.PACKAGE_EXCEPTIONS:
            return exc.code == errors.PACKAGE_EXCEPTIONS[qualified]
        if qualified in errors.PACKAGE_USER_EXCEPTIONS:
            return isinstance(exc, UserDefinedError) and exc.decl_id == qualified
        if name in errors.PREDEFINED:                    # STANDARD.NO_DATA_FOUND and the like
            return exc.code == errors.PREDEFINED[name]
        return False

    def lookup_exception(self, parts, scope):
        if len(parts) == 1:
            return scope.lookup_exception(parts[0])
        package = self.get_package(parts[0], required=False)
        if package is not None:
            return package.scope.exceptions.get(parts[-1].upper())
        return None

    def process_declarations(self, declarations, scope, package=None):
        """Two passes: types and subprograms first, then variables.

        Subprograms are hoisted so that two nested procedures can call each
        other without a forward declaration, which is friendlier than Oracle
        and never wrong for code Oracle would accept.
        """
        for decl in declarations:
            kind = type(decl).__name__
            if kind == "RecordTypeDecl":
                scope.declare_type(decl.name, self.build_record_type(decl, scope))
            elif kind == "CollectionTypeDecl":
                scope.declare_type(decl.name, self.build_collection_type(decl, scope))
            elif kind == "RefCursorTypeDecl":
                scope.declare_type(decl.name, RefCursorType(decl.name))
            elif kind == "SubtypeDecl":
                scope.declare_type(decl.name, self.resolve_type(decl.base, scope))
            elif kind == "SubprogramDecl":
                scope.declare_subprogram(Subprogram(decl, scope, package))

        for decl in declarations:
            kind = type(decl).__name__
            if kind == "VarDecl":
                self.declare_variable(decl, scope)
            elif kind == "ExceptionDecl":
                scope.declare_exception(decl.name)
            elif kind == "CursorDecl":
                scope.declare_cursor(decl.name, decl.params, decl.query,
                                     decl.return_type)
            elif kind == "PragmaExceptionInit":
                definition = scope.lookup_exception(decl.exception_name)
                if definition is None:
                    raise PlsqlError(
                        -6550, "PRAGMA EXCEPTION_INIT names an undeclared "
                        "exception '%s'" % decl.exception_name, line=decl.line)
                definition.error_code = decl.error_code

    def declare_variable(self, decl, scope):
        datatype = self.resolve_type(decl.datatype, scope)
        value = datatype.default()
        variable = scope.declare_variable(decl.name, datatype, value,
                                          decl.constant, decl.not_null)
        if decl.default is not None:
            initial = self.evaluate(decl.default, scope)
            # Bypass the constant check: this is the initialisation, not an
            # assignment to it.
            coerced = datatype.coerce(initial, decl.line)
            if coerced is None and decl.not_null:
                raise errors.value_error(
                    "cannot initialise NOT NULL variable '%s' with NULL" % decl.name,
                    decl.line)
            variable.value = coerced
        elif decl.not_null and not decl.constant:
            raise PlsqlError(
                -1400, "a NOT NULL variable must have an initialisation "
                "expression ('%s')" % decl.name, line=decl.line)
        return variable

    # -- type resolution ------------------------------------------------

    def resolve_type(self, node, scope):
        if node is None:
            return AnyType()
        kind = type(node).__name__

        if kind == "ScalarType":
            # The parser cannot tell "v_x t_my_table;" from "v_x NUMBER;" --
            # both are a bare name.  A user-declared type of that name wins,
            # which is also what makes SUBTYPE work.
            declared = scope.lookup_type(node.name)
            if declared is not None:
                return declared
            # An unknown name is normally left permissive -- it may be an
            # Oracle type this does not model. One the session created at
            # schema level is not that: it is known, and known not to work,
            # so it is refused here rather than passing and failing later on
            # an attribute read that mentions none of this.
            if self.schema_type_source(node.name) is not None:
                # A schema-level type (object, varray, nested table) --
                # parse the recorded source to produce a real
                # CollectionType / AnyType so parameter + variable
                # bindings get the right method dispatch (.FIRST,
                # .COUNT, subscript) once the value is instantiated.
                return self._type_from_schema_source(node.name)
            if getattr(node, "precision_expr", None) is not None:
                precision = self.to_int(self.evaluate(node.precision_expr, scope), node.line)
                scale = (self.to_int(self.evaluate(node.scale_expr, scope), node.line)
                         if node.scale_expr is not None else None)
                return scalar_type(node.name, precision, scale)
            return scalar_type(node.name, node.precision, node.scale)

        if kind == "NamedType":
            return self.resolve_named_type(node.parts, scope, node.line)

        if kind == "AnchoredType":
            return self.resolve_anchored_type(node, scope)

        return AnyType()

    def _type_from_schema_source(self, name):
        """A real CollectionType / RecordType / AnyType for a schema-level type.

        Parse the recorded CREATE TYPE source once to decide the shape:

        * ``AS VARRAY(n) OF ...`` -> CollectionType(VARRAY, limit=n)
        * ``AS TABLE OF ...``    -> CollectionType(TABLE)
        * ``AS OBJECT (...)``    -> AnyType() (dict-shaped at runtime)
        * anything else          -> AnyType()

        Caller holds this value as the resolved type for a parameter
        or local variable, so later ``v.FIRST`` / subscript dispatch
        picks the right CollectionValue method.
        """
        from .types import CollectionType, AnyType

        source = self.schema_type_source(name)
        if source is None:
            return AnyType()
        shape = object_types.collection_shape(source)
        if shape is not None:
            return CollectionType(
                name=str(name).upper(),
                kind=shape["kind"],
                element_type=AnyType(),
                limit=shape["limit"])
        if object_types.attributes(source) is not None:
            return object_methods.object_type(name)
        return AnyType()

    def resolve_named_type(self, parts, scope, line=None):
        if len(parts) == 1:
            found = scope.lookup_type(parts[0])
            if found is not None:
                return found
            if self.schema_type_source(parts[0]) is not None:
                return self._type_from_schema_source(parts[0])
            return scalar_type(parts[0])
        package = self.get_package(parts[0], required=False)
        if package is not None:
            found = package.scope.types.get(parts[-1].upper())
            if found is not None:
                return found
        qualified = ".".join(p.upper() for p in parts)
        defined = packages.SUPPLIED_TYPE_DEFS.get(qualified)
        if defined is not None:
            return defined()
        if qualified in packages.SUPPLIED_TYPES:
            return AnyType()
        raise PlsqlError(-6550, "type '%s' must be declared" % ".".join(parts),
                         line=line)

    def resolve_anchored_type(self, node, scope):
        parts = node.parts

        if node.kind == "TYPE":
            # A PL/SQL variable's type, or a table column's type.
            if len(parts) == 1:
                variable = scope.lookup_variable(parts[0])
                if variable is not None:
                    return variable.type
            if len(parts) >= 2:
                owner = scope.lookup_variable(parts[0])
                if owner is not None and isinstance(owner.type, RecordType):
                    index = owner.type.index.get(parts[1].upper())
                    if index is not None:
                        return owner.type.fields[index][1]
                package = self.get_package(parts[0], required=False)
                if package is not None:
                    member = package.scope.variables.get(parts[1].upper())
                    if member is not None:
                        return member.type
                # SCHEMA.TABLE.COLUMN as well as TABLE.COLUMN. Taking
                # parts[-2] alone dropped the schema, so PURCH.MYTABLE.MYCOL
                # resolved against whichever MYTABLE was found first -- a
                # name that exists in two schemas anchored to the wrong one
                # silently, and came out NUMBER where the module said
                # VARCHAR2. The bare name is still tried afterwards, because
                # a schema that is not attached here is better answered by
                # the table of that name than by refusing to declare at all.
                column = parts[-1]
                names = []
                if len(parts) >= 3:
                    names.append(".".join(parts[-3:-1]))
                names.append(parts[-2])
                for table in names:
                    for name, declared in self.engine.table_column_list(table):
                        if name.upper() == column.upper():
                            return self.type_from_sql(declared)
            raise PlsqlError(-6550, "cannot resolve %%TYPE for '%s'"
                             % ".".join(parts), line=node.line)

        # %ROWTYPE: a table, a view, or a declared cursor.
        name = parts[-1]
        cursor_def = self.lookup_cursor_def(parts, scope)
        if cursor_def is not None and cursor_def.query:
            # The cursor's own parameters must be visible while describing its
            # query, or they look like unknown columns to the database.
            probe_scope = Scope(parent=scope, kind="block")
            for param in cursor_def.params:
                probe_scope.declare_variable(
                    param.name, self.resolve_type(param.datatype, scope))
            columns = self.describe_query(cursor_def.query, probe_scope)
            if not columns:
                raise PlsqlError(
                    -6550, "cannot determine the columns of cursor '%s'" % name,
                    line=node.line)
            return make_row_type(name, columns)
        # A bare name that is a subprogram in scope -- a package's own procedure APP,
        # read from inside that package -- names the subprogram, not a table of the
        # same name: Oracle refuses app%ROWTYPE there (PLS-00310), so the code would
        # not compile when it reached Oracle.  Schema-level subprograms cannot share a
        # table's name in Oracle, so only the enclosing blocks and packages are asked.
        if len(parts) == 1:
            probe = scope
            while probe is not None and probe.kind != "global":
                if probe.subprograms.get(name.upper()):
                    raise PlsqlError(
                        -6550, "PLS-00310: with %%ROWTYPE attribute, '%s' must name a table, "
                        "cursor or cursor-variable (it names a subprogram here)" % name.upper(),
                        line=node.line)
                probe = probe.parent
        # SCHEMA.TABLE%ROWTYPE as well as TABLE%ROWTYPE, for the same reason
        # the %TYPE branch above needs it: parts[-1] alone asked about
        # whichever table of that name turned up first.
        for candidate in ([".".join(parts[-2:])] if len(parts) >= 2 else []) + [name]:
            columns = self.engine.table_column_list(candidate)
            if columns:
                # without its INVISIBLE columns, as SELECT * gives them (12c)
                visible = self.engine.visible_columns(candidate) if (
                    self.engine.adapter.name == "mariadb" or self.engine._load_invisible()) else None
                if visible:
                    keep = {c.upper() for c in visible}
                    columns = [(c, d) for c, d in columns if c.upper() in keep]
                return RecordType("%s%%ROWTYPE" % candidate.upper(),
                                  [(column, self.type_from_sql(declared), None)
                                   for column, declared in columns])
        raise PlsqlError(-6550, "cannot resolve %%ROWTYPE for '%s'" % name,
                         line=node.line)

    def type_from_sql(self, declared):
        """Map a database column type name onto a PL/SQL type."""
        if not declared:
            return AnyType()
        base = declared.upper().split("(")[0].strip()
        if base in ("INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT", "HUGEINT"):
            return NumberType(name="NUMBER")
        if base in ("REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL", "NUMBER"):
            return NumberType(name="NUMBER")
        if base in ("BOOLEAN", "BOOL"):
            return BooleanType()
        if base in ("DATE", "DATETIME", "TIMESTAMP"):
            return DateType("DATE")
        if base in ("TEXT", "VARCHAR", "VARCHAR2", "CHAR", "CLOB", "STRING"):
            # Column widths are enforced by the database on write; enforcing them
            # again here would reject values the database accepted.
            return StringType(None, name="VARCHAR2")
        return AnyType()

    def build_record_type(self, decl, scope):
        fields = []
        for field in decl.fields:
            field_type = self.resolve_type(field.datatype, scope)
            default = None
            if field.default is not None:
                default = self.evaluate(field.default, scope)
            fields.append((field.name, field_type, default))
        return RecordType(decl.name, fields)

    def build_collection_type(self, decl, scope):
        element = self.resolve_type(decl.element_type, scope)
        index = self.resolve_type(decl.index_type, scope) if decl.index_type else None
        return CollectionType(decl.name, decl.kind, element, index, decl.limit)

    def describe_query(self, sql, scope):
        """Column names of a query, without running it for real."""
        probe = "SELECT * FROM (%s) AS q WHERE 1 = 0" % sql.rstrip().rstrip(";")
        try:
            prepared, params = self.engine.prepare(probe, self.make_resolver(scope))
            result = self.engine.execute(prepared, params, fetch=True)
            return result.columns
        except PlsqlError:
            return []

    # ==================================================================
    # Statements
    # ==================================================================

    def exec_statements(self, statements, scope):
        """Run a statement list, honouring GOTO into labels within this list."""
        index = 0
        while index < len(statements):
            statement = statements[index]
            try:
                self.exec_statement(statement, scope)
            except GotoSignal as signal:
                target = self.find_label(statements, signal.label)
                if target is None:
                    raise
                index = target
                continue
            index += 1

    @staticmethod
    def find_label(statements, label):
        for index, statement in enumerate(statements):
            if isinstance(statement, ast.LabelStmt) and statement.name.upper() == label:
                return index
        return None

    def exec_statement(self, node, scope):
        line = getattr(node, "line", None)
        if line:
            frame = self.call_stack[-1] if self.call_stack else self._base_frame
            frame[1] = line - frame[2]
        method = _STATEMENTS.get(type(node).__name__)
        if method is None:
            raise PlsqlError(-6550, "cannot execute a %s" % type(node).__name__,
                             line=getattr(node, "line", None))
        try:
            return method(self, node, scope)
        except PlsqlError as exc:
            # Where it went wrong, filled in as the error passes the statement
            # that raised it. Only when nothing has said yet, so the innermost
            # statement wins: it is the one the reader has to look at, not the
            # BEGIN twenty lines above it.
            #
            # A script pasted into the playground can be thousands of lines,
            # and "ORA-00942: table or view does not exist" with no line to go
            # with it leaves nothing to search for.
            if exc.line is None:
                exc.line = getattr(node, "line", None)
            raise

    # -- simple statements ----------------------------------------------

    def st_null(self, node, scope):
        return None

    def st_label(self, node, scope):
        return None

    def st_assign(self, node, scope):
        binding = self.resolve_target(node.target, scope)
        binding.set(self.evaluate(node.expr, scope))

    def st_if(self, node, scope):
        for condition, body in node.branches:
            if self.truthy(self.evaluate(condition, scope)):
                self.exec_statements(body, scope)
                return
        if node.else_body is not None:
            self.exec_statements(node.else_body, scope)

    def st_case(self, node, scope):
        if node.selector is not None:
            selector = self.evaluate(node.selector, scope)
            for test, body in node.whens:
                if self._case_matches(selector, test, scope):
                    self.exec_statements(body, scope)
                    return
        else:
            for test, body in node.whens:
                if self.truthy(self.evaluate(test, scope)):
                    self.exec_statements(body, scope)
                    return
        if node.else_body is not None:
            self.exec_statements(node.else_body, scope)
            return
        # Oracle raises rather than falling through silently.
        raise errors.predefined("CASE_NOT_FOUND", line=node.line)

    def st_block(self, node, scope):
        self.exec_block(node, scope)

    def st_return(self, node, scope):
        value = self.evaluate(node.expr, scope) if node.expr is not None else None
        raise ReturnSignal(value)

    def st_exit(self, node, scope):
        if node.when is not None and not self.truthy(self.evaluate(node.when, scope)):
            return
        raise ExitSignal(node.label)

    def st_pipe_row(self, node, scope):
        pipes = self.__dict__.get("_pipes")
        if not pipes:
            raise PlsqlError(-6550, "PLS-00629: PIPE statement cannot be used in non-pipelined functions",
                             line=node.line)
        rows = pipes[-1]
        rows.append(rows.type.element_type.coerce(self.evaluate(node.expr, scope), node.line))

    def st_continue(self, node, scope):
        if node.when is not None and not self.truthy(self.evaluate(node.when, scope)):
            return
        raise ContinueSignal(node.label)

    def st_goto(self, node, scope):
        raise GotoSignal(node.label)

    def st_raise(self, node, scope):
        if node.name is None:
            if self.current_exception is None:
                raise PlsqlError(
                    -6510, "RAISE with no exception name outside a handler",
                    line=node.line)
            raise self.current_exception
        name = node.name[-1].upper()
        definition = self.lookup_exception(node.name, scope)
        if definition is not None:
            raise definition.raise_it(node.line)
        if name in errors.PREDEFINED:
            raise errors.predefined(name, line=node.line)
        qualified = ".".join(p.upper() for p in node.name[-2:])
        if qualified in errors.PACKAGE_EXCEPTIONS or qualified in errors.PACKAGE_USER_EXCEPTIONS:
            raise errors.package_exception(qualified, line=node.line)   # RAISE utl_file.invalid_path
        raise PlsqlError(-6550, "exception '%s' must be declared" % name,
                         line=node.line)

    # -- loops ------------------------------------------------------------

    def run_loop_body(self, body, scope, label, node_label):
        """Run one iteration.  Returns False when the loop should stop.

        A labelled EXIT/CONTINUE aimed at an outer loop is re-raised so the
        outer loop handles it; one aimed here (or unlabelled) is consumed.
        """
        try:
            self.exec_statements(body, scope)
        except ExitSignal as signal:
            if signal.label is None or signal.label == node_label:
                return False
            raise
        except ContinueSignal as signal:
            if signal.label is None or signal.label == node_label:
                return True
            raise
        return True

    def st_loop(self, node, scope):
        label = (node.label or "").upper() or None
        while True:
            body_scope = Scope(parent=scope, label=label, kind="block")
            if not self.run_loop_body(node.body, body_scope, scope, label):
                break

    def st_while(self, node, scope):
        label = (node.label or "").upper() or None
        while self.truthy(self.evaluate(node.condition, scope)):
            body_scope = Scope(parent=scope, label=label, kind="block")
            if not self.run_loop_body(node.body, body_scope, scope, label):
                break

    def st_for(self, node, scope):
        label = (node.label or "").upper() or None
        # the bounds are rounded, as a PLS_INTEGER takes them: 1.4 .. 3.6 runs 1 to 4
        low, high = self.evaluate(node.low, scope), self.evaluate(node.high, scope)
        low = None if low is None else int(_round_half_up(to_decimal(low, node.line)))
        high = None if high is None else int(_round_half_up(to_decimal(high, node.line)))
        if low is None or high is None:
            raise errors.value_error("FOR loop bounds cannot be NULL", node.line)

        values = range(high, low - 1, -1) if node.reverse else range(low, high + 1)
        for value in values:
            body_scope = Scope(parent=scope, label=label, kind="block")
            # The index is read-only inside the loop, which `constant` enforces.
            index = body_scope.declare_variable(
                node.var, IntegerType("PLS_INTEGER"), constant=True)
            index.value = value
            if not self.run_loop_body(node.body, body_scope, scope, label):
                break

    def st_for_iteration(self, node, scope):
        """The 21c FOR loop (ast.ForIteration)."""
        label = (node.label or "").upper() or None
        for body_scope in self.iterate(node, scope, label):
            if not self.run_loop_body(node.body, body_scope, scope, label):
                break

    def iterate(self, node, scope, label=None):
        """Each iteration of a 21c FOR -- a fresh scope holding the iterand(s),
        past the WHEN and WHILE of its control.  A MUTABLE iterand changed in
        the body is where a range or REPEAT steps on from (Oracle 26ai)."""
        declared = self.resolve_type(node.datatype, scope) if node.datatype is not None else None
        line = node.line
        last = None                                       # what the iterand held last

        def make_scope(value, second=None, kind=None):
            body_scope = Scope(parent=scope, label=label, kind="block")
            itype = declared or (AnyType() if kind in ("VALUES", "PAIRS", "QUERY", "INDICES")
                                 else IntegerType("PLS_INTEGER"))
            iterand = body_scope.declare_variable(node.var, itype, constant=not node.mutable)
            iterand.value = itype.coerce(value, line)
            if node.var2 is not None:
                other = body_scope.declare_variable(node.var2, AnyType(), constant=not node.mutable)
                other.value = second
            return body_scope, iterand

        def number(expr):
            value = self.evaluate(expr, scope)
            if value is None:
                raise errors.value_error("FOR loop bounds cannot be NULL", line)
            return to_decimal(value, line)

        for control in node.controls:
            kind = control.kind

            def candidates():
                nonlocal last
                if kind == "RANGE":
                    low, high = number(control.low), number(control.high)
                    step = number(control.step) if control.step is not None else Decimal(1)
                    if declared is None:                  # a PLS_INTEGER iterand: all three rounded
                        low, high, step = _round_half_up(low), _round_half_up(high), _round_half_up(step)
                    if step <= 0:
                        raise errors.value_error("a FOR loop's BY step must be positive", line)
                    value = high if control.reverse else low
                    while (value >= low) if control.reverse else (value <= high):
                        mutated = yield value
                        base = mutated if mutated is not None else value
                        value = to_decimal(base, line) - step if control.reverse \
                            else to_decimal(base, line) + step
                elif kind == "SINGLE":
                    yield self.evaluate(control.expr, scope)
                elif kind == "REPEAT":
                    while True:
                        holder = Scope(parent=scope, kind="block")
                        holder.declare_variable(node.var, AnyType(), value=last)
                        yield self.evaluate(control.expr, holder)
                elif kind in ("VALUES", "INDICES", "PAIRS"):
                    collection = self.evaluate(control.expr, scope)
                    if collection is None:
                        raise errors.predefined("COLLECTION_IS_NULL", line=line)
                    for key in list(collection.keys()):
                        if not collection.exists(key):
                            continue
                        if kind == "VALUES":
                            yield collection.data[key]
                        elif kind == "INDICES":
                            yield key
                        else:
                            yield (key, collection.data[key])
                else:                                     # QUERY
                    cursor = CursorValue("<loop>")
                    self._open_cursor_with_for_update(cursor, control.query, scope, line)
                    try:
                        while True:
                            row = cursor.fetch(line)
                            if row is None:
                                break
                            yield cursor.to_record(row)
                    finally:
                        if cursor.is_open:
                            cursor.close()

            source = candidates()
            sent = None
            while True:
                try:
                    value = source.send(sent) if sent is not None else next(source)
                except StopIteration:
                    break
                sent = None
                second = None
                if kind == "PAIRS":
                    value, second = value
                body_scope, iterand = make_scope(value, second, kind)
                if control.while_cond is not None \
                        and not self.truthy(self.evaluate(control.while_cond, body_scope)):
                    source.close()
                    break
                last = iterand.value
                if control.when_cond is not None \
                        and not self.truthy(self.evaluate(control.when_cond, body_scope)):
                    continue
                yield body_scope
                last = iterand.value
                if node.mutable and kind == "RANGE":
                    sent = iterand.value if iterand.value is not None else value

    def st_for_cursor(self, node, scope):
        label = (node.label or "").upper() or None
        cursor, opened_here = self.open_loop_cursor(node, scope)
        try:
            while True:
                row = cursor.fetch(node.line)
                if row is None:
                    break
                body_scope = Scope(parent=scope, label=label, kind="block")
                record = body_scope.declare_variable(node.var, cursor.row_type)
                record.value = cursor.to_record(row)
                self.implicit_cursor.record(cursor.rowcount)
                if not self.run_loop_body(node.body, body_scope, scope, label):
                    break
        finally:
            if opened_here and cursor.is_open:
                cursor.close()

    def open_loop_cursor(self, node, scope):
        if node.query is not None:
            cursor = CursorValue("<loop>")
            self._open_cursor_with_for_update(cursor, node.query, scope,
                                              node.line)
            return cursor, True

        definition = self.lookup_cursor_def(node.cursor_name, scope)
        if definition is not None:
            # A ``FOR r IN c LOOP ... WHERE CURRENT OF c`` reads c inside
            # the body -- cursor_slot makes it findable by name while the
            # loop runs, instead of creating an inline cursor the DML
            # cannot see.
            cursor = self.cursor_slot(node.cursor_name, scope, definition)
            if cursor.is_open:
                cursor.close()
            self.open_declared_cursor(cursor, definition, node.cursor_args,
                                      scope, node.line)
            return cursor, True

        # A cursor *variable* may also be used, already opened.
        variable = self.resolve_cursor_variable(node.cursor_name, scope, node.line)
        return variable, False

    # -- SQL statements ---------------------------------------------------

    def st_sql_passthrough(self, node, scope):
        sql = self._rewrite_where_current_of(node.sql, scope, node.line)
        # Oracle exports and Designer DDL commonly emit each index
        # twice -- a per-table block and a standalone block, or a
        # ``CREATE UNIQUE INDEX`` alongside an ``ADD CONSTRAINT ...
        # USING INDEX`` whose synthetic backing index already took the
        # name.  Both forms are captured in self._known_indexes, so a
        # repeat with the same shape is a no-op instead of
        # ``index already exists``.
        if not node.is_query and self._is_known_index_dup(sql):
            return
        prepared, params = self.engine.prepare(sql, self.make_resolver(scope))
        if node.is_query:
            result = self.engine.execute(prepared, params, fetch=True)
            self.implicit_cursor.record(len(result.rows))
            self.last_query_table = _table_in(sql)
            self.show_query(result.columns, result.rows)
            return

        self._execute_dml_with_triggers(prepared, params, node.line)
        self.engine.invalidate_schema_cache()
        self._forget_comments_of(sql)
        if self._CREATE_INDEX_RE.match(sql):
            self._remember_user_index(sql)

    def record_from_row(self, record_type, row):
        """A RecordValue holding this row, each value coerced to its field type.

        Assigning the row straight in leaves whatever the database handed
        back. SQLite has no DATE, so a DATE column arrives as text, and a
        %ROWTYPE field then held a string: TO_CHAR(r.hired, 'YYYY') returned
        the whole timestamp unchanged instead of the year, and date
        arithmetic on a fetched record was wrong without ever erroring. A
        scalar SELECT INTO has always coerced through the variable's type;
        this is the same rule for the fields of a record.

        A value the field cannot hold is kept as it came rather than raising:
        the database accepted that row, and refusing to fetch it here would
        be a worse answer than a field of the wrong shape.
        """
        record = RecordValue(record_type)
        values = []
        for index, field in enumerate(record_type.fields):
            value = row[index] if index < len(row) else None
            try:
                values.append(field[1].coerce(value))
            except PlsqlError:
                values.append(value)
        record.values = values
        return record

    def st_select_into(self, node, scope):
        prepared, params = self.engine.prepare(node.sql, self.make_resolver(scope))
        result = self.engine.execute(prepared, params, fetch=True)

        if node.bulk_collect:
            self.bulk_collect(node.targets, result, scope, node.line)
            self.implicit_cursor.record(len(result.rows))
            return

        if len(result.rows) == 0:
            self.implicit_cursor.record(0)
            raise errors.no_data_found(node.line)
        if len(result.rows) > 1:
            self.implicit_cursor.record(len(result.rows))
            raise errors.too_many_rows(node.line)

        self.implicit_cursor.record(1)
        self.store_row(result.rows[0], result.columns, node.targets, scope, node.line)

    def store_row(self, row, columns, targets, scope, line):
        """Distribute one result row across the INTO targets.

        A single record target absorbs the whole row; otherwise the counts must
        match exactly, as Oracle requires.
        """
        if len(targets) == 1:
            binding = self.resolve_target(targets[0], scope)
            # Read only to find out whether the target already holds a record,
            # and a target that does not exist yet is not an error here: an
            # element of an associative array is created by being assigned to,
            # so SELECT ... INTO a(1) raised the NO_DATA_FOUND of reading a(1)
            # rather than storing the row -- a query that found its row
            # reporting that it had not.
            try:
                current = binding.get()
            except PlsqlError:
                current = None
            if isinstance(current, RecordValue):
                binding.set(self.record_from_row(current.type, row))
                return
            declared = self.target_type(targets[0], scope)
            # A subscripted target names an element, not the collection:
            # SELECT * INTO a(1) fills one row of the array, so the row is
            # shaped by the element type. Read as the collection's own type it
            # looked like a single scalar target and the row was "too many
            # values".
            if (isinstance(declared, CollectionType)
                    and getattr(targets[0], "args", None)):
                declared = declared.element_type
            if isinstance(declared, RecordType):
                binding.set(self.record_from_row(declared, row))
                return

        if len(targets) != len(row):
            raise PlsqlError(
                -947 if len(targets) > len(row) else -913,
                "not enough values" if len(targets) > len(row)
                else "too many values (%d columns into %d targets)"
                     % (len(row), len(targets)),
                line=line)
        for target, value in zip(targets, row):
            self.resolve_target(target, scope).set(value)

    def bulk_collect(self, targets, result, scope, line):
        """BULK COLLECT INTO: fill one collection per selected column."""
        for position, target in enumerate(targets):
            binding = self.resolve_target(target, scope)
            declared = self.target_type(target, scope)
            if not isinstance(declared, CollectionType):
                raise PlsqlError(
                    -6550, "BULK COLLECT target must be a collection", line=line)
            if len(targets) == 1 and isinstance(declared.element_type, RecordType):
                items = []
                for row in result.rows:
                    items.append(
                        self.record_from_row(declared.element_type, row))
            else:
                items = [row[position] for row in result.rows]
            binding.set(declared.instantiate(items))

    def execute_dml_returning(self, prepared, params, line=0):
        """An INSERT / UPDATE / DELETE ... RETURNING, as Oracle runs it: through a simple
        view onto its base table, with the statement and row triggers firing around it,
        and the RETURNING rows as a QueryResult.  PL/SQL's RETURNING INTO uses it, and so
        does a Forms block inserting a row whose key the database supplies.
        """
        event, _, table = trigger_dispatch.classify_dml(prepared)
        if event is not None and table is not None:
            prepared = self._rewrite_view_dml(event, table, prepared) or prepared
        event, table_owner, table = trigger_dispatch.classify_dml(prepared)
        if event is not None and table is not None:
            self._fire_statement_triggers(event, table_owner, table,
                                            "BEFORE", line)
        # Pull out the user's RETURNING column list -- the engine
        # already has it in ``prepared`` after the appended
        # ``RETURNING <cols>``; the replay routines need it as text.
        m = re.search(r"\bRETURNING\b(.*)$", prepared,
                      re.IGNORECASE | re.DOTALL)
        returning_cols_text = m.group(1).strip() if m else "*"
        base_sql = prepared[:m.start()].rstrip() if m else prepared
        result = None
        replayed = False
        if event is not None and table is not None:
            index = self._get_trigger_index()
            row_before = index.for_dml(table_owner, table, event,
                                        "BEFORE", "ROW")
            row_after = index.for_dml(table_owner, table, event,
                                        "AFTER", "ROW")
            if event == "INSERT" and (row_before or row_after):
                maybe = self._run_insert_with_row_triggers(
                    base_sql, params, table_owner, table,
                    row_before, row_after, line,
                    user_returning_cols=returning_cols_text)
                if isinstance(maybe, QueryResult):
                    result = maybe
                    replayed = True
            elif event == "UPDATE" and (row_before or row_after):
                maybe = self._run_update_with_row_triggers(
                    base_sql, params, table_owner, table,
                    row_before, row_after, line,
                    user_returning_cols=returning_cols_text)
                if isinstance(maybe, QueryResult):
                    result = maybe
                    replayed = True
            elif event == "DELETE" and (row_before or row_after):
                maybe = self._run_delete_with_row_triggers(
                    base_sql, params, table_owner, table,
                    row_before, row_after, line,
                    user_returning_cols=returning_cols_text)
                if isinstance(maybe, QueryResult):
                    result = maybe
                    replayed = True
        if not replayed:
            old_new = _RETURNING_OLD_NEW.search(returning_cols_text) if m else None
            if old_new is not None and event == "UPDATE":
                result = self._update_returning_old_new(base_sql, returning_cols_text, params)
            if result is None:
                if old_new is not None:
                    # INSERT gives the NEW row and DELETE the OLD one anyway
                    prepared = base_sql + " RETURNING " + _RETURNING_OLD_NEW.sub("", returning_cols_text)
                result = self.engine.execute(prepared, params, fetch=True)
            self.implicit_cursor.record(len(result.rows))
        if event is not None and table is not None:
            self._fire_statement_triggers(event, table_owner, table,
                                            "AFTER", line)
        return result

    _UPDATE_PARTS = re.compile(r"(?is)^\s*UPDATE\s+([\w$#\".]+)(?:\s+(?!SET\b)([A-Za-z_][\w$#]*))?\s+SET\s+")

    def _update_returning_old_new(self, base_sql, returning, params):
        """UPDATE ... RETURNING OLD x, NEW x (23ai): the values before the update
        beside those after. SQLite: the matching rows' OLD values read first by
        rowid, then the UPDATE returning rowid and the NEW ones, the two put
        together. Postgres: the table joined to itself as it was (by ctid), which
        RETURNING may name. None where neither can be done."""
        from .sql_engine import _find_top_level, _split_top_level, _strip_sql_noise
        head = self._UPDATE_PARTS.match(base_sql)
        if head is None:
            return None
        table, alias = head.group(1), head.group(2)
        owner = alias or table.split(".")[-1]
        items = []
        for item in _split_top_level(returning):
            found = re.match(r"(?is)^\s*(OLD|NEW)\s+(.*)$", item)
            items.append(((found.group(1).upper(), found.group(2).strip()) if found else ("NEW", item.strip())))
        rest = base_sql[head.end():]
        wheres = list(_find_top_level(re.compile(r"(?i)\bWHERE\b"), rest))
        assignments = rest[:wheres[0][0]] if wheres else rest
        condition = rest[wheres[0][1]:] if wheres else ""
        adapter = self.engine.adapter.name
        if adapter in ("postgres", "pglite"):
            # the table as it was, by ctid, carrying only the OLD values -- under
            # names of their own, so the SET and WHERE still mean the table
            olds = [e for kind, e in items if kind == "OLD"]
            snapshot = "SELECT ctid AS sqlingpl_ctid%s FROM %s" % (
                "".join(", %s AS sqlingpl_o%d" % (e, k) for k, e in enumerate(olds)), table)
            columns, k = [], 0
            for kind, expression in items:
                if kind == "OLD":
                    columns.append("sqlingpl_old.sqlingpl_o%d" % k)
                    k += 1
                else:
                    columns.append(expression)
            sql = "UPDATE %s%s SET %s FROM (%s) sqlingpl_old WHERE %s.ctid = sqlingpl_old.sqlingpl_ctid%s RETURNING %s" % (
                table, (" " + alias) if alias else "", assignments.strip(), snapshot, owner,
                (" AND (%s)" % condition.strip()) if condition.strip() else "", ", ".join(columns))
            return self.engine.execute(sql, params, fetch=True)
        if adapter != "sqlite":
            return None
        set_binds = len(re.findall(r"\?", _strip_sql_noise(assignments)))
        olds = [e for kind, e in items if kind == "OLD"]
        before = self.engine.execute(
            "SELECT %s.rowid%s FROM %s%s%s" % (owner, "".join(", " + e for e in olds), table,
                                              (" " + alias) if alias else "",
                                              (" WHERE " + condition) if condition.strip() else ""),
            list(params)[set_binds:], fetch=True)
        old_rows = {row[0]: row[1:] for row in before.rows}
        news = [e for kind, e in items if kind == "NEW"]
        after = self.engine.execute(
            base_sql + " RETURNING rowid%s" % "".join(", " + e for e in news), params, fetch=True)
        rows = []
        for row in after.rows:
            old_values, new_values = iter(old_rows.get(row[0], [None] * len(olds))), iter(row[1:])
            rows.append(tuple(next(old_values) if kind == "OLD" else next(new_values) for kind, _e in items))
        from .sql_engine import QueryResult
        return QueryResult([e for _k, e in items], rows)

    def st_dml(self, node, scope):
        self._dml_texts.append(node.sql)
        try:
            return self._st_dml(node, scope)
        finally:
            self._dml_texts.pop()

    def _st_dml(self, node, scope):
        sql = self._rewrite_where_current_of(node.sql, scope, node.line)
        prepared, params = self.engine.prepare(sql, self.make_resolver(scope))
        if node.returning_targets:
            # A user RETURNING INTO owns the RETURNING clause.
            # Statement-level triggers still fire around it; row-level
            # triggers also need to run so BEFORE ROW can mutate :NEW
            # (the test case: a trigger that assigns NEXTVAL to a
            # column the INSERT didn't list, and the user then expects
            # RETURNING to see what the trigger wrote).
            result = self.execute_dml_returning(prepared, params, node.line)
            if node.returning_bulk:
                self.bulk_collect(node.returning_targets, result, scope, node.line)
            elif result and result.rows:
                self.store_row(result.rows[0], result.columns,
                               node.returning_targets, scope, node.line)
            return
        self._execute_dml_with_triggers(prepared, params, node.line)

    def dynamic_sql(self, text):
        """Dynamic SQL text, ready for the engine: its ``:1`` / ``:name`` placeholders made
        positional, then the same Oracle rewrites static SQL gets (SYSDATE, USER, (+)
        joins, CONNECT BY, ...).  Without prepare() the statement reached the backend as
        Oracle wrote it -- ``OPEN c FOR 'SELECT ... WHERE d > TRUNC(SYSDATE)'`` failed with
        ORA-00904 on SYSDATE.  Dynamic SQL cannot see PL/SQL variables, so nothing resolves
        to one: every name is left to SQL.
        """
        sql = self.engine.positional_binds(text)
        prepared, params = self.engine.prepare(sql, lambda name: (False, None))
        return sql if params else prepared

    def st_execute_immediate(self, node, scope):
        sql = self.evaluate(node.sql_expr, scope)
        if sql is None:
            raise errors.value_error("EXECUTE IMMEDIATE of a NULL statement", node.line)
        text = str(sql).strip()

        # A dynamic *PL/SQL block* is not SQL and must not go to the database.
        if _is_plsql_block(text):
            return self.execute_dynamic_block(text, node, scope)
        # Nor is CREATE PROCEDURE / PACKAGE / ... -- an install script's way of
        # creating its units.
        if _PLSQL_UNIT_DDL.match(text):
            return self.execute_dynamic_unit(text, node)
        if _SYNONYM_DDL.match(text):
            return self.execute_dynamic_synonym(text)

        text = text.rstrip(";")

        # ``RETURNING <cols> INTO :a, :b, ...`` -- the SQL-embedded form of
        # dynamic RETURNING.  The matching USING arguments are OUT binds
        # that receive the returned columns.  Strip the ``INTO ...``
        # segment so the engine sees a plain ``RETURNING <cols>`` and
        # collect the bind names so the OUT USING args can be matched to
        # them in positional order.
        text, embedded_returning_binds = _strip_returning_into_binds(text)

        sql = self.dynamic_sql(text)

        # Walk USING in order so IN values and OUT destinations stay
        # positionally aligned with the SQL's placeholders -- Oracle
        # binds strictly by position, even when the same placeholder is
        # repeated.
        params = []
        out_targets = []
        for arg in node.using:
            if arg.mode in ("IN", "IN OUT"):
                params.append(self.to_db_param(self.evaluate(arg.expr, scope)))
            if arg.mode in ("OUT", "IN OUT"):
                target = self.resolve_target_safe(arg.expr, scope)
                if target is None:
                    raise PlsqlError(
                        -6531, "OUT bind in USING requires an assignable"
                        " variable", line=node.line)
                out_targets.append(target)

        if out_targets and len(out_targets) != len(embedded_returning_binds):
            raise PlsqlError(
                -1006, "OUT bind count does not match RETURNING INTO list"
                " (%d OUT vs %d INTO)" % (len(out_targets),
                                          len(embedded_returning_binds)),
                line=node.line)

        upper = sql.lstrip().upper()
        is_query = upper.startswith(("SELECT", "WITH")) or bool(node.into)
        # Three ways to want rows back from this one statement: a SELECT
        # with its INTO, a DML with the EXECUTE IMMEDIATE RETURNING INTO
        # clause (external), or a DML whose SQL text has ``RETURNING col
        # INTO :bind`` and OUT binds in USING (internal).
        wants_rows = is_query or node.returning or out_targets

        if wants_rows:
            result = self.engine.execute(sql, params, fetch=True)
            if node.into:
                if node.into_bulk:
                    self.bulk_collect(node.into, result, scope, node.line)
                else:
                    if not result.rows:
                        raise errors.no_data_found(node.line)
                    if len(result.rows) > 1:
                        raise errors.too_many_rows(node.line)
                    self.store_row(result.rows[0], result.columns, node.into,
                                   scope, node.line)
            if node.returning:
                # DML + external RETURNING INTO: a DML with no rows is
                # legal here (Oracle leaves the targets NULL).  Keep that
                # behaviour.
                if result.rows:
                    self.store_row(result.rows[0], result.columns,
                                   node.returning, scope, node.line)
            if out_targets:
                # SQL-embedded RETURNING INTO :bind: write each returned
                # column to its OUT variable.  No rows means the DML
                # matched nothing; leave the targets alone, same as
                # Oracle.
                if result.rows:
                    row = result.rows[0]
                    for position, target in enumerate(out_targets):
                        target.set(row[position] if position < len(row) else None)
            if not node.into and not node.returning and not out_targets \
                    and self.settings.termout and is_query:
                self.print_grid(result.columns, result.rows)
            self.implicit_cursor.record(len(result.rows))
            return

        self.engine.execute(sql, params)
        self.engine.invalidate_schema_cache()
        self.implicit_cursor.record(self.engine.rowcount)

    def execute_dynamic_unit(self, text, node):
        """EXECUTE IMMEDIATE 'CREATE [OR REPLACE] PROCEDURE ...': compiled and
        stored as the same statement in a script is, without its feedback line.
        One that does not compile is ORA-24344, as Oracle reports it (Oracle
        keeps it, INVALID; here it is not stored)."""
        source = text.rstrip().rstrip("/").rstrip()
        if not source.endswith(";"):
            source += ";"
        try:
            program = parse(source + "\n/\n", "<dynamic DDL>")
        except PlsqlSyntaxError:
            raise PlsqlError(-24344, "success with compilation error", line=node.line) from None
        self.flush_pending_output()
        saved, self.stream = self.stream, io.StringIO()
        try:
            for item in program.items:
                self.execute_item(item)
        finally:
            self.stream = saved

    def execute_dynamic_synonym(self, text):
        """EXECUTE IMMEDIATE 'CREATE / DROP [PUBLIC] SYNONYM ...' as the same
        statement in a script, without its feedback line; its errors -- ORA-01434
        for a synonym that is not there, unless IF EXISTS -- are the caller's."""
        program = parse(text.rstrip().rstrip(";") + ";", "<dynamic DDL>")
        self.flush_pending_output()
        saved, self.stream = self.stream, io.StringIO()
        try:
            for item in program.items:
                self.execute_item(item)
        finally:
            self.stream = saved

    def execute_dynamic_block(self, text, node, scope):
        """Run an anonymous block supplied as text, binding its placeholders.

        Placeholders bind by *name*, in order of first appearance, which is how
        Oracle binds a dynamic PL/SQL block -- unlike dynamic SQL, where each
        occurrence of a placeholder consumes another USING argument.  OUT and
        IN OUT arguments are written back into the caller's variables.
        """
        names = _placeholder_names(text)
        if len(node.using) > len(names):
            raise PlsqlError(
                -1006, "bind variable does not exist: %d values supplied for "
                       "%d placeholders" % (len(node.using), len(names)),
                line=node.line)

        # The block refers to a placeholder as ":x", and ":x" resolves to a
        # variable named "x", so a scratch scope holding those names is all the
        # binding that is needed.
        block_scope = Scope(parent=self.globals, kind="block")
        bindings = []
        for index, placeholder in enumerate(names):
            using = node.using[index] if index < len(node.using) else None
            variable = block_scope.declare_variable(placeholder, AnyType())
            if using is None:
                bindings.append((placeholder, None))
                continue
            if using.mode in ("IN", "IN OUT"):
                variable.value = self.evaluate(using.expr, scope)
            target = (self.resolve_target_safe(using.expr, scope)
                      if using.mode in ("OUT", "IN OUT") else None)
            bindings.append((placeholder, target))

        try:
            program = parse(text if text.rstrip().endswith(";") else text + ";",
                            "<dynamic block>")
        except PlsqlSyntaxError as exc:
            # compiled when it runs: a block that does not compile is ORA-06550
            # there, which the caller's handlers catch, as in Oracle
            raise _compile_error(exc, node.line) from None
        for item in program.items:
            if not isinstance(item, ast.Block):
                raise PlsqlError(
                    -6550, "EXECUTE IMMEDIATE of a PL/SQL block expected a "
                           "block, found a %s" % type(item).__name__,
                    line=node.line)
            self.exec_block(item, block_scope)

        for placeholder, target in bindings:
            if target is not None:
                target.set(block_scope.lookup_variable(placeholder).value)

    def st_commit(self, node, scope):
        # Session-data tables disposed per Oracle's commit rules:
        # ON COMMIT DELETE ROWS (GLOBAL default) clears the rows,
        # ON COMMIT DROP DEFINITION (18c PRIVATE default) drops the
        # whole table.  Both run as part of the same transaction.
        self.clear_temp_tables("DELETE")
        self.clear_temp_tables("DROP")
        # Application-scoped commit if the host installed a hook (e.g.
        # Forms COMMIT_FORM), else the plain SQL commit. The hook is
        # responsible for calling engine.commit itself once its own
        # queued work has run.
        if self.commit_hook is not None:
            try:
                self.commit_hook()
                return
            except Exception:
                raise
        self.engine.commit()

    def st_rollback(self, node, scope):
        self.engine.rollback(node.savepoint)

    def st_savepoint(self, node, scope):
        self.engine.savepoint(node.name)

    def forall_subscripts(self, node, scope):
        """The subscripts one FORALL will run over, in order.

        The range form is a range. INDICES OF walks the subscripts the
        collection actually has -- the only form that works on a sparse array,
        since 1..COUNT walks over holes that do not exist -- and VALUES OF
        uses that collection's values as the subscripts of another.
        """
        if node.mode is None:
            low = self.to_int(self.evaluate(node.low, scope), node.line)
            high = self.to_int(self.evaluate(node.high, scope), node.line)
            return list(range(low, high + 1))

        collection = self.evaluate(node.bound, scope)
        if not isinstance(collection, CollectionValue):
            raise PlsqlError(-6550, "FORALL %s OF needs a collection"
                             % node.mode, line=node.line)
        keys = list(collection.keys())
        if node.mode == "VALUES":
            return [collection.get(key) for key in keys]
        if node.low is not None:
            # BETWEEN narrows INDICES OF; a subscript outside it is skipped
            # rather than being an error, and one inside it that the
            # collection does not have is still not visited.
            low = self.to_int(self.evaluate(node.low, scope), node.line)
            high = self.to_int(self.evaluate(node.high, scope), node.line)
            keys = [k for k in keys if not isinstance(k, str) and low <= k <= high]
        return keys

    def st_forall(self, node, scope):
        """FORALL runs the statement once per index.

        Oracle sends the whole batch to SQL in one round trip; here the win is
        semantic rather than performance, so the loop is explicit.
        """
        subscripts = self.forall_subscripts(node, scope)
        per_iteration = []
        failures = []
        array = self._forall_array_insert(node, scope)
        if array is not None:
            # INSERT ... VALUES is one array insert in Oracle: its statement
            # triggers fire once around all of it, and -- without SAVE
            # EXCEPTIONS -- each batch's AFTER ROWs after its BEFORE ROWs
            array["firing"] = True
            self._fire_statement_triggers("INSERT", array["table"][0], array["table"][1],
                                          "BEFORE", node.line)
            array["firing"] = False
            outer, self._array_insert = self._array_insert, array
        try:
            self._forall_elements(node, scope, subscripts, per_iteration, failures)
            if array is not None:
                if array["pending"]:
                    rows_after = self._get_trigger_index().for_dml(
                        array["table"][0], array["table"][1], "INSERT", "AFTER", "ROW")
                    while array["pending"]:
                        columns, rows = array["pending"].pop(0)
                        self._fire_row_triggers(rows_after, columns, rows, "INSERT", node.line)
                array["firing"] = True
                self._fire_statement_triggers("INSERT", array["table"][0], array["table"][1],
                                              "AFTER", node.line)
        finally:
            if array is not None:
                self._array_insert = outer

        # SQL%ROWCOUNT is the total; SQL%BULK_ROWCOUNT(i) is each iteration.
        self.implicit_cursor.record(sum(per_iteration), per_iteration, failures)

        if failures:
            # Oracle reports the batch as a whole once it finishes, leaving the
            # detail in SQL%BULK_EXCEPTIONS for the handler to walk.
            raise errors.predefined("DML_ERRORS", line=node.line)

    def _forall_array_insert(self, node, scope):
        """The array-insert state for a FORALL whose statement is INSERT ...
        VALUES (st_forall), or None for any other statement."""
        sql = getattr(node.statement, "sql", None)
        if not isinstance(sql, str) or not _INSERT_VALUES.match(sql):
            return None
        event, owner, table = trigger_dispatch.classify_dml(sql)
        if event != "INSERT" or table is None:
            return None
        return {"table": (owner, table), "pending": None if node.save_exceptions else [],
                "firing": False}

    def _forall_elements(self, node, scope, subscripts, per_iteration, failures):
        for iteration, value in enumerate(subscripts, start=1):
            body_scope = Scope(parent=scope, kind="block")
            # A subscript is not always a number: INDICES OF over an array
            # indexed by VARCHAR2 hands the loop its string keys.
            index_type = (StringType(None, name="VARCHAR2")
                          if isinstance(value, str) else IntegerType("PLS_INTEGER"))
            index = body_scope.declare_variable(
                node.var, index_type, constant=True)
            index.value = value
            try:
                self.exec_statement(node.statement, body_scope)
            except ControlSignal:
                raise
            except PlsqlError as exc:
                if not node.save_exceptions:
                    # Without SAVE EXCEPTIONS the first failure ends the FORALL,
                    # leaving the attributes describing what happened so far.
                    self.implicit_cursor.record(sum(per_iteration),
                                                per_iteration)
                    raise
                failures.append((iteration, exc.code if exc.code else 1))
                per_iteration.append(0)
                continue
            per_iteration.append(self.implicit_cursor.rowcount)

    # -- cursor statements -------------------------------------------------

    def st_open(self, node, scope):
        definition = self.lookup_cursor_def(node.name, scope)
        if definition is None:
            raise PlsqlError(-6550, "cursor '%s' must be declared"
                             % ".".join(node.name), line=node.line)
        cursor = self.cursor_slot(node.name, scope, definition)
        self.open_declared_cursor(cursor, definition, node.args, scope, node.line)

    def open_declared_cursor(self, cursor, definition, args, scope, line):
        if definition.query is None:
            raise PlsqlError(-6550, "cursor '%s' has no query" % definition.name,
                             line=line)
        # Cursor parameters live in a scope of their own so they cannot leak.
        call_scope = Scope(parent=scope, kind="block")
        values = self.bind_arguments(definition.params, args, scope, definition.name,
                                     line, allow_out=False)
        for param, value in zip(definition.params, values):
            call_scope.declare_variable(
                param.name, self.resolve_type(param.datatype, scope), value)
        self._open_cursor_with_for_update(cursor, definition.query,
                                          call_scope, line)

    def _open_cursor_with_for_update(self, cursor, query, scope, line):
        """Prepare + open ``query`` on ``cursor``, injecting the engine's
        rowid when the query is ``SELECT ... FOR UPDATE`` so a later
        ``UPDATE ... WHERE CURRENT OF <cursor>`` can be rewritten to a
        rowid predicate.  Multi-table cursors and engines without a
        row identifier (Postgres) open the same way they always did
        -- CURRENT OF just has nothing to say about them."""
        from .sql_engine import cursor_for_update_key
        rowid_column = self.engine.adapter.row_identifier

        def key_for(table):
            # No rowid (MariaDB, Postgres): the row's primary key instead.
            for kind, columns in self.engine.table_constraints(table):
                if (kind or "").upper().startswith("PRIMARY") or (kind or "").upper() == "P":
                    return [c.strip() for c in (columns or "").split(",") if c.strip()]
            return None
        rewritten, base_table, key = cursor_for_update_key(
            query, rowid_column, None if rowid_column is not None else key_for)
        prepared, params = self.engine.prepare(rewritten,
                                               self.make_resolver(scope))
        columns, rows = self.engine.open_cursor(prepared, params)
        rowid_index = None
        if base_table is not None:
            # The injection added one trailing column named
            # __sqlingpl_rowid.  Find and remove it from the user-visible
            # list; the raw row still carries it, and the cursor hides
            # it on the way out.
            for position, column in enumerate(columns):
                if (column or "").lower() == "__sqlingpl_rowid":
                    rowid_index = position
                    break
            if rowid_index is not None:
                columns = list(columns)
                del columns[rowid_index:rowid_index + len(key)]
        if key and len(key) > 1:
            key_text = "(%s)" % ", ".join(key)
        else:
            key_text = key[0] if key else None
        cursor.open(columns, rows, query, line,
                    base_table=base_table,
                    rowid_column=key_text if rowid_index is not None else None,
                    rowid_index=rowid_index,
                    rowid_width=len(key) if key else 1)
        self._type_date_fields(cursor, query)

    def _type_date_fields(self, cursor, query):
        """Make a cursor record's DATE columns DATE fields.

        A fetched row carries what the engine stored -- on SQLite a DATE is
        text -- and a record field of no particular type kept it so:
        TO_CHAR(r.hiredate, 'YYYY-MM-DD') returned '1987-04-19 00:00:00'
        untouched.  Typed only where the select list names the column
        itself (hiredate, e.hiredate, *): an expression aliased with a date
        column's name may be anything, and stays as it came.
        """
        try:
            named, star = _plain_select_columns(query)
            if not named and not star:
                return
            kinds = {}
            for table in _from_tables(query):
                try:
                    described = self.engine.table_description(table)
                except Exception:
                    continue
                for column in described or ():
                    name = (column.get("name") or "").upper()
                    is_date = bool(re.match(r"\s*(DATE|TIMESTAMP)", column.get("type") or "",
                                            re.I))
                    kinds.setdefault(name, set()).add(is_date)
            fields = list(cursor.row_type.fields)
            changed = False
            for index, (name, kind, default) in enumerate(fields):
                key = (name or "").upper()
                if (key in named or star) and kinds.get(key) == {True}:
                    fields[index] = (name, DateType(), default)
                    changed = True
            if changed:
                cursor.row_type = RecordType(cursor.row_type.name, fields)
        except Exception:
            return

    def st_open_for(self, node, scope):
        cursor = self.cursor_slot(node.name, scope, None)
        if cursor.is_open:
            cursor.close()
        if node.sql is not None:
            prepared, params = self.engine.prepare(node.sql, self.make_resolver(scope))
        else:
            sql = self.evaluate(node.expr, scope)
            if sql is None:
                raise errors.value_error("OPEN ... FOR a NULL statement", node.line)
            prepared = self.dynamic_sql(str(sql).strip().rstrip(";"))
            params = [self.to_db_param(self.evaluate(a.expr, scope))
                      for a in node.using]
        columns, rows = self.engine.open_cursor(prepared, params)
        cursor.open(columns, rows, prepared, node.line)
        self._type_date_fields(cursor, prepared)

    def st_fetch(self, node, scope):
        cursor = self.resolve_cursor_variable(node.name, scope, node.line)

        if node.bulk_collect:
            limit = self.to_int(self.evaluate(node.limit, scope), node.line) \
                if node.limit is not None else None
            rows = []
            while limit is None or len(rows) < limit:
                row = cursor.fetch(node.line)
                if row is None:
                    break
                rows.append(row)
            self.bulk_collect(node.targets, QueryResult(cursor.columns, rows),
                              scope, node.line)
            self.implicit_cursor.record(len(rows))
            return

        row = cursor.fetch(node.line)
        if row is None:
            # Oracle leaves the targets untouched when there is no row.
            return
        self.store_row(self._dates_as_dates(cursor, row), cursor.columns,
                       node.targets, scope, node.line)

    def _dates_as_dates(self, cursor, row):
        """The row with the cursor's DATE fields as dates.  FETCH c INTO rec,
        where rec is c%ROWTYPE declared before the cursor was opened (and so
        before its date columns were known), kept SQLite's text --
        TO_CHAR(rec.first_class_date, 'MM/DD/YYYY') gave '2026-12-27 00:00:00'."""
        fields = getattr(getattr(cursor, "row_type", None), "fields", None)
        if not fields or len(fields) != len(row):
            return row
        out = list(row)
        for index, (name, kind, default) in enumerate(fields):
            if isinstance(kind, DateType) and isinstance(out[index], str):
                try:
                    out[index] = kind.coerce(out[index])
                except Exception:
                    pass
        return tuple(out)

    def st_close(self, node, scope):
        self.resolve_cursor_variable(node.name, scope, node.line).close(node.line)

    def cursor_slot(self, parts, scope, definition):
        """Find (or create) the CursorValue backing a declared cursor name."""
        name = parts[-1]
        variable = self.lookup_variable_parts(parts, scope)
        if variable is not None:
            if not isinstance(variable.value, CursorValue):
                variable.value = CursorValue(name, definition)
            return variable.value
        # A declared cursor has no variable slot; keep one in the owning scope.
        owner = self.cursor_owner_scope(parts, scope)
        key = "\x00cursor:" + name.upper()
        existing = owner.variables.get(key)
        if existing is None:
            existing = Variable(key, AnyType(), CursorValue(name, definition))
            owner.variables[key] = existing
        if not isinstance(existing.value, CursorValue):
            existing.value = CursorValue(name, definition)
        return existing.value

    def cursor_owner_scope(self, parts, scope):
        if len(parts) > 1:
            package = self.get_package(parts[0], required=False)
            if package is not None:
                return package.scope
        current = scope
        key = parts[-1].upper()
        while current is not None:
            if key in current.cursors:
                return current
            current = current.parent
        return scope

    def lookup_cursor_def(self, parts, scope):
        if len(parts) == 1:
            return scope.lookup_cursor(parts[0])
        package = self.get_package(parts[0], required=False)
        if package is not None:
            return package.scope.cursors.get(parts[-1].upper())
        return None

    def resolve_cursor_variable(self, parts, scope, line):
        definition = self.lookup_cursor_def(parts, scope)
        if definition is not None:
            return self.cursor_slot(parts, scope, definition)
        variable = self.lookup_variable_parts(parts, scope)
        if variable is not None and isinstance(variable.value, CursorValue):
            return variable.value
        if variable is not None and variable.value is None:
            raise errors.predefined("INVALID_CURSOR", line=line)
        raise PlsqlError(-6550, "cursor '%s' must be declared" % ".".join(parts),
                         line=line)

    def lookup_variable_parts(self, parts, scope):
        if len(parts) == 1:
            return scope.lookup_variable(parts[0])
        package = self.get_package(parts[0], required=False)
        if package is not None:
            return package.scope.variables.get(parts[-1].upper())
        return None

    # -- procedure calls ---------------------------------------------------

    def st_call(self, node, scope):
        self.evaluate_call(node.call, scope, as_statement=True)

    # ==================================================================
    # Subprogram invocation
    # ==================================================================

    def call_subprogram(self, subprogram, args, scope, line, as_statement=False, bound=None):
        """``bound``: a context the body runs in, its arguments already
        evaluated -- an object method's SELF (object_methods)."""
        if self.call_depth >= self.max_call_depth:
            raise PlsqlError(
                -6500, "PL/SQL: storage error -- maximum call depth (%d) exceeded"
                % self.max_call_depth, line=line)
        if subprogram.body is None:
            raise PlsqlError(
                -6550, "subprogram '%s' is declared but has no body"
                % subprogram.name, line=line)
        decl = getattr(subprogram, "decl", subprogram)
        if getattr(decl, "call_spec", None):
            if decl.call_spec == "JAVA":
                # What Oracle itself says calling one on a database with no JVM (23ai Free).
                raise PlsqlError(
                    -29538, "Java not installed: %s, which sqling does not run -- only "
                    "PL/SQL is implemented" % ast.call_spec_description(decl), line=line)
            raise PlsqlError(
                -6550, "PLS-00999: implementation restriction: %s, which sqling does not "
                "run -- only PL/SQL is implemented" % ast.call_spec_description(decl), line=line)
        self._check_accessible_by(subprogram, line)
        if subprogram.is_function and as_statement:
            raise PlsqlError(
                -221, "'%s' is a function; call it in an expression"
                % subprogram.name, line=line)
        if not subprogram.is_function and not as_statement:
            raise PlsqlError(
                -221, "'%s' is a procedure; it cannot be used in an expression"
                % subprogram.name, line=line)

        values, out_bindings = self.bind_arguments(
            subprogram.params, args, scope, subprogram.name, line, allow_out=True,
            default_scope=subprogram.scope)

        # Labelled with the subprogram's own name: inside it, Oracle lets a
        # parameter or local be qualified by that name -- WHERE deptno =
        # list.deptno -- to tell it apart from a column called the same.
        call_scope = Scope(parent=subprogram.scope, kind="subprogram",
                           label=(subprogram.name or "").split(".")[-1] or None)
        for param, value in zip(subprogram.params, values):
            param_type = self._formal_type(param.datatype, subprogram.scope)
            variable = call_scope.declare_variable(param.name, param_type)
            if param.mode in ("IN", "IN OUT"):
                variable.value = param_type.coerce(value, line)
            else:
                variable.value = param_type.default()

        if bound is not None:
            bound.__enter__()
        try:
            return self._call_subprogram_body(subprogram, values, out_bindings, call_scope, line)
        finally:
            if bound is not None:
                bound.__exit__(None, None, None)

    def _call_subprogram_body(self, subprogram, values, out_bindings, call_scope, line):
        # the frame is up before the declarations: a default there can read the stack
        # (OWA_UTIL.WHO_CALLED_ME's stack VARCHAR2 := FORMAT_CALL_STACK)
        self.call_stack.append(self._frame(subprogram, self._schema_of(subprogram)))
        try:
            self.process_declarations(subprogram.decl.declarations, call_scope)
        except BaseException:
            self.call_stack.pop()
            raise

        return_value = None
        self.call_depth += 1
        # A stored unit runs as its schema (definer's rights): unqualified
        # names inside PURCH.GET_USER_ID or PURCH.ADMIN_PKG resolve in PURCH.
        # An unqualified (anonymous / session) unit inherits the caller's.
        owner = self._schema_of(subprogram)
        self._definer_schemas.append(
            owner if owner else (self._definer_schemas[-1]
                                 if self._definer_schemas else None))
        pipelined = subprogram.is_function and getattr(subprogram.decl, "pipelined", False)
        if pipelined:
            # its rows, PIPE ROW by PIPE ROW: what the function returns at its RETURN
            pipe = _PipedRows(self._formal_type(subprogram.decl.return_type, subprogram.scope))
            self.__dict__.setdefault("_pipes", []).append(pipe)
        try:
            try:
                self.run_protected(subprogram.body, subprogram.decl.handlers,
                                   call_scope)
                if pipelined:
                    raise ReturnSignal(None)
                if subprogram.is_function:
                    raise PlsqlError(
                        -6503, "PL/SQL: function returned without a value (%s)"
                        % subprogram.name, line=line)
            except ReturnSignal as signal:
                return_value = signal.value
            except RecursionError:
                # Deeply nested *expressions* can exhaust Python's stack even
                # when the PL/SQL call depth is fine.  Report it the same way.
                raise PlsqlError(
                    -6500, "PL/SQL: storage error -- expression nesting too deep",
                    line=line) from None
        finally:
            self.call_stack.pop()
            self._definer_schemas.pop()
            self.call_depth -= 1
            if pipelined:
                self._pipes.pop()
        if pipelined:
            return_value = pipe.type.instantiate(pipe)

        # Copy OUT / IN OUT parameters back into the caller's variables.
        for param, binding in out_bindings:
            if binding is not None:
                binding.set(call_scope.variables[param.name.upper()].value)

        if subprogram.is_function:
            return_type = self._formal_type(subprogram.decl.return_type,
                                            subprogram.scope)
            return return_type.coerce(return_value, line)
        return None

    def _formal_type(self, declared, scope):
        """The type of a formal parameter or a function's return value.

        Both are unconstrained in Oracle: their length is the value's. A bare
        CHAR is CHAR(1) as a variable, and read that way here it failed
        PROCEDURE p(name IN CHAR) called with 'alltables' ("buffer too small
        (9 > 1)", 1992's TABRPT) and every Reports formula declared
        ``return Char`` ("90 > 1", datadict's trigger description). A subtype
        is different: SUBTYPE code_t IS CHAR(2) keeps its length on a
        parameter or a return, as Oracle checks it there too.
        """
        resolved = self.resolve_type(declared, scope)
        if (isinstance(resolved, StringType) and resolved.length is not None
                and type(declared).__name__ == "ScalarType"
                and declared.name.upper() in _BUILTIN_STRING_TYPES):
            return StringType(None, name=resolved.name)
        return resolved

    def bind_arguments(self, params, args, scope, name, line, allow_out, default_scope=None):
        """Match actual arguments to formals, honouring named notation.

        Returns the evaluated values, and -- when ``allow_out`` -- the list of
        ``(param, binding)`` pairs the call must write back into.

        A missing argument's DEFAULT is evaluated where the subprogram is declared
        (``default_scope``), not where it is called: ``PROCEDURE a(x DEFAULT dflt)`` in a
        package means that package's DFLT.  In the caller's scope it was not declared at all
        (ORA-06550 from outside the package), or worse, was the caller's own DFLT.
        """
        positional = [a for a in args if not isinstance(a, ast.NamedArg)]
        named = {a.name.upper(): a.expr for a in args if isinstance(a, ast.NamedArg)}

        if len(positional) > len(params):
            raise PlsqlError(-6553, "wrong number of arguments in call to '%s'"
                             % name, line=line)

        values = []
        bindings = []
        for index, param in enumerate(params):
            expression = None
            if index < len(positional):
                expression = positional[index]
                if param.name.upper() in named:
                    raise PlsqlError(
                        -6553, "argument '%s' supplied twice in call to '%s'"
                        % (param.name, name), line=line)
            elif param.name.upper() in named:
                expression = named.pop(param.name.upper())

            if expression is None:
                if param.default is None and param.mode == "IN":
                    raise PlsqlError(
                        -6553, "wrong number of arguments in call to '%s' "
                        "(no value for '%s')" % (name, param.name), line=line)
                values.append(self.evaluate(param.default, default_scope or scope)
                              if param.default is not None else None)
                bindings.append((param, None))
                continue

            if allow_out and param.mode in ("OUT", "IN OUT"):
                binding = self.resolve_target(expression, scope)
                bindings.append((param, binding))
                values.append(binding.get() if param.mode == "IN OUT" else None)
            else:
                bindings.append((param, None))
                values.append(self.evaluate(expression, scope))

        if named:
            raise PlsqlError(-6550, "'%s' has no parameter named '%s'"
                             % (name, next(iter(named))), line=line)
        return (values, bindings) if allow_out else values

    # ==================================================================
    # Packages
    # ==================================================================

    def _check_accessible_by(self, subprogram, line):
        """ACCESSIBLE BY (12c): a unit -- or a package, or one of its
        subprograms -- that lists who may call it refuses anyone else.  Oracle
        refuses at compile time (PLS-00904); here, at the call."""
        decl = getattr(subprogram, "decl", subprogram)
        package = getattr(subprogram, "package", None)
        own = str(getattr(package, "name", "") or "").split(".")[-1].upper()
        bare = (subprogram.name or "").split(".")[-1].upper()
        lists = [(getattr(decl, "accessible_by", None), bare),
                 (getattr(package, "accessible_by", None), own or bare)]
        lists = [(entries, what) for entries, what in lists if entries]
        if not lists:
            return
        caller = self.call_stack[-1] if self.call_stack else self._base_frame
        unit, unit_type = (caller[3], caller[4]) if len(caller) > 4 else (None, "ANONYMOUS BLOCK")
        if unit is not None and own and unit == own and lists[0][1] == own:
            return                                        # a package calling its own
        for entries, what in lists:
            allowed = any(unit is not None and name == unit and (
                kind is None or kind == unit_type or (kind == "PACKAGE" and unit_type == "PACKAGE BODY"))
                for kind, name in entries)
            if not allowed:
                raise PlsqlError(-6550, "PLS-00904: insufficient privilege to access object %s" % what,
                                 line=line)

    def _frame(self, subprogram, owner):
        """A subprogram's call-stack frame, named the way Oracle 26ai's
        FORMAT_CALL_STACK names it: package body HR.EMP_PKG.LIST, procedure
        HR.ADD_EMP. A subprogram declared inside a block or another subprogram
        is a line of that one's unit, so it carries its name and offset. A
        package body's lines already count from its own first line; a
        standalone unit's count from the script it was created in."""
        name = (subprogram.name or "").split(".")[-1].upper()
        schema = (owner or self._current_user_upper() or "").upper()
        package = getattr(getattr(subprogram, "package", None), "name", None)
        if package:
            package = str(package).upper()
            if "." not in package and schema:
                package = schema + "." + package
            bare = package.split(".")[-1]
            return ["package body %s.%s" % (package, name), 0, 0, bare, "PACKAGE BODY",
                    schema, [bare, name]]
        if subprogram.scope is not None and subprogram.scope.kind not in ("global", "package"):
            enclosing = self.call_stack[-1] if self.call_stack else self._base_frame
            return [enclosing[0], 0, enclosing[2]] + list(enclosing[3:6]) + [
                list(enclosing[6] if len(enclosing) > 6 else []) + [name]]
        kind = "function" if subprogram.is_function else "procedure"
        start = getattr(subprogram.decl, "line", None) or 1
        # [FORMAT_CALL_STACK's name, line, offset, unit, unit type, owner, qualified name]
        return ["%s %s" % (kind, (schema + "." if schema else "") + name), 0, start - 1,
                name, kind.upper(), schema, [name]]

    def _schema_of(self, subprogram):
        """The schema a subprogram belongs to: PURCH for PURCH.GET_USER_ID, or for
        a member of package PURCH.ADMIN_PKG; None for an unqualified one."""
        name = subprogram.name or ""
        if "." in name:
            return name.rsplit(".", 1)[0].upper()
        if getattr(subprogram, "owner", None):
            return subprogram.owner
        scope = subprogram.scope
        while scope is not None:
            if scope.kind == "package" and scope.label and "." in scope.label:
                return scope.label.rsplit(".", 1)[0]
            if scope.kind == "package" and getattr(scope, "owner", None):
                return scope.owner
            scope = scope.parent
        return None

    def _local_subprograms(self, scope, name):
        """Overloads of ``name`` declared in a block or unit around the call --
        not the session's stored ones."""
        key = name.upper()
        found = []
        while scope is not None and scope is not self.globals:
            found.extend(scope.subprograms.get(key, ()))
            scope = scope.parent
        return found

    def _resolution_schemas(self):
        """Where an unqualified stored unit is looked for after the name as
        written: the running code's own schema, then the session's."""
        found = []
        if self._definer_schemas and self._definer_schemas[-1]:
            found.append(self._definer_schemas[-1])
        try:
            from .sql_functions import session_user
            user = session_user()
        except Exception:
            user = None
        if user and user.upper() not in found:
            found.append(user.upper())
        return found

    def lookup_unqualified_subprogram(self, scope, name):
        """``get_user_id`` -> the unit as written, else SCHEMA.GET_USER_ID in
        each resolution schema.  Returns overloads (possibly empty)."""
        local = self._local_subprograms(scope, name)
        if local:
            return local
        for schema in self._resolution_schemas():
            qualified = "%s.%s" % (schema, name.upper())
            own = None if qualified in self._catalog_misses else (
                self.globals.subprograms.get(qualified) or self.load_stored_subprogram(qualified))
            if own:
                return own
            if any(self._owner_of(name.upper(), kind) == schema for kind in ("PROCEDURE", "FUNCTION")):
                break                         # the bare one is this schema's own
        overloads = scope.lookup_subprograms(name) or self.load_stored_subprogram(name)
        if overloads:
            return overloads
        for schema in self._resolution_schemas():
            qualified = "%s.%s" % (schema, name.upper())
            overloads = (scope.lookup_subprograms(qualified)
                         or self.load_stored_subprogram(qualified))
            if overloads:
                return overloads
        return []

    def load_stored_subprogram(self, name):
        """Fetch a standalone PROCEDURE/FUNCTION from the catalog on first use.

        This is what makes a unit created in an earlier session callable now:
        its source is read back, parsed, and registered globally.  Misses are
        remembered so an undeclared identifier does not hit the catalog on
        every mention.
        """
        key = name.upper()
        if key in self._catalog_misses:
            return []
        object_type = "PROCEDURE"
        source = self.catalog.load(name, "PROCEDURE")
        if source is None:
            object_type = "FUNCTION"
            source = self.catalog.load(name, "FUNCTION")
        if source is None:
            self._catalog_misses.add(key)
            return []
        owner = None if "." in key else self._owner_of(key, object_type)
        program = parse(source, "stored %s" % key)
        for item in program.items:
            if isinstance(item, ast.CreateSubprogram):
                self.globals.declare_subprogram(
                    Subprogram(item.subprogram, self.globals, owner=owner))
        return self.globals.subprograms.get(key, [])

    def get_package(self, name, required=True, line=None, exact=False):
        """``exact``: the package stored under ``name`` itself, without looking
        for the running schema's own of that name first."""
        key = name.upper()
        # An unqualified name in PURCH's code (or a PURCH session) means PURCH's own
        # package of that name first, when PURCH has one kept as PURCH.<name>
        # (_storage_name) -- before the bare one another schema owns
        if "." not in key and not exact:
            for schema in self._resolution_schemas():
                qualified = "%s.%s" % (schema, key)
                found = self.packages.get(qualified) or (
                    None if ("pkg:" + qualified) in self._catalog_misses
                    else self.get_package(qualified, required=False))
                if found is not None:
                    return found
                if self._owner_of(key, "PACKAGE") == schema:
                    break                     # the bare one is this schema's own
        instance = self.packages.get(key)
        if instance is not None:
            return instance
        if "." not in key and not exact:
            for schema in self._resolution_schemas():
                qualified = "%s.%s" % (schema, key)
                found = self.packages.get(qualified) or (
                    None if ("pkg:" + qualified) in self._catalog_misses
                    else self.get_package(qualified, required=False))
                if found is not None:
                    return found
        if ("pkg:" + key) in self._catalog_misses:
            if required:
                raise PlsqlError(-6550, "package '%s' must be declared" % key,
                                 line=line)
            return None

        spec_source = self.catalog.load(name, "PACKAGE")
        body_source = self.catalog.load(name, "PACKAGE BODY")
        if spec_source is None and body_source is None and "." not in key:
            # a synonym for a package: CREATE SYNONYM app_orders FOR sales_app.orders
            target = self.catalog.load(key, "SYNONYM")
            if target and target.upper() != key:
                found = self.get_package(target, required=False, line=line)
                if found is not None:
                    self.packages[key] = found
                    return found
        if spec_source is None and body_source is None and "." in key:
            # OWNER.PACKAGE for a package stored under its bare name by that owner
            schema, _, bare = key.rpartition(".")
            if "." not in schema and self._owns(schema, bare):
                found = self.get_package(bare, required=False, line=line, exact=True)
                if found is not None:
                    return found
        if spec_source is None and body_source is None:
            # a supplied package written in PL/SQL (plsql_library), when the database has
            # no package of that name of its own
            from . import plsql_library
            spec_source, body_source = plsql_library.SOURCES.get(key, (None, None))
        if spec_source is None and body_source is None:
            self._catalog_misses.add("pkg:" + key)
            if required:
                raise PlsqlError(-6550, "package '%s' must be declared" % key,
                                 line=line)
            return None

        instance = PackageInstance(key, Scope(parent=self.globals, kind="package",
                                              label=key))
        # A package stored under its bare name runs as the schema that owns it.
        instance.scope.owner = None if "." in key else self._owner_of(key, "PACKAGE")
        # Register before loading so a package that refers to itself terminates.
        self.packages[key] = instance
        try:
            self.load_package(instance, spec_source, body_source)
        except Exception:
            self.packages.pop(key, None)
            raise
        return instance

    def load_package(self, instance, spec_source, body_source):
        init_body = init_handlers = None
        for source in (spec_source, body_source):
            if source is None:
                continue
            program = parse(source, "package %s" % instance.name)
            for item in program.items:
                if not isinstance(item, ast.CreatePackage):
                    continue
                # process_declarations already registers the subprograms;
                # declaring them again here appended a duplicate once the body
                # supplied the version with a body.
                self.process_declarations(item.declarations, instance.scope,
                                          package=instance)
                if item.is_body:
                    init_body = item.init_body
                    init_handlers = item.init_handlers
                    instance.body_loaded = True
                else:
                    instance.spec_loaded = True
                    instance.accessible_by = item.accessible_by

        # The body's BEGIN section runs once, the first time the package is used.
        if init_body and not instance.initialised:
            instance.initialised = True
            self.run_protected(init_body, init_handlers or [], instance.scope)

    # ==================================================================
    # Expressions
    # ==================================================================

    def evaluate(self, node, scope):
        if node is None:
            return None
        method = _EXPRESSIONS.get(type(node).__name__)
        if method is None:
            raise PlsqlError(-6550, "cannot evaluate a %s" % type(node).__name__,
                             line=getattr(node, "line", None))
        return method(self, node, scope)

    def ex_literal(self, node, scope):
        if node.type_hint == "NUMBER":
            return normalize_number(node.value)
        return node.value

    def ex_ident(self, node, scope):
        return self.resolve_value(node.parts, scope, node.line)

    def ex_call(self, node, scope):
        return self.evaluate_call(node, scope, as_statement=False)

    def ex_field(self, node, scope):
        base = self.evaluate(node.base, scope)
        return self.read_member(base, node.name, node.line)

    def ex_method(self, node, scope, as_statement=False):
        if not node.name and isinstance(node.base, ast.Field):
            # expr.method(args): parsed as a call on a field of expr
            owner = self.evaluate(node.base.base, scope)
            if isinstance(owner, ObjectValue) and node.base.name.upper() not in owner:
                result, found = self.call_object_method(owner, node.base.name, node.args, scope,
                                                        node.line, as_statement)
                if found:
                    return result
            if isinstance(owner, JsonElement):
                return self._json_method(owner, node.base.name, node.args, scope, node.line)
            base = self.read_member(owner, node.base.name, node.line)
        else:
            base = self.evaluate(node.base, scope)
        if node.name and isinstance(base, JsonElement):
            return self._json_method(base, node.name, node.args, scope, node.line)
        if node.name and isinstance(base, ObjectValue):
            # coll(i).method(...): a method of the object an expression gives
            result, found = self.call_object_method(base, node.name, node.args, scope, node.line,
                                                    as_statement)
            if found:
                return result
        if node.name:
            return self.collection_method(base, node.name, node.args, scope, node.line)
        # An unnamed call on an expression is a subscript -- how
        # SQL%BULK_ROWCOUNT(i) reaches the collection the attribute returned.
        if isinstance(base, CollectionValue):
            if len(node.args) != 1:
                raise PlsqlError(-6550, "a subscript takes one value",
                                 line=node.line)
            return base.get(_key(self.evaluate(node.args[0], scope)), node.line)
        raise PlsqlError(-6550, "cannot call this expression", line=node.line)

    def ex_attribute(self, node, scope):
        return self.read_attribute(node.parts, node.attr, scope, node.line)

    def ex_unary(self, node, scope):
        op = node.op
        if op in ("IS A SET", "IS EMPTY"):
            value = self.evaluate(node.operand, scope)
            if value is None:
                return None
            from .types import CollectionValue
            items = ([value.data[k] for k in value.keys()]
                     if isinstance(value, CollectionValue) else list(value))
            if op == "IS EMPTY":
                return len(items) == 0
            seen = set()
            for v in items:
                k = self._key(v)
                if k in seen:
                    return False
                seen.add(k)
            return True
        value = self.evaluate(node.operand, scope)
        if op == "NOT":
            # Three-valued: NOT NULL is NULL.
            return None if value is None else not self.truthy_strict(value, node.line)
        if value is None:
            return None
        number = to_decimal(value, node.line)
        return -number if op == "-" else number

    def ex_binary(self, node, scope):
        op = node.op

        if op in ("AND", "OR"):
            return self.logical(op, node, scope)

        left = self.evaluate(node.left, scope)
        right = self.evaluate(node.right, scope)

        if op == "||":
            # Concatenation is the one operator that ignores NULL.
            return self.concat(left, right)

        if op.startswith("MULTISET "):
            return self.multiset_op(op, left, right, node.line)

        if op in ("SUBMULTISET OF", "MEMBER OF"):
            return self.collection_predicate(op, left, right, node.line)

        if left is None or right is None:
            return None

        if op in ("=", "<>", "<", ">", "<=", ">="):
            return self.compare(op, left, right, node.line)

        return self.arithmetic(op, left, right, node.line)

    def collection_predicate(self, op, left, right, line):
        """``SUBMULTISET OF`` / ``MEMBER OF`` on PL/SQL collections.

        * ``a SUBMULTISET OF b`` -- every element of a is in b, with
          multiplicity.  NULL element in a mismatches by Oracle's rule.
        * ``a MEMBER OF b``     -- the scalar a appears in b.
        """
        from .types import CollectionValue

        def _items(v):
            if v is None:
                return []
            if isinstance(v, CollectionValue):
                return [v.data[k] for k in v.keys()]
            return list(v)

        if op == "SUBMULTISET OF":
            if left is None or right is None:
                return None
            la = _items(left)
            counts = {}
            for v in _items(right):
                k = self._key(v)
                counts[k] = counts.get(k, 0) + 1
            for v in la:
                k = self._key(v)
                if counts.get(k, 0) <= 0:
                    return False
                counts[k] -= 1
            return True

        # MEMBER OF
        if right is None:
            return False
        target_key = self._key(left)
        return any(self._key(v) == target_key for v in _items(right))

    def multiset_op(self, op, left, right, line):
        """``MULTISET UNION / INTERSECT / EXCEPT`` on PL/SQL collections.

        ``[ALL]`` -- the default for all three, as Oracle has it -- keeps
        bag semantics: INTERSECT keeps an element as many times as it is in
        both, EXCEPT takes one copy away per copy on the right (checked
        against Oracle 26ai); ``DISTINCT`` dedupes.  A NULL operand is
        treated as an empty collection, as Oracle does.

        Result is a CollectionValue of the same type as the operand
        that provided one, so downstream reads keep using
        ``.FIRST`` / ``.COUNT`` etc. instead of hitting a bare list.
        """
        from .types import CollectionValue

        if left is None and right is None:
            return None

        def _items(v):
            if v is None:
                return []
            if isinstance(v, CollectionValue):
                return [v.data[k] for k in v.keys()]
            return list(v)

        la = _items(left)
        ra = _items(right)
        template = (left if isinstance(left, CollectionValue)
                    else right if isinstance(right, CollectionValue) else None)
        la_or_ra = la
        kind = op[len("MULTISET "):].split()
        name = kind[0]
        qualifier = kind[1] if len(kind) > 1 else ""
        if name == "UNION":
            combined = la + ra
            items = (self._dedupe(combined)
                     if qualifier == "DISTINCT" else combined)
        else:                                      # INTERSECT, EXCEPT
            counts = {}
            for v in ra:
                k = self._key(v)
                counts[k] = counts.get(k, 0) + 1
            kept = []
            for v in la:
                k = self._key(v)
                in_right = counts.get(k, 0) > 0
                if in_right:
                    counts[k] -= 1
                if in_right == (name == "INTERSECT"):
                    kept.append(v)
            if qualifier == "DISTINCT" and name == "EXCEPT":
                # the distinct elements not on the right at all (Oracle 26ai)
                right = {self._key(v) for v in ra}
                kept = [v for v in la if self._key(v) not in right]
            items = self._dedupe(kept) if qualifier == "DISTINCT" else kept

        if template is not None:
            return template.type.instantiate(items)
        return items

    @staticmethod
    def _key(v):
        """Hashable key for a collection element.

        Oracle treats two NULLs as equal under MULTISET operators;
        Python's ``None`` already compares equal in a dict key, so
        no special case needed here.
        """
        try:
            hash(v)
            return v
        except TypeError:
            return repr(v)

    @staticmethod
    def _dedupe(items):
        seen = set()
        out = []
        for v in items:
            k = Interpreter._key(v)
            if k not in seen:
                seen.add(k)
                out.append(v)
        return out

    def logical(self, op, node, scope):
        """Three-valued AND / OR, with Oracle's short-circuit rules.

        FALSE AND <anything> is FALSE even when the right side is NULL or would
        raise; TRUE OR <anything> is TRUE.
        """
        left = self.evaluate(node.left, scope)
        left_bool = None if left is None else self.truthy_strict(left, node.line)
        if op == "AND":
            if left_bool is False:
                return False
        else:
            if left_bool is True:
                return True
        right = self.evaluate(node.right, scope)
        right_bool = None if right is None else self.truthy_strict(right, node.line)
        if op == "AND":
            if right_bool is False:
                return False
            if left_bool is None or right_bool is None:
                return None
            return True
        if right_bool is True:
            return True
        if left_bool is None or right_bool is None:
            return None
        return False

    def concat(self, left, right):
        if left is None and right is None:
            return None
        return (bi._str(left) or "") + (bi._str(right) or "")

    def arithmetic(self, op, left, right, line):
        # DATE arithmetic: date +/- number is days; date - date is a day count.
        if isinstance(left, datetime.datetime) or isinstance(right, datetime.datetime):
            return self.date_arithmetic(op, left, right, line)

        a = to_decimal(left, line)
        b = to_decimal(right, line)
        if a is None or b is None:
            return None
        # Computed in Oracle's 38 digits rather than Python's default 28.
        # The context is asked to do the sum, so the width applies here and
        # not to whatever else the embedding process is doing with Decimal.
        if op == "+":
            return normalize_number(ORACLE_NUMBER.add(a, b))
        if op == "-":
            return normalize_number(ORACLE_NUMBER.subtract(a, b))
        if op == "*":
            return normalize_number(ORACLE_NUMBER.multiply(a, b))
        if op == "/":
            if b == 0:
                raise errors.zero_divide(line)
            return normalize_number(ORACLE_NUMBER.divide(a, b))
        if op == "**":
            return bi._power([a, b])
        if op == "MOD":
            return bi._mod([a, b])
        raise PlsqlError(-6550, "unknown operator %r" % op, line=line)

    def date_arithmetic(self, op, left, right, line):
        left_is_date = isinstance(left, datetime.datetime)
        right_is_date = isinstance(right, datetime.datetime)

        if left_is_date and right_is_date:
            if op != "-":
                raise errors.value_error("cannot %s two dates" % op, line)
            delta = left - right
            return normalize_number(
                ORACLE_NUMBER.add(Decimal(delta.days),
                                  ORACLE_NUMBER.divide(Decimal(delta.seconds),
                                                       Decimal(86400))))

        if left_is_date:
            days = to_decimal(right, line)
            if days is None:
                return None
            offset = datetime.timedelta(days=float(days))
            if op == "+":
                return left + offset
            if op == "-":
                return left - offset
            raise errors.value_error("cannot %s a date and a number" % op, line)

        if op == "+":
            days = to_decimal(left, line)
            return right + datetime.timedelta(days=float(days))
        raise errors.value_error("cannot %s a number and a date" % op, line)

    def compare(self, op, left, right, line):
        ordering = self.order(left, right, line)
        return {
            "=": ordering == 0, "<>": ordering != 0, "<": ordering < 0,
            ">": ordering > 0, "<=": ordering <= 0, ">=": ordering >= 0,
        }[op]

    def order(self, left, right, line):
        """Return -1/0/1, applying Oracle's implicit comparison conversions."""
        if isinstance(left, bool) or isinstance(right, bool):
            if isinstance(left, bool) and isinstance(right, bool):
                return (left > right) - (left < right)
            raise errors.value_error("cannot compare BOOLEAN with a non-BOOLEAN", line)
        if isinstance(left, datetime.datetime) or isinstance(right, datetime.datetime):
            a, b = bi._date(left), bi._date(right)
            return (a > b) - (a < b)
        if is_number(left) and is_number(right):
            a, b = to_decimal(left, line), to_decimal(right, line)
            return (a > b) - (a < b)
        if is_number(left) or is_number(right):
            # A number compared with a string converts the string, as Oracle does.
            a, b = to_decimal(left, line), to_decimal(right, line)
            return (a > b) - (a < b)
        a, b = bi._str(left), bi._str(right)
        return (a > b) - (a < b)

    def equal(self, left, right):
        if left is None or right is None:
            return False
        return self.order(left, right, None) == 0

    def ex_between(self, node, scope):
        value = self.evaluate(node.expr, scope)
        low = self.evaluate(node.low, scope)
        high = self.evaluate(node.high, scope)
        if value is None or low is None or high is None:
            return None
        inside = (self.order(value, low, node.line) >= 0
                  and self.order(value, high, node.line) <= 0)
        return not inside if node.negated else inside

    def ex_in(self, node, scope):
        value = self.evaluate(node.expr, scope)
        if value is None:
            return None
        saw_null = False
        for item in node.items:
            candidate = self.evaluate(item, scope)
            if candidate is None:
                saw_null = True
                continue
            if self.order(value, candidate, node.line) == 0:
                return not node.negated
        # NOT IN with a NULL in the list is NULL, never TRUE -- a classic trap.
        if saw_null:
            return None
        return node.negated

    def ex_like(self, node, scope):
        value = self.evaluate(node.expr, scope)
        pattern = self.evaluate(node.pattern, scope)
        if value is None or pattern is None:
            return None
        escape = self.evaluate(node.escape, scope) if node.escape else None
        matched = like_match(bi._str(value), bi._str(pattern),
                             bi._str(escape) if escape else None)
        return not matched if node.negated else matched

    def ex_is_null(self, node, scope):
        value = self.evaluate(node.expr, scope)
        is_null = value is None
        return not is_null if node.negated else is_null

    def _case_matches(self, selector, test, scope):
        """Whether a simple CASE's WHEN takes the selector's value."""
        if not isinstance(test, ast.CaseChoices):
            return self.equal(selector, self.evaluate(test, scope))
        for choice, predicate in zip(test.choices, test.predicates):
            if not predicate:
                if self.equal(selector, self.evaluate(choice, scope)):
                    return True
                continue
            stack = self.__dict__.setdefault("_case_selectors", [])
            stack.append(selector)
            try:
                if self.truthy(self.evaluate(choice, scope)):
                    return True
            finally:
                stack.pop()
        return False

    def ex_case_selector(self, node, scope):
        return self._case_selectors[-1]

    def ex_case(self, node, scope):
        if node.selector is not None:
            selector = self.evaluate(node.selector, scope)
            for test, result in node.whens:
                if self._case_matches(selector, test, scope):
                    return self.evaluate(result, scope)
        else:
            for test, result in node.whens:
                if self.truthy(self.evaluate(test, scope)):
                    return self.evaluate(result, scope)
        return self.evaluate(node.else_expr, scope) if node.else_expr else None

    def ex_scalar_subquery(self, node, scope):
        prepared, params = self.engine.prepare(node.sql, self.make_resolver(scope))
        result = self.engine.execute(prepared, params, fetch=True)
        if not result.rows:
            return None
        if len(result.rows) > 1:
            raise errors.too_many_rows(node.line)
        return result.rows[0][0]

    def ex_conversion(self, node, scope):
        """TO_NUMBER / TO_DATE / CAST ... DEFAULT d ON CONVERSION ERROR, and
        VALIDATE_CONVERSION, with Oracle's rules: NULL converts to NULL (and validates as 1),
        and the default is converted only when it is needed -- in PL/SQL; SQL converts it
        up front (sql_engine.rewrite_conversion_errors)."""
        from . import builtins as _builtins
        value = self.evaluate(node.expr, scope)
        extra = [self.evaluate(a, scope) for a in node.args]
        convert_name = "TO_NUMBER" if node.kind == "number" else "TO_DATE"

        def convert(v):
            result = _builtins.BUILTINS[convert_name]([v] + extra)
            if node.function == "CAST":
                result = self.resolve_type(node.datatype, scope).coerce(result, node.line)
            return result

        if node.function == "VALIDATE_CONVERSION":
            if isinstance(value, (datetime.datetime, datetime.date)) and node.kind == "date":
                return Decimal(1)
            if value is None or value == "":
                return Decimal(1)
            try:
                convert(value)
            except PlsqlError:
                return Decimal(0)
            return Decimal(1)
        if value is None or value == "":
            return None
        try:
            return convert(value)
        except PlsqlError:
            default = self.evaluate(node.default, scope)
            return None if default is None else convert(default)

    def ex_cast(self, node, scope):
        value = self.evaluate(node.expr, scope)
        return self.resolve_type(node.datatype, scope).coerce(value, node.line)

    # -- truthiness ---------------------------------------------------------

    def truthy(self, value):
        """For IF / WHILE: only TRUE proceeds; NULL and FALSE do not."""
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        raise errors.value_error(
            "a condition must be BOOLEAN, not %s" % type(value).__name__)

    def truthy_strict(self, value, line=None):
        if isinstance(value, bool):
            return value
        raise errors.value_error(
            "a condition must be BOOLEAN, not %s" % type(value).__name__, line)

    def to_int(self, value, line=None):
        if value is None:
            return None
        return int(to_decimal(value, line))

    # ==================================================================
    # Name resolution
    # ==================================================================

    def resolve_value(self, parts, scope, line):
        """Read the value named by a dotted path."""
        if parts[0].startswith(":"):
            head = parts[0][1:]
            # A qualified colon-prefixed name (``:BLOCK.ITEM``) is Oracle
            # Forms' host bind: it always resolves against form-item
            # bindings, never a PL/SQL local. Trigger code in the wild
            # declares local variables with the same name as a form
            # block and expects the ``:BLOCK`` reference to still hit
            # the block (rep_pur's WEB.SHOW_DOCUMENT trigger opens
            # ``DECLARE report VARCHAR2(2000); BEGIN report := ... ||
            # :REPORT.START_DATE || ...;`` — without this the local
            # ``report`` shadows the block and ORA-06530 fires). A bare
            # ``:X`` (no dots) stays scope-aware so dynamic-block
            # placeholders and SQL*Plus ``VARIABLE`` binds keep working.
            if len(parts) > 1:
                variable = (self.globals.lookup_variable(head)
                            or scope.lookup_variable(head))
            else:
                variable = self.colon_item(head) or scope.lookup_variable(head)
            if variable is None and self.bind_fallback is not None:
                variable = self.bind_fallback(head)
            if variable is None:
                raise PlsqlError(-1008, "not all variables bound (%s)" % parts[0],
                                 line=line)
            # Walk the rest of the path, as the unprefixed branch below does.
            # A host variable holding a record has fields like any other, and
            # returning the record itself for ":rec.field" silently yields the
            # wrong value rather than an error.
            value = variable.value
            for name in parts[1:]:
                value = self.read_member(value, name, line)
            return value

        head = parts[0]

        variable = scope.lookup_variable(head)
        if variable is None and len(parts) > 1:
            # proc_name.param / block_label.var, as in make_resolver.
            owner = self._labelled_scope(scope, head)
            if owner is not None:
                variable = owner.lookup_variable(parts[1])
                if variable is not None:
                    parts = parts[1:]
        if variable is not None:
            value = variable.value
            for name in parts[1:]:
                value = self.read_member(value, name, line)
            return value

        if len(parts) > 1:
            package = self.get_package(head, required=False, line=line)
            if package is not None:
                return self.read_package_member(package, parts[1:], scope, line)

        # A parameterless function: user-defined, supplied, or built-in.
        result, found = self.try_call_by_name(parts, [], scope, line,
                                              as_statement=False)
        if found:
            return result

        # A supplied package constant -- DBMS_SQL.NATIVE and the like.
        qualified = ".".join(parts).upper()
        if qualified in packages.SUPPLIED_CONSTANTS:
            return packages.SUPPLIED_CONSTANTS[qualified]

        value, found = self.try_sequence_value(parts, line)
        if found:
            return value

        # A cursor used bare (only legal as FOR ... IN cur, handled elsewhere).
        raise PlsqlError(-6550, "identifier '%s' must be declared"
                         % qualified, line=line)

    def try_sequence_value(self, parts, line):
        """``seq.NEXTVAL`` / ``seq.CURRVAL`` used as a PL/SQL expression.

        Oracle has allowed this outside SQL since 11g, and Forms code assigns
        a generated key that way far more often than it selects one.  The
        value comes from the same query the SQL path would run, so both
        spellings share one implementation and one set of rules.
        """
        if len(parts) < 2 or parts[-1].upper() not in ("NEXTVAL", "CURRVAL"):
            return None, False
        # Everything before the attribute is the sequence's name, schema and
        # all: hr.emp_seq.NEXTVAL names the sequence HR.EMP_SEQ.
        name = ".".join(parts[:-1])
        if not self.engine.sequence_exists(name):
            return None, False
        # Written in the engines' spelling rather than Oracle's: this query
        # is built here, so it never passes the rewriter that would translate
        # it.
        call = "%s('%s')" % (parts[-1].lower(), name.replace("'", "''"))
        result = self.engine.execute("SELECT %s FROM dual" % call, fetch=True)
        return (result.rows[0][0] if result.rows else None), True

    def read_package_member(self, package, parts, scope, line):
        name = parts[0]
        variable = package.scope.variables.get(name.upper())
        if variable is not None:
            value = variable.value
            for extra in parts[1:]:
                value = self.read_member(value, extra, line)
            return value
        overloads = package.scope.subprograms.get(name.upper())
        if overloads:
            return self.call_subprogram(overloads[0], [], scope, line)
        raise PlsqlError(-6550, "'%s' is not a component of package '%s'"
                         % (name.upper(), package.name), line=line)

    def read_member(self, base, name, line):
        """Field of a record, or a no-argument collection method."""
        if isinstance(base, JsonElement):
            value, found = json_types.call_method(base, name, [])
            if found:
                return value
            raise PlsqlError(-6550, "PLS-00302: component '%s' must be declared" % name.upper(),
                             line=line)
        if isinstance(base, RecordValue):
            return base.get(name, line)
        if isinstance(base, CollectionValue):
            return self.collection_method(base, name, [], None, line)
        if isinstance(base, dict):
            # A supplied-type opaque record (UTL_HTTP.REQ / RESP and the
            # like).  Keys are uppercased by the supplied-package code so
            # ``resp.status_code`` matches ``resp.STATUS_CODE``.
            key = name.upper()
            if key in base:
                return base[key]
            if isinstance(base, ObjectValue):
                value, found = self.call_object_method(base, key, [], self.globals, line)
                if found:
                    return value
            raise PlsqlError(-6550, "'%s' is not a component of this value"
                             % key, line=line)
        if base is None:
            raise errors.predefined("ACCESS_INTO_NULL", line=line)
        raise PlsqlError(-6550, "'%s' is not a component of this value"
                         % name.upper(), line=line)

    def read_attribute(self, parts, attr, scope, line):
        if len(parts) == 1 and parts[0].upper() == "SQL":
            return self.implicit_cursor.attribute(attr, line)
        cursor = self.resolve_cursor_variable(parts, scope, line)
        return cursor.attribute(attr, line)

    def collection_method(self, collection, name, args, scope, line):
        name = name.upper()
        if collection is None:
            if name == "COUNT":
                raise errors.predefined("COLLECTION_IS_NULL", line=line)
            raise errors.predefined("COLLECTION_IS_NULL", line=line)
        if not isinstance(collection, CollectionValue):
            raise PlsqlError(-6550, "'%s' applies only to collections" % name,
                             line=line)

        values = [self.evaluate(a, scope) for a in (args or [])] if scope \
            else list(args or [])
        if name in ("NEXT", "PRIOR") and not values:
            raise PlsqlError(-6550, "%s requires a subscript" % name, line=line)
        if name == "EXISTS" and not values:
            raise PlsqlError(-6550, "EXISTS requires a subscript", line=line)

        if name == "COUNT":
            return Decimal(collection.count())
        if name == "FIRST":
            return _as_subscript(collection.first())
        if name == "LAST":
            return _as_subscript(collection.last())
        if name == "LIMIT":
            limit = collection.limit()
            return None if limit is None else Decimal(limit)
        if name == "NEXT":
            return _as_subscript(collection.next_key(_key(values[0])))
        if name == "PRIOR":
            return _as_subscript(collection.prior_key(_key(values[0])))
        if name == "EXISTS":
            return collection.exists(_key(values[0]))
        if name == "DELETE":
            if not values:
                collection.delete()
            elif len(values) == 1:
                collection.delete(_key(values[0]))
            else:
                collection.delete(_key(values[0]), _key(values[1]))
            return None
        if name == "EXTEND":
            count = int(values[0]) if values else 1
            collection.extend(count, _key(values[1]) if len(values) > 1 else None, line)
            return None
        if name == "TRIM":
            collection.trim(int(values[0]) if values else 1, line)
            return None
        raise PlsqlError(-6550, "unknown collection method '%s'" % name, line=line)

    # -- calls --------------------------------------------------------------

    def evaluate_call(self, node, scope, as_statement):
        """A ``Call`` node is a function call, a collection subscript, or a
        collection method -- decided here, where the symbol table is known."""
        if isinstance(node, ast.Ident):
            node = ast.Call(parts=node.parts, args=[], line=node.line)
        if isinstance(node, ast.MethodCall) and as_statement:
            return self.ex_method(node, scope, as_statement=True)
        if not isinstance(node, ast.Call):
            if as_statement:
                raise PlsqlError(-6550, "this expression is not a procedure call",
                                 line=getattr(node, "line", None))
            return self.evaluate(node, scope)

        parts, line = node.parts, node.line

        # A constructor: t_nested(), t_varr(1,2,3), t_rec(1,'x').
        # A variable of the same name would shadow the type, so this comes first
        # only when no variable matches -- checked below.
        if len(parts) == 1 and scope.lookup_variable(parts[0]) is None:
            declared = scope.lookup_type(parts[0])
            if declared is not None:
                return self.construct(declared, node.args, scope, line)

        # A subscript on a collection variable: t(i), or t(i).field via Field.
        variable = scope.lookup_variable(parts[0]) if parts else None
        # A host constant named alone as a statement is a call: Forms has HELP
        # both as a CURSOR_STYLE value and as the built-in a KEY-HELP trigger runs.
        if variable is not None and as_statement and len(parts) == 1 \
                and parts[0].upper() in self.bind_constants:
            variable = None
        if variable is not None:
            return self.index_or_method(variable, parts, node.args, scope, line, as_statement)

        if len(parts) > 1:
            package = self.get_package(parts[0], required=False, line=line)
            if package is not None:
                member = package.scope.variables.get(parts[1].upper())
                if member is not None:
                    # ``pkg.var`` and ``pkg.var.method`` / ``pkg.var(i)``
                    # both land here -- index_or_method picks the right
                    # branch based on parts[1:] length and the value's
                    # kind.
                    return self.index_or_method(member, parts[1:], node.args,
                                                scope, line, as_statement)
                # ``pkg.coll_t(...)``: a constructor of a type the package declares
                declared = package.scope.types.get(parts[1].upper()) if len(parts) == 2 else None
                if declared is not None and not package.scope.subprograms.get(parts[1].upper()):
                    return self.construct(declared, node.args, scope, line)

        result, found = self.try_call_by_name(parts, node.args, scope, line,
                                              as_statement)
        if found:
            return result

        # Collection built-ins -- SET(coll) dedupes while preserving
        # the collection type.  Oracle shipped this with 10g alongside
        # the MULTISET / IS A SET family.
        if len(parts) == 1 and parts[0].upper() == "SET" and len(node.args) == 1:
            from .types import CollectionValue
            arg_expr = (node.args[0].expr if isinstance(node.args[0], ast.NamedArg)
                        else node.args[0])
            value = self.evaluate(arg_expr, scope)
            if value is None:
                return None
            if isinstance(value, CollectionValue):
                deduped = self._dedupe([value.data[k] for k in value.keys()])
                return value.type.instantiate(deduped)
            return self._dedupe(list(value))

        # CARDINALITY(coll): its number of elements; NULL for a NULL collection.
        # (Oracle's documentation says NULL for an empty one too; 26ai says 0.)
        if len(parts) == 1 and parts[0].upper() == "CARDINALITY" and len(node.args) == 1:
            from .types import CollectionValue
            arg_expr = (node.args[0].expr if isinstance(node.args[0], ast.NamedArg)
                        else node.args[0])
            value = self.evaluate(arg_expr, scope)
            if value is None:
                return None
            count = len(list(value.keys())) if isinstance(value, CollectionValue) else len(value)
            return Decimal(count)

        # Schema-level type constructor: ``strings_nt('a', 'b')`` for a
        # nested table / varray / object type.  The source has been
        # recorded by CREATE TYPE; parse it to decide whether the call
        # builds a CollectionValue (TABLE / VARRAY) or an OBJECT dict,
        # then populate it with the positional arguments.
        if len(parts) == 1:
            source = self.schema_type_source(parts[0])
            constructed = self._user_constructor(parts[0], source, node.args, scope, line) \
                if source is not None else None
            if constructed is not None:
                return constructed
            shape = object_types.collection_shape(source) if source is not None else None
            if shape is not None and any(isinstance(a, (ast.IndexedArg, ast.IteratorChoice))
                                         for a in node.args):
                from .types import CollectionType, AnyType
                return self._qualified_collection(
                    CollectionType(name=parts[0].upper(), kind=shape["kind"], element_type=AnyType(),
                                   limit=shape["limit"]), node.args, scope, line)
            if source is not None:
                values = [
                    self.evaluate(a.expr if isinstance(a, ast.NamedArg) else a,
                                  scope)
                    for a in node.args]
                shape = object_types.collection_shape(source)
                if shape is not None:
                    from .types import CollectionType, AnyType
                    coll_type = CollectionType(
                        name=parts[0].upper(),
                        kind=shape["kind"],
                        element_type=AnyType(),
                        limit=shape["limit"])
                    return coll_type.instantiate(values)
                attrs = object_types.attributes(source)
                if attrs is not None:
                    if len(values) != len(attrs):
                        raise PlsqlError(-6550, "PLS-00306: wrong number or types of arguments in call to '%s'"
                                         % parts[0].upper(), line=line)
                    out = ObjectValue(parts[0])
                    for (attr_name, _attr_type), value in zip(attrs, values):
                        out[attr_name.upper()] = value
                    return out
                return list(values)

        # Nothing here knows the name. On Oracle it may well be a package the
        # customer has had in the database for twenty years -- the reason to
        # run against Oracle at all -- so ask the server before giving up.
        stored = self._call_stored_in_database(parts, node.args, scope, line)
        if stored is not _NOT_IN_DATABASE:
            return stored
        raise PlsqlError(-6550, "identifier '%s' must be declared"
                         % ".".join(parts).upper(), line=line)

    def _call_stored_in_database(self, parts, args, scope, line):
        """Call a program unit that lives in the database, or say it is not there.

        Only on a backend that is Oracle: everywhere else an unknown name is
        a mistake, and turning it into a database round trip would hide it.
        """
        engine = getattr(self, "engine", None)
        adapter = getattr(engine, "adapter", None)
        if adapter is None or not getattr(adapter, "native_oracle", False):
            return _NOT_IN_DATABASE
        name = ".".join(p.upper() for p in parts)
        if not self._stored_unit_exists(name):
            return _NOT_IN_DATABASE
        values = [self.evaluate(a.expr if isinstance(a, ast.NamedArg) else a, scope)
                  for a in args]
        try:
            return adapter.call_stored(engine, name, values, as_function=True)
        except Exception as exc:
            raise PlsqlError(-6550, "calling %s in the database: %s" % (name, exc),
                             line=line) from None

    def _stored_unit_exists(self, name):
        """Does Oracle have this package or unit? Asked once per name."""
        cache = getattr(self, "_db_unit_cache", None)
        if cache is None:
            cache = self._db_unit_cache = {}
        if name in cache:
            return cache[name]
        parts = name.split(".")
        head = parts[-2] if len(parts) > 1 else parts[-1]
        found = False
        try:
            result = self.engine.execute(
                "SELECT 1 FROM all_objects WHERE object_name = ?"
                "   AND object_type IN ('PACKAGE', 'FUNCTION', 'PROCEDURE')"
                " FETCH FIRST 1 ROWS ONLY",
                [head.upper()], fetch=True, internal=True)
            found = bool(result and result.rows)
        except Exception:
            found = False
        cache[name] = found
        return found

    def _json_method(self, element, name, args, scope, line):
        """A method of a JSON_ELEMENT_T / JSON_OBJECT_T / JSON_ARRAY_T value."""
        values = [self.evaluate(a.expr if isinstance(a, ast.NamedArg) else a, scope) for a in args]
        result, found = json_types.call_method(element, name, values)
        if not found:
            raise PlsqlError(-6550, "PLS-00302: component '%s' must be declared" % name.upper(),
                             line=line)
        return result

    def _object_methods(self, type_name):
        """The compiled methods of a schema-level object type, or None."""
        key = str(type_name).upper().strip('"')
        if key not in self._type_methods:
            spec = self.schema_type_source(key)
            body = self.catalog.load(key, "TYPE BODY") if spec is not None else None
            self._type_methods[key] = (object_methods.compile_methods(self, key, spec, body)
                                       if body else None)
        return self._type_methods[key]

    def call_object_method(self, obj, name, args, scope, line, as_statement=None):
        """(result, True) for a MEMBER method of ``obj``'s type, else (None, False)."""
        methods = self._object_methods(obj.type_name)
        overloads = methods.overloads(object_methods.MEMBER, name) if methods else []
        if not overloads:
            return None, False
        chosen = self.choose_overload(overloads, args, scope, as_statement, self._call_kind)
        return self.call_subprogram(chosen, args, scope, line, bool(as_statement),
                                    bound=methods.bound(obj)), True

    def _user_constructor(self, type_name, source, args, scope, line):
        """A user-defined constructor's object, when the type has one that
        takes these arguments; Oracle prefers it to the attribute one."""
        attrs = object_types.attributes(source)
        methods = self._object_methods(type_name) if attrs is not None else None
        if methods is None:
            return None
        candidates = object_methods.fitting(
            methods.overloads(object_methods.CONSTRUCTOR, type_name.split(".")[-1]), len(args))
        if not candidates:
            return None
        chosen = self.choose_overload(candidates, args, scope, False, self._call_kind)
        obj = ObjectValue(type_name, {name: None for name, _ in attrs})
        self.call_subprogram(chosen, args, scope, line, False, bound=methods.bound(obj))
        return obj

    def construct(self, declared, args, scope, line):
        """Evaluate a type constructor call.

        A collection constructor builds and fills the collection; a record
        constructor fills its fields positionally.
        """
        if isinstance(declared, CollectionType) and any(
                isinstance(a, (ast.IndexedArg, ast.IteratorChoice, ast.NamedArg)) for a in args):
            return self._qualified_collection(declared, args, scope, line)
        if isinstance(declared, RecordType) and any(isinstance(a, ast.NamedArg) for a in args):
            # r_t(b => 'x', a => 1): by name, in any order (18c)
            record = RecordValue(declared)
            for position, arg in enumerate(args):
                if isinstance(arg, ast.NamedArg):
                    index = declared.index.get(arg.name.upper())
                    if index is None:
                        raise PlsqlError(-6550, "PLS-00302: component '%s' must be declared"
                                         % arg.name.upper(), line=line)
                    value = self.evaluate(arg.expr, scope)
                else:
                    index, value = position, self.evaluate(arg, scope)
                record.values[index] = declared.fields[index][1].coerce(value, line)
            return record
        values = [self.evaluate(a.expr if isinstance(a, ast.NamedArg) else a, scope)
                  for a in args]
        if isinstance(declared, CollectionType):
            return declared.instantiate(values)
        if isinstance(declared, RecordType):
            if len(values) > len(declared.fields):
                raise PlsqlError(-6553, "too many values for '%s'" % declared.name,
                                 line=line)
            record = RecordValue(declared)
            for index, value in enumerate(values):
                record.values[index] = declared.fields[index][1].coerce(value, line)
            return record
        raise PlsqlError(-6550, "'%s' cannot be constructed" % declared.name,
                         line=line)

    def _qualified_collection(self, declared, args, scope, line):
        """A collection built from 18c/21c choices: ``key => value`` (a name
        before => is an index too, for a collection), positional values, and
        iterator choices -- ``FOR i IN ... => v`` keyed by the iterand,
        ``INDEX k`` keyed by k, ``SEQUENCE`` appended."""
        pairs = []                                        # [(key or None for "next", value)]
        for arg in args:
            if isinstance(arg, ast.IteratorChoice):
                for body_scope in self.iterate(arg.loop, scope):
                    value = self.evaluate(arg.expr, body_scope)
                    if arg.sequence:
                        pairs.append((None, value))
                    elif arg.index is not None:
                        pairs.append((self.evaluate(arg.index, body_scope), value))
                    else:
                        pairs.append((body_scope.lookup_variable(arg.loop.var).value, value))
            elif isinstance(arg, ast.IndexedArg):
                pairs.append((self.evaluate(arg.key, scope), self.evaluate(arg.expr, scope)))
            elif isinstance(arg, ast.NamedArg):
                key = self.evaluate(ast.Ident(parts=[arg.name], line=line), scope)
                pairs.append((key, self.evaluate(arg.expr, scope)))
            else:
                pairs.append((None, self.evaluate(arg, scope)))
        if declared.kind == "ASSOC":
            collection = declared.instantiate([])
            for key, value in pairs:
                if key is None:
                    last = collection.last()
                    key = (last if last is not None else 0) + 1
                collection.set(_key(key), value, line)
            return collection
        # a nested table or VARRAY is dense: its elements in index order
        keyed, position = {}, 0
        for key, value in pairs:
            if key is None:
                position = (max(keyed) if keyed else 0) + 1
                key = position
            keyed[int(to_decimal(key, line))] = value
        if keyed and sorted(keyed) != list(range(1, len(keyed) + 1)):
            raise PlsqlError(-6533, "Subscript beyond count: a qualified expression for %s must "
                             "give indexes 1 .. n" % declared.name, line=line)
        return declared.instantiate([keyed[k] for k in sorted(keyed)])

    def index_or_method(self, variable, parts, args, scope, line, as_statement=None):
        value = variable.value
        if len(parts) == 1 and parts[0].upper() == "UPDATING" and len(args) == 1 \
                and isinstance(value, bool):
            # UPDATING('COL') in a trigger: an UPDATE whose SET list names
            # the column.  A SET list that could not be read counts every
            # column as named.
            if not value:
                return False
            column = str(self.evaluate(args[0], scope) or "").strip().strip('"').upper()
            found = scope.lookup_variable("\x00UPDATING_COLUMNS")
            columns = getattr(found, "value", None) if found is not None else None
            return True if columns is None else column in columns
        # Walk any intermediate record fields: rec.items(3)
        for name in parts[1:-1]:
            value = self.read_member(value, name, line)
        if len(parts) > 1:
            last = parts[-1]
            if isinstance(value, CollectionValue) and last.upper() in _COLLECTION_METHODS:
                return self.collection_method(value, last, args, scope, line)
            if isinstance(value, ObjectValue) and last.upper() not in value:
                result, found = self.call_object_method(value, last, args, scope, line, as_statement)
                if found:
                    return result
            if isinstance(value, JsonElement):
                return self._json_method(value, last, args, scope, line)
            value = self.read_member(value, last, line)

        if isinstance(value, CollectionValue):
            if len(args) != 1:
                raise PlsqlError(-6550, "a collection subscript takes one value",
                                 line=line)
            return value.get(_key(self.evaluate(args[0], scope)), line)
        if isinstance(value, str) and args:
            raise PlsqlError(-6550, "'%s' is not a collection or function"
                             % parts[0].upper(), line=line)
        if value is None:
            raise errors.predefined("COLLECTION_IS_NULL", line=line)
        raise PlsqlError(-6550, "'%s' cannot be called or subscripted"
                         % ".".join(parts).upper(), line=line)

    def _call_kind(self, parts, scope):
        """The kind ('char', 'number', 'date') a function call returns, when every
        function of that name returns the same kind; else None.  Never raises."""
        try:
            if len(parts) == 1:
                overloads = self.lookup_unqualified_subprogram(scope, parts[0])
            elif len(parts) == 2:
                package = self.get_package(parts[0], required=False)
                overloads = package.scope.subprograms.get(parts[1].upper(), []) if package else []
            else:
                return None
            kinds = {_declared_kind(getattr(getattr(s, "decl", s), "return_type", None))
                     for s in overloads if s.is_function}
        except Exception:
            return None
        return kinds.pop() if len(kinds) == 1 else None

    def try_call_by_name(self, parts, args, scope, line, as_statement):
        """Try user subprograms, then package members, then supplied, then
        built-ins.  Returns ``(value, found)``."""
        qualified = ".".join(p.upper() for p in parts)

        if len(parts) == 1:
            overloads = self.lookup_unqualified_subprogram(scope, parts[0])
            chosen = self.choose_overload(overloads, args, scope, as_statement, self._call_kind)
            if chosen is not None:
                return self.call_subprogram(chosen, args, scope, line,
                                            as_statement), True
            # a synonym for a procedure or function (CREATE SYNONYM x FOR owner.proc)
            target = self._unit_synonym(parts[0])
            if target is not None:
                return self.try_call_by_name(target.split("."), args, scope, line, as_statement)

        if len(parts) >= 2:
            # All but the last part names the package, so "hr.pkg.proc" finds
            # a package called HR.PKG the same way "pkg.proc" finds PKG.
            package = self.get_package(".".join(parts[:-1]), required=False,
                                       line=line)
            if package is not None:
                overloads = package.scope.subprograms.get(parts[-1].upper(), [])
                chosen = self.choose_overload(overloads, args, scope, as_statement, self._call_kind)
                if chosen is not None:
                    return self.call_subprogram(chosen, args, scope, line,
                                                as_statement), True

            # Otherwise the whole thing is one name: a standalone unit stored
            # as HR.GREET, since its schema is part of what it is called.
            overloads = scope.lookup_subprograms(qualified)
            if not overloads:
                overloads = self.load_stored_subprogram(qualified)
            chosen = self.choose_overload(overloads, args, scope, as_statement, self._call_kind)
            if chosen is not None:
                return self.call_subprogram(chosen, args, scope, line,
                                            as_statement), True

            # SCHEMA.PROC / SCHEMA.PKG.PROC with the session's own schema: a
            # unit created without one belongs to it (see _find_subprogram).
            # Or with a schema that owns the bare unit (catalog owner column).
            if len(parts) == 2 and self._owns(parts[0], parts[1]):
                # APP.F for the F stored bare that APP owns: that one, not
                # whichever F the calling schema would find by name
                bare = parts[1].strip('"').upper()
                overloads = self.globals.subprograms.get(bare) or self.load_stored_subprogram(bare)
                chosen = self.choose_overload(overloads or [], args, scope, as_statement, self._call_kind)
                if chosen is not None:
                    return self.call_subprogram(chosen, args, scope, line, as_statement), True
            if parts[0].upper() == self._current_user_upper() or self._owns(parts[0], parts[1]):
                return self.try_call_by_name(parts[1:], args, scope, line,
                                             as_statement)

        if len(parts) == 2 and self.schema_type_source(parts[0]) is not None:
            methods = self._object_methods(parts[0])
            overloads = methods.overloads(object_methods.STATIC, parts[1]) if methods else []
            if overloads:
                chosen = self.choose_overload(overloads, args, scope, as_statement, self._call_kind)
                return self.call_subprogram(chosen, args, scope, line, as_statement,
                                            bound=methods.bound(None)), True

        supplied = packages.SUPPLIED.get(qualified)
        if supplied is not None:
            return self.call_supplied(qualified, supplied, args, scope, line,
                                      as_statement), True

        # STANDARD is the package Oracle's built-ins live in: STANDARD.COMMIT
        # is COMMIT, STANDARD.TO_CHAR is TO_CHAR -- Forms code writes
        # STANDARD.COMMIT to reach the database's COMMIT past the form's own.
        if len(parts) >= 2 and parts[0].upper() == "STANDARD":
            if [p.upper() for p in parts[1:]] == ["COMMIT"]:
                self.engine.commit()
                return None, True
            return self.try_call_by_name(parts[1:], args, scope, line, as_statement)

        if len(parts) == 1:
            builtin = bi.BUILTINS.get(parts[0].upper())
            if builtin is not None:
                if as_statement:
                    raise PlsqlError(
                        -221, "'%s' is a function; call it in an expression"
                        % parts[0].upper(), line=line)
                values = [self.evaluate(a.expr if isinstance(a, ast.NamedArg) else a,
                                        scope) for a in args]
                try:
                    return builtin(values), True
                except IndexError:
                    raise PlsqlError(
                        -6553, "wrong number of arguments to '%s'"
                        % parts[0].upper(), line=line) from None

        return None, False

    def call_supplied(self, qualified, func, args, scope, line, as_statement):
        is_function = qualified in packages.FUNCTIONS
        if is_function and as_statement and qualified != "RAISE_APPLICATION_ERROR" \
                and qualified not in packages.ALSO_PROCEDURES:
            raise PlsqlError(-221, "'%s' is a function; call it in an expression"
                             % qualified, line=line)
        if not is_function and not as_statement:
            raise PlsqlError(-221, "'%s' is a procedure; it cannot be used in an "
                             "expression" % qualified, line=line)

        # Re-order named arguments into the declared positional slot
        # when the supplied function has a param list attached.  Oracle
        # allows ``UTL_MAIL.SEND(sender => 'a', recipients => 'b', ...)``
        # with any arg skipped; without the remap, named args evaluate
        # in call order and land at the wrong parameter index.
        params = packages.SUPPLIED_PARAMS.get(qualified)
        if params is not None and any(isinstance(a, ast.NamedArg) for a in args):
            positional = []
            named = {}
            for a in args:
                if isinstance(a, ast.NamedArg):
                    named[a.name.upper()] = a.expr
                else:
                    positional.append(a)
            ordered = list(positional) + [None] * (len(params) - len(positional))
            for pos, name in enumerate(params):
                if name.upper() in named and pos >= len(positional):
                    ordered[pos] = named.pop(name.upper())
                elif name.upper() in named and pos < len(positional):
                    # A name that was also supplied positionally: Oracle
                    # calls this "argument duplicated".
                    raise PlsqlError(
                        -6550, "'%s' got multiple values for parameter '%s'"
                        % (qualified, name), line=line)
            if named:
                leftover = next(iter(named))
                raise PlsqlError(
                    -6550, "'%s' has no parameter named '%s'"
                    % (qualified, leftover), line=line)
            # Trim trailing Nones that correspond to parameters the
            # caller omitted so the supplied function reads
            # ``len(args)`` as the number of args the caller actually
            # supplied (named or positional).
            while ordered and ordered[-1] is None:
                ordered.pop()
            args = ordered

        bindings = [self.resolve_target_safe(a, scope) for a in args]
        defaults = packages.SUPPLIED_DEFAULTS.get(qualified)
        values = []
        for position, (arg, binding) in enumerate(zip(args, bindings)):
            if arg is None and defaults and params is not None and position < len(params):
                # a parameter named notation skipped: its default, not NULL
                values.append(defaults.get(params[position].upper()))
                continue
            expression = arg.expr if isinstance(arg, ast.NamedArg) else arg
            values.append(binding.get() if binding is not None
                          else self.evaluate(expression, scope))

        result = func(self, values)

        # A supplied procedure with OUT parameters signals them this way; a
        # function with OUT parameters (HTP.GET_LINE) adds its "__return__".
        if isinstance(result, dict) and "__out__" in result:
            for position, value in result["__out__"].items():
                if position < len(bindings) and bindings[position] is not None:
                    bindings[position].set(value)
            return result.get("__return__")
        return result

    def resolve_target_safe(self, node, scope):
        """A binding for ``node`` if it could be an OUT target, else None."""
        expression = node.expr if isinstance(node, ast.NamedArg) else node
        if not isinstance(expression, (ast.Ident, ast.Call, ast.Field)):
            return None
        try:
            return self.resolve_target(expression, scope)
        except Exception:
            # Speculative: if it will not resolve as a target it is simply an
            # ordinary input expression, and evaluating it is the caller's job.
            return None

    @staticmethod
    def choose_overload(overloads, args, scope=None, as_statement=None, resolver=None):
        """Pick an overload by argument count, then by argument kind.

        Of the overloads the count fits, the one whose parameters best match
        what the call site shows -- a string or number literal, a variable of
        a declared type -- wins: f('x') reaches f(p VARCHAR2), not f(p NUMBER).
        An argument whose kind cannot be told (an expression, a column) counts
        for neither, so with nothing to go on the first fitting one is taken,
        as before.
        """
        candidates = [s for s in overloads if s.body is not None] or list(overloads)
        if not candidates:
            return None
        if as_statement is not None:
            # a call statement reaches the procedure of a name that is both, an
            # expression the function (OWA_PATTERN.CHANGE)
            candidates = [s for s in candidates if bool(s.is_function) != as_statement] or candidates
        if len(candidates) == 1:
            return candidates[0]
        supplied = len(args)
        fitting = [s for s in candidates
                   if sum(1 for p in s.params if p.default is None) <= supplied
                   <= len(s.params)]
        if not fitting:
            return candidates[0]
        if len(fitting) == 1:
            return fitting[0]
        kinds = [Interpreter._argument_kind(a, scope, resolver) for a in args]

        def score(subprogram):
            total = 0
            for kind, param in zip(kinds, subprogram.params):
                datatype = getattr(param, "datatype", None)
                if kind and kind.startswith("composite:"):
                    # a record or collection reaches a parameter of its own type
                    total += 1 if _composite_kind(datatype) == kind else -1
                    continue
                wanted = _declared_kind(datatype)
                if kind and wanted:
                    total += 1 if kind == wanted else -1
            return total
        best = max(score(s) for s in fitting)
        return next(s for s in fitting if score(s) == best)

    @staticmethod
    def _argument_kind(arg, scope, resolver=None):
        """'char', 'number', 'date' or None for a call's argument node.  With a
        resolver (Interpreter._call_kind), a function call's argument is the kind
        the function returns."""
        if isinstance(arg, ast.NamedArg):
            arg = arg.expr
        if isinstance(arg, ast.Call) and resolver is not None:
            return resolver(arg.parts, scope)
        if isinstance(arg, ast.Ident) and len(arg.parts) == 2 and resolver is not None \
                and scope is not None and scope.lookup_variable(arg.parts[0]) is None:
            return resolver(arg.parts, scope)            # pkg.fn, called with no arguments
        if isinstance(arg, ast.Literal):
            return {"STRING": "char", "NUMBER": "number"}.get(arg.type_hint or "")
        if isinstance(arg, ast.Ident) and len(arg.parts) == 1 and scope is not None:
            try:
                variable = scope.lookup_variable(arg.parts[0])
            except Exception:
                variable = None
            declared = getattr(variable, "type", None)
            kind = type(declared).__name__
            if kind in ("RecordType", "CollectionType") and getattr(declared, "name", None):
                return "composite:" + declared.name.upper().split(".")[-1]
            return {"StringType": "char", "NumberType": "number",
                    "IntegerType": "number", "DateType": "date"}.get(kind)
        return None

    # ==================================================================
    # Assignment targets
    # ==================================================================

    def resolve_target(self, node, scope):
        kind = type(node).__name__

        if kind == "Ident":
            return self.target_from_parts(node.parts, None, scope, node.line)

        if kind == "Call":
            return self.target_from_parts(node.parts, node.args, scope, node.line)

        if kind == "Field":
            base_binding = self.resolve_target(node.base, scope)
            name = node.name

            def get(binding=base_binding, name=name, line=node.line):
                return self.read_member(binding.get(), name, line)

            def set_(value, binding=base_binding, name=name, line=node.line):
                owner = binding.ensure()
                if not isinstance(owner, RecordValue):
                    raise errors.predefined("ACCESS_INTO_NULL", line=line)
                owner.set(name, value, line)

            return Binding(get, set_, node.name)

        raise PlsqlError(-6550, "this expression cannot be assigned to",
                         line=getattr(node, "line", None))

    def target_from_parts(self, parts, args, scope, line):
        colon = parts[0].startswith(":")
        if colon:
            parts = [parts[0][1:]] + list(parts[1:])

        # A qualified colon-prefixed target (``:BLOCK.ITEM``) is a form
        # host bind; local variables of the same name must not shadow
        # it. A bare ``:X`` stays scope-aware for dynamic-SQL and
        # SQL*Plus host binds (see resolve_value for the same split).
        if colon and len(parts) > 1:
            variable = (self.globals.lookup_variable(parts[0])
                        or scope.lookup_variable(parts[0]))
        else:
            variable = (self.colon_item(parts[0]) if colon else None) \
                or scope.lookup_variable(parts[0])
        if variable is None and colon and len(parts) == 1 and self.bind_fallback is not None:
            variable = self.bind_fallback(parts[0])
        owner_parts = parts[1:]

        if variable is None and len(parts) > 1:
            package = self.get_package(parts[0], required=False, line=line)
            if package is not None:
                variable = package.scope.variables.get(parts[1].upper())
                owner_parts = parts[2:]
                if variable is None:
                    raise PlsqlError(
                        -6550, "'%s' is not a variable of package '%s'"
                        % (parts[1].upper(), package.name), line=line)

        if variable is None:
            raise PlsqlError(-6550, "identifier '%s' must be declared"
                             % ".".join(parts).upper(), line=line)

        # t.COUNT, t.NEXT(i) and friends read a collection; they are not slots.
        if len(parts) > 1 and parts[-1].upper() in _COLLECTION_METHODS \
                and isinstance(variable.type, CollectionType):
            raise PlsqlError(-6550, "'%s' cannot be assigned to"
                             % ".".join(parts).upper(), line=line)

        # Walk down to the container that actually holds the slot.
        container_path = list(owner_parts)
        subscript = None
        if args:
            if len(args) != 1:
                raise PlsqlError(-6550, "a collection subscript takes one value",
                                 line=line)
            subscript = self.evaluate(args[0], scope)

        def resolve_container():
            value = variable.value
            for name in container_path:
                value = self.read_member(value, name, line)
            return value

        if subscript is None and not container_path:
            return Binding(lambda: variable.value,
                           lambda value: variable.assign(value, line),
                           variable.name)

        if subscript is None:
            last = container_path[-1]
            prefix = container_path[:-1]

            def get_field():
                value = variable.value
                for name in prefix:
                    value = self.read_member(value, name, line)
                return self.read_member(value, last, line)

            def set_field(new_value):
                value = variable.value
                for name in prefix:
                    value = self.read_member(value, name, line)
                if isinstance(value, ObjectValue):
                    if last.upper() not in value:
                        raise PlsqlError(-6550, "'%s' is not an attribute of %s"
                                         % (last.upper(), value.type_name), line=line)
                    value[last.upper()] = new_value
                    return
                if not isinstance(value, RecordValue):
                    raise errors.predefined("ACCESS_INTO_NULL", line=line)
                value.set(last, new_value, line)

            return Binding(get_field, set_field, ".".join(parts))

        key = _key(subscript)

        def get_element():
            collection = resolve_container()
            if collection is None:
                raise errors.predefined("COLLECTION_IS_NULL", line=line)
            return collection.get(key, line)

        def writable_collection():
            collection = resolve_container()
            if collection is None:
                # An associative array auto-creates; a nested table does not.
                declared = variable.type
                if isinstance(declared, CollectionType) and declared.kind == "ASSOC" \
                        and not container_path:
                    collection = declared.instantiate()
                    variable.value = collection
                else:
                    raise errors.predefined("COLLECTION_IS_NULL", line=line)
            if not isinstance(collection, CollectionValue):
                raise PlsqlError(-6550, "'%s' is not a collection"
                                 % ".".join(parts).upper(), line=line)
            return collection

        def set_element(new_value):
            writable_collection().set(key, new_value, line)

        def ensure_element():
            collection = writable_collection()
            if not collection.exists(key):
                if collection.type.kind != "ASSOC":
                    # Let the collection raise the right subscript error.
                    return collection.get(key, line)
                collection.set(key, collection.type.element_type.default(), line)
            return collection.get(key, line)

        return Binding(get_element, set_element, ".".join(parts), ensure_element)

    def target_type(self, node, scope):
        """The declared type of an assignment target, when it has one."""
        parts = getattr(node, "parts", None)
        if not parts:
            return None
        variable = scope.lookup_variable(parts[0])
        if variable is None and len(parts) > 1:
            package = self.get_package(parts[0], required=False)
            if package is not None:
                variable = package.scope.variables.get(parts[1].upper())
                parts = parts[1:]
        if variable is None:
            return None
        declared = variable.type
        for name in parts[1:]:
            if isinstance(declared, RecordType):
                index = declared.index.get(name.upper())
                declared = declared.fields[index][1] if index is not None else AnyType()
            else:
                return AnyType()
        return declared

    # ==================================================================
    # SQL support
    # ==================================================================

    def _is_zero_arg_function(self, name):
        """Whether ``name`` is a function that can be called with no arguments -- asked
        without calling it, so SQL can call it once per row instead (SQLite)."""
        if not name or "(" in name or "." in name:
            return False
        try:
            subprogram = self._find_subprogram(name)
        except Exception:
            return False
        decl = getattr(subprogram, "decl", None)
        return bool(decl is not None and decl.is_function and decl.body is not None and not any(
            getattr(p, "default", None) is None and getattr(p, "mode", "IN") == "IN" for p in (decl.params or [])))

    def _zero_arg_function_value(self, name, scope):
        """``get_user_id`` (or ``purch.get_user_id``) in SQL with no brackets.

        Oracle lets a statement name a function that takes no arguments
        without calling it -- PURCH's code writes ``VALUES (..., get_user_id)``
        and ``(select get_user_id from dual)``.  The SQL layer asks only
        after ruling out columns, and this comes after PL/SQL variables, so
        the order is Oracle's: column, variable, function.  Evaluated once
        for the statement.
        """
        if not name or "(" in name or self._in_zero_arg_probe:
            return False, None
        try:
            subprogram = self._find_subprogram(name)
        except Exception:
            return False, None
        decl = getattr(subprogram, "decl", None)
        if decl is None or not decl.is_function:
            return False, None
        if any(getattr(p, "default", None) is None
               and getattr(p, "mode", "IN") == "IN" for p in (decl.params or [])):
            return False, None
        self._in_zero_arg_probe = True
        try:
            value = self.call_subprogram(subprogram, [], scope, None)
        except PlsqlError:
            raise
        except Exception:
            return False, None
        finally:
            self._in_zero_arg_probe = False
        return True, self.to_db_param(value)

    @staticmethod
    def _labelled_scope(scope, label):
        """The enclosing scope a subprogram name or block label names."""
        wanted = label.upper()
        while scope is not None and scope.label != wanted:
            scope = scope.parent
        return scope

    def colon_item(self, name):
        """The host's item for a bare ``:NAME`` that is also one of its
        constants, or None -- see ``bind_constants``."""
        if self.bind_fallback is None or str(name).upper() not in self.bind_constants:
            return None
        return self.bind_fallback(name)

    def make_resolver(self, scope):
        """A callable the SQL layer uses to find PL/SQL variables by name."""
        def resolve(name):
            # "coll(expr)": evaluate the subscript here, where the PL/SQL
            # scope is, and hand back the element's value.
            if name.endswith(")") and "(" in name:
                base, _, inner = name.partition("(")
                variable = scope.lookup_variable(base)
                if variable is None or not isinstance(variable.value,
                                                      CollectionValue):
                    return False, None
                try:
                    subscript = Parser(inner[:-1], "<subscript>")
                    key = _key(self.evaluate(subscript.parse_expression(), scope))
                    element = variable.value.get(key)
                except (PlsqlError, PlsqlSyntaxError):
                    return False, None
                if isinstance(element, (RecordValue, CollectionValue)):
                    return True, COMPOSITE
                return True, self.to_db_param(element)

            parts = name.split(".")
            variable = scope.lookup_variable(parts[0])
            if variable is None and len(parts) > 1:
                # proc_name.param or block_label.var: the qualifier names an
                # enclosing subprogram or labelled block, and the variable is
                # looked up from there.
                owner = self._labelled_scope(scope, parts[0])
                if owner is not None:
                    variable = owner.lookup_variable(parts[1])
                    parts = parts[1:]
            if variable is None and len(parts) > 1:
                # pkg.var / schema.pkg.var: a package variable or constant is
                # a bind in static SQL, as it is in Oracle --
                # INSERT ... VALUES (app_pkg.app_id, ...).
                variable, parts = self._package_variable_in_sql(parts)
            if variable is None:
                return False, None

            # Walk record fields, so "rec.col" inside SQL binds the field.
            value = variable.value
            for field in parts[1:]:
                if not isinstance(value, RecordValue):
                    return False, None
                try:
                    value = value.get(field)
                except PlsqlError:
                    return False, None

            if isinstance(value, (RecordValue, CollectionValue, CursorValue)) \
                    or (len(parts) == 1
                        and isinstance(variable.type, (RecordType, CollectionType))):
                # Exists, but has no scalar form to bind.  Reported by the SQL
                # layer as a PL/SQL error rather than left for the database.
                return True, COMPOSITE
            # The declared type goes with it: for a NULL it is the only thing
            # that says what kind of NULL, and on Oracle that is the
            # difference between a row and ORA-00932.  A record field's own
            # type where we walked into one, else the variable's.
            return True, self.to_db_param(
                value, _declared_type_of(variable, parts))
        # Separate from variables on purpose: the SQL layer also asks the
        # resolver "is this a variable?" to police record components, and a
        # function answering yes there would be read as one.
        resolve.collection_rows = lambda text: self._collection_rows(text, scope)
        resolve.function_value = lambda name: self._zero_arg_function_value(name, scope)
        resolve.zero_arg_function = lambda name: self._is_zero_arg_function(name)
        return resolve

    def collection_rows(self, text):
        """TABLE(...) in SQL outside any block: the session's own scope."""
        return self._collection_rows(text, self.globals)

    def _collection_rows(self, text, scope):
        """(columns, rows) of the PL/SQL collection ``text`` names or computes
        -- a variable, a package's, a function's result (a pipelined function's
        rows) -- for TABLE(...) in SQL; None when it is not one.  A record
        element gives a column a field, a scalar one COLUMN_VALUE, as Oracle's."""
        text = (text or "").strip()
        cast = re.match(r"(?is)^CAST\s*\((.*)\s+AS\s+[\w$#.\"]+\s*\)$", text)
        if cast:
            text = cast.group(1).strip()
        head = re.match(r'^([A-Za-z_][\w$#]*)((?:\s*\.\s*[A-Za-z_][\w$#]*)*)\s*(\(?)', text)
        if not head:
            return None
        parts = [head.group(1)] + [p.strip() for p in head.group(2).split(".") if p.strip()]
        known = scope.lookup_variable(parts[0]) is not None or (
            len(parts) > 1 and self._package_variable_in_sql(parts)[0] is not None)
        if not known:
            try:
                subprogram = self._find_subprogram(".".join(parts))
            except Exception:
                subprogram = None
            decl = getattr(subprogram, "decl", subprogram)
            known = bool(getattr(decl, "is_function", False))
        if not known:
            return None
        try:
            parser = Parser(text, "<table>")
            expression = parser.parse_expression()
            if not parser.at_eof():
                return None
        except PlsqlSyntaxError:
            return None
        value = self.evaluate(expression, scope)
        if not isinstance(value, CollectionValue):
            return None
        elements = [value.data[k] for k in value.keys()]
        element_type = value.type.element_type
        if isinstance(element_type, RecordType):
            columns = element_type.field_names()
        elif elements and isinstance(elements[0], RecordValue):
            columns = elements[0].type.field_names()
        else:
            columns = ["COLUMN_VALUE"]
        rows = []
        for element in elements:
            if isinstance(element, RecordValue):
                rows.append([self.to_db_param(v) for v in element.values])
            else:
                rows.append([self.to_db_param(element)])
        return columns, rows

    def _package_variable_in_sql(self, parts):
        """(variable, the parts after it) for PKG.VAR[.field] or
        SCHEMA.PKG.VAR[.field] named in SQL; (None, parts) when no package
        variable answers to the name."""
        for take in (1, 2):
            if len(parts) <= take:
                break
            try:
                package = self.get_package(".".join(parts[:take]), required=False)
            except PlsqlError:
                package = None
            if package is None:
                continue
            member = package.scope.variables.get(parts[take].upper())
            if member is not None:
                return member, parts[take:]
        return None, parts

    def to_db_param(self, value, declared=None):
        """Convert a PL/SQL value into something the driver accepts.

        ``declared`` is the variable's PL/SQL type where the caller knows it.
        It matters only for NULL: a value carries its own type and a driver
        reads it off, but a NULL carries nothing, and Oracle will not accept
        an untyped one in a position where it can see what the type should
        be -- ``NVL(:1, numeric_column)`` is ORA-00932, not NULL. Oracle's
        own PL/SQL gets this right because the declaration is in front of it;
        this passes it the same way.
        """
        if value is None:
            return self.engine.adapter.typed_null(declared)
        if isinstance(value, bool):
            # Postgres and pgLite have a real BOOLEAN type and type-infer
            # bind parameters from the surrounding SQL; CASE WHEN $N expects
            # bool, not smallint.  DuckDB has native bool too.  Only SQLite
            # has no bool, so cast to int there.
            if self.engine.adapter.name == "sqlite":
                return 1 if value else 0
            return value
        if isinstance(value, datetime.datetime):
            return self.engine.adapter.to_datetime_param(value)
        if isinstance(value, Decimal):
            return self.engine.adapter.to_decimal_param(value)
        if isinstance(value, JsonElement):
            return json_types.serialize(value)
        return value

    # ==================================================================
    # Output
    # ==================================================================

    # A host that takes DBMS_SQL.RETURN_RESULT's result sets itself -- a
    # driver's implicit results -- sets this to a callable(columns, rows).
    implicit_result_handler = None

    def return_result(self, columns, rows):
        """A result set DBMS_SQL.RETURN_RESULT hands the client: shown as
        SQL*Plus shows one, or given to implicit_result_handler."""
        if self.implicit_result_handler is not None:
            self.implicit_result_handler(columns, rows)
            return
        self._result_sets = self.__dict__.get("_result_sets", 0) + 1
        self.report("ResultSet #%d" % self._result_sets)
        self.show_query([str(c).upper() for c in columns], rows)

    def show_query(self, columns, rows):
        """A script's query result: its COLUMN NEW_VALUE / OLD_VALUE variables
        set, then shown -- on screen, or with TERMOUT OFF in the spool file
        alone, which is how a SQL*Plus report script writes its report."""
        self._capture_new_values(columns, rows)
        if self.settings.termout:
            self.print_grid(columns, rows)
        elif self._spool_file is not None:
            saved = self.stream
            self.stream = self._spool_file
            try:
                self.print_grid(columns, rows)
            finally:
                self.stream = saved

    def _capture_new_values(self, columns, rows):
        """COLUMN x NEW_VALUE v: v takes x's value from the last row fetched (and
        OLD_VALUE the same); no rows leaves it as it was."""
        if not rows or not self.report_state.columns:
            return
        names = [str(c).upper() for c in columns]
        for definition in self.report_state.columns.values():
            for target in (definition.new_value, definition.old_value):
                if not target or definition.name.upper() not in names:
                    continue
                value = rows[-1][names.index(definition.name.upper())]
                if value is None:
                    text = ""
                elif isinstance(value, (datetime.datetime, datetime.date)) or is_number(value):
                    text = str(StringType(None).coerce(value))
                else:
                    text = str(value).rstrip()
                self.substitutor.define(target, text)

    def print_grid(self, columns, rows, footer=True, use_format=True):
        """Render a result set, honouring the SET options that shape output.

        ``use_format`` is False for the interpreter's own listings -- PRINT,
        SHOW OBJECTS -- which should stay readable even while SQLFORMAT is set
        to CSV for exporting query results.
        """
        if not columns:
            return
        self.flush_pending_output()
        settings = self.settings

        spec = settings.sqlformat if use_format else None
        if spec is not None and spec.name != "default":
            renderers.render(spec.name, columns, rows, self.stream, settings,
                             table=self.last_query_table, args=spec.args)
        elif use_format and self.report_state.active():
            # COLUMN/BREAK/COMPUTE produce a SQL*Plus-shaped report; a subtotal
            # line inside a bordered box would look wrong.
            report_module.render(columns, rows, self.stream, settings,
                                 self.report_state)
        else:
            render_bordered_grid(columns, rows, self.stream, settings)

        if footer and settings.feedback_applies(len(rows)):
            print(_row_feedback(len(rows)), file=self.stream)

    @staticmethod
    def _column_widths(headers, body, linesize, separator_width):
        """Column widths that fit inside LINESIZE, trimming the widest first."""
        widths = [len(h) for h in headers]
        for row in body:
            for index, cell in enumerate(row):
                if index < len(widths):
                    widths[index] = max(widths[index], len(cell))

        # Each column costs its width plus a space either side, and every
        # column is followed by a separator, with one more at the start.
        def total():
            return sum(w + 2 + separator_width for w in widths) + separator_width

        while total() > linesize and max(widths) > 3:
            widest = widths.index(max(widths))
            widths[widest] -= 1
        return widths


# ---------------------------------------------------------------------------
# LIKE
# ---------------------------------------------------------------------------

def render_bordered_grid(columns, rows, stream, settings):
    """The default layout: a bordered table, with PAGESIZE heading repetition."""
    null_text = settings.null
    separator = settings.colsep or "|"

    headers = [str(c) for c in columns]
    body = [[(null_text if v is None
              else report_module.default_text(v, settings)) for v in row]
            for row in rows]
    widths = Interpreter._column_widths(headers, body, settings.linesize,
                                        len(separator))

    show_headings = settings.heading and settings.pagesize != 0
    page = settings.pagesize if settings.pagesize > 0 else 0
    rule = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    def render_row(cells):
        return (separator
                + separator.join(" %s " % c[:w].ljust(w)
                                 for c, w in zip(cells, widths))
                + separator)

    def heading():
        print(rule, file=stream)
        print(render_row(headers), file=stream)
        print(rule, file=stream)

    if show_headings:
        heading()
    else:
        print(rule, file=stream)

    for index, row in enumerate(body):
        if show_headings and page and index and index % page == 0:
            print(rule, file=stream)
            print("", file=stream)
            heading()
        print(render_row(row), file=stream)
    print(rule, file=stream)


def _table_in(sql):
    """The first table a query reads from, for the "insert" SQLFORMAT."""
    match = re.search(r"\bFROM\s+(\"?[A-Za-z_][\w$#]*\"?)", sql, re.IGNORECASE)
    return match.group(1).strip('"') if match else None


# ORA codes translate_error assigns for "object does not exist" conditions.
# A DROP that fails with one of these is a target-missing case the operator
# almost always intended to swallow.  Kept in sync with translate_error.
_NOT_EXIST_CODES = frozenset({
    -942,    # table or view does not exist
    -4043,   # object does not exist (procedure / function)
    -2289,   # sequence does not exist
    -1918,   # user does not exist
    -1919,   # role does not exist
    -1432,   # view does not exist
    -4080,   # trigger does not exist
    -2443,   # cannot drop constraint - nonexistent constraint
})


def _is_drop(sql):
    """True when the statement's leading verb is DROP.

    Skips leading ``-- line comments`` and whitespace so a real script
    that documents each DROP still reads as one.
    """
    head = re.sub(r"^\s*(?:--[^\n]*\n\s*)*", "", sql, count=1)
    return bool(re.match(r"DROP\b", head, re.IGNORECASE))


def _first_words(sql, n=4):
    """First N tokens of a statement -- for a compact log line."""
    head = re.sub(r"^\s*(?:--[^\n]*\n\s*)*", "", sql, count=1)
    return " ".join(head.split()[:n])


# ---------------------------------------------------------------------------
# Row-level trigger helpers
# ---------------------------------------------------------------------------

_RETURNING = re.compile(r"\bRETURNING\b", re.IGNORECASE)

# A dynamic DML's own ``RETURNING <cols> INTO :bind1, :bind2, ...`` tail --
# the shape where OUT binds in USING name the columns the DML returned.
# Matched case-insensitively.  The leading RETURNING and its column list
# stay; only the ``INTO :bind, :bind, ...`` segment is pulled out so the
# engine, which does not know the INTO form, sees a plain RETURNING.
_RETURNING_INTO_TAIL = re.compile(
    r"\bRETURNING\b(.*?)\bINTO\s+(:\w+(?:\s*,\s*:\w+)*)\s*",
    re.IGNORECASE | re.DOTALL)

# ``WHERE CURRENT OF <cursor>`` in a DML -- Oracle's "the row this cursor is
# parked on."  Captured here as text so the interpreter can rewrite it to a
# rowid predicate before the SQL reaches the engine (which does not know
# the clause).  The cursor name is a plain PL/SQL identifier.
_CURRENT_OF = re.compile(
    r"\bWHERE\s+CURRENT\s+OF\s+([A-Za-z_][\w$#]*)",
    re.IGNORECASE)


def _has_returning(sql):
    """A DML that already asks for RETURNING is left alone; adding RETURNING *
    on top would either be a syntax error or silently override the caller's
    columns.  We simply do not fire row-level triggers on those (rare) DMLs."""
    return _RETURNING.search(sql) is not None


def _top_level_select_list(query):
    """The text between a query's first SELECT and its top-level FROM."""
    text = query
    m = re.match(r"\s*SELECT\s+(?:DISTINCT\s+|ALL\s+)?", text, re.I)
    if not m:
        return None
    depth, i, quote = 0, m.end(), None
    while i < len(text):
        c = text[i]
        if quote:
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif depth == 0 and re.match(r"FROM\b", text[i:i + 5], re.I) \
                and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            return text[m.end():i]
        i += 1
    return None


def _plain_select_columns(query):
    """({names a select item names bare}, whether there is a * item)."""
    select_list = _top_level_select_list(query)
    if select_list is None:
        return set(), False
    names, star, depth, item = set(), False, 0, ""
    items = []
    for c in select_list:
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        if c == "," and depth == 0:
            items.append(item)
            item = ""
        else:
            item += c
    items.append(item)
    for item in items:
        item = item.strip()
        if item == "*" or re.fullmatch(r"[\w$#]+\s*\.\s*\*", item):
            star = True
            continue
        m = re.fullmatch(r'(?:[\w$#"]+\s*\.\s*)?"?([A-Za-z_][\w$#]*)"?', item)
        if m:
            names.add(m.group(1).upper())
    return names, star


def _from_tables(query):
    """Tables a query names after FROM or JOIN -- every one of a comma list
    (FROM app_class a, app_class_type b), not only the first."""
    name = r'"?[A-Za-z_][\w$#]*"?(?:\."?[A-Za-z_][\w$#]*"?)?'
    found = [m.group(1) for m in re.finditer(r'\b(?:FROM|JOIN)\s+(%s)' % name, query, re.I)]
    for m in re.finditer(r'\bFROM\s+(.*?)(?=\bWHERE\b|\bGROUP\b|\bORDER\b|\bCONNECT\b|'
                         r'\bSTART\b|\bUNION\b|\bMINUS\b|\bINTERSECT\b|\)|$)', query, re.I | re.S):
        for part in m.group(1).split(",")[1:]:
            table = re.match(r'\s*(%s)' % name, part)
            if table:
                found.append(table.group(1))
    return [t.replace('"', '') for t in found]


def _row_record_type(columns):
    """A RecordType whose fields are the columns returned from RETURNING *.

    AnyType keeps the values as-received: driver returns them already coerced
    by the engine, and forcing them through a PL/SQL scalar type here would
    strip that -- SQLite's TEXT-for-DATE is right for :NEW / :OLD access
    because the surrounding trigger code compares against what the engine
    would store."""
    fields = [(name, AnyType(), None) for name in columns]
    return RecordType("__TRIGGER_ROW__", fields)


def _row_record(record_type, row):
    return RecordValue(record_type, list(row))


def _empty_record(record_type):
    """A record with every field NULL, for the :NEW side of a DELETE trigger
    (Oracle's rule: :NEW is null there, but accessing :NEW.column returns
    NULL rather than raising -- an audit trigger that reads both sides can
    stay uniform)."""
    return RecordValue(record_type, [None] * len(record_type.fields))


class TeeStream:
    """Writes to several destinations at once -- the screen and a spool file."""

    __slots__ = ("streams",)

    def __init__(self, *streams):
        self.streams = streams

    def write(self, text):
        for stream in self.streams:
            stream.write(text)
        return len(text)

    def flush(self):
        for stream in self.streams:
            try:
                stream.flush()
            except ValueError:
                pass            # already closed; the other destinations stand


def _row_feedback(count):
    """Oracle's wording: "no rows selected" rather than "0 rows selected"."""
    if count == 0:
        return "no rows selected"
    return "%d row%s selected." % (count, "" if count == 1 else "s")


def _attachment_list(attach):
    """Normalise the attach argument into ordered (name, path) pairs."""
    if not attach:
        return []
    if isinstance(attach, dict):
        return [(name, path) for name, path in attach.items()]
    pairs = []
    for item in attach:
        if isinstance(item, (tuple, list)):
            pairs.append((item[0], item[1]))
            continue
        name, separator, path = str(item).partition("=")
        if not separator:
            raise PlsqlError(
                -2000, "attach expects NAME=PATH, not %r" % item)
        pairs.append((name.strip(), path.strip()))
    return pairs


def _elapsed(seconds):
    """SQL*Plus renders elapsed time as HH:MM:SS.ss."""
    whole = int(seconds)
    return "%02d:%02d:%02d.%02d" % (whole // 3600, whole // 60 % 60, whole % 60,
                                    int((seconds - whole) * 100))


_PLSQL_UNIT_DDL = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NON)?EDITIONABLE\s+)?"
    r"(?:PROCEDURE|FUNCTION|PACKAGE|TRIGGER|TYPE)\b", re.IGNORECASE)


# Synonym DDL is the interpreter's (catalog synonyms, views for tables): in
# dynamic SQL it reached the database as written, which knows no SYNONYM.
_SYNONYM_DDL = re.compile(
    r"^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:PUBLIC\s+)?|DROP\s+(?:PUBLIC\s+)?)SYNONYM\b",
    re.IGNORECASE)


def _is_plsql_block(text):
    """True when dynamic text is an anonymous block rather than a SQL statement."""
    word = text.lstrip().split(None, 1)[0].upper().rstrip(";") if text.strip() else ""
    return word in ("BEGIN", "DECLARE")


def _placeholder_names(text):
    """Placeholder names in order of first appearance, ignoring string literals."""
    names = []
    for match in re.finditer(r"'(?:[^']|'')*'|:(\w+)", text, re.DOTALL):
        name = match.group(1)
        if name and name not in names:
            names.append(name)
    return names


def _strip_returning_into_binds(sql):
    """Pull ``INTO :bind, :bind, ...`` out of the tail of a DML's RETURNING
    clause.  Returns ``(sql_without_into, [bind_name, ...])`` so the engine
    runs a plain ``RETURNING <cols>`` (which SQLite 3.35+ and DuckDB
    understand) and the caller knows which OUT USING arguments the
    returned columns map to.

    The match is a no-op when the SQL doesn't contain the pattern (plain
    SELECT, plain DML, DML with RETURNING but external RETURNING INTO on
    the EXECUTE IMMEDIATE itself) -- the returned bind list is then
    empty.
    """
    match = _RETURNING_INTO_TAIL.search(sql)
    if not match:
        return sql, []
    binds = [b.strip().lstrip(":") for b in match.group(2).split(",")]
    new_sql = sql[:match.start()] + "RETURNING " + match.group(1).strip() \
              + " " + sql[match.end():]
    return new_sql.rstrip(), binds


def like_match(text, pattern, escape=None):
    """SQL LIKE: ``%`` is any run, ``_`` is one character."""
    import re as _re
    out = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if escape and ch == escape and i + 1 < len(pattern):
            out.append(_re.escape(pattern[i + 1]))
            i += 2
            continue
        if ch == "%":
            out.append(".*")
        elif ch == "_":
            out.append(".")
        else:
            out.append(_re.escape(ch))
        i += 1
    return _re.fullmatch("".join(out), text, _re.DOTALL) is not None


def _key(value):
    """Normalise a collection subscript to int or str."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise errors.value_error("a collection subscript cannot be BOOLEAN")
    if isinstance(value, Decimal):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return value
    return value


def _as_subscript(key):
    return Decimal(key) if isinstance(key, int) else key


# ---------------------------------------------------------------------------
# Dispatch tables, built once from the methods above.
# ---------------------------------------------------------------------------

_STATEMENTS = {
    "NullStmt": Interpreter.st_null,
    "LabelStmt": Interpreter.st_label,
    "Assign": Interpreter.st_assign,
    "If": Interpreter.st_if,
    "CaseStmt": Interpreter.st_case,
    "Block": Interpreter.st_block,
    "ReturnStmt": Interpreter.st_return,
    "ExitStmt": Interpreter.st_exit,
    "ContinueStmt": Interpreter.st_continue,
    "PipeRow": Interpreter.st_pipe_row,
    "GotoStmt": Interpreter.st_goto,
    "RaiseStmt": Interpreter.st_raise,
    "LoopStmt": Interpreter.st_loop,
    "WhileLoop": Interpreter.st_while,
    "ForLoop": Interpreter.st_for,
    "ForCursorLoop": Interpreter.st_for_cursor,
    "ForIteration": Interpreter.st_for_iteration,
    "ForallStmt": Interpreter.st_forall,
    "SqlPassthrough": Interpreter.st_sql_passthrough,
    "SelectInto": Interpreter.st_select_into,
    "DmlStmt": Interpreter.st_dml,
    "ExecuteImmediate": Interpreter.st_execute_immediate,
    "CommitStmt": Interpreter.st_commit,
    "RollbackStmt": Interpreter.st_rollback,
    "SavepointStmt": Interpreter.st_savepoint,
    "OpenStmt": Interpreter.st_open,
    "OpenForStmt": Interpreter.st_open_for,
    "FetchStmt": Interpreter.st_fetch,
    "CloseStmt": Interpreter.st_close,
    "CallStmt": Interpreter.st_call,
}

_EXPRESSIONS = {
    "Literal": Interpreter.ex_literal,
    "Ident": Interpreter.ex_ident,
    "Call": Interpreter.ex_call,
    "Field": Interpreter.ex_field,
    "MethodCall": Interpreter.ex_method,
    "Attribute": Interpreter.ex_attribute,
    "Unary": Interpreter.ex_unary,
    "Binary": Interpreter.ex_binary,
    "Between": Interpreter.ex_between,
    "InExpr": Interpreter.ex_in,
    "LikeExpr": Interpreter.ex_like,
    "IsNull": Interpreter.ex_is_null,
    "CaseExpr": Interpreter.ex_case,
    "CaseSelector": Interpreter.ex_case_selector,
    "ScalarSubquery": Interpreter.ex_scalar_subquery,
    "Cast": Interpreter.ex_cast,
    "Conversion": Interpreter.ex_conversion,
}


def _declared_disabled(sql):
    """Whether an ADD CONSTRAINT ends DISABLE (outside its strings)."""
    code = re.sub(r"'(?:[^']|'')*'", "''", sql or "")
    return re.search(r"\bDISABLE\b", code, re.IGNORECASE) is not None


def _compile_error(exc, line):
    """A compile error raised at run time -- dynamic PL/SQL -- as Oracle raises
    it: ORA-06550, "line l, column c:" then the PLS- error."""
    where = ""
    if exc.line is not None:
        where = "line %d, column %d:\n" % (exc.line, exc.col or 0)
    return PlsqlError(-6550, "%s%s: %s" % (where, exc.code, exc.message), line=line)


# Rows Oracle inserts at a time: an INSERT's AFTER ROW triggers fire for each
# such batch once its BEFORE ROWs have (Oracle 26ai, INSERT ... SELECT of 300 rows).
_INSERT_BATCH = 256
_INSERT_VALUES = re.compile(r"(?is)^\s*INSERT\s+INTO\s+[\w$#.\"]+\s*(?:\([^)]*\)\s*)?VALUES\b")


def _anonymous_frame(offset):
    """The call-stack frame of the block a script runs (see Interpreter._frame)."""
    return ["anonymous block", 0, offset, None, "ANONYMOUS BLOCK", None, ["__anonymous_block"]]


def _round_half_up(value):
    """A Decimal rounded to a whole number, halves away from zero, as Oracle does."""
    from decimal import ROUND_HALF_UP
    return value.to_integral_value(rounding=ROUND_HALF_UP)


class _PipedRows(list):
    """A pipelined function's rows so far, with the collection type they make."""

    def __init__(self, collection_type):
        super().__init__()
        self.type = collection_type


def _session_scoped(method):
    """Run an entry point with this interpreter's session settings in force
    -- NLS_DATE_FORMAT, PLSQL_CCFLAGS -- so sessions sharing a process keep their own."""
    import functools

    @functools.wraps(method)
    def scoped(self, *args, **kwargs):
        with _formats.session_formats(getattr(self, "nls_date_format", None)), \
                conditional.session(getattr(self, "plsql_ccflags", None), self._current_user_upper,
                                    self._package_spec_source):
            return method(self, *args, **kwargs)
    return scoped


for _name in ("run_source", "parse_source", "run_program", "call", "evaluate_expression"):
    setattr(Interpreter, _name, _session_scoped(getattr(Interpreter, _name)))
del _name
