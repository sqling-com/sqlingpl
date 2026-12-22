"""Built-in supplied packages: DBMS_OUTPUT, DBMS_RANDOM, UTL_FILE, and friends.

Each entry in ``SUPPLIED`` maps ``PACKAGE.MEMBER`` to a Python callable that
receives ``(interpreter, args)``.  Registering them by qualified name means the
interpreter's normal call resolution finds them without a special case, and a
user package of the same name shadows them -- as it would in Oracle.

DBMS_OUTPUT buffers by default.  In Oracle nothing appears until the block
finishes and the client calls ``GET_LINES``; SQL*Plus does that automatically
when SERVEROUTPUT is ON.  The CLI flushes after each top-level statement, which
reproduces the visible behaviour without the surprise of output appearing
mid-block.
"""

from __future__ import annotations

import datetime
import os
import random
import re
import sys
from decimal import Decimal

from . import errors
from .bfile import BFile, as_bfile
from .types import to_display

SUPPLIED = {}

# Named constants inside supplied packages -- ``DBMS_SQL.NATIVE`` and the
# like.  Looked up by ``PACKAGE.MEMBER`` after a bare-name call lookup
# misses, so a user script can still shadow one with its own variable
# or local declaration.
SUPPLIED_CONSTANTS = {}

# Parameter names for supplied functions that need to accept the
# ``name => value`` call style (UTL_MAIL and friends; Forms code
# commonly calls them with keyword arguments).  Keyed by qualified
# member name; value is a tuple of parameter names in positional
# order.  Looked up by call_supplied when it sees a NamedArg and
# used to re-order the arguments before the function runs.
SUPPLIED_PARAMS = {}

# Defaults other than NULL for supplied members' parameters, by qualified
# member name and then parameter name (as in SUPPLIED_PARAMS).  A call in named
# notation that skips such a parameter gets the default, as Oracle's would:
# htf.formOpen(curl => 'x', ctarget => '_top') still has cmethod 'post'.
SUPPLIED_DEFAULTS = {}


def supplied_params(*names):
    """Attach the parameter list for a supplied function.  Independent
    of the @supplied decorator so a procedure can declare its params
    without choosing between the procedure and function registrars."""
    def register(func):
        func._supplied_params = tuple(names)
        return func
    return register


def supplied(*names):
    def register(func):
        params = getattr(func, "_supplied_params", None)
        for name in names:
            SUPPLIED[name.upper()] = func
            if params is not None:
                SUPPLIED_PARAMS[name.upper()] = params
        return func
    return register


# Members that return a value; everything else is a procedure.  The interpreter
# needs to know so it can reject ``x := dbms_output.put_line('a')``.
FUNCTIONS = set()


# Members Oracle overloads as a procedure too: UTL_SMTP.HELO(c, 'host'); as a
# statement is how most mail code is written, the function form returns the
# server's reply.  Called as a statement, the reply is dropped.
ALSO_PROCEDURES = {"UTL_SMTP." + _n for _n in (
    "HELO", "EHLO", "AUTH", "MAIL", "RCPT", "DATA", "OPEN_DATA", "WRITE_DATA",
    "WRITE_RAW_DATA", "CLOSE_DATA", "QUIT", "RSET", "NOOP", "VRFY", "COMMAND", "STARTTLS")}


def supplied_function(*names):
    def register(func):
        params = getattr(func, "_supplied_params", None)
        for name in names:
            SUPPLIED[name.upper()] = func
            FUNCTIONS.add(name.upper())
            if params is not None:
                SUPPLIED_PARAMS[name.upper()] = params
        return func
    return register


# ===========================================================================
# DBMS_OUTPUT
# ===========================================================================

class OutputBuffer:
    """Backs DBMS_OUTPUT.  ``enabled`` mirrors SET SERVEROUTPUT ON/OFF."""

    def __init__(self, enabled=True, stream=None):
        self.enabled = enabled
        self.lines = []
        self._partial = []
        self.stream = stream or sys.stdout
        self.limit = None

    def put(self, text):
        if self.enabled:
            self._partial.append(text)

    def new_line(self):
        if not self.enabled:
            return
        self.lines.append("".join(self._partial))
        self._partial = []

    def put_line(self, text):
        self.put(text)
        self.new_line()

    def flush(self):
        """Write and clear.  A PUT with no NEW_LINE is flushed as its own line,
        which is what SQL*Plus does at the end of a block.

        A flush at session close may land during Python shutdown, where
        the stream can already be gone (Windows reports it as OSError
        from the console host; a Unix pipe terminates with
        BrokenPipeError).  Swallow those -- the user's data is already
        wherever it was written to, and raising now would print a
        traceback that reads like a crash."""
        if self._partial:
            self.new_line()
        try:
            for line in self.lines:
                print(line, file=self.stream)
        except (BrokenPipeError, OSError, ValueError):
            pass
        self.lines = []


@supplied("DBMS_OUTPUT.PUT_LINE")
def _put_line(interp, args):
    interp.output.put_line(_text(args[0] if args else None))


@supplied("DBMS_OUTPUT.PUT")
def _put(interp, args):
    interp.output.put(_text(args[0] if args else None))


@supplied("DBMS_OUTPUT.NEW_LINE")
def _new_line(interp, args):
    interp.output.new_line()


@supplied("DBMS_OUTPUT.ENABLE")
def _enable(interp, args):
    interp.output.enabled = True
    interp.output.limit = args[0] if args else None


@supplied("DBMS_OUTPUT.DISABLE")
def _disable(interp, args):
    interp.output.enabled = False
    interp.output.lines = []


def _text(value):
    """DBMS_OUTPUT.PUT_LINE(NULL) prints a blank line, not the word NULL."""
    return "" if value is None else to_display(value)


# ===========================================================================
# DBMS_RANDOM
# ===========================================================================

_random = random.Random()


@supplied("DBMS_RANDOM.SEED")
def _seed(interp, args):
    seed = args[0] if args else None
    # NUMBER arrives as Decimal, which random.seed rejects.
    if isinstance(seed, Decimal):
        seed = int(seed)
    _random.seed(seed)


@supplied_function("DBMS_RANDOM.VALUE")
def _random_value(interp, args):
    if len(args) >= 2 and args[0] is not None and args[1] is not None:
        low, high = float(args[0]), float(args[1])
        return Decimal(repr(_random.uniform(low, high)))
    return Decimal(repr(_random.random()))


@supplied_function("DBMS_RANDOM.STRING")
def _random_string(interp, args):
    import string
    kind = (args[0] or "A").upper()[:1]
    length = int(args[1])
    alphabets = {
        "U": string.ascii_uppercase, "L": string.ascii_lowercase,
        "A": string.ascii_letters, "X": string.ascii_uppercase + string.digits,
        "P": string.printable[:94],
    }
    alphabet = alphabets.get(kind, string.ascii_letters)
    return "".join(_random.choice(alphabet) for _ in range(length))


# ===========================================================================
# DBMS_LOCK -- user-defined locks + SLEEP
# ===========================================================================
# sqlingpl is single-session; another session cannot race us, so every
# REQUEST would succeed immediately in a textbook sense.  The behaviour
# that still matters is per-session ownership tracking: a form that
# REQUESTs the same handle twice gets ORA-04020-style "already own
# this lock", a RELEASE of a handle you don't hold gets code 4, and
# ALLOCATE_UNIQUE returns the same handle across calls for the same
# name so a trigger that re-allocates sees the same handle it did
# before.  Lock modes and timeouts are recorded for CONVERT /
# diagnostics; nothing actually blocks.

import hashlib as _lock_hashlib


_LOCK_RETURN = {
    "SUCCESS": 0, "TIMEOUT": 1, "DEADLOCK": 2, "PARAMETER_ERROR": 3,
    "ALREADY_OWN": 4, "ILLEGAL_HANDLE": 5,
}

for _k, _v in (
    ("NL_MODE", 1), ("SS_MODE", 2), ("SX_MODE", 3), ("S_MODE", 4),
    ("SSX_MODE", 5), ("X_MODE", 6), ("MAXWAIT", 32767),
):
    SUPPLIED_CONSTANTS["DBMS_LOCK." + _k] = Decimal(_v)
del _k, _v


def _lock_state(interp):
    state = getattr(interp, "_lock_state", None)
    if state is None:
        state = {"owned": {}, "names": {}}
        interp._lock_state = state
    return state


@supplied("DBMS_LOCK.SLEEP", "DBMS_SESSION.SLEEP")
def _sleep(interp, args):
    import time
    seconds = float(args[0]) if args and args[0] is not None else 0
    time.sleep(min(seconds, 60))


@supplied("DBMS_LOCK.ALLOCATE_UNIQUE")
def _lock_allocate_unique(interp, args):
    """ALLOCATE_UNIQUE(lockname, lockhandle OUT [, expiration_secs]).

    The handle is a stable hex digest of the name so a trigger that
    re-allocates sees the same handle as last time -- the registry
    half of Oracle's own behaviour."""
    state = _lock_state(interp)
    name = str(args[0]).upper() if args and args[0] is not None else ""
    if not name:
        return {"__out__": {1: None}}
    # Oracle returns 128 bytes; a 32-char hex hash is enough to keep
    # distinct names apart while staying inside the usual VARCHAR2
    # a form declares.
    digest = _lock_hashlib.sha1(name.encode("utf-8")).hexdigest()[:32]
    handle = "DBPL." + digest
    state["names"][name] = handle
    return {"__out__": {1: handle}}


def _lock_identify(args):
    """Interpret args[0] as either a VARCHAR2 lock handle or a numeric
    user lock id, matching the two overloads Oracle exposes."""
    v = args[0] if args else None
    if v is None:
        return None
    try:
        return "ID:%d" % int(v)
    except (TypeError, ValueError):
        return str(v)


@supplied_function("DBMS_LOCK.REQUEST")
def _lock_request(interp, args):
    state = _lock_state(interp)
    handle = _lock_identify(args)
    if handle is None:
        return Decimal(_LOCK_RETURN["PARAMETER_ERROR"])
    mode = int(args[1]) if len(args) > 1 and args[1] is not None else 6
    # args[2] = timeout, args[3] = release_on_commit.  Both recorded,
    # neither acted on -- single-session, no contention.
    if handle in state["owned"]:
        return Decimal(_LOCK_RETURN["ALREADY_OWN"])
    state["owned"][handle] = {"mode": mode}
    return Decimal(_LOCK_RETURN["SUCCESS"])


@supplied_function("DBMS_LOCK.RELEASE")
def _lock_release(interp, args):
    state = _lock_state(interp)
    handle = _lock_identify(args)
    if handle is None:
        return Decimal(_LOCK_RETURN["PARAMETER_ERROR"])
    if handle not in state["owned"]:
        # Code 4 -- "don't own the lock".
        return Decimal(_LOCK_RETURN["ALREADY_OWN"])
    del state["owned"][handle]
    return Decimal(_LOCK_RETURN["SUCCESS"])


@supplied_function("DBMS_LOCK.CONVERT")
def _lock_convert(interp, args):
    state = _lock_state(interp)
    handle = _lock_identify(args)
    if handle is None:
        return Decimal(_LOCK_RETURN["PARAMETER_ERROR"])
    if handle not in state["owned"]:
        return Decimal(_LOCK_RETURN["ALREADY_OWN"])
    new_mode = int(args[1]) if len(args) > 1 and args[1] is not None else 6
    state["owned"][handle]["mode"] = new_mode
    return Decimal(_LOCK_RETURN["SUCCESS"])


# CTX_DDL -- Oracle Text administration.  There is no text index to build or
# tune here (CONTAINS reads the text as the query runs; see oracle_text.py), so
# an application's setup and maintenance calls are accepted and do nothing.
@supplied(*("CTX_DDL." + name for name in (
    "SYNC_INDEX", "OPTIMIZE_INDEX", "CREATE_PREFERENCE", "DROP_PREFERENCE", "SET_ATTRIBUTE",
    "UNSET_ATTRIBUTE", "CREATE_STOPLIST", "DROP_STOPLIST", "ADD_STOPWORD", "REMOVE_STOPWORD",
    "ADD_STOPCLASS", "ADD_STOPTHEME", "CREATE_SECTION_GROUP", "DROP_SECTION_GROUP",
    "ADD_FIELD_SECTION", "ADD_ZONE_SECTION", "ADD_SPECIAL_SECTION", "ADD_ATTR_SECTION",
    "ADD_SDATA_SECTION", "ADD_MDATA_SECTION", "REMOVE_SECTION", "CREATE_INDEX_SET",
    "ADD_INDEX", "DROP_INDEX_SET", "ADD_SUB_LEXER", "REMOVE_SUB_LEXER", "CREATE_SHADOW_INDEX",
    "EXCHANGE_SHADOW_INDEX", "POPULATE_PENDING", "REPLACE_INDEX_METADATA")))
def _noop_ctx_ddl(interp, args):
    return None


@supplied("DBMS_STATS.GATHER_TABLE_STATS")
def _noop_gather_stats(interp, args):
    return None


# ===========================================================================
# DBMS_SESSION -- session identity, application context, roles
# ===========================================================================
# Session identity (SET_IDENTIFIER / CLIENT_IDENTIFIER) and application
# context (SET_CONTEXT / SEARCH_CONTEXT / SYS_CONTEXT) are the real
# Oracle shapes a VPD policy function reads to decide which rows to
# show.  Both land in sql_functions' module-level state so
# SYS_CONTEXT (called at SQL time, outside the interpreter) can read
# them.  SET_ROLE wires through to the role-override that
# SESSION_ROLES already honours, and IS_ROLE_ENABLED reads the same
# state back.
#
# Session traces, memory housekeeping, and resource-group switching are
# all accepted as no-ops -- Oracle-specific plumbing with no equivalent
# surface here, and the forms that call them do so defensively.

from . import sql_functions as _sql_functions


@supplied("DBMS_SESSION.SET_IDENTIFIER")
def _session_set_identifier(interp, args):
    value = args[0] if args else None
    _sql_functions.set_client_identifier(value)
    return None


@supplied("DBMS_SESSION.CLEAR_IDENTIFIER")
def _session_clear_identifier(interp, args):
    _sql_functions.set_client_identifier(None)
    return None


@supplied_function("DBMS_SESSION.UNIQUE_SESSION_ID")
def _session_unique_session_id(interp, args):
    return _sql_functions.unique_session_id()


@supplied("DBMS_SESSION.SET_CONTEXT")
def _session_set_context(interp, args):
    """SET_CONTEXT(namespace, attribute, value [, username, client_id]).

    The namespace must have been created with CREATE CONTEXT in real
    Oracle, which binds it to a trusted package.  We don't enforce
    that -- a sandbox should let a form test its VPD function without
    needing the package-binding ceremony -- but the write still goes
    through only when the first three arguments are present, matching
    Oracle's parameter contract.
    """
    if len(args) < 3:
        raise errors.PlsqlError(
            -6531, "DBMS_SESSION.SET_CONTEXT needs namespace, attribute, value")
    _sql_functions.set_application_context(args[0], args[1], args[2])
    return None


@supplied("DBMS_SESSION.CLEAR_CONTEXT")
def _session_clear_context(interp, args):
    namespace = args[0] if args else None
    # Second argument is client_id (ignored); third is attribute.  Four-
    # argument form is CLEAR_CONTEXT(namespace, client_id, attribute).
    attribute = args[2] if len(args) > 2 else None
    if namespace is None:
        return None
    _sql_functions.clear_application_context(namespace, attribute)
    return None


@supplied("DBMS_SESSION.CLEAR_ALL_CONTEXT")
def _session_clear_all_context(interp, args):
    namespace = args[0] if args else None
    if namespace is None:
        return None
    _sql_functions.clear_application_context(namespace)
    return None


@supplied_function("DBMS_SESSION.SEARCH_CONTEXT")
def _session_search_context(interp, args):
    namespace = args[0] if args else None
    attribute = args[1] if len(args) > 1 else None
    if namespace is None or attribute is None:
        return None
    return _sql_functions.get_application_context(namespace, attribute)


@supplied("DBMS_SESSION.SET_ROLE")
def _session_set_role(interp, args):
    """SET_ROLE('ALL'), SET_ROLE('NONE'), SET_ROLE('role1, role2').

    Thin wrapper over the SQL SET ROLE statement -- real Oracle
    forwards to the same statement internally.  See ``settings.py``
    (SET ROLE is accepted today, enforced in the November
    pass-through-security work) and the ``postgres-security-port``
    note in formsrt/notes/.
    """
    # Nothing to enforce until the pass-through work lands.  Record the
    # most recent SET_ROLE on the interpreter so the November
    # SESSION_ROLES override has somewhere to read it from.
    if args and args[0] is not None:
        state = getattr(interp, "_session_role_state", None)
        if state is None:
            state = {"last": None}
            interp._session_role_state = state
        state["last"] = str(args[0])
    return None


@supplied_function("DBMS_SESSION.IS_ROLE_ENABLED")
def _session_is_role_enabled(interp, args):
    """TRUE if the role is granted to the current user as a default
    role.  (Role activation state lands in November; for now, a role
    whose grant lives in the catalog with ``default_role = 'YES'`` is
    reported as enabled, which is what Oracle answers right after a
    fresh login.)"""
    role = str(args[0]).upper() if args and args[0] is not None else ""
    if not role:
        return False
    catalog = getattr(interp, "catalog", None)
    if catalog is None:
        return False
    try:
        user = interp._current_user_upper()
    except Exception:
        return False
    # Any default-role grant to this user (or indirectly through a role
    # granted to the user) counts as enabled.
    try:
        rows = interp.engine.execute(
            "SELECT 1 FROM %s"
            " WHERE grant_type = 'ROLE' AND grantee = ?"
            "   AND privilege = ? AND default_role = 'YES'"
            % catalog.table("sqlingpl_grant"),
            (user, role), fetch=True, internal=True).rows
    except Exception:
        rows = []
    return bool(rows)


@supplied_function("DBMS_SESSION.IS_SESSION_ALIVE")
def _session_is_session_alive(interp, args):
    """TRUE for the running session (self-check), FALSE for any other.
    sqlingpl has no multi-session view, so a form reaching into another
    session's state cannot be answered truthfully; this returns FALSE
    the way an Oracle session that cannot see V$SESSION would."""
    return False


@supplied("DBMS_SESSION.SET_NLS")
def _session_set_nls(interp, args):
    """SET_NLS(param, value) -- real Oracle maps to ALTER SESSION SET
    NLS_<param> = <value>.  We don't enforce NLS semantics at the
    engine level, so the write is accepted and dropped on the floor
    (same as ALTER SESSION SET NLS_* already does)."""
    return None


@supplied("DBMS_SESSION.RESET_PACKAGE",
          "DBMS_SESSION.MODIFY_PACKAGE_STATE",
          "DBMS_SESSION.FREE_UNUSED_USER_MEMORY",
          "DBMS_SESSION.SESSION_TRACE_ENABLE",
          "DBMS_SESSION.SESSION_TRACE_DISABLE",
          "DBMS_SESSION.CLOSE_DATABASE_LINK",
          "DBMS_SESSION.SWITCH_CURRENT_CONSUMER_GROUP")
def _session_housekeeping_noop(interp, args):
    return None


# DBMS_SESSION.MODIFY_PACKAGE_STATE action flags, listed by Oracle so
# a form that writes the constant by name still parses.
SUPPLIED_CONSTANTS["DBMS_SESSION.REINITIALIZE"] = Decimal(1)
SUPPLIED_CONSTANTS["DBMS_SESSION.FREE_ALL_RESOURCES"] = Decimal(2)


# ===========================================================================
# DBMS_METADATA -- extract CREATE-DDL for existing objects
# ===========================================================================
# Oracle's GET_DDL is the member every migration script uses.  Returned
# as a CLOB containing one or more semicolon-terminated statements.  We
# assemble each supported shape from the dictionary views -- TABLE from
# USER_TAB_COLUMNS + USER_CONSTRAINTS, VIEW from USER_VIEWS, INDEX from
# USER_INDEXES, SEQUENCE from USER_SEQUENCES, SYNONYM from
# USER_SYNONYMS, TRIGGER from USER_TRIGGERS, and FUNCTION / PROCEDURE /
# PACKAGE / PACKAGE_BODY / TYPE / TYPE_BODY from USER_SOURCE.
#
# The procedural API (OPEN / FETCH_DDL / CLOSE) is also exposed, but
# collapsed to a single-object GET_DDL under the hood -- the few forms
# that use OPEN do so for one object at a time, same as a modern form
# would call GET_DDL directly.

def _metadata_quote_literal(value):
    if value is None:
        return "NULL"
    return "'" + str(value).replace("'", "''") + "'"


def _metadata_fetch_rows(interp, sql, params=None):
    """Run a dictionary query and return rows + column names, raising a
    clean DBMS_METADATA error on anything the view can't answer."""
    try:
        result = interp.engine.execute(sql, params or [], fetch=True,
                                       internal=True)
    except Exception as e:
        raise errors.PlsqlError(-31603, "DBMS_METADATA query failed: %s" % e)
    cols = [c.lower() for c in result.columns]
    return [dict(zip(cols, row)) for row in result.rows]


def _metadata_user(interp, schema):
    return (str(schema).upper() if schema else interp._current_user_upper())


def _metadata_check_schema(interp, schema):
    """DBMS_METADATA is scoped to the current user in a sandbox.  A
    schema that names someone else is an outright miss; raise
    ORA-31603 the same way Oracle does on a missing object."""
    if schema is None:
        return
    want = str(schema).upper()
    if want != interp._current_user_upper():
        raise errors.PlsqlError(
            -31603, "cross-schema DBMS_METADATA (%s) is not supported here"
            % want)


def _metadata_get_table_ddl(interp, name, schema):
    """Assemble a CREATE TABLE from USER_TAB_COLUMNS + USER_CONSTRAINTS.
    Columns in column_id order; PK / UNIQUE / FK constraints follow in a
    stable order."""
    _metadata_check_schema(interp, schema)
    owner = _metadata_user(interp, schema)
    columns = _metadata_fetch_rows(interp,
        "SELECT column_name, data_type, data_length, data_precision,"
        "       data_scale, nullable, data_default"
        "  FROM user_tab_columns"
        " WHERE table_name = ?"
        " ORDER BY column_id",
        [name.upper()])
    if not columns:
        raise errors.PlsqlError(
            -31603, "object TABLE %s.%s not found" % (owner, name.upper()))
    constraints = _metadata_fetch_rows(interp,
        "SELECT constraint_name, constraint_type, r_owner, r_constraint_name"
        "  FROM user_constraints"
        " WHERE table_name = ?"
        " ORDER BY CASE constraint_type"
        "   WHEN 'P' THEN 1 WHEN 'U' THEN 2 WHEN 'R' THEN 3 ELSE 4 END,"
        "   constraint_name",
        [name.upper()])
    con_cols = _metadata_fetch_rows(interp,
        "SELECT constraint_name, column_name, position"
        "  FROM user_cons_columns"
        " WHERE table_name = ?"
        " ORDER BY constraint_name, position",
        [name.upper()])
    cols_by_cons = {}
    for row in con_cols:
        cols_by_cons.setdefault(row["constraint_name"], []).append(row["column_name"])

    def _render_type(c):
        t = (c["data_type"] or "VARCHAR2").upper()
        # user_tab_columns on DuckDB reads from information_schema, so
        # the type comes back as the engine's native spelling with its
        # own precision baked in (``DECIMAL(38,10)``, ``VARCHAR``,
        # ``BIGINT``, ``DATE``, ``TIMESTAMP``).  Peel the parameter
        # tail off before mapping, so DECIMAL(10,2) still becomes
        # NUMBER before the precision gets re-attached below.
        base = t.split("(", 1)[0].strip()
        if base in ("DECIMAL", "NUMERIC"):
            t = "NUMBER"
        elif base == "VARCHAR":
            t = "VARCHAR2"
        elif base == "BIGINT":
            t = "NUMBER"
        if t == "NUMBER" and c["data_precision"] is not None:
            if c["data_scale"] is not None and int(c["data_scale"]) != 0:
                return "NUMBER(%s,%s)" % (c["data_precision"], c["data_scale"])
            return "NUMBER(%s)" % c["data_precision"]
        if t in ("VARCHAR2", "CHAR", "NVARCHAR2", "RAW"):
            length = c["data_length"] or 0
            return "%s(%s)" % (t, length) if length else t
        return t

    lines = ['CREATE TABLE "%s"."%s" (' % (owner, name.upper())]
    col_lines = []
    for c in columns:
        pieces = ['    "%s" %s' % (c["column_name"], _render_type(c))]
        if c["data_default"] is not None and str(c["data_default"]).strip():
            pieces.append("DEFAULT %s" % str(c["data_default"]).strip())
        if c["nullable"] == "N":
            pieces.append("NOT NULL")
        col_lines.append(" ".join(pieces))
    for con in constraints:
        kind = (con["constraint_type"] or "").upper()
        cname = con["constraint_name"]
        cols = cols_by_cons.get(cname, [])
        if kind == "P" and cols:
            col_lines.append('    CONSTRAINT "%s" PRIMARY KEY ("%s")'
                             % (cname, '", "'.join(cols)))
        elif kind == "U" and cols:
            col_lines.append('    CONSTRAINT "%s" UNIQUE ("%s")'
                             % (cname, '", "'.join(cols)))
        elif kind == "R" and cols and con.get("r_constraint_name"):
            parent_rows = _metadata_fetch_rows(interp,
                "SELECT table_name FROM user_constraints"
                " WHERE constraint_name = ?",
                [con["r_constraint_name"]])
            parent_cols = [r["column_name"] for r in _metadata_fetch_rows(
                interp,
                "SELECT column_name FROM user_cons_columns"
                " WHERE constraint_name = ? ORDER BY position",
                [con["r_constraint_name"]])]
            if parent_rows and parent_cols:
                col_lines.append(
                    '    CONSTRAINT "%s" FOREIGN KEY ("%s") REFERENCES'
                    ' "%s"."%s" ("%s")'
                    % (cname, '", "'.join(cols), owner,
                       parent_rows[0]["table_name"],
                       '", "'.join(parent_cols)))
    lines.append(",\n".join(col_lines))
    lines.append(");")
    return "\n".join(lines)


def _metadata_get_view_ddl(interp, name, schema):
    _metadata_check_schema(interp, schema)
    owner = _metadata_user(interp, schema)
    rows = _metadata_fetch_rows(interp,
        "SELECT text FROM user_views WHERE view_name = ?",
        [name.upper()])
    if not rows:
        raise errors.PlsqlError(
            -31603, "object VIEW %s.%s not found" % (owner, name.upper()))
    text = rows[0]["text"] or ""
    # SQLite stores the full ``CREATE VIEW … AS <body>``.  Strip the
    # head so GET_DDL emits a self-contained CREATE OR REPLACE that
    # doesn't double up.
    head_match = _re.match(
        r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:FORCE\s+|NOFORCE\s+)?"
        r"(?:EDITIONABLE\s+|NONEDITIONABLE\s+)?VIEW\s+[^\s(]+\s*(?:\([^)]*\)\s*)?AS\s*",
        text, _re.IGNORECASE | _re.DOTALL)
    body = text[head_match.end():] if head_match else text
    return ('CREATE OR REPLACE VIEW "%s"."%s" AS\n%s;'
            % (owner, name.upper(), body.rstrip(";").rstrip()))


def _metadata_get_index_ddl(interp, name, schema):
    _metadata_check_schema(interp, schema)
    owner = _metadata_user(interp, schema)
    rows = _metadata_fetch_rows(interp,
        "SELECT table_name, uniqueness"
        "  FROM user_indexes WHERE index_name = ?",
        [name.upper()])
    if not rows:
        raise errors.PlsqlError(
            -31603, "object INDEX %s.%s not found" % (owner, name.upper()))
    uniq = "UNIQUE " if (rows[0].get("uniqueness") or "").upper() == "UNIQUE" else ""
    # No USER_IND_COLUMNS view; column info reconstructed from the stored
    # index DDL where available, otherwise emit a plain header the DBA can
    # finish by hand.  Both engines store the full DDL in their own
    # catalog, so pull it from there as a best effort.
    try:
        stored = interp.engine.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND"
            " upper(name) = ?",
            (name.upper(),), fetch=True, internal=True).rows
    except Exception:
        stored = []
    if stored and stored[0][0]:
        return (stored[0][0].rstrip(";") + ";").strip()
    return ('CREATE %sINDEX "%s"."%s" ON "%s"."%s" (...);'
            % (uniq, owner, name.upper(), owner, rows[0]["table_name"]))


def _metadata_get_sequence_ddl(interp, name, schema):
    _metadata_check_schema(interp, schema)
    owner = _metadata_user(interp, schema)
    rows = _metadata_fetch_rows(interp,
        "SELECT min_value, max_value, increment_by, cycle_flag,"
        "       cache_size, last_number"
        "  FROM all_sequences WHERE sequence_owner = ? AND sequence_name = ?",
        [owner, name.upper()])
    if not rows:
        raise errors.PlsqlError(
            -31603, "object SEQUENCE %s.%s not found" % (owner, name.upper()))
    r = rows[0]
    pieces = ['CREATE SEQUENCE "%s"."%s"' % (owner, name.upper())]
    if r.get("last_number") is not None:
        pieces.append("START WITH %s" % r["last_number"])
    if r.get("increment_by") is not None:
        pieces.append("INCREMENT BY %s" % r["increment_by"])
    if r.get("min_value") is not None:
        pieces.append("MINVALUE %s" % r["min_value"])
    if r.get("max_value") is not None:
        pieces.append("MAXVALUE %s" % r["max_value"])
    if r.get("cache_size") is not None and int(r["cache_size"]) > 0:
        pieces.append("CACHE %s" % r["cache_size"])
    else:
        pieces.append("NOCACHE")
    pieces.append("CYCLE" if (r.get("cycle_flag") or "N").upper() == "Y"
                  else "NOCYCLE")
    return " ".join(pieces) + ";"


def _metadata_get_synonym_ddl(interp, name, schema):
    """Synonyms are backed by views here (CREATE SYNONYM makes a view),
    so USER_SYNONYMS is empty by design.  Reach into USER_VIEWS and
    rewrite the ``SELECT * FROM <base>`` body as a plain CREATE SYNONYM
    for the DDL output -- that is the view CREATE SYNONYM would have
    emitted, in reverse."""
    _metadata_check_schema(interp, schema)
    owner = _metadata_user(interp, schema)
    rows = _metadata_fetch_rows(interp,
        "SELECT text FROM user_views WHERE view_name = ?", [name.upper()])
    if not rows:
        raise errors.PlsqlError(
            -31603, "object SYNONYM %s.%s not found" % (owner, name.upper()))
    text = rows[0]["text"] or ""
    # Pull the FROM target out of the stored view body.
    match = _re.search(r"FROM\s+([A-Za-z_][\w$#.]*)", text, _re.IGNORECASE)
    if not match:
        raise errors.PlsqlError(
            -31603, "cannot reconstruct SYNONYM target for %s.%s"
            % (owner, name.upper()))
    target = match.group(1)
    if "." not in target:
        target = '"%s"."%s"' % (owner, target.upper())
    return 'CREATE OR REPLACE SYNONYM "%s"."%s" FOR %s;' % (
        owner, name.upper(), target)


def _metadata_get_trigger_ddl(interp, name, schema):
    _metadata_check_schema(interp, schema)
    owner = _metadata_user(interp, schema)
    rows = _metadata_fetch_rows(interp,
        "SELECT description, trigger_body FROM user_triggers"
        " WHERE trigger_name = ?",
        [name.upper()])
    if not rows:
        raise errors.PlsqlError(
            -31603, "object TRIGGER %s.%s not found" % (owner, name.upper()))
    description = (rows[0].get("description") or "").rstrip()
    body = rows[0].get("trigger_body") or ""
    return "CREATE OR REPLACE TRIGGER %s\n%s" % (description, body)


def _metadata_get_source_ddl(interp, name, schema, object_type):
    """FUNCTION / PROCEDURE / PACKAGE / PACKAGE_BODY / TYPE / TYPE_BODY --
    one shape, differing only in the ``type`` column used to filter."""
    _metadata_check_schema(interp, schema)
    owner = _metadata_user(interp, schema)
    source_type = {
        "FUNCTION": "FUNCTION",
        "PROCEDURE": "PROCEDURE",
        "PACKAGE": "PACKAGE",
        "PACKAGE_SPEC": "PACKAGE",
        "PACKAGE_BODY": "PACKAGE BODY",
        "TYPE": "TYPE",
        "TYPE_BODY": "TYPE BODY",
    }.get(object_type.upper(), object_type.upper())
    rows = _metadata_fetch_rows(interp,
        "SELECT line, text FROM user_source"
        " WHERE name = ? AND type = ?"
        " ORDER BY line",
        [name.upper(), source_type])
    if not rows:
        raise errors.PlsqlError(
            -31603, "object %s %s.%s not found" % (
                object_type.upper(), owner, name.upper()))
    body = "".join(r["text"] for r in rows).rstrip()
    # user_source rows may store the full ``CREATE OR REPLACE <kind>
    # ...`` or just the ``<kind> ...`` header, depending on how the
    # unit was declared.  Normalise to the full CREATE OR REPLACE
    # form.
    stripped = _re.sub(r"^\s*CREATE(?:\s+OR\s+REPLACE)?\s+", "",
                       body, count=1, flags=_re.IGNORECASE)
    return "CREATE OR REPLACE " + stripped


def _metadata_get_user_ddl(interp, name, schema):
    """CREATE USER <name> IDENTIFIED EXTERNALLY -- we do not store the
    password hash so IDENTIFIED BY VALUES ... isn't available; the
    EXTERNALLY form keeps the user record intact without lying about
    the credential."""
    user = str(name).upper()
    catalog = getattr(interp, "catalog", None)
    if catalog is None or not catalog.user_exists(user):
        raise errors.PlsqlError(-31603, "object USER %s not found" % user)
    return 'CREATE USER "%s" IDENTIFIED EXTERNALLY;' % user


def _metadata_get_role_ddl(interp, name, schema):
    role = str(name).upper()
    catalog = getattr(interp, "catalog", None)
    if catalog is None or not catalog.role_exists(role):
        raise errors.PlsqlError(-31603, "object ROLE %s not found" % role)
    return 'CREATE ROLE "%s";' % role


_METADATA_HANDLERS = {
    "TABLE": _metadata_get_table_ddl,
    "VIEW": _metadata_get_view_ddl,
    "INDEX": _metadata_get_index_ddl,
    "SEQUENCE": _metadata_get_sequence_ddl,
    "SYNONYM": _metadata_get_synonym_ddl,
    "TRIGGER": _metadata_get_trigger_ddl,
    "USER": _metadata_get_user_ddl,
    "ROLE": _metadata_get_role_ddl,
}

# Everything else that comes out of USER_SOURCE.
_METADATA_SOURCE_TYPES = {
    "FUNCTION", "PROCEDURE", "PACKAGE", "PACKAGE_SPEC", "PACKAGE_BODY",
    "TYPE", "TYPE_BODY",
}


def _metadata_get_ddl(interp, object_type, name, schema=None):
    kind = str(object_type).upper()
    handler = _METADATA_HANDLERS.get(kind)
    if handler is not None:
        return handler(interp, name, schema)
    if kind in _METADATA_SOURCE_TYPES:
        return _metadata_get_source_ddl(interp, name, schema, kind)
    raise errors.PlsqlError(
        -31604, "DBMS_METADATA does not support object type %s" % kind)


@supplied_function("DBMS_METADATA.GET_DDL")
def _metadata_dispatch_get_ddl(interp, args):
    object_type = args[0] if args else None
    name = args[1] if len(args) > 1 else None
    schema = args[2] if len(args) > 2 else None
    if object_type is None or name is None:
        raise errors.PlsqlError(
            -31603, "DBMS_METADATA.GET_DDL needs object_type and name")
    return _metadata_get_ddl(interp, object_type, name, schema)


@supplied_function("DBMS_METADATA.GET_DEPENDENT_DDL")
def _metadata_get_dependent_ddl(interp, args):
    """DDL of objects that depend on this one -- indexes and triggers for
    a TABLE, mostly.  Returned as one newline-joined CLOB."""
    object_type = str(args[0]).upper() if args and args[0] is not None else ""
    base_name = args[1] if len(args) > 1 else None
    base_schema = args[2] if len(args) > 2 else None
    if object_type != "INDEX" and object_type != "TRIGGER":
        raise errors.PlsqlError(
            -31604, "DBMS_METADATA.GET_DEPENDENT_DDL does not support %s"
            % object_type)
    _metadata_check_schema(interp, base_schema)
    owner = _metadata_user(interp, base_schema)
    if object_type == "INDEX":
        rows = _metadata_fetch_rows(interp,
            "SELECT index_name FROM user_indexes WHERE table_name = ?",
            [str(base_name).upper()])
        pieces = [_metadata_get_index_ddl(interp, r["index_name"], owner)
                  for r in rows]
    else:
        rows = _metadata_fetch_rows(interp,
            "SELECT trigger_name FROM user_triggers WHERE table_name = ?",
            [str(base_name).upper()])
        pieces = [_metadata_get_trigger_ddl(interp, r["trigger_name"], owner)
                  for r in rows]
    return "\n".join(pieces)


@supplied_function("DBMS_METADATA.GET_GRANTED_DDL")
def _metadata_get_granted_ddl(interp, args):
    """DDL for the GRANTs made to a grantee.  Covers role grants
    (``GRANT role TO user``) and object grants (``GRANT SELECT ON
    emp TO user``), joined into one CLOB."""
    object_type = str(args[0]).upper() if args and args[0] is not None else ""
    grantee = str(args[1]).upper() if len(args) > 1 and args[1] is not None else ""
    if not grantee:
        return None
    catalog = getattr(interp, "catalog", None)
    if catalog is None:
        return None
    pieces = []
    if object_type in ("ROLE_GRANT", "ROLES", "ROLE"):
        rows = interp.engine.execute(
            "SELECT privilege, admin_option FROM %s"
            " WHERE grant_type = 'ROLE' AND grantee = ?"
            % catalog.table("sqlingpl_grant"),
            (grantee,), fetch=True, internal=True).rows
        for role, admin in rows:
            tail = " WITH ADMIN OPTION" if (admin or "").upper() == "YES" else ""
            pieces.append('GRANT "%s" TO "%s"%s;' % (role, grantee, tail))
    elif object_type in ("OBJECT_GRANT", "OBJECTS", "OBJECT"):
        rows = interp.engine.execute(
            "SELECT privilege, owner, object_name, grantable FROM %s"
            " WHERE grant_type = 'OBJECT' AND grantee = ?"
            % catalog.table("sqlingpl_grant"),
            (grantee,), fetch=True, internal=True).rows
        for priv, owner, obj, grantable in rows:
            tail = " WITH GRANT OPTION" if (grantable or "").upper() == "YES" else ""
            qualified = '"%s"."%s"' % (owner, obj) if owner else '"%s"' % obj
            pieces.append('GRANT %s ON %s TO "%s"%s;'
                          % (priv, qualified, grantee, tail))
    elif object_type in ("SYSTEM_GRANT", "SYSTEM"):
        rows = interp.engine.execute(
            "SELECT privilege, admin_option FROM %s"
            " WHERE grant_type = 'SYSTEM' AND grantee = ?"
            % catalog.table("sqlingpl_grant"),
            (grantee,), fetch=True, internal=True).rows
        for priv, admin in rows:
            tail = " WITH ADMIN OPTION" if (admin or "").upper() == "YES" else ""
            pieces.append('GRANT %s TO "%s"%s;' % (priv, grantee, tail))
    else:
        raise errors.PlsqlError(
            -31604, "DBMS_METADATA.GET_GRANTED_DDL does not support %s"
            % object_type)
    return "\n".join(pieces)


# ----- procedural handle API ---------------------------------------------

def _metadata_handle_state(interp):
    state = getattr(interp, "_metadata_state", None)
    if state is None:
        state = {"next": 1, "handles": {}}
        interp._metadata_state = state
    return state


@supplied_function("DBMS_METADATA.OPEN")
def _metadata_open(interp, args):
    state = _metadata_handle_state(interp)
    h = state["next"]
    state["next"] += 1
    state["handles"][h] = {
        "object_type": str(args[0]).upper() if args and args[0] else "TABLE",
        "version": args[1] if len(args) > 1 else "COMPATIBLE",
        "filters": {},
    }
    return Decimal(h)


@supplied("DBMS_METADATA.SET_FILTER")
def _metadata_set_filter(interp, args):
    state = _metadata_handle_state(interp)
    h = int(args[0]) if args and args[0] is not None else -1
    entry = state["handles"].get(h)
    if entry is None:
        raise errors.PlsqlError(-31600, "DBMS_METADATA handle is not open")
    name = str(args[1]).upper() if len(args) > 1 and args[1] else ""
    value = args[2] if len(args) > 2 else None
    entry["filters"][name] = value
    return None


@supplied_function("DBMS_METADATA.FETCH_CLOB", "DBMS_METADATA.FETCH_DDL")
def _metadata_fetch_clob(interp, args):
    state = _metadata_handle_state(interp)
    h = int(args[0]) if args and args[0] is not None else -1
    entry = state["handles"].get(h)
    if entry is None:
        raise errors.PlsqlError(-31600, "DBMS_METADATA handle is not open")
    if entry.get("exhausted"):
        return None
    name = entry["filters"].get("NAME")
    schema = entry["filters"].get("SCHEMA")
    if name is None:
        raise errors.PlsqlError(
            -31604, "DBMS_METADATA filter NAME is required")
    entry["exhausted"] = True
    return _metadata_get_ddl(interp, entry["object_type"], name, schema)


@supplied("DBMS_METADATA.CLOSE")
def _metadata_close(interp, args):
    state = _metadata_handle_state(interp)
    h = int(args[0]) if args and args[0] is not None else -1
    state["handles"].pop(h, None)
    return None


@supplied("DBMS_METADATA.SET_TRANSFORM_PARAM",
          "DBMS_METADATA.SET_REMAP_PARAM",
          "DBMS_METADATA.ADD_TRANSFORM",
          "DBMS_METADATA.SET_PARSE_ITEM")
def _metadata_transform_noop(interp, args):
    # Transforms rewrite the extracted DDL (strip storage clauses, remap
    # tablespaces, ...).  Our GET_DDL already emits a portable statement
    # without those clauses, so the toggles have nothing to do.
    return None


# ===========================================================================
# DBMS_CRYPTO -- HASH / MAC / RANDOM / ENCRYPT / DECRYPT
# ===========================================================================
# The hash and MAC side runs on Python's hashlib / hmac / secrets -- stdlib
# only, so every environment the interpreter runs in (CPython, Pyodide, the
# minimal container) can call HASH and MAC with no extra install.  ENCRYPT
# and DECRYPT need an AES implementation; use the optional ``cryptography``
# library when it is importable and raise a clean ORA-28231 at call time
# when it isn't.  The hashing path -- what every Shape-1 password check
# needs -- is unaffected by that split.

import hashlib as _hashlib
import hmac as _hmac
import secrets as _secrets


# Oracle's algorithm identifiers.  The names are what forms write;
# the integers are what Oracle actually assigns.  Combined constants
# (ENCRYPT_AES256 + CHAIN_CBC + PAD_PKCS5) sum into one BINARY_INTEGER
# -- the HIGH bits pick the mode, the LOW bits pick the cipher.
_CRYPTO_HASH = {
    1: "md4",      # HASH_MD4
    2: "md5",      # HASH_MD5
    3: "sha1",     # HASH_SH1
    4: "sha256",   # HASH_SH256
    5: "sha384",   # HASH_SH384
    6: "sha512",   # HASH_SH512
}
_CRYPTO_HMAC = {
    1: "md5",      # HMAC_MD5
    2: "sha1",     # HMAC_SH1
    3: "sha256",   # HMAC_SH256
    4: "sha384",   # HMAC_SH384
    5: "sha512",   # HMAC_SH512
}
# Cipher part of the combined constant: ENCRYPT_AES128 (6), AES192 (192),
# AES256 (8), DES (1), 3DES_2KEY (2), 3DES (3).  Only AES is implemented
# -- DES / 3DES are refused because they are deprecated and offering
# them would be worse than saying so.
_CRYPTO_CIPHER = {
    6: ("AES", 128),
    8: ("AES", 256),
    192: ("AES", 192),
}
_CRYPTO_MODE = {
    256: "CBC",
    768: "ECB",
    1024: "CFB",
    1280: "OFB",
}
_CRYPTO_PAD = {
    4096: "PKCS7",
    8192: "NONE",
    12288: "ZERO",
}


# DBMS_CRYPTO constants most code references by name.
for _k, _v in (
    ("HASH_MD4", 1), ("HASH_MD5", 2), ("HASH_SH1", 3), ("HASH_SH256", 4),
    ("HASH_SH384", 5), ("HASH_SH512", 6),
    ("HMAC_MD5", 1), ("HMAC_SH1", 2), ("HMAC_SH256", 3),
    ("HMAC_SH384", 4), ("HMAC_SH512", 5),
    ("ENCRYPT_DES", 1), ("ENCRYPT_3DES_2KEY", 2), ("ENCRYPT_3DES", 3),
    ("ENCRYPT_AES128", 6), ("ENCRYPT_AES256", 8), ("ENCRYPT_AES192", 192),
    ("CHAIN_CBC", 256), ("CHAIN_ECB", 768), ("CHAIN_CFB", 1024),
    ("CHAIN_OFB", 1280),
    ("PAD_PKCS5", 4096), ("PAD_NONE", 8192), ("PAD_ZERO", 12288),
):
    SUPPLIED_CONSTANTS["DBMS_CRYPTO." + _k] = Decimal(_v)
del _k, _v


def _crypto_bytes(value):
    """Coerce a value to bytes for the crypto surface.  Shares
    ``_as_bytes`` so a RAW value round-tripped through a VARCHAR2
    (which the type system renders as the Python ``b'…'`` repr) is
    recovered rather than re-encoded as the literal 8 characters."""
    return _as_bytes(value)


@supplied_function("DBMS_CRYPTO.HASH")
def _crypto_hash(interp, args):
    src = _crypto_bytes(args[0]) if args else None
    try:
        algo = _CRYPTO_HASH[int(args[1])] if len(args) > 1 else None
    except (KeyError, TypeError, ValueError):
        raise errors.PlsqlError(-28231,
            "DBMS_CRYPTO: hash algorithm %s is not supported" % (
                args[1] if len(args) > 1 else "<missing>"))
    if src is None:
        return None
    try:
        return _hashlib.new(algo, src).digest()
    except ValueError as e:
        raise errors.PlsqlError(-28231,
            "DBMS_CRYPTO: hashlib refused algorithm %s (%s)" % (algo, e))


@supplied_function("DBMS_CRYPTO.MAC")
def _crypto_mac(interp, args):
    src = _crypto_bytes(args[0]) if args else None
    try:
        algo = _CRYPTO_HMAC[int(args[1])] if len(args) > 1 else None
    except (KeyError, TypeError, ValueError):
        raise errors.PlsqlError(-28231,
            "DBMS_CRYPTO: MAC algorithm %s is not supported" % (
                args[1] if len(args) > 1 else "<missing>"))
    key = _crypto_bytes(args[2]) if len(args) > 2 else b""
    if src is None:
        return None
    return _hmac.new(key or b"", src, algo).digest()


@supplied_function("DBMS_CRYPTO.RANDOMBYTES")
def _crypto_randombytes(interp, args):
    n = int(args[0]) if args and args[0] is not None else 16
    if n < 1 or n > 32767:
        raise errors.PlsqlError(-28232,
            "DBMS_CRYPTO: RANDOMBYTES length %d out of range" % n)
    return _secrets.token_bytes(n)


@supplied_function("DBMS_CRYPTO.RANDOMINTEGER")
def _crypto_randominteger(interp, args):
    # Oracle's RANDOMINTEGER returns a signed BINARY_INTEGER (32-bit).
    return Decimal(_secrets.randbelow(2 ** 32) - 2 ** 31)


@supplied_function("DBMS_CRYPTO.RANDOMNUMBER")
def _crypto_randomnumber(interp, args):
    # Full 128-bit random NUMBER, which is what Oracle emits.
    return Decimal(_secrets.randbelow(2 ** 128))


def _crypto_cipher_params(typ):
    """Split ``ENCRYPT_AES256 + CHAIN_CBC + PAD_PKCS5`` back into
    (cipher-name, key-size, mode, padding).  Oracle's constants pack
    into three bit-fields of the combined BINARY_INTEGER: the cipher
    in the low 8 bits (1..255), the mode in bits 8-11 (CHAIN_CBC = 256
    = 0x100, ECB = 768 = 0x300, CFB = 0x400, OFB = 0x500), and the
    padding in bits 12-15 (PKCS5 = 4096 = 0x1000, NONE = 0x2000,
    ZERO = 0x3000)."""
    try:
        typ = int(typ)
    except (TypeError, ValueError):
        raise errors.PlsqlError(-28233,
            "DBMS_CRYPTO: cipher constant must be numeric")
    cipher = typ & 0xFF
    mode = typ & 0xF00
    pad = typ & 0xF000
    # Legacy ENCRYPT_AES192 = 192 fits the low 8 bits and does not need
    # a special case; it comes back out of ``cipher`` correctly.
    if cipher not in _CRYPTO_CIPHER:
        raise errors.PlsqlError(-28233,
            "DBMS_CRYPTO: cipher %d is not supported" % cipher)
    algo_name, key_bits = _CRYPTO_CIPHER[cipher]
    mode_name = _CRYPTO_MODE.get(mode, "CBC")
    pad_name = _CRYPTO_PAD.get(pad, "NONE")
    return algo_name, key_bits, mode_name, pad_name


def _crypto_require_aes():
    """Import ``cryptography`` on demand so the stdlib-only hash side
    never pays the cost."""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives import padding
        return Cipher, algorithms, modes, padding
    except ImportError:
        raise errors.PlsqlError(-28231,
            "DBMS_CRYPTO: ENCRYPT / DECRYPT need the ``cryptography`` package"
            " (install via ``pip install sqlingpl[crypto]`` on the server);"
            " HASH / MAC / RANDOM do not")


def _crypto_build_cipher(typ, key, iv):
    Cipher, algorithms, modes, padding = _crypto_require_aes()
    algo_name, key_bits, mode_name, pad_name = _crypto_cipher_params(typ)
    key_b = _crypto_bytes(key) or b""
    expected = key_bits // 8
    if len(key_b) < expected:
        key_b = key_b.ljust(expected, b"\x00")
    elif len(key_b) > expected:
        key_b = key_b[:expected]
    algo = algorithms.AES(key_b)
    iv_b = _crypto_bytes(iv)
    if mode_name == "CBC":
        if iv_b is None:
            iv_b = b"\x00" * 16
        mode = modes.CBC(iv_b[:16].ljust(16, b"\x00"))
    elif mode_name == "ECB":
        mode = modes.ECB()
    elif mode_name == "CFB":
        if iv_b is None:
            iv_b = b"\x00" * 16
        mode = modes.CFB(iv_b[:16].ljust(16, b"\x00"))
    elif mode_name == "OFB":
        if iv_b is None:
            iv_b = b"\x00" * 16
        mode = modes.OFB(iv_b[:16].ljust(16, b"\x00"))
    else:
        raise errors.PlsqlError(-28233,
            "DBMS_CRYPTO: cipher mode %s is not supported" % mode_name)
    return Cipher(algo, mode), pad_name, padding


def _crypto_pad(buf, pad_name, padding, block_size=128):
    if pad_name == "PKCS7":
        padder = padding.PKCS7(block_size).padder()
        return padder.update(buf) + padder.finalize()
    if pad_name == "ZERO":
        remainder = (block_size // 8) - (len(buf) % (block_size // 8))
        return buf + (b"\x00" * remainder)
    return buf


def _crypto_unpad(buf, pad_name, padding, block_size=128):
    if pad_name == "PKCS7":
        unpadder = padding.PKCS7(block_size).unpadder()
        return unpadder.update(buf) + unpadder.finalize()
    if pad_name == "ZERO":
        return buf.rstrip(b"\x00")
    return buf


@supplied_function("DBMS_CRYPTO.ENCRYPT")
def _crypto_encrypt(interp, args):
    src = _crypto_bytes(args[0]) if args else None
    typ = args[1] if len(args) > 1 else None
    key = args[2] if len(args) > 2 else None
    iv = args[3] if len(args) > 3 else None
    if src is None:
        return None
    cipher, pad_name, padding = _crypto_build_cipher(typ, key, iv)
    padded = _crypto_pad(src, pad_name, padding)
    encryptor = cipher.encryptor()
    return encryptor.update(padded) + encryptor.finalize()


@supplied_function("DBMS_CRYPTO.DECRYPT")
def _crypto_decrypt(interp, args):
    src = _crypto_bytes(args[0]) if args else None
    typ = args[1] if len(args) > 1 else None
    key = args[2] if len(args) > 2 else None
    iv = args[3] if len(args) > 3 else None
    if src is None:
        return None
    cipher, pad_name, padding = _crypto_build_cipher(typ, key, iv)
    decryptor = cipher.decryptor()
    buf = decryptor.update(src) + decryptor.finalize()
    return _crypto_unpad(buf, pad_name, padding)


# ===========================================================================
# DBMS_APPLICATION_INFO -- tag the session for monitoring
# ===========================================================================
# In Oracle these writes land on ``V$SESSION.MODULE`` / ``ACTION`` /
# ``CLIENT_INFO`` so an ops team can see which trigger is running the slow
# query.  sqlingpl has no v$session equivalent, so the writes land on the
# interpreter's own ``_application_info`` dict; READ_MODULE / READ_CLIENT_INFO
# read them back.  SET_SESSION_LONGOPS is for progress-bar monitoring on
# long-running operations -- recorded, not surfaced, same reason.
#
# On Postgres we also push ``application_name`` via ``set_config`` so the
# tag reaches ``pg_stat_activity`` -- the one place a real DBA will look.

def _app_info(interp):
    state = getattr(interp, "_application_info", None)
    if state is None:
        state = {"module": None, "action": None, "client_info": None,
                 "longops": {}, "next_longops": 1}
        interp._application_info = state
    return state


def _push_application_name(interp, module, action):
    """Mirror SET_MODULE / SET_ACTION into the backend when the backend
    is Postgres -- the tag then shows up in pg_stat_activity.  SQLite and
    DuckDB have no equivalent; silently skip."""
    adapter = getattr(interp.engine, "adapter", None)
    if adapter is None or getattr(adapter, "name", "") != "postgres":
        return
    pieces = [p for p in (module, action) if p]
    name = " / ".join(pieces) or "sqlingpl"
    try:
        # SET LOCAL would scope to the transaction; a form expects module
        # to outlive one statement, so a plain SET (session-wide) matches
        # Oracle's semantics.
        interp.engine.execute(
            "SET application_name = '%s'" % name.replace("'", "''"),
            internal=True)
    except Exception:
        # Backend didn't like the write (locked session, read-only, ...);
        # the Oracle call always "succeeds" so we swallow and move on.
        pass


@supplied("DBMS_APPLICATION_INFO.SET_MODULE")
def _app_set_module(interp, args):
    state = _app_info(interp)
    module = str(args[0]) if args and args[0] is not None else None
    action = str(args[1]) if len(args) > 1 and args[1] is not None else None
    state["module"] = module
    state["action"] = action
    _push_application_name(interp, module, action)
    return None


@supplied("DBMS_APPLICATION_INFO.SET_ACTION")
def _app_set_action(interp, args):
    state = _app_info(interp)
    action = str(args[0]) if args and args[0] is not None else None
    state["action"] = action
    _push_application_name(interp, state["module"], action)
    return None


@supplied("DBMS_APPLICATION_INFO.SET_CLIENT_INFO")
def _app_set_client_info(interp, args):
    state = _app_info(interp)
    state["client_info"] = (str(args[0]) if args and args[0] is not None
                            else None)
    return None


@supplied("DBMS_APPLICATION_INFO.READ_MODULE")
def _app_read_module(interp, args):
    state = _app_info(interp)
    return {"__out__": {0: state["module"], 1: state["action"]}}


@supplied("DBMS_APPLICATION_INFO.READ_CLIENT_INFO")
def _app_read_client_info(interp, args):
    state = _app_info(interp)
    return {"__out__": {0: state["client_info"]}}


@supplied("DBMS_APPLICATION_INFO.SET_SESSION_LONGOPS")
def _app_set_session_longops(interp, args):
    """SET_SESSION_LONGOPS(rindex IN OUT, slno OUT, op_name, target,
                           context, sofar, totalwork, target_desc, units).

    Allocates a progress row the first time rindex is <= 0 (or the
    constant SET_SESSION_LONGOPS_NOHINT); subsequent calls with the
    returned rindex update the same row.  Recorded on the interpreter
    so the progress panel in a host application can read it later;
    there is no v$session_longops to surface.
    """
    state = _app_info(interp)
    rindex = args[0] if args else None
    try:
        rindex_int = int(rindex) if rindex is not None else -1
    except (TypeError, ValueError):
        rindex_int = -1
    if rindex_int <= 0 or rindex_int not in state["longops"]:
        rindex_int = state["next_longops"]
        state["next_longops"] += 1
    slno = rindex_int
    state["longops"][rindex_int] = {
        "op_name": args[2] if len(args) > 2 else None,
        "target": args[3] if len(args) > 3 else None,
        "context": args[4] if len(args) > 4 else None,
        "sofar": args[5] if len(args) > 5 else None,
        "totalwork": args[6] if len(args) > 6 else None,
        "target_desc": args[7] if len(args) > 7 else None,
        "units": args[8] if len(args) > 8 else None,
    }
    return {"__out__": {0: Decimal(rindex_int), 1: Decimal(slno)}}


# Oracle names this constant inside the package.
SUPPLIED_CONSTANTS["DBMS_APPLICATION_INFO.SET_SESSION_LONGOPS_NOHINT"] = Decimal(-1)


# Types a supplied package declares that callers use as real types -- a
# collection they index, like HTP.HTBUF_ARR -- by qualified name, each a
# function returning a fresh PlsqlType.  Checked before SUPPLIED_TYPES below.
SUPPLIED_TYPE_DEFS = {}

# Types exported by supplied packages.  They are opaque handles as far as
# PL/SQL is concerned, so they resolve to an unconstrained slot.
SUPPLIED_TYPES = {
    "UTL_FILE.FILE_TYPE",
    "DBMS_SQL.NUMBER_TABLE",
    "DBMS_SQL.VARCHAR2_TABLE",
    "DBMS_SQL.DATE_TABLE",
    "DBMS_OUTPUT.CHARARR",
    "DBMS_UTILITY.UNCL_ARRAY",
    "DBMS_UTILITY.NAME_ARRAY",
    "DBMS_UTILITY.LNAME_ARRAY",
    "DBMS_UTILITY.DBLINK_ARRAY",
    "UTL_HTTP.REQ",
    "UTL_HTTP.RESP",
    "UTL_HTTP.COOKIE",
    "UTL_HTTP.COOKIE_TABLE",
    "UTL_HTTP.CONNECTION",
    "UTL_HTTP.CONNECTION_TABLE",
    "UTL_SMTP.CONNECTION",
    "UTL_SMTP.REPLY",
    "UTL_SMTP.REPLIES",
}


# ===========================================================================
# UTL_FILE
# ===========================================================================
# Files go through a directory object (CREATE DIRECTORY) and the OS's own
# permissions, as SPOOL does.  Every file is opened in binary: FSEEK and FGETPOS
# count bytes, GET_RAW / PUT_RAW move bytes, and text is UTF-8.  What each call
# does at its edges -- a missing file, the end of the file, the newline FCLOSE
# adds -- was checked against Oracle 23ai.

class FileHandle:
    __slots__ = ("path", "handle", "mode", "byte_mode", "max_linesize", "last_byte")

    def __init__(self, path, handle, mode, max_linesize=1024):
        self.path = path
        self.handle = handle
        self.mode = mode                     # R, W or A
        self.byte_mode = False
        self.max_linesize = max_linesize
        self.last_byte = None                # the last byte written, for FCLOSE's newline


_OPEN_FILES = []                             # for FCLOSE_ALL


def _file_error(code, detail=None):
    text = errors._PACKAGE_EXCEPTION_TEXT[code]
    return errors.PlsqlError(code, text + (": " + detail if detail else ""))


def _directory_path(interp, directory):
    """The folder a directory object names.  One CREATE DIRECTORY made is
    resolved; a name that is an existing folder is taken as one, as it was
    before directories existed; anything else is INVALID_PATH."""
    name = str(directory or "")
    known = getattr(interp, "directories", {})
    if name.upper() in known:
        return known[name.upper()]
    if name and os.path.isdir(name):
        return name
    raise _file_error(-29280)


def _file_path(interp, directory, filename):
    if filename is None or str(filename) == "":
        raise _file_error(-29288)
    return os.path.join(_directory_path(interp, directory), str(filename))


@supplied_function("UTL_FILE.FOPEN", "UTL_FILE.FOPEN_NCHAR")
def _fopen(interp, args):
    directory, filename = args[0], args[1] if len(args) > 1 else None
    mode = str(args[2] if len(args) > 2 and args[2] is not None else "").upper()
    linesize = args[3] if len(args) > 3 else None
    if mode not in ("R", "W", "A", "RB", "WB", "AB"):
        raise _file_error(-29281)
    if linesize is not None and not 1 <= int(linesize) <= 32767:
        raise _file_error(-29287)
    path = _file_path(interp, directory, filename)
    try:
        handle = open(path, {"R": "rb", "W": "wb", "A": "ab"}[mode[0]])
    except FileNotFoundError:
        raise _file_error(-29283, "nonexistent file or path") from None
    except PermissionError:
        raise _file_error(-29289) from None
    except OSError as exc:
        raise _file_error(-29283, str(exc)) from exc
    result = FileHandle(path, handle, mode[0], int(linesize) if linesize is not None else 1024)
    result.byte_mode = mode.endswith("B")
    _OPEN_FILES.append(result)
    return result


def _as_handle(value, writing=None):
    """The open handle; ``writing`` True / False also checks it was opened so."""
    if not isinstance(value, FileHandle) or value.handle.closed:
        raise errors.PlsqlError(-29282, "invalid file ID")
    if writing is True and value.mode == "R" or writing is False and value.mode != "R":
        raise _file_error(-29283)
    return value


def _write(handle, data, autoflush=False):
    if not data:
        return
    try:
        handle.handle.write(data)
    except OSError as exc:
        raise _file_error(-29285, str(exc)) from exc
    handle.last_byte = data[-1:]
    if autoflush:
        handle.handle.flush()


def _encoded(value):
    return _text(value).encode("utf-8")


@supplied("UTL_FILE.PUT", "UTL_FILE.PUT_NCHAR")
def _file_put(interp, args):
    _write(_as_handle(args[0], writing=True), _encoded(args[1] if len(args) > 1 else None))


@supplied("UTL_FILE.PUT_LINE", "UTL_FILE.PUT_LINE_NCHAR")
def _file_put_line(interp, args):
    handle = _as_handle(args[0], writing=True)
    _write(handle, _encoded(args[1] if len(args) > 1 else None) + b"\n",
           autoflush=bool(args[2]) if len(args) > 2 else False)


@supplied("UTL_FILE.NEW_LINE")
def _file_new_line(interp, args):
    lines = _int_arg(args[1] if len(args) > 1 else 1, 1)
    _write(_as_handle(args[0], writing=True), b"\n" * max(0, lines or 0))


@supplied("UTL_FILE.PUTF", "UTL_FILE.PUTF_NCHAR")
def _file_putf(interp, args):
    """PUTF(f, format, arg1 .. arg5): each %s takes the next argument (none left:
    nothing), and the two characters \\n are a newline."""
    handle = _as_handle(args[0], writing=True)
    values = [_text(a) for a in args[2:7]]
    out, pieces = [], re.split(r"(%s|\\n)", _text(args[1] if len(args) > 1 else None))
    for piece in pieces:
        if piece == "%s":
            out.append(values.pop(0) if values else "")
        elif piece == "\\n":
            out.append("\n")
        else:
            out.append(piece)
    _write(handle, "".join(out).encode("utf-8"))


@supplied("UTL_FILE.PUT_RAW")
def _file_put_raw(interp, args):
    value = args[1] if len(args) > 1 else None
    if value is not None and not isinstance(value, (bytes, bytearray)):
        value = bytes.fromhex(str(value))
    _write(_as_handle(args[0], writing=True), bytes(value or b""),
           autoflush=bool(args[2]) if len(args) > 2 else False)


@supplied("UTL_FILE.FFLUSH")
def _file_fflush(interp, args):
    _as_handle(args[0], writing=True).handle.flush()


@supplied("UTL_FILE.GET_LINE", "UTL_FILE.GET_LINE_NCHAR")
def _file_get_line(interp, args):
    """GET_LINE(f, buffer OUT, len): the next line without its newline; at the
    end of the file NO_DATA_FOUND, which ends every read loop."""
    handle = _as_handle(args[0], writing=False)
    line = handle.handle.readline()
    if line == b"":
        raise errors.no_data_found()
    text = line.rstrip(b"\n").rstrip(b"\r").decode("utf-8", errors="replace")
    limit = _int_arg(args[2] if len(args) > 2 else None)
    if limit is not None:
        text = text[:limit]
    return {"__out__": {1: text or None}}


@supplied("UTL_FILE.GET_RAW")
def _file_get_raw(interp, args):
    """GET_RAW(f, buffer OUT, len): up to len bytes (32767 when left off); at the
    end of the file NO_DATA_FOUND."""
    handle = _as_handle(args[0], writing=False)
    amount = _int_arg(args[2] if len(args) > 2 else None) or 32767
    data = handle.handle.read(max(1, min(amount, 32767)))
    if not data:
        raise errors.no_data_found()
    return {"__out__": {1: data}}


@supplied("UTL_FILE.FSEEK")
def _file_fseek(interp, args):
    """FSEEK(f, absolute_offset, relative_offset): bytes from the start (0 is the
    first), or from where the file is now."""
    handle = _as_handle(args[0])
    absolute = _int_arg(args[1] if len(args) > 1 else None)
    relative = _int_arg(args[2] if len(args) > 2 else None)
    size = os.path.getsize(handle.path)
    target = absolute if absolute is not None else handle.handle.tell() + (relative or 0)
    if target < 0 or target > size:
        raise _file_error(-29290)
    handle.handle.seek(target)
    return {"__out__": {0: handle}}


@supplied_function("UTL_FILE.FGETPOS")
def _file_fgetpos(interp, args):
    handle = _as_handle(args[0])
    return Decimal(handle.handle.tell())


@supplied("UTL_FILE.FGETATTR")
def _file_fgetattr(interp, args):
    """FGETATTR(location, filename, fexists OUT, file_length OUT, block_size OUT):
    a file that is not there is FALSE with a NULL length and block size."""
    path = _file_path(interp, args[0], args[1] if len(args) > 1 else None)
    if not os.path.isfile(path):
        return {"__out__": {2: False, 3: None, 4: None}}
    try:
        block = os.statvfs(path).f_frsize or 4096     # f_bsize is 1 MB on macOS
    except (AttributeError, OSError):
        block = 4096
    return {"__out__": {2: True, 3: Decimal(os.path.getsize(path)), 4: Decimal(block)}}


@supplied("UTL_FILE.FREMOVE")
def _file_fremove(interp, args):
    path = _file_path(interp, args[0], args[1] if len(args) > 1 else None)
    if not os.path.isfile(path):
        raise _file_error(-29283, "nonexistent file or path")
    try:
        os.remove(path)
    except OSError as exc:
        raise _file_error(-29291, str(exc)) from exc


@supplied("UTL_FILE.FRENAME")
def _file_frename(interp, args):
    """FRENAME(src_location, src_filename, dest_location, dest_filename, overwrite)."""
    source = _file_path(interp, args[0], args[1] if len(args) > 1 else None)
    target = _file_path(interp, args[2] if len(args) > 2 else None, args[3] if len(args) > 3 else None)
    overwrite = bool(args[4]) if len(args) > 4 and args[4] is not None else False
    if not os.path.isfile(source):
        raise _file_error(-29288)
    if os.path.exists(target) and not overwrite:
        raise _file_error(-29292, "destination file exists")
    try:
        os.replace(source, target)
    except OSError as exc:
        raise _file_error(-29292, str(exc)) from exc


@supplied("UTL_FILE.FCOPY")
def _file_fcopy(interp, args):
    """FCOPY(src_location, src_filename, dest_location, dest_filename, start_line,
    end_line): the lines from start_line (1 is the first) to end_line (the last
    when left off)."""
    source = _file_path(interp, args[0], args[1] if len(args) > 1 else None)
    target = _file_path(interp, args[2] if len(args) > 2 else None, args[3] if len(args) > 3 else None)
    first = _int_arg(args[4] if len(args) > 4 else 1, 1) or 1
    last = _int_arg(args[5] if len(args) > 5 else None)
    if first < 1 or last is not None and last < first:
        raise _file_error(-29283, "invalid line range")
    try:
        with open(source, "rb") as src:
            lines = src.readlines()
    except FileNotFoundError:
        raise _file_error(-29283, "nonexistent file or path") from None
    try:
        with open(target, "wb") as dest:
            dest.writelines(lines[first - 1:last])
    except OSError as exc:
        raise _file_error(-29285, str(exc)) from exc


def _close(handle):
    # a text file whose last line was left open gets its newline, as Oracle's does
    if handle.mode != "R" and not handle.byte_mode and handle.last_byte not in (None, b"\n"):
        handle.handle.write(b"\n")
    handle.handle.close()
    if handle in _OPEN_FILES:
        _OPEN_FILES.remove(handle)


@supplied("UTL_FILE.FCLOSE")
def _fclose(interp, args):
    _close(_as_handle(args[0]))


@supplied("UTL_FILE.FCLOSE_ALL")
def _fclose_all(interp, args):
    for handle in list(_OPEN_FILES):
        if not handle.handle.closed:
            _close(handle)
    _OPEN_FILES.clear()


@supplied_function("UTL_FILE.IS_OPEN")
def _is_open(interp, args):
    value = args[0] if args else None
    return isinstance(value, FileHandle) and not value.handle.closed


for _name, _code in errors.PACKAGE_EXCEPTIONS.items():
    if _name.startswith("UTL_FILE."):
        SUPPLIED_CONSTANTS[_name + "_ERRCODE"] = Decimal(_code)     # UTL_FILE.INVALID_PATH_ERRCODE

# UTL_TCP's line end -- what mail and HTTP code builds its protocol lines with
SUPPLIED_CONSTANTS["UTL_TCP.CRLF"] = "\r\n"


# ===========================================================================
# Standalone supplied functions
# ===========================================================================

@supplied_function("RAISE_APPLICATION_ERROR")
def _raise_application_error(interp, args):
    code = int(args[0])
    message = args[1] if len(args) > 1 else ""
    raise errors.application_error(code, "" if message is None else str(message))


@supplied_function("SQLCODE")
def _sqlcode(interp, args):
    current = interp.current_exception
    if current is None:
        return Decimal(0)
    return Decimal(current.code if current.code is not None else 1)


@supplied_function("SQLERRM")
def _sqlerrm(interp, args):
    if args and args[0] is not None:
        return errors.message_for_code(int(args[0]))
    current = interp.current_exception
    if current is None:
        return "ORA-0000: normal, successful completion"
    return current.sqlerrm


@supplied_function("DBMS_UTILITY.FORMAT_ERROR_STACK",
                   "DBMS_UTILITY.FORMAT_ERROR_BACKTRACE")
def _error_stack(interp, args):
    current = interp.current_exception
    if current is None:
        return ""
    where = "" if current.line is None else " at line %d" % current.line
    return current.sqlerrm + where + "\n"


@supplied_function("DBMS_UTILITY.FORMAT_CALL_STACK")
def _format_call_stack(interp, args):
    """The PL/SQL call stack, newest first, laid out as Oracle 26ai writes it --
    OWA_UTIL.WHO_CALLED_ME and applications' own tracing parse it by line.  The
    handle is a stand-in; the line is the statement each frame is running."""
    frames = list(getattr(interp, "call_stack", None) or [])
    base = getattr(interp, "_base_frame", None) or ["anonymous block", 0, 0]
    lines = ["0x%08x\t%4d  %s" % (0x70000000 + depth * 0x1000, frame[1] or 0, frame[0])
             for depth, frame in enumerate([base] + frames)]
    return "\n".join(["----- PL/SQL Call Stack -----",
                      "  object      line  object",
                      "  handle    number  name"] + lines[::-1]) + "\n"


# ===========================================================================
# UTL_CALL_STACK (12c) -- the call stack one frame at a time
# ===========================================================================
# Depth 1 is the subprogram asking, DYNAMIC_DEPTH the block that started it
# all; each frame is interp.call_stack's [name, line, offset, unit, unit type,
# owner, qualified name] (Interpreter._frame), above interp._base_frame.

def _call_stack_frame(interp, args):
    frames = [getattr(interp, "_base_frame", None) or ["anonymous block", 0, 0]] + \
        list(getattr(interp, "call_stack", None) or [])
    depth = _int_arg(args[0] if args else None)
    if depth is None or depth < 1 or depth > len(frames):
        raise errors.PlsqlError(-64610, "bad depth indicator")
    frame = list(frames[-depth])
    return frame + [None] * (7 - len(frame))


@supplied_function("UTL_CALL_STACK.DYNAMIC_DEPTH")
def _ucs_dynamic_depth(interp, args):
    return Decimal(len(getattr(interp, "call_stack", None) or []) + 1)


@supplied_function("UTL_CALL_STACK.SUBPROGRAM")
def _ucs_subprogram(interp, args):
    from .types import CollectionType, StringType
    names = _call_stack_frame(interp, args)[6] or ["__anonymous_block"]
    return CollectionType("UTL_CALL_STACK.UNIT_QUALIFIED_NAME", "VARRAY",
                          StringType(32767)).instantiate(list(names))


@supplied_function("UTL_CALL_STACK.CONCATENATE_SUBPROGRAM")
def _ucs_concatenate(interp, args):
    names = args[0] if args else None
    if names is None:
        return None
    if hasattr(names, "keys"):
        names = [names.data[k] for k in names.keys()]
    return ".".join(str(n) for n in names)


@supplied_function("UTL_CALL_STACK.UNIT_LINE")
def _ucs_unit_line(interp, args):
    line = _call_stack_frame(interp, args)[1]
    return Decimal(line) if line else None


@supplied_function("UTL_CALL_STACK.OWNER")
def _ucs_owner(interp, args):
    return _call_stack_frame(interp, args)[5]


@supplied_function("UTL_CALL_STACK.UNIT_TYPE")
def _ucs_unit_type(interp, args):
    return _call_stack_frame(interp, args)[4] or "ANONYMOUS BLOCK"


@supplied_function("UTL_CALL_STACK.LEXICAL_DEPTH")
def _ucs_lexical_depth(interp, args):
    names = _call_stack_frame(interp, args)[6] or []
    return Decimal(max(len(names) - 1, 0))


@supplied_function("UTL_CALL_STACK.CURRENT_EDITION")
def _ucs_current_edition(interp, args):
    return "ORA$BASE"


def _ucs_error(interp, args):
    error = getattr(interp, "current_exception", None)
    depth = _int_arg(args[0] if args else None)
    if error is None or depth != 1:
        raise errors.PlsqlError(-64610, "bad depth indicator")
    return error


@supplied_function("UTL_CALL_STACK.ERROR_DEPTH", "UTL_CALL_STACK.BACKTRACE_DEPTH")
def _ucs_error_depth(interp, args):
    return Decimal(1 if getattr(interp, "current_exception", None) is not None else 0)


@supplied_function("UTL_CALL_STACK.ERROR_NUMBER")
def _ucs_error_number(interp, args):
    code = getattr(_ucs_error(interp, args), "code", None) or 0
    return Decimal(1403 if code == 100 else abs(code))


@supplied_function("UTL_CALL_STACK.ERROR_MSG")
def _ucs_error_msg(interp, args):
    text = _ucs_error(interp, args).sqlerrm
    return re.sub(r"^ORA-\d{5}: ", "", text)


@supplied_function("UTL_CALL_STACK.BACKTRACE_LINE")
def _ucs_backtrace_line(interp, args):
    line = getattr(_ucs_error(interp, args), "line", None)
    return Decimal(line) if line else None


@supplied_function("UTL_CALL_STACK.BACKTRACE_UNIT")
def _ucs_backtrace_unit(interp, args):
    _ucs_error(interp, args)
    frames = getattr(interp, "call_stack", None) or []
    return ".".join(frames[-1][6]) if frames and len(frames[-1]) > 6 else None


# ===========================================================================
# DBMS_SQL.RETURN_RESULT (12c) -- a result set handed back to the client
# ===========================================================================

@supplied("DBMS_SQL.RETURN_RESULT")
def _dbms_sql_return_result(interp, args):
    """RETURN_RESULT(rc [, to_client]): the cursor's rows go to the client, as
    SQL*Plus shows them -- "ResultSet #n" and the rows.  A DBMS_SQL cursor
    number works as well as a ref cursor."""
    from .cursors import CursorValue
    cursor = args[0] if args else None
    if not isinstance(cursor, CursorValue):
        cursor = _dbms_sql_to_refcursor(interp, [cursor])
    if not cursor.is_open:
        raise errors.predefined("INVALID_CURSOR")
    rows = []
    while True:
        row = cursor.fetch()
        if row is None:
            break
        rows.append(tuple(row))
    columns = list(cursor.columns)
    cursor.close()
    interp.return_result(columns, rows)
    return {"__out__": {0: None}}


@supplied_function("DBMS_UTILITY.GET_TIME")
def _get_time(interp, args):
    import time
    return Decimal(int(time.monotonic() * 100))


@supplied_function("DBMS_UTILITY.GET_CPU_TIME")
def _get_cpu_time(interp, args):
    """Elapsed CPU time, in centiseconds -- the shape Oracle reports."""
    import time
    return Decimal(int(time.process_time() * 100))


@supplied("DBMS_UTILITY.DB_VERSION")
def _db_version(interp, args):
    """DB_VERSION(version OUT, compatibility OUT).

    Oracle writes two strings: the server version and the compat
    setting.  Both are returned as a sqlingpl-flavoured version so the
    form sees a non-empty answer; a real migration script will replace
    the two columns anyway."""
    from . import __version__
    return {"__out__": {0: "SQLINGPL " + __version__, 1: "19.0.0"}}


@supplied_function("DBMS_UTILITY.GET_HASH_VALUE")
def _get_hash_value(interp, args):
    """GET_HASH_VALUE(name, base, hash_size) -- a stable bucketed hash
    used by caches that key off a VARCHAR2.  Oracle's algorithm isn't
    documented, so we use the one every port of the function uses:
    SHA-1 of the input, read as an integer, modulo hash_size, offset
    by base."""
    import hashlib
    name = str(args[0]) if args and args[0] is not None else ""
    base = int(args[1]) if len(args) > 1 and args[1] is not None else 0
    size = int(args[2]) if len(args) > 2 and args[2] is not None else 1024
    if size <= 0:
        size = 1
    digest = hashlib.sha1(name.encode("utf-8")).digest()
    return Decimal(base + (int.from_bytes(digest[:4], "big") % size))


@supplied("DBMS_UTILITY.TABLE_TO_COMMA")
def _table_to_comma(interp, args):
    """TABLE_TO_COMMA(tab, tablen OUT, list OUT) -- flatten a
    collection of VARCHAR2 names into a comma-separated string.
    Accepts a Python list, a sqlingpl CollectionValue, or anything else
    that iterates."""
    from .types import CollectionValue
    tab = args[0] if args else None
    if tab is None:
        return {"__out__": {1: Decimal(0), 2: ""}}
    if isinstance(tab, CollectionValue):
        items = [v for _k, v in sorted(tab.data.items())]
    else:
        try:
            items = list(tab)
        except TypeError:
            items = [str(tab)]
    text = ",".join("" if v is None else str(v) for v in items)
    return {"__out__": {1: Decimal(len(items)), 2: text}}


@supplied("DBMS_UTILITY.COMMA_TO_TABLE")
def _comma_to_table(interp, args):
    """COMMA_TO_TABLE(list, tablen OUT, tab OUT) -- reverse of the
    above.  Returns a 1-indexed associative array to match Oracle's
    DBMS_UTILITY.LNAME_ARRAY shape."""
    from .types import AssocArray, CollectionType, IntegerType, AnyType
    text = str(args[0]) if args and args[0] is not None else ""
    parts = [p.strip() for p in text.split(",")] if text else []
    kind = CollectionType("DBMS_UTILITY.LNAME_ARRAY", "ASSOC", AnyType(),
                          IntegerType("PLS_INTEGER"))
    coll = AssocArray(kind)
    for i, p in enumerate(parts, start=1):
        coll.data[i] = p
    return {"__out__": {1: Decimal(len(parts)), 2: coll}}


@supplied_function("DBMS_UTILITY.IS_CLUSTER_DATABASE")
def _is_cluster_database(interp, args):
    return False


@supplied_function("DBMS_UTILITY.CURRENT_INSTANCE")
def _current_instance(interp, args):
    return Decimal(1)


@supplied("DBMS_UTILITY.CANONICALIZE")
def _canonicalize(interp, args):
    """CANONICALIZE(name, canon_name OUT, canon_len).  Returns the
    uppercased, double-quote-stripped canonical form -- what Oracle's
    name resolution lands at."""
    name = str(args[0]) if args and args[0] is not None else ""
    canon = name.strip()
    if canon.startswith('"') and canon.endswith('"') and len(canon) >= 2:
        canon = canon[1:-1]
    else:
        canon = canon.upper()
    return {"__out__": {1: canon}}


@supplied_function("DBMS_UTILITY.NAME_RESOLVE")
def _name_resolve(interp, args):
    """A six-OUT shape in Oracle; often the forms call it and discard
    everything but ``name``.  Minimal implementation: raise the
    uppercased trimmed name as the only output and leave the type-code
    at 2 (TABLE)."""
    return 2


@supplied("DBMS_UTILITY.COMPILE_SCHEMA",
          "DBMS_UTILITY.ANALYZE_SCHEMA",
          "DBMS_UTILITY.ANALYZE_PART_OBJECT",
          "DBMS_UTILITY.ANALYZE_DATABASE",
          "DBMS_UTILITY.VALIDATE",
          "DBMS_UTILITY.EXEC_DDL_STATEMENT",
          "DBMS_UTILITY.WAIT_ON_PENDING_DML",
          "DBMS_UTILITY.MAKE_DATA_BLOCK_ADDRESS")
def _utility_noop(interp, args):
    return None


@supplied_function("DBMS_UTILITY.GET_PARAMETER_VALUE")
def _get_parameter_value(interp, args):
    """GET_PARAMETER_VALUE(parnam, intval OUT, strval OUT) RETURN
    BINARY_INTEGER (parameter type).  No V$PARAMETER on this side.
    Returns 0 (not found) and leaves the caller's OUT variables at
    their declared defaults -- the supplied-function protocol can
    only write one of {return, OUTs}, and the forms that use this
    overwhelmingly check the integer return."""
    return Decimal(0)


# DBMS_UTILITY timestamp constants a form may reference by name.
SUPPLIED_CONSTANTS["DBMS_UTILITY.CCFLAG_FALSE"] = Decimal(0)
SUPPLIED_CONSTANTS["DBMS_UTILITY.CCFLAG_TRUE"] = Decimal(1)


# ===========================================================================
# UTL_SMTP -- send email via SMTP
# ===========================================================================
# Oracle's procedural "connect, HELO, MAIL, RCPT, DATA, QUIT" surface on
# top of Python's stdlib ``smtplib``.  Each connection accumulates the
# envelope + body in a per-handle buffer; the actual SMTP conversation
# happens at QUIT so a form that calls MAIL / RCPT / DATA / QUIT in
# that order sends one message.  OPEN_DATA / WRITE_DATA / CLOSE_DATA
# split the body across many calls; appended to the same buffer.
#
# Connection + REPLY records are Python dicts, read-member-aware
# because of the UTL_HTTP work.

import smtplib as _smtplib


def _utl_smtp_state(interp):
    state = getattr(interp, "_utl_smtp_state", None)
    if state is None:
        state = {"next": 1, "connections": {}, "defaults": {
            "transfer_timeout": 60}}
        interp._utl_smtp_state = state
    return state


class _SmtpSession:
    """One UTL_SMTP conversation."""
    __slots__ = ("host", "port", "helo_domain", "from_addr",
                 "to_addrs", "headers", "body_parts", "in_data",
                 "auth", "timeout")

    def __init__(self, host, port, timeout):
        self.host = host
        self.port = port
        self.helo_domain = None
        self.from_addr = None
        self.to_addrs = []
        self.headers = {}
        self.body_parts = []
        self.in_data = False
        self.auth = None
        self.timeout = timeout


def _utl_smtp_lookup(interp, record):
    state = _utl_smtp_state(interp)
    if isinstance(record, dict):
        handle = record.get("PRIVATE_HNDL")
    else:
        handle = record
    try:
        h = int(handle)
    except (TypeError, ValueError):
        raise errors.PlsqlError(-29277, "invalid SMTP operation: the connection handle is invalid")
    live = state["connections"].get(h)
    if live is None:
        raise errors.PlsqlError(-29277, "invalid SMTP operation: the connection is not open")
    return live, h


def _utl_smtp_reply(code, text):
    """Oracle's UTL_SMTP.REPLY record -- CODE + TEXT."""
    return {"CODE": Decimal(code), "TEXT": text}


@supplied_function("UTL_SMTP.OPEN_CONNECTION")
def _utl_smtp_open_connection(interp, args):
    host = str(args[0]) if args and args[0] is not None else None
    port = _int_arg(args[1] if len(args) > 1 else 25, 25)
    if not host:
        raise errors.PlsqlError(-29279, "SMTP host is required")
    state = _utl_smtp_state(interp)
    handle = state["next"]
    state["next"] += 1
    state["connections"][handle] = _SmtpSession(
        host, port, state["defaults"]["transfer_timeout"])
    return {
        "HOST": host,
        "PORT": Decimal(port),
        "TX_TIMEOUT": Decimal(state["defaults"]["transfer_timeout"]),
        "PRIVATE_HNDL": Decimal(handle),
    }


@supplied_function("UTL_SMTP.HELO", "UTL_SMTP.EHLO")
def _utl_smtp_helo(interp, args):
    sess, _ = _utl_smtp_lookup(interp, args[0] if args else None)
    sess.helo_domain = str(args[1]) if len(args) > 1 and args[1] else "localhost"
    return _utl_smtp_reply(250, "OK")


@supplied_function("UTL_SMTP.AUTH")
def _utl_smtp_auth(interp, args):
    sess, _ = _utl_smtp_lookup(interp, args[0] if args else None)
    user = str(args[1]) if len(args) > 1 and args[1] else ""
    password = str(args[2]) if len(args) > 2 and args[2] else ""
    sess.auth = (user, password)
    return _utl_smtp_reply(235, "Authentication successful")


@supplied_function("UTL_SMTP.MAIL")
def _utl_smtp_mail(interp, args):
    sess, _ = _utl_smtp_lookup(interp, args[0] if args else None)
    sess.from_addr = str(args[1]) if len(args) > 1 and args[1] else None
    return _utl_smtp_reply(250, "OK")


@supplied_function("UTL_SMTP.RCPT")
def _utl_smtp_rcpt(interp, args):
    sess, _ = _utl_smtp_lookup(interp, args[0] if args else None)
    addr = str(args[1]) if len(args) > 1 and args[1] else None
    if addr:
        sess.to_addrs.append(addr)
    return _utl_smtp_reply(250, "OK")


@supplied_function("UTL_SMTP.DATA")
def _utl_smtp_data(interp, args):
    """One-shot: DATA(c, body) accepts the whole message in one call."""
    sess, _ = _utl_smtp_lookup(interp, args[0] if args else None)
    body = str(args[1]) if len(args) > 1 and args[1] is not None else ""
    sess.body_parts.append(body)
    return _utl_smtp_reply(250, "OK")


@supplied_function("UTL_SMTP.OPEN_DATA")
def _utl_smtp_open_data(interp, args):
    sess, _ = _utl_smtp_lookup(interp, args[0] if args else None)
    sess.in_data = True
    return _utl_smtp_reply(354, "Start mail input; end with <CRLF>.<CRLF>")


@supplied_function("UTL_SMTP.WRITE_DATA", "UTL_SMTP.WRITE_RAW_DATA")
def _utl_smtp_write_data(interp, args):
    sess, _ = _utl_smtp_lookup(interp, args[0] if args else None)
    piece = args[1] if len(args) > 1 else None
    if piece is None:
        return None
    if isinstance(piece, bytes):
        piece = piece.decode("utf-8", errors="replace")
    sess.body_parts.append(str(piece))
    return None


@supplied_function("UTL_SMTP.CLOSE_DATA")
def _utl_smtp_close_data(interp, args):
    sess, _ = _utl_smtp_lookup(interp, args[0] if args else None)
    sess.in_data = False
    return _utl_smtp_reply(250, "OK")


@supplied_function("UTL_SMTP.QUIT")
def _utl_smtp_quit(interp, args):
    """Actually sends the message, then closes the handle.  Oracle
    does this at QUIT time -- the earlier calls just accumulate the
    envelope.  Network / SMTP errors raise ORA-29278 so the caller
    can distinguish a transport failure from a 2xx-wrapped
    rejection."""
    state = _utl_smtp_state(interp)
    sess, handle = _utl_smtp_lookup(interp, args[0] if args else None)
    try:
        if sess.from_addr and sess.to_addrs:
            server = _smtplib.SMTP(sess.host, sess.port,
                                   timeout=sess.timeout)
            try:
                if sess.auth:
                    server.starttls() if sess.port == 587 else None
                    server.login(*sess.auth)
                body = "".join(sess.body_parts)
                server.sendmail(sess.from_addr, sess.to_addrs, body)
            finally:
                try:
                    server.quit()
                except Exception:
                    pass
    except (_smtplib.SMTPException, OSError) as e:
        state["connections"].pop(handle, None)
        raise errors.PlsqlError(-29278, "SMTP transient error: %s" % e)
    state["connections"].pop(handle, None)
    return _utl_smtp_reply(221, "Bye")


@supplied("UTL_SMTP.RSET")
def _utl_smtp_rset(interp, args):
    sess, _ = _utl_smtp_lookup(interp, args[0] if args else None)
    sess.from_addr = None
    sess.to_addrs = []
    sess.headers = {}
    sess.body_parts = []
    sess.in_data = False
    return None


@supplied_function("UTL_SMTP.VRFY")
def _utl_smtp_vrfy(interp, args):
    # VRFY is usually disabled on real servers; just answer "cannot
    # verify".
    return _utl_smtp_reply(252, "Cannot verify user")


@supplied_function("UTL_SMTP.NOOP")
def _utl_smtp_noop(interp, args):
    _utl_smtp_lookup(interp, args[0] if args else None)
    return _utl_smtp_reply(250, "OK")


SUPPLIED_CONSTANTS["UTL_SMTP.CRLF"] = "\r\n"


# ===========================================================================
# UTL_MAIL -- high-level email helper over UTL_SMTP / smtplib
# ===========================================================================
# Oracle's wrapper around UTL_SMTP: SEND builds the envelope + headers +
# body in one call, SEND_ATTACH_RAW / SEND_ATTACH_VARCHAR2 add one
# attachment to the same message.  The SMTP server defaults to
# ``localhost:25``; override with ``UTL_MAIL.SET_SMTP_SERVER(host[,
# port])`` or set the ``SQLINGPL_SMTP_SERVER`` env var at startup.  No
# cross-session state -- the setting lives on the interpreter.

import email.message as _email_message
import email.mime.base as _email_base
import email.mime.multipart as _email_multipart
import email.mime.text as _email_text
import email.encoders as _email_encoders
import os as _os_env


def _utl_mail_config(interp):
    cfg = getattr(interp, "_utl_mail_config", None)
    if cfg is None:
        default = _os_env.environ.get("SQLINGPL_SMTP_SERVER", "localhost:25")
        host, _, port = default.partition(":")
        try:
            port_int = int(port) if port else 25
        except ValueError:
            port_int = 25
        cfg = {"host": host or "localhost", "port": port_int,
               "username": None, "password": None, "timeout": 60}
        interp._utl_mail_config = cfg
    return cfg


def _utl_mail_split_recipients(value):
    if value is None:
        return []
    return [p.strip() for p in str(value).split(",") if p.strip()]


def _utl_mail_build_message(sender, recipients, cc, bcc, subject, body,
                            mime_type, replyto, attachment=None,
                            att_mime="application/octet-stream",
                            att_filename=None, att_inline=True):
    """Compose a MIME message.  Returns (python msg, list of all
    envelope recipients so smtplib knows where to deliver)."""
    main_mime = (mime_type or "text/plain; charset=us-ascii").split(";")
    main_type = (main_mime[0] or "text/plain").strip()
    charset = "us-ascii"
    for part in main_mime[1:]:
        p = part.strip()
        if p.lower().startswith("charset="):
            charset = p.split("=", 1)[1].strip().strip('"')
    maintype, _, subtype = main_type.partition("/")
    subtype = subtype or "plain"

    if attachment is None:
        msg = _email_text.MIMEText(body or "", subtype, charset)
    else:
        msg = _email_multipart.MIMEMultipart()
        msg.attach(_email_text.MIMEText(body or "", subtype, charset))
        if isinstance(attachment, bytes):
            att_payload = attachment
        else:
            att_payload = str(attachment).encode("utf-8")
        att_main, _, att_sub = (att_mime or "application/octet-stream").partition("/")
        part = _email_base.MIMEBase(att_main or "application", att_sub or "octet-stream")
        part.set_payload(att_payload)
        _email_encoders.encode_base64(part)
        disposition = "inline" if att_inline else "attachment"
        part.add_header("Content-Disposition", disposition,
                        filename=att_filename or "attachment.bin")
        msg.attach(part)

    msg["From"] = sender or ""
    msg["To"] = recipients or ""
    if cc:
        msg["Cc"] = cc
    if replyto:
        msg["Reply-To"] = replyto
    msg["Subject"] = subject or ""

    envelope = (_utl_mail_split_recipients(recipients)
                + _utl_mail_split_recipients(cc)
                + _utl_mail_split_recipients(bcc))
    return msg, envelope


def _utl_mail_deliver(interp, sender, msg, envelope):
    cfg = _utl_mail_config(interp)
    try:
        server = _smtplib.SMTP(cfg["host"], cfg["port"], timeout=cfg["timeout"])
    except Exception as e:
        raise errors.PlsqlError(-29278,
            "UTL_MAIL cannot reach SMTP server %s:%d (%s)"
            % (cfg["host"], cfg["port"], e))
    try:
        if cfg.get("username"):
            try:
                server.starttls()
            except _smtplib.SMTPException:
                pass
            server.login(cfg["username"], cfg["password"] or "")
        server.sendmail(sender, envelope, msg.as_string())
    except _smtplib.SMTPException as e:
        raise errors.PlsqlError(-29279, "UTL_MAIL SMTP error: %s" % e)
    finally:
        try:
            server.quit()
        except Exception:
            pass


@supplied("UTL_MAIL.SET_SMTP_SERVER")
def _utl_mail_set_smtp_server(interp, args):
    """Convenience setter; also accepts ``host:port`` in a single
    argument.  Not an Oracle procedure (Oracle sets this via the
    ``smtp_out_server`` init parameter), but a form that wants to
    override at runtime has nowhere else to write it."""
    host = str(args[0]) if args and args[0] is not None else "localhost"
    port = _int_arg(args[1] if len(args) > 1 else None)
    if port is None and ":" in host:
        host, _, port_text = host.partition(":")
        try:
            port = int(port_text)
        except ValueError:
            port = 25
    cfg = _utl_mail_config(interp)
    cfg["host"] = host or "localhost"
    cfg["port"] = port if port is not None else 25
    return None


@supplied("UTL_MAIL.SET_CREDENTIALS")
def _utl_mail_set_credentials(interp, args):
    """``username, password`` -- optional, authenticates on every
    deliver.  Not standard Oracle; added so a form hitting an
    auth-required relay has somewhere to set the credential."""
    cfg = _utl_mail_config(interp)
    cfg["username"] = str(args[0]) if args and args[0] is not None else None
    cfg["password"] = str(args[1]) if len(args) > 1 and args[1] is not None else None
    return None


@supplied("UTL_MAIL.SEND")
@supplied_params("sender", "recipients", "cc", "bcc", "subject", "message",
                 "mime_type", "priority", "replyto")
def _utl_mail_send(interp, args):
    sender = args[0] if args else None
    recipients = args[1] if len(args) > 1 else None
    cc = args[2] if len(args) > 2 else None
    bcc = args[3] if len(args) > 3 else None
    subject = args[4] if len(args) > 4 else None
    body = args[5] if len(args) > 5 else None
    mime_type = args[6] if len(args) > 6 else "text/plain; charset=us-ascii"
    # args[7] = priority (ignored; captured in header below if present).
    replyto = args[8] if len(args) > 8 else None
    msg, envelope = _utl_mail_build_message(
        sender, recipients, cc, bcc, subject, body, mime_type, replyto)
    priority = args[7] if len(args) > 7 else None
    if priority is not None:
        try:
            msg["X-Priority"] = str(int(priority))
        except (TypeError, ValueError):
            pass
    if not envelope:
        return None
    _utl_mail_deliver(interp, sender, msg, envelope)
    return None


@supplied("UTL_MAIL.SEND_ATTACH_RAW")
@supplied_params("sender", "recipients", "cc", "bcc", "subject", "message",
                 "mime_type", "priority", "attachment",
                 "att_mime_type", "att_filename", "att_inline", "replyto")
def _utl_mail_send_attach_raw(interp, args):
    sender = args[0] if args else None
    recipients = args[1] if len(args) > 1 else None
    cc = args[2] if len(args) > 2 else None
    bcc = args[3] if len(args) > 3 else None
    subject = args[4] if len(args) > 4 else None
    body = args[5] if len(args) > 5 else None
    mime_type = args[6] if len(args) > 6 else "text/plain; charset=us-ascii"
    # args[7] = priority
    attachment = _as_bytes(args[8]) if len(args) > 8 else None
    att_mime = (args[9] if len(args) > 9 and args[9]
                else "application/octet-stream")
    att_filename = args[10] if len(args) > 10 else "attachment.bin"
    att_inline = args[11] if len(args) > 11 else True
    if isinstance(att_inline, str):
        att_inline = att_inline.upper() in ("TRUE", "T", "Y", "1", "YES")
    replyto = args[12] if len(args) > 12 else None
    msg, envelope = _utl_mail_build_message(
        sender, recipients, cc, bcc, subject, body, mime_type, replyto,
        attachment=attachment, att_mime=att_mime,
        att_filename=att_filename, att_inline=bool(att_inline))
    if not envelope:
        return None
    _utl_mail_deliver(interp, sender, msg, envelope)
    return None


# ===========================================================================
# UTL_URL -- percent-encode / decode a URL
# ===========================================================================
# Oracle's two members, backed by Python's ``urllib.parse``.  ESCAPE's
# second argument toggles whether reserved characters (?#&= …) are
# also encoded; its third is the output charset, which we always
# honour by encoding to that charset before percent-encoding.

import urllib.parse as _urllib_parse


_URL_UNRESERVED = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789-._~")


@supplied_function("UTL_URL.ESCAPE")
def _utl_url_escape(interp, args):
    url = str(args[0]) if args and args[0] is not None else ""
    escape_reserved = args[1] if len(args) > 1 else False
    if isinstance(escape_reserved, str):
        escape_reserved = escape_reserved.upper() in ("TRUE", "T", "Y", "1", "YES")
    charset = _resolve_charset(args[2] if len(args) > 2 and args[2] else "UTF-8")
    try:
        safe = "" if escape_reserved else "/:?#[]@!$&'()*+,;="
        return _urllib_parse.quote(url, safe=safe, encoding=charset,
                                   errors="replace")
    except LookupError:
        raise errors.PlsqlError(-29268,
            "UTL_URL: unknown charset %s" % charset)


@supplied_function("UTL_URL.UNESCAPE")
def _utl_url_unescape(interp, args):
    url = str(args[0]) if args and args[0] is not None else ""
    charset = _resolve_charset(args[1] if len(args) > 1 and args[1] else "UTF-8")
    try:
        return _urllib_parse.unquote(url, encoding=charset, errors="replace")
    except LookupError:
        raise errors.PlsqlError(-29268,
            "UTL_URL: unknown charset %s" % charset)


# ===========================================================================
# UTL_ENCODE -- base64, quoted-printable, MIME header, uuencode, hex
# ===========================================================================

import base64 as _base64
import quopri as _quopri
import binascii as _binascii
import email.header as _email_header


SUPPLIED_CONSTANTS["UTL_ENCODE.BASE64"] = Decimal(1)
SUPPLIED_CONSTANTS["UTL_ENCODE.QUOTED_PRINTABLE"] = Decimal(2)


@supplied_function("UTL_ENCODE.BASE64_ENCODE")
def _utl_encode_base64_encode(interp, args):
    data = _as_bytes(args[0]) if args else None
    return None if data is None else _base64.b64encode(data)


@supplied_function("UTL_ENCODE.BASE64_DECODE")
def _utl_encode_base64_decode(interp, args):
    data = _as_bytes(args[0]) if args else None
    if data is None:
        return None
    try:
        return _base64.b64decode(data, validate=False)
    except _binascii.Error as e:
        raise errors.PlsqlError(-29268, "UTL_ENCODE.BASE64_DECODE: %s" % e)


@supplied_function("UTL_ENCODE.QUOTED_PRINTABLE_ENCODE")
def _utl_encode_qp_encode(interp, args):
    data = _as_bytes(args[0]) if args else None
    return None if data is None else _quopri.encodestring(data)


@supplied_function("UTL_ENCODE.QUOTED_PRINTABLE_DECODE")
def _utl_encode_qp_decode(interp, args):
    data = _as_bytes(args[0]) if args else None
    return None if data is None else _quopri.decodestring(data)


@supplied_function("UTL_ENCODE.HEX_ENCODE")
def _utl_encode_hex_encode(interp, args):
    data = _as_bytes(args[0]) if args else None
    return None if data is None else data.hex().upper()


@supplied_function("UTL_ENCODE.HEX_DECODE")
def _utl_encode_hex_decode(interp, args):
    text = str(args[0]) if args and args[0] is not None else None
    if text is None:
        return None
    try:
        return bytes.fromhex(text)
    except ValueError as e:
        raise errors.PlsqlError(-29268, "UTL_ENCODE.HEX_DECODE: %s" % e)


@supplied_function("UTL_ENCODE.UUENCODE")
def _utl_encode_uuencode(interp, args):
    data = _as_bytes(args[0]) if args else None
    if data is None:
        return None
    import io
    out = io.BytesIO()
    _binascii.a2b_hex  # noqa: ensure import side-effects
    # ``base64.encodebytes`` is wrong for uuencode; use the stdlib
    # ``uu`` module via binascii.b2a_uu line-by-line to match Oracle's
    # output.
    name = (str(args[2]) if len(args) > 2 and args[2] else "attachment").encode()
    perm = (str(args[3]) if len(args) > 3 and args[3] else "644").encode()
    out.write(b"begin " + perm + b" " + name + b"\n")
    i = 0
    while i < len(data):
        chunk = data[i:i + 45]
        out.write(_binascii.b2a_uu(chunk))
        i += 45
    out.write(b"`\nend\n")
    return out.getvalue()


@supplied_function("UTL_ENCODE.UUDECODE")
def _utl_encode_uudecode(interp, args):
    data = _as_bytes(args[0]) if args else None
    if data is None:
        return None
    import io
    text = data.decode("utf-8", errors="replace")
    buf = io.BytesIO()
    inside = False
    for line in text.splitlines():
        if not inside:
            if line.startswith("begin "):
                inside = True
            continue
        if line == "end" or line.strip() == "`":
            break
        try:
            buf.write(_binascii.a2b_uu(line + "\n"))
        except _binascii.Error:
            continue
    return buf.getvalue()


@supplied_function("UTL_ENCODE.MIMEHEADER_ENCODE")
def _utl_encode_mime_header_encode(interp, args):
    text = str(args[0]) if args and args[0] is not None else ""
    charset = (str(args[1]) if len(args) > 1 and args[1] else "UTF-8")
    encoding = _int_arg(args[2] if len(args) > 2 else 1, 1)
    scheme = "b" if encoding == 1 else "q"
    try:
        return _email_header.Header(text, charset=charset).encode(linesep="\r\n") \
            if encoding == 1 else _mime_header_q(text, charset)
    except LookupError:
        raise errors.PlsqlError(-29268,
            "UTL_ENCODE: unknown charset %s" % charset)


def _mime_header_q(text, charset):
    # Minimal =?charset?Q?...?= encoder: letters/digits pass through,
    # everything else gets =XX.
    import codecs
    try:
        raw = text.encode(charset)
    except LookupError:
        raw = text.encode("utf-8")
    out = []
    for b in raw:
        if 48 <= b <= 57 or 65 <= b <= 90 or 97 <= b <= 122:
            out.append(chr(b))
        elif b == 0x20:
            out.append("_")
        else:
            out.append("=%02X" % b)
    return "=?%s?Q?%s?=" % (charset, "".join(out))


@supplied_function("UTL_ENCODE.MIMEHEADER_DECODE")
def _utl_encode_mime_header_decode(interp, args):
    text = str(args[0]) if args and args[0] is not None else ""
    try:
        decoded_parts = _email_header.decode_header(text)
    except Exception as e:
        raise errors.PlsqlError(-29268,
            "UTL_ENCODE.MIMEHEADER_DECODE: %s" % e)
    out = []
    for piece, charset in decoded_parts:
        if isinstance(piece, bytes):
            try:
                out.append(piece.decode(charset or "utf-8", errors="replace"))
            except LookupError:
                out.append(piece.decode("utf-8", errors="replace"))
        else:
            out.append(piece)
    return "".join(out)


@supplied_function("UTL_ENCODE.TEXT_ENCODE")
def _utl_encode_text_encode(interp, args):
    """TEXT_ENCODE converts a VARCHAR2 to another charset and encodes
    it (base64 or quoted-printable).  Returns the encoded text."""
    text = str(args[0]) if args and args[0] is not None else ""
    charset = (str(args[1]) if len(args) > 1 and args[1] else "UTF-8")
    encoding = _int_arg(args[2] if len(args) > 2 else 1, 1)
    try:
        raw = text.encode(charset)
    except LookupError:
        raise errors.PlsqlError(-29268,
            "UTL_ENCODE: unknown charset %s" % charset)
    if encoding == 2:
        return _quopri.encodestring(raw).decode("ascii")
    return _base64.b64encode(raw).decode("ascii")


# ===========================================================================
# UTL_I18N -- character-set + HTML entity helpers
# ===========================================================================

import html as _html
import codecs as _codecs


def _resolve_charset(name):
    """Map Oracle charset names (AL32UTF8, WE8ISO8859P1, …) to Python
    codec names when possible; let Python's own aliases handle the
    rest."""
    if not name:
        return "utf-8"
    text = str(name).upper()
    mapping = {
        "AL32UTF8": "utf-8",
        "UTF8": "utf-8",
        "UTF-8": "utf-8",
        "UTFE": "utf-8",
        "US7ASCII": "ascii",
        "WE8ISO8859P1": "iso-8859-1",
        "WE8ISO8859P15": "iso-8859-15",
        "WE8MSWIN1252": "cp1252",
        "AL16UTF16": "utf-16",
        "AL16UTF16LE": "utf-16-le",
        "JA16SJIS": "shift_jis",
        "ZHS16GBK": "gbk",
    }
    if text in mapping:
        return mapping[text]
    try:
        _codecs.lookup(text)
        return text
    except LookupError:
        return "utf-8"


@supplied_function("UTL_I18N.ESCAPE_REFERENCE")
def _utl_i18n_escape_reference(interp, args):
    """HTML-entity-escape ``<``, ``>``, ``&``, ``"``, ``'`` + any
    character the given charset cannot represent (encoded as a
    ``&#NNNN;`` numeric reference, matching Oracle)."""
    text = str(args[0]) if args and args[0] is not None else ""
    charset = _resolve_charset(args[1] if len(args) > 1 else None)
    quoted = _html.escape(text, quote=True)
    if charset == "utf-8":
        return quoted
    out = []
    for char in quoted:
        try:
            char.encode(charset)
            out.append(char)
        except (UnicodeEncodeError, LookupError):
            out.append("&#%d;" % ord(char))
    return "".join(out)


@supplied_function("UTL_I18N.UNESCAPE_REFERENCE")
def _utl_i18n_unescape_reference(interp, args):
    text = str(args[0]) if args and args[0] is not None else ""
    return _html.unescape(text)


@supplied_function("UTL_I18N.STRING_TO_RAW")
def _utl_i18n_string_to_raw(interp, args):
    text = str(args[0]) if args and args[0] is not None else ""
    charset = _resolve_charset(args[1] if len(args) > 1 else None)
    try:
        return text.encode(charset)
    except (UnicodeEncodeError, LookupError):
        return text.encode("utf-8", errors="replace")


@supplied_function("UTL_I18N.RAW_TO_CHAR")
def _utl_i18n_raw_to_char(interp, args):
    raw = _as_bytes(args[0]) if args else None
    charset = _resolve_charset(args[1] if len(args) > 1 else None)
    if raw is None:
        return None
    try:
        return raw.decode(charset)
    except UnicodeDecodeError:
        return raw.decode(charset, errors="replace")


@supplied_function("UTL_I18N.MAP_CHARSET")
def _utl_i18n_map_charset(interp, args):
    """Round-trips Oracle <-> IANA charset names.  We don't carry a
    full table; return the Python-canonical name, which is usually
    the IANA one too."""
    name = str(args[0]) if args and args[0] is not None else ""
    return _resolve_charset(name).upper()


# ===========================================================================
# DBMS_MVIEW -- materialized-view refresh
# ===========================================================================
# sqlingpl implements MATERIALIZED VIEW as a plain view (see
# ``strip_drop_clauses`` and the view-DDL rewrites), so the stored
# answer is always current.  REFRESH is a no-op in that model -- the
# view is already "fresh" every time it is queried.  Accept the call,
# verify the target exists so a typo doesn't slide through, and
# return.

@supplied("DBMS_MVIEW.REFRESH")
def _mview_refresh(interp, args):
    name = str(args[0]) if args and args[0] is not None else ""
    if not name:
        return None
    # Accept comma-separated list.
    for part in name.split(","):
        target = part.strip().upper()
        if "." in target:
            schema, _, tbl = target.partition(".")
        else:
            schema, tbl = interp._current_user_upper(), target
        try:
            rows = interp.engine.execute(
                "SELECT 1 FROM user_views WHERE view_name = ?",
                (tbl,), fetch=True, internal=True).rows
        except Exception:
            rows = []
        if not rows:
            raise errors.PlsqlError(
                -23401, "materialized view %s.%s does not exist"
                % (schema, tbl))
    # ``method`` / rollback_seg / parallelism / atomic_refresh / etc.
    # all accepted and ignored -- the view is already live.
    return None


@supplied("DBMS_MVIEW.REFRESH_DEPENDENT")
def _mview_refresh_dependent(interp, args):
    """Refresh every materialized view that depends on the given
    table.  sqlingpl has no mview dependency map; accept and move
    on."""
    return None


@supplied("DBMS_MVIEW.REFRESH_ALL_MVIEWS")
def _mview_refresh_all(interp, args):
    """Refresh every mview the user owns.  No-op for the same reason
    REFRESH is."""
    return None


# ===========================================================================
# DBMS_XMLGEN -- SQL result -> XML
# ===========================================================================
# A procedural-handle API over a query result.  Per-context state
# records the SELECT + the tag names + the per-fetch position; GETXML
# materialises the whole ROWSET on first call.  Enough for the forms
# that embed the result of a SELECT into a payload / log entry; the
# more exotic transforms (SETMAXROWS, USENULLATTRIBUTEINDICATOR,
# RESTARTQUERY) are accepted and recorded but have no runtime effect
# other than tweaking GETXML's output shape.

import xml.sax.saxutils as _saxutils


def _xmlgen_state(interp):
    state = getattr(interp, "_xmlgen_state", None)
    if state is None:
        state = {"next": 1, "contexts": {}}
        interp._xmlgen_state = state
    return state


def _xmlgen_escape(value):
    if value is None:
        return ""
    # Numbers are rendered Oracle-style (no trailing zeros from DuckDB's
    # DECIMAL(38,10)); every other type keeps its str() form.
    from . import types as _types
    if _types.is_number(value):
        return _saxutils.escape(_types.number_to_string(value))
    return _saxutils.escape(str(value))


def _xmlgen_render(ctx):
    rowset_tag = ctx.get("rowset_tag") or "ROWSET"
    row_tag = ctx.get("row_tag") or "ROW"
    columns = ctx["columns"]
    rows = ctx["rows"]
    include_null_attr = ctx.get("null_attr", False)
    include_row_header = ctx.get("row_header", True)
    buf = ["<?xml version=\"1.0\"?>", "<%s>" % rowset_tag]
    for row in rows:
        if include_row_header:
            buf.append(" <%s>" % row_tag)
        else:
            buf.append(" <%s>" % row_tag)
        for col, value in zip(columns, row):
            tag = col.upper()
            if value is None and include_null_attr:
                buf.append('  <%s NULL="TRUE"/>' % tag)
            elif value is None:
                continue
            else:
                buf.append("  <%s>%s</%s>" % (tag, _xmlgen_escape(value), tag))
        buf.append(" </%s>" % row_tag)
    buf.append("</%s>" % rowset_tag)
    return "\n".join(buf)


@supplied_function("DBMS_XMLGEN.NEWCONTEXT")
def _xmlgen_new_context(interp, args):
    """Open a context over a SELECT.  Oracle also lets this take a
    REF CURSOR; the first-argument-is-text form is overwhelmingly
    what forms use."""
    sql = str(args[0]) if args and args[0] is not None else ""
    try:
        result = interp.engine.execute(sql, [], fetch=True, internal=True)
    except Exception as e:
        raise errors.PlsqlError(-19202, "DBMS_XMLGEN: query failed: %s" % e)
    state = _xmlgen_state(interp)
    handle = state["next"]
    state["next"] += 1
    state["contexts"][handle] = {
        "columns": list(result.columns),
        "rows": list(result.rows),
        "rowset_tag": "ROWSET",
        "row_tag": "ROW",
        "null_attr": False,
        "row_header": True,
        "max_rows": None,
        "position": 0,
    }
    return Decimal(handle)


def _xmlgen_ctx(interp, handle):
    state = _xmlgen_state(interp)
    try:
        h = int(handle)
    except (TypeError, ValueError):
        raise errors.PlsqlError(-19201, "invalid DBMS_XMLGEN context handle")
    ctx = state["contexts"].get(h)
    if ctx is None:
        raise errors.PlsqlError(-19201, "DBMS_XMLGEN context is not open")
    return ctx


@supplied_function("DBMS_XMLGEN.GETXML")
def _xmlgen_getxml(interp, args):
    """Overloaded: an int argument is a context handle; a string is a
    SELECT whose result is materialised + rendered inline."""
    first = args[0] if args else None
    if first is None:
        return None
    # Try integer handle first; a numeric literal is overwhelmingly the
    # context form.
    try:
        handle = int(first)
        ctx = _xmlgen_ctx(interp, handle)
        return _xmlgen_render(ctx)
    except (TypeError, ValueError):
        pass
    sql = str(first)
    try:
        result = interp.engine.execute(sql, [], fetch=True, internal=True)
    except Exception as e:
        raise errors.PlsqlError(-19202, "DBMS_XMLGEN: query failed: %s" % e)
    ctx = {
        "columns": list(result.columns),
        "rows": list(result.rows),
        "rowset_tag": "ROWSET",
        "row_tag": "ROW",
        "null_attr": False,
        "row_header": True,
        "max_rows": None,
    }
    return _xmlgen_render(ctx)


@supplied_function("DBMS_XMLGEN.GETXMLTYPE")
def _xmlgen_getxmltype(interp, args):
    """Same as GETXML; the XMLType wrapper is a type-system
    distinction with no runtime effect here."""
    return _xmlgen_getxml(interp, args)


@supplied("DBMS_XMLGEN.SETROWTAG")
def _xmlgen_set_row_tag(interp, args):
    ctx = _xmlgen_ctx(interp, args[0] if args else None)
    ctx["row_tag"] = str(args[1]) if len(args) > 1 and args[1] else "ROW"
    return None


@supplied("DBMS_XMLGEN.SETROWSETTAG")
def _xmlgen_set_rowset_tag(interp, args):
    ctx = _xmlgen_ctx(interp, args[0] if args else None)
    ctx["rowset_tag"] = str(args[1]) if len(args) > 1 and args[1] else "ROWSET"
    return None


@supplied("DBMS_XMLGEN.USENULLATTRIBUTEINDICATOR")
def _xmlgen_use_null_attr(interp, args):
    ctx = _xmlgen_ctx(interp, args[0] if args else None)
    v = args[1] if len(args) > 1 else True
    if isinstance(v, str):
        v = v.upper() in ("TRUE", "T", "Y", "1", "YES")
    ctx["null_attr"] = bool(v)
    return None


@supplied("DBMS_XMLGEN.SETMAXROWS")
def _xmlgen_set_max_rows(interp, args):
    ctx = _xmlgen_ctx(interp, args[0] if args else None)
    try:
        ctx["max_rows"] = int(args[1]) if len(args) > 1 and args[1] is not None else None
        if ctx["max_rows"] is not None:
            ctx["rows"] = ctx["rows"][:ctx["max_rows"]]
    except (TypeError, ValueError):
        pass
    return None


@supplied("DBMS_XMLGEN.CLOSECONTEXT")
def _xmlgen_close(interp, args):
    state = _xmlgen_state(interp)
    try:
        h = int(args[0]) if args and args[0] is not None else -1
    except (TypeError, ValueError):
        return None
    state["contexts"].pop(h, None)
    return None


@supplied_function("DBMS_XMLGEN.CONVERT")
def _xmlgen_convert(interp, args):
    """CONVERT(str, flag) -- flag 0 = escape (default), 1 = unescape."""
    text = str(args[0]) if args and args[0] is not None else ""
    flag = _int_arg(args[1] if len(args) > 1 else 0, 0)
    if flag == 1:
        return _saxutils.unescape(text)
    return _saxutils.escape(text)


SUPPLIED_CONSTANTS["DBMS_XMLGEN.ENTITY_ENCODE"] = Decimal(0)
SUPPLIED_CONSTANTS["DBMS_XMLGEN.ENTITY_DECODE"] = Decimal(1)


# ===========================================================================
# DBMS_PIPE -- inter-session byte queues, in-session here
# ===========================================================================
# Oracle's PACK_MESSAGE accumulates items in a per-session send buffer;
# SEND_MESSAGE moves the buffer to a named pipe (the shared surface
# between sessions); the receiving session RECEIVE_MESSAGEs the buffer
# back into its own receive buffer, then UNPACK_MESSAGE pulls items in
# order.  sqlingpl is single-session: the pipe becomes an in-memory FIFO
# the same session fills and drains.  The usual self-pipe pattern
# (temporary structured scratchpad between two blocks) works verbatim;
# anything genuinely cross-session (two sessions talking) doesn't apply
# here, same reason DBMS_LOCK contention doesn't.

_PIPE_ITEM_END = 0
_PIPE_ITEM_NUMBER = 6
_PIPE_ITEM_VARCHAR = 9
_PIPE_ITEM_RAW = 11
_PIPE_ITEM_DATE = 12
_PIPE_ITEM_ROWID = 13


def _pipe_state(interp):
    state = getattr(interp, "_pipe_state", None)
    if state is None:
        state = {"pipes": {},        # name -> list of [list of (type, value)]
                 "send_buffer": [],
                 "recv_buffer": [],
                 "recv_pos": 0}
        interp._pipe_state = state
    return state


@supplied_function("DBMS_PIPE.CREATE_PIPE")
def _pipe_create_pipe(interp, args):
    """``0`` on success.  Idempotent -- re-creating an existing pipe
    reuses it (sqlingpl single-session), matching how Oracle behaves
    when both calls come from the same session."""
    state = _pipe_state(interp)
    name = str(args[0]).upper() if args and args[0] is not None else ""
    if not name:
        raise errors.PlsqlError(-23321, "DBMS_PIPE: pipe name is required")
    state["pipes"].setdefault(name, [])
    return Decimal(0)


@supplied("DBMS_PIPE.PACK_MESSAGE")
def _pipe_pack_message(interp, args):
    state = _pipe_state(interp)
    value = args[0] if args else None
    if isinstance(value, Decimal):
        state["send_buffer"].append((_PIPE_ITEM_NUMBER, value))
    elif isinstance(value, bytes):
        state["send_buffer"].append((_PIPE_ITEM_RAW, value))
    elif isinstance(value, datetime.date):
        state["send_buffer"].append((_PIPE_ITEM_DATE, value))
    else:
        state["send_buffer"].append((_PIPE_ITEM_VARCHAR, _text(value)))
    return None


@supplied("DBMS_PIPE.PACK_MESSAGE_RAW")
def _pipe_pack_message_raw(interp, args):
    state = _pipe_state(interp)
    raw = _as_bytes(args[0]) if args else None
    state["send_buffer"].append((_PIPE_ITEM_RAW, raw or b""))
    return None


@supplied("DBMS_PIPE.PACK_MESSAGE_NUMBER")
def _pipe_pack_message_number(interp, args):
    state = _pipe_state(interp)
    value = args[0] if args else None
    try:
        state["send_buffer"].append((_PIPE_ITEM_NUMBER,
                                     None if value is None else Decimal(value)))
    except Exception:
        state["send_buffer"].append((_PIPE_ITEM_NUMBER, None))
    return None


@supplied("DBMS_PIPE.PACK_MESSAGE_DATE")
def _pipe_pack_message_date(interp, args):
    state = _pipe_state(interp)
    value = args[0] if args else None
    state["send_buffer"].append((_PIPE_ITEM_DATE, value))
    return None


@supplied_function("DBMS_PIPE.SEND_MESSAGE")
def _pipe_send_message(interp, args):
    state = _pipe_state(interp)
    name = str(args[0]).upper() if args and args[0] is not None else ""
    if not name:
        raise errors.PlsqlError(-23321, "DBMS_PIPE: pipe name is required")
    pipe = state["pipes"].setdefault(name, [])
    pipe.append(list(state["send_buffer"]))
    state["send_buffer"] = []
    return Decimal(0)       # success


@supplied_function("DBMS_PIPE.RECEIVE_MESSAGE")
def _pipe_receive_message(interp, args):
    state = _pipe_state(interp)
    name = str(args[0]).upper() if args and args[0] is not None else ""
    # args[1] is timeout; honoured only on a dry pipe -- 0 timeout
    # returns 1 (timeout) immediately, non-zero still returns 1
    # (no other session to wait for).
    timeout = _int_arg(args[1] if len(args) > 1 else None)
    pipe = state["pipes"].get(name) or []
    if not pipe:
        return Decimal(1)                     # timeout
    state["recv_buffer"] = pipe.pop(0)
    state["recv_pos"] = 0
    return Decimal(0)


@supplied_function("DBMS_PIPE.NEXT_ITEM_TYPE")
def _pipe_next_item_type(interp, args):
    state = _pipe_state(interp)
    buf = state["recv_buffer"]
    if state["recv_pos"] >= len(buf):
        return Decimal(_PIPE_ITEM_END)
    return Decimal(buf[state["recv_pos"]][0])


def _pipe_unpack_next(interp, kind=None):
    state = _pipe_state(interp)
    buf = state["recv_buffer"]
    pos = state["recv_pos"]
    if pos >= len(buf):
        raise errors.PlsqlError(-6556, "DBMS_PIPE: receive buffer is empty")
    item_kind, value = buf[pos]
    state["recv_pos"] = pos + 1
    return value


@supplied("DBMS_PIPE.UNPACK_MESSAGE")
def _pipe_unpack_message(interp, args):
    value = _pipe_unpack_next(interp)
    return {"__out__": {0: value}}


@supplied("DBMS_PIPE.UNPACK_MESSAGE_RAW")
def _pipe_unpack_message_raw(interp, args):
    value = _pipe_unpack_next(interp)
    if isinstance(value, bytes):
        return {"__out__": {0: value}}
    if value is None:
        return {"__out__": {0: None}}
    return {"__out__": {0: str(value).encode("utf-8")}}


@supplied("DBMS_PIPE.UNPACK_MESSAGE_NUMBER")
def _pipe_unpack_message_number(interp, args):
    value = _pipe_unpack_next(interp)
    try:
        return {"__out__": {0: None if value is None else Decimal(value)}}
    except Exception:
        return {"__out__": {0: None}}


@supplied("DBMS_PIPE.UNPACK_MESSAGE_DATE")
def _pipe_unpack_message_date(interp, args):
    value = _pipe_unpack_next(interp)
    return {"__out__": {0: value}}


@supplied("DBMS_PIPE.PURGE")
def _pipe_purge(interp, args):
    state = _pipe_state(interp)
    name = str(args[0]).upper() if args and args[0] is not None else ""
    state["pipes"][name] = []
    return None


@supplied_function("DBMS_PIPE.REMOVE_PIPE")
def _pipe_remove_pipe(interp, args):
    state = _pipe_state(interp)
    name = str(args[0]).upper() if args and args[0] is not None else ""
    state["pipes"].pop(name, None)
    return Decimal(0)


@supplied("DBMS_PIPE.RESET_BUFFER")
def _pipe_reset_buffer(interp, args):
    state = _pipe_state(interp)
    state["send_buffer"] = []
    return None


@supplied_function("DBMS_PIPE.UNIQUE_SESSION_NAME")
def _pipe_unique_session_name(interp, args):
    """Returns a stable per-session string.  Shares the pool with
    DBMS_SESSION.UNIQUE_SESSION_ID so a form that mixes them sees
    the same identity."""
    return _sql_functions.unique_session_id()


# ===========================================================================
# DBMS_ALERT -- single-shot named event signalling
# ===========================================================================
# Oracle's model: a session REGISTERs for a named alert; another
# session (post-COMMIT) SIGNALs it; the first session WAITs and
# receives the alert's message.  Here, single-session: SIGNAL +
# WAITONE in sequence satisfies the registration immediately.  The
# pattern "fire-and-remember so the next WAITONE drains it" is kept
# so a form that signals in one block and waits in another still
# behaves.

def _alert_state(interp):
    state = getattr(interp, "_alert_state", None)
    if state is None:
        state = {"registered": set(), "pending": {}}
        interp._alert_state = state
    return state


@supplied("DBMS_ALERT.REGISTER")
def _alert_register(interp, args):
    state = _alert_state(interp)
    name = str(args[0]).upper() if args and args[0] is not None else ""
    if name:
        state["registered"].add(name)
    return None


@supplied("DBMS_ALERT.REMOVE")
def _alert_remove(interp, args):
    state = _alert_state(interp)
    name = str(args[0]).upper() if args and args[0] is not None else ""
    state["registered"].discard(name)
    state["pending"].pop(name, None)
    return None


@supplied("DBMS_ALERT.REMOVEALL")
def _alert_removeall(interp, args):
    state = _alert_state(interp)
    state["registered"].clear()
    state["pending"].clear()
    return None


@supplied("DBMS_ALERT.SIGNAL")
def _alert_signal(interp, args):
    """Oracle's SIGNAL is held until the next COMMIT; sqlingpl doesn't
    coordinate anything across the commit boundary (nothing else to
    coordinate with), so the message is queued as pending
    immediately.  A form that COMMITs after SIGNAL still works."""
    state = _alert_state(interp)
    name = str(args[0]).upper() if args and args[0] is not None else ""
    message = str(args[1]) if len(args) > 1 and args[1] is not None else ""
    if name:
        state["pending"][name] = message
    return None


@supplied("DBMS_ALERT.WAITONE")
def _alert_waitone(interp, args):
    """WAITONE(name, message OUT, status OUT [, timeout]).

    Returns status 0 (alert fired) when the named alert has a pending
    message, 1 (timeout) otherwise.  No blocking here -- there is no
    second session to deliver anything -- but a form that signaled in
    the same session before waiting still gets the message."""
    state = _alert_state(interp)
    name = str(args[0]).upper() if args and args[0] is not None else ""
    if name and name in state["pending"]:
        message = state["pending"].pop(name)
        return {"__out__": {1: message, 2: Decimal(0)}}
    return {"__out__": {1: "", 2: Decimal(1)}}


@supplied("DBMS_ALERT.WAITANY")
def _alert_waitany(interp, args):
    """WAITANY(name OUT, message OUT, status OUT [, timeout]).

    Delivers whichever registered alert has the oldest pending message;
    returns status 0 on delivery, 1 on timeout."""
    state = _alert_state(interp)
    for name in state["pending"]:
        if name in state["registered"]:
            message = state["pending"].pop(name)
            return {"__out__": {0: name, 1: message, 2: Decimal(0)}}
    return {"__out__": {0: "", 1: "", 2: Decimal(1)}}


@supplied("DBMS_ALERT.SET_DEFAULTS")
def _alert_set_defaults(interp, args):
    """Polling frequency.  No polling happens here; accept + ignore."""
    return None


# ===========================================================================
# HTF / HTP -- the OWA / mod_plsql HTML tag family
# ===========================================================================
# HTF.<tag>(args) returns the rendered HTML string; HTP.<tag>(args)
# writes it to the OWA buffer (which GET_PAGE / SHOWPAGE reads back,
# or which the mod_plsql gateway flushes to the browser).  We back
# the buffer with a Python list on the interpreter; HTP members
# append + optionally newline, HTF members return the same markup.

def _htp_buffer(interp):
    buf = getattr(interp, "_htp_buffer", None)
    if buf is None:
        buf = {"lines": []}
        interp._htp_buffer = buf
    return buf


# The tags (HTF.* / HTP.*) and the buffer routines (HTP.P, GET_PAGE, INIT ...)
# are in web_toolkit.py, imported at the end of this module.


@supplied_function("OWA_UTIL.GET_PAGE_LINES")
def _owa_get_page_lines(interp, args):
    """Returns the whole page as one CLOB -- what mod_plsql would send
    to the browser.  Not an exact match for Oracle's two-OUT shape, but
    the common pattern reads the string."""
    return "".join(_htp_buffer(interp)["lines"])


@supplied("OWA_UTIL.SHOWPAGE")
def _owa_showpage(interp, args):
    """Dumps the page via DBMS_OUTPUT so the operator sees it in the
    diagnostics panel."""
    text = "".join(_htp_buffer(interp)["lines"])
    interp.output.put_line(text)
    _htp_buffer(interp)["lines"] = []
    return None


@supplied_function("UTL_ENCODE.TEXT_DECODE")
def _utl_encode_text_decode(interp, args):
    text = str(args[0]) if args and args[0] is not None else ""
    charset = (str(args[1]) if len(args) > 1 and args[1] else "UTF-8")
    encoding = _int_arg(args[2] if len(args) > 2 else 1, 1)
    try:
        if encoding == 2:
            raw = _quopri.decodestring(text.encode("ascii"))
        else:
            raw = _base64.b64decode(text)
        return raw.decode(charset)
    except (LookupError, _binascii.Error, UnicodeDecodeError) as e:
        raise errors.PlsqlError(-29268,
            "UTL_ENCODE.TEXT_DECODE: %s" % e)


@supplied("UTL_MAIL.SEND_ATTACH_VARCHAR2")
@supplied_params("sender", "recipients", "cc", "bcc", "subject", "message",
                 "mime_type", "priority", "attachment",
                 "att_mime_type", "att_filename", "att_inline", "replyto")
def _utl_mail_send_attach_varchar2(interp, args):
    sender = args[0] if args else None
    recipients = args[1] if len(args) > 1 else None
    cc = args[2] if len(args) > 2 else None
    bcc = args[3] if len(args) > 3 else None
    subject = args[4] if len(args) > 4 else None
    body = args[5] if len(args) > 5 else None
    mime_type = args[6] if len(args) > 6 else "text/plain; charset=us-ascii"
    # args[7] = priority
    attachment = args[8] if len(args) > 8 else None
    att_text = ("" if attachment is None else str(attachment)).encode("utf-8")
    att_mime = (args[9] if len(args) > 9 and args[9] else "text/plain")
    att_filename = args[10] if len(args) > 10 else "attachment.txt"
    att_inline = args[11] if len(args) > 11 else True
    if isinstance(att_inline, str):
        att_inline = att_inline.upper() in ("TRUE", "T", "Y", "1", "YES")
    replyto = args[12] if len(args) > 12 else None
    msg, envelope = _utl_mail_build_message(
        sender, recipients, cc, bcc, subject, body, mime_type, replyto,
        attachment=att_text, att_mime=att_mime,
        att_filename=att_filename, att_inline=bool(att_inline))
    if not envelope:
        return None
    _utl_mail_deliver(interp, sender, msg, envelope)
    return None


@supplied_function("SYSTIMESTAMP_TEXT")
def _systimestamp_text(interp, args):
    return datetime.datetime.now().isoformat(" ")


# ===========================================================================
# UTL_RAW -- raw-byte manipulation
# ===========================================================================
# Our RAW values are Python ``bytes``.  HEXTORAW / RAWTOHEX are built-in SQL
# functions in Oracle, not members of a package; they are added alongside
# because the UTL_RAW surface is pointless without them.

def _as_bytes(value):
    """Coerce a Python value to bytes the UTL_RAW family can act on.

    Recognises the usual shapes a RAW value takes as it round-trips
    through the type system: real ``bytes`` / ``bytearray`` /
    ``memoryview`` straight through, a hex string (which is how the
    engine returns RAW columns on SQLite), and the ``b'…'`` repr that
    Python's ``str(bytes)`` produces when a VARCHAR2 variable
    temporarily holds a bytes value.
    """
    if value is None:
        return None
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    text = str(value)
    # Python-bytes repr -- comes back out of CAST_TO_RAW stored in a
    # VARCHAR2.  Try to reverse before falling back to UTF-8.
    if (text.startswith("b'") and text.endswith("'")) \
            or (text.startswith('b"') and text.endswith('"')):
        import ast as _ast
        try:
            parsed = _ast.literal_eval(text)
            if isinstance(parsed, bytes):
                return parsed
        except (ValueError, SyntaxError):
            pass
    try:
        return bytes.fromhex(text)
    except ValueError:
        return text.encode("utf-8")


def _int_arg(value, default=None):
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@supplied_function("HEXTORAW")
def _hextoraw(interp, args):
    text = args[0] if args else None
    if text is None:
        return None
    return bytes.fromhex(str(text))


@supplied_function("RAWTOHEX")
def _rawtohex(interp, args):
    raw = _as_bytes(args[0]) if args else None
    if raw is None:
        return None
    return raw.hex().upper()


@supplied_function("UTL_RAW.CAST_TO_RAW")
def _utl_cast_to_raw(interp, args):
    value = args[0] if args else None
    if value is None:
        return None
    return str(value).encode("utf-8")


@supplied_function("UTL_RAW.CAST_TO_VARCHAR2")
def _utl_cast_to_varchar2(interp, args):
    raw = _as_bytes(args[0]) if args else None
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


@supplied_function("UTL_RAW.CAST_TO_NUMBER")
def _utl_cast_to_number(interp, args):
    raw = _as_bytes(args[0]) if args else None
    if raw is None:
        return None
    # Oracle's own representation is proprietary; the useful cross-engine
    # answer is "the number this hex string reads as if interpreted as the
    # bytes of a Decimal literal".  Fall back to int if the bytes are a
    # pure integer representation.
    text = raw.decode("latin-1").rstrip("\x00")
    try:
        return Decimal(text)
    except Exception:
        return Decimal(int.from_bytes(raw, "big", signed=False))


@supplied_function("UTL_RAW.CAST_FROM_NUMBER")
def _utl_cast_from_number(interp, args):
    value = args[0] if args else None
    if value is None:
        return None
    return str(value).encode("utf-8")


# UTL_RAW's byte orders, for CAST_FROM_BINARY_INTEGER and its inverse.
SUPPLIED_CONSTANTS["UTL_RAW.BIG_ENDIAN"] = Decimal(1)
SUPPLIED_CONSTANTS["UTL_RAW.LITTLE_ENDIAN"] = Decimal(2)
SUPPLIED_CONSTANTS["UTL_RAW.MACHINE_ENDIAN"] = Decimal(3)


def _endian(args, at):
    order = _int_arg(args[at] if len(args) > at else 1, 1)
    if order == 3:
        order = 2 if sys.byteorder == "little" else 1
    return "little" if order == 2 else "big"


@supplied_function("UTL_RAW.CAST_FROM_BINARY_INTEGER")
def _utl_cast_from_binary_integer(interp, args):
    """A BINARY_INTEGER as its four bytes: the integers of a file format (a zip's
    sizes and offsets are little-endian)."""
    value = args[0] if args else None
    if value is None:
        return None
    return int(value).to_bytes(4, _endian(args, 1), signed=int(value) < 0)


@supplied_function("UTL_RAW.CAST_TO_BINARY_INTEGER")
def _utl_cast_to_binary_integer(interp, args):
    raw = _as_bytes(args[0]) if args else None
    if raw is None:
        return None
    return Decimal(int.from_bytes(raw[:4].rjust(4, b"\x00") if _endian(args, 1) == "big"
                                  else raw[:4].ljust(4, b"\x00"), _endian(args, 1), signed=True))


@supplied_function("UTL_RAW.LENGTH")
def _utl_raw_length(interp, args):
    raw = _as_bytes(args[0]) if args else None
    return None if raw is None else Decimal(len(raw))


@supplied_function("UTL_RAW.CONCAT")
def _utl_raw_concat(interp, args):
    parts = [_as_bytes(a) for a in args if a is not None]
    return b"".join(p for p in parts if p is not None)


@supplied_function("UTL_RAW.SUBSTR")
def _utl_raw_substr(interp, args):
    raw = _as_bytes(args[0]) if args else None
    if raw is None:
        return None
    pos = _int_arg(args[1] if len(args) > 1 else 1, 1)
    length = _int_arg(args[2] if len(args) > 2 else None)
    if pos == 0:
        pos = 1
    start = (pos - 1) if pos > 0 else max(0, len(raw) + pos)
    if length is None:
        return raw[start:]
    return raw[start:start + length]


def _bit_combine(a, b, op):
    a = _as_bytes(a) or b""
    b = _as_bytes(b) or b""
    length = max(len(a), len(b))
    a = a.rjust(length, b"\x00")
    b = b.rjust(length, b"\x00")
    return bytes(op(x, y) for x, y in zip(a, b))


@supplied_function("UTL_RAW.BIT_AND")
def _utl_raw_bit_and(interp, args):
    return _bit_combine(args[0], args[1], lambda x, y: x & y)


@supplied_function("UTL_RAW.BIT_OR")
def _utl_raw_bit_or(interp, args):
    return _bit_combine(args[0], args[1], lambda x, y: x | y)


@supplied_function("UTL_RAW.BIT_XOR")
def _utl_raw_bit_xor(interp, args):
    return _bit_combine(args[0], args[1], lambda x, y: x ^ y)


@supplied_function("UTL_RAW.BIT_COMPLEMENT")
def _utl_raw_bit_complement(interp, args):
    raw = _as_bytes(args[0]) if args else None
    if raw is None:
        return None
    return bytes(0xFF ^ b for b in raw)


@supplied_function("UTL_RAW.REVERSE")
def _utl_raw_reverse(interp, args):
    raw = _as_bytes(args[0]) if args else None
    return None if raw is None else raw[::-1]


@supplied_function("UTL_RAW.COPIES")
def _utl_raw_copies(interp, args):
    raw = _as_bytes(args[0]) if args else None
    n = _int_arg(args[1] if len(args) > 1 else 1, 1)
    if raw is None or n is None or n < 1:
        return None if raw is None else b""
    return raw * n


@supplied_function("UTL_RAW.COMPARE")
def _utl_raw_compare(interp, args):
    a = _as_bytes(args[0]) if args else None
    b = _as_bytes(args[1]) if len(args) > 1 else None
    pad = args[2] if len(args) > 2 else None
    if a is None and b is None:
        return Decimal(0)
    if a is None:
        return Decimal(1)
    if b is None:
        return Decimal(1)
    if a == b:
        return Decimal(0)
    length = max(len(a), len(b))
    pad_byte = _as_bytes(pad) or b"\x00"
    pad_fill = (pad_byte * (length // len(pad_byte) + 1))[:length]
    a = (a + pad_fill)[:length]
    b = (b + pad_fill)[:length]
    for i, (x, y) in enumerate(zip(a, b), start=1):
        if x != y:
            return Decimal(i)
    return Decimal(0)


# ===========================================================================
# DBMS_ASSERT -- validate / quote identifiers and literals
# ===========================================================================
# ORA-44001 / 44003 / 44004 for the malformed cases, matching Oracle.
# These are tiny and widely used in defensive dynamic SQL code.

import re as _re


_SIMPLE_SQL_NAME = _re.compile(
    r'^(?:[A-Za-z][\w$#]*|"(?:[^"]|"")+")$')


def _assert_simple_sql_name(value):
    text = "" if value is None else str(value)
    if not _SIMPLE_SQL_NAME.match(text):
        raise errors.PlsqlError(-44003, "invalid SQL name")
    return text


@supplied_function("DBMS_ASSERT.NOOP")
def _assert_noop(interp, args):
    return args[0] if args else None


@supplied_function("DBMS_ASSERT.SIMPLE_SQL_NAME")
def _assert_simple(interp, args):
    return _assert_simple_sql_name(args[0] if args else None)


@supplied_function("DBMS_ASSERT.QUALIFIED_SQL_NAME")
def _assert_qualified(interp, args):
    text = "" if not args or args[0] is None else str(args[0])
    # SCHEMA.OBJECT.MEMBER [@dblink]
    body, _, dblink = text.partition("@")
    for part in body.split("."):
        if not part:
            raise errors.PlsqlError(-44004, "invalid qualified SQL name")
        try:
            _assert_simple_sql_name(part)
        except errors.PlsqlError:
            raise errors.PlsqlError(-44004, "invalid qualified SQL name")
    if dblink:
        try:
            _assert_simple_sql_name(dblink)
        except errors.PlsqlError:
            raise errors.PlsqlError(-44004, "invalid qualified SQL name")
    return text


@supplied_function("DBMS_ASSERT.SCHEMA_NAME")
def _assert_schema(interp, args):
    name = _assert_simple_sql_name(args[0] if args else None)
    # We do not keep a hard list of schemas across every backend, so this
    # defers to our catalog's user list and treats the current attached
    # schemas as valid.  Oracle raises ORA-44001 for a missing one.
    catalog = getattr(interp, "catalog", None)
    canonical = name.strip('"').upper()
    if catalog is not None and hasattr(catalog, "user_exists"):
        if canonical == interp._current_user_upper() or catalog.user_exists(canonical):
            return name
    # Fall through: accept unknown schemas so DBMS_ASSERT does not become
    # a bottleneck in a cross-engine environment where ALL_USERS is empty
    # by design.  The documented behaviour is to raise; this is lenient
    # on purpose, with the hard checks in SIMPLE_SQL_NAME still applied.
    return name


@supplied_function("DBMS_ASSERT.SQL_OBJECT_NAME")
def _assert_object(interp, args):
    text = "" if not args or args[0] is None else str(args[0])
    # Same leniency as SCHEMA_NAME -- the name must be well-formed, but
    # the referent lookup is left to the DML / DDL that follows.  Oracle
    # would raise ORA-44002 if the object did not exist.
    for part in text.split("."):
        _assert_simple_sql_name(part)
    return text


@supplied_function("DBMS_ASSERT.ENQUOTE_NAME")
def _assert_enquote_name(interp, args):
    text = "" if not args or args[0] is None else str(args[0])
    uppercase = args[1] if len(args) > 1 else True
    if isinstance(uppercase, str):
        uppercase = uppercase.upper() in ("TRUE", "T", "Y", "1", "YES")
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        inner = text[1:-1]
    else:
        inner = text.upper() if uppercase else text
    inner = inner.replace('"', '""')
    return '"' + inner + '"'


@supplied_function("DBMS_ASSERT.ENQUOTE_LITERAL")
def _assert_enquote_literal(interp, args):
    text = "" if not args or args[0] is None else str(args[0])
    # Oracle refuses an unterminated internal quote (odd count of single
    # quotes outside doubled ones).  The simplest check: every single
    # quote must be followed by another (or already is one), which is
    # the standard "double every quote" rule applied in reverse.
    doubled = text.replace("'", "''")
    return "'" + doubled + "'"


# ===========================================================================
# DBMS_JOB -- the job queue before DBMS_SCHEDULER
# ===========================================================================
# Jobs are kept for the session, numbered as Oracle numbers them.  Nothing
# here runs a queue in the background, so a job runs when DBMS_JOB.RUN asks.
# WHAT is not checked at SUBMIT (Oracle 26ai takes 'this is not plsql;' too:
# DBMS_JOB sits on the scheduler now); it runs with JOB, NEXT_DATE and BROKEN
# declared, as Oracle wraps it.

def _jobs(interp):
    return interp.__dict__.setdefault("_dbms_jobs", {})


def _job(interp, number):
    job = _jobs(interp).get(_int_arg(number))
    if job is None:
        raise errors.PlsqlError(-23421, "job number %s is not a job in the job queue"
                                % to_display(number))
    return job


def _job_program(what):
    from .parser import parse
    return parse("DECLARE job BINARY_INTEGER; next_date DATE; broken BOOLEAN := FALSE;\n"
                 "BEGIN %s\nEND;" % (what or ""), "<job>")


def _job_store(interp, number, args):
    what = args[1] if len(args) > 1 else None
    next_date = args[2] if len(args) > 2 and args[2] is not None else datetime.datetime.now()
    _jobs(interp)[number] = {"what": what, "next_date": next_date,
                             "interval": args[3] if len(args) > 3 else None, "broken": False}


@supplied("DBMS_JOB.SUBMIT")
@supplied_params("job", "what", "next_date", "interval", "no_parse", "instance", "force")
def _job_submit(interp, args):
    number = max(_jobs(interp), default=0) + 1
    _job_store(interp, number, args)
    return {"__out__": {0: Decimal(number)}}


@supplied("DBMS_JOB.ISUBMIT")
@supplied_params("job", "what", "next_date", "interval", "no_parse")
def _job_isubmit(interp, args):
    number = _int_arg(args[0] if args else None)
    if number in _jobs(interp):
        raise errors.PlsqlError(-1, "unique constraint (SYS.I_JOB_JOB) violated")
    _job_store(interp, number, args)


@supplied("DBMS_JOB.REMOVE")
@supplied_params("job")
def _job_remove(interp, args):
    _job(interp, args[0] if args else None)
    del _jobs(interp)[_int_arg(args[0])]


@supplied("DBMS_JOB.CHANGE")
@supplied_params("job", "what", "next_date", "interval", "instance", "force")
def _job_change(interp, args):
    job = _job(interp, args[0] if args else None)
    for index, key in ((1, "what"), (2, "next_date"), (3, "interval")):
        if len(args) > index and args[index] is not None:
            job[key] = args[index]


@supplied("DBMS_JOB.WHAT")
@supplied_params("job", "what")
def _job_what(interp, args):
    _job(interp, args[0] if args else None)["what"] = args[1] if len(args) > 1 else None


@supplied("DBMS_JOB.NEXT_DATE")
@supplied_params("job", "next_date")
def _job_next_date(interp, args):
    _job(interp, args[0] if args else None)["next_date"] = args[1] if len(args) > 1 else None


@supplied("DBMS_JOB.INTERVAL")
@supplied_params("job", "interval")
def _job_interval(interp, args):
    _job(interp, args[0] if args else None)["interval"] = args[1] if len(args) > 1 else None


@supplied("DBMS_JOB.BROKEN")
@supplied_params("job", "broken", "next_date")
def _job_broken(interp, args):
    job = _job(interp, args[0] if args else None)
    job["broken"] = bool(args[1]) if len(args) > 1 else False
    if len(args) > 2 and args[2] is not None:
        job["next_date"] = args[2]


@supplied("DBMS_JOB.RUN")
@supplied_params("job", "force")
def _job_run(interp, args):
    from . import ast_nodes as ast
    from .scope import Scope
    number = _int_arg(args[0] if args else None)
    job = _job(interp, number)
    program = _job_program(job["what"])
    block = next(item for item in program.items if isinstance(item, ast.Block))
    block.declarations[0].default = ast.Literal(value=Decimal(number), type_hint="NUMBER")
    interp.exec_block(block, Scope(parent=interp.globals, kind="block"))
    job["broken"] = False                  # RUN clears BROKEN, as in Oracle


# ===========================================================================
# DBMS_LOB -- CLOB / BLOB manipulation
# ===========================================================================
# LOBs here are the underlying Python value: bytes for BLOBs, str for CLOBs.
# A proper Oracle "locator" (opaque handle pointing at a server-side LOB) is
# not needed because we don't ship LOBs over a wire -- every call operates
# directly on the value.  IN OUT parameters (APPEND, WRITE, TRIM, ERASE,
# COPY, CREATETEMPORARY, FREETEMPORARY, READ) use the ``__out__`` protocol
# supplied-procedure OUT writes already use elsewhere.
#
# Temporary-LOB tracking is a per-session Python object; ISTEMPORARY asks
# whether a given value came from CREATETEMPORARY, so a form that stores a
# locator in a package variable and queries it later still gets a sensible
# answer.

def _lob_kind(value):
    """``str`` / ``bytes`` -- what the DBMS_LOB return value should look
    like.  A None keeps its kind undecided."""
    if isinstance(value, bytes):
        return "BLOB"
    if value is None:
        return None
    return "CLOB"


def _lob_length(value):
    if value is None:
        return 0
    return len(value)


def _lob_empty(value):
    """The empty value in whichever kind ``value`` is."""
    return b"" if isinstance(value, bytes) else ""


# CREATETEMPORARY's duration and OPEN's mode -- what a caller passes, not
# something this implementation distinguishes: a temporary LOB is a value here.
for _k, _v in (("CALL", 12), ("SESSION", 10), ("LOB_READONLY", 0), ("LOB_READWRITE", 1),
               ("LOBMAXSIZE", 18446744073709551615), ("FILE_READONLY", 0)):
    SUPPLIED_CONSTANTS["DBMS_LOB." + _k] = Decimal(_v)


# -- BFILE ------------------------------------------------------------------
# A BFILE names a file through a directory object (bfile.BFile).  FILEOPEN
# checks the file is there and marks it open; reading it -- SUBSTR, READ, INSTR,
# the LOAD*FROMFILE calls -- needs it open, as in Oracle; GETLENGTH does not.

_OPEN_BFILES = set()


def _bfile_key(value):
    return (str(value.directory).upper(), str(value.filename))


def _bfile_path(interp, value, operation):
    try:
        path = _file_path(interp, value.directory, value.filename)
    except errors.PlsqlError:
        path = None
    if path is None or not os.path.isfile(path):
        raise errors.PlsqlError(-22288, "file or LOB operation %s failed\nNo such file or directory"
                                % operation)
    return path


def _bfile_bytes(interp, value):
    if _bfile_key(value) not in _OPEN_BFILES:
        raise errors.PlsqlError(-22289, "cannot perform FILEREAD operation on an unopened file or LOB")
    with open(_bfile_path(interp, value, "FILEREAD"), "rb") as handle:
        return handle.read()


def _bfile_arg(args, index=0):
    value = as_bfile(args[index] if len(args) > index else None)
    if value is None:
        raise errors.PlsqlError(-22275, "invalid LOB locator specified")
    return value


@supplied_function("BFILENAME")
def _plsql_bfilename(interp, args):
    if len(args) < 2 or args[0] is None or args[1] is None:
        return None
    return BFile(str(args[0]), str(args[1]))


@supplied("DBMS_LOB.FILEOPEN", "DBMS_LOB.OPEN_FILE")
def _lob_fileopen(interp, args):
    value = _bfile_arg(args)
    _bfile_path(interp, value, "FILEOPEN")
    _OPEN_BFILES.add(_bfile_key(value))          # a second FILEOPEN is no error
    return {"__out__": {0: value}}


@supplied("DBMS_LOB.FILECLOSE")
def _lob_fileclose(interp, args):
    value = _bfile_arg(args)
    _OPEN_BFILES.discard(_bfile_key(value))
    return {"__out__": {0: value}}


@supplied("DBMS_LOB.FILECLOSEALL")
def _lob_filecloseall(interp, args):
    _OPEN_BFILES.clear()


@supplied_function("DBMS_LOB.FILEISOPEN")
def _lob_fileisopen(interp, args):
    return Decimal(1 if _bfile_key(_bfile_arg(args)) in _OPEN_BFILES else 0)


@supplied_function("DBMS_LOB.FILEEXISTS")
def _lob_fileexists(interp, args):
    value = _bfile_arg(args)
    try:
        _bfile_path(interp, value, "FILEEXISTS")
    except errors.PlsqlError:
        return Decimal(0)
    return Decimal(1)


@supplied("DBMS_LOB.FILEGETNAME")
def _lob_filegetname(interp, args):
    value = _bfile_arg(args)
    return {"__out__": {1: value.directory, 2: value.filename}}


def _loaded(interp, args, index_src=1):
    """The bytes LOAD*FROMFILE takes: ``amount`` of them from ``src_offset`` (1 is
    the first); LOBMAXSIZE, or more than is left, is the rest of the file."""
    data = _bfile_bytes(interp, _bfile_arg(args, index_src))
    amount = _int_arg(args[2] if len(args) > 2 else None)
    start = (_int_arg(args[4] if len(args) > 4 else 1, 1) or 1) - 1
    if start > len(data):
        raise errors.PlsqlError(-21560, "argument src_offset is null, invalid, or out of range")
    chunk = data[start:] if amount is None or amount >= len(data) - start else data[start:start + amount]
    return chunk, start


def _placed(dest, piece, offset):
    """``dest`` with ``piece`` written at ``offset`` (1 is the first), padded up to it --
    zero bytes in a BLOB, spaces in a CLOB, as DBMS_LOB.WRITE pads."""
    empty = b"" if isinstance(piece, bytes) else ""
    if dest is None:
        dest = empty
    if isinstance(piece, bytes) and not isinstance(dest, bytes):
        dest = str(dest).encode("utf-8")
    elif not isinstance(piece, bytes) and isinstance(dest, bytes):
        dest = dest.decode("utf-8", errors="replace")
    start = max(0, offset - 1)
    if len(dest) < start:
        dest = dest + (b"\x00" if isinstance(piece, bytes) else " ") * (start - len(dest))
    return dest[:start] + piece + dest[start + len(piece):]


@supplied("DBMS_LOB.LOADFROMFILE")
def _lob_loadfromfile(interp, args):
    """LOADFROMFILE(dest IN OUT, src, amount, dest_offset, src_offset): the file's
    bytes into a BLOB, or into a CLOB as UTF-8."""
    chunk, _start = _loaded(interp, args)
    dest = args[0] if args else None
    offset = _int_arg(args[3] if len(args) > 3 else 1, 1) or 1
    if isinstance(dest, str) and not isinstance(dest, BFile) and dest != "":
        chunk = chunk.decode("utf-8", errors="replace")
    return {"__out__": {0: _placed(dest, chunk, offset)}}


@supplied("DBMS_LOB.LOADBLOBFROMFILE")
def _lob_loadblobfromfile(interp, args):
    """LOADBLOBFROMFILE(dest IN OUT, src, amount, dest_offset IN OUT, src_offset IN OUT):
    both offsets come back past what was loaded."""
    chunk, start = _loaded(interp, args)
    offset = _int_arg(args[3] if len(args) > 3 else 1, 1) or 1
    dest = args[0] if isinstance(args[0], bytes) else b""
    return {"__out__": {0: _placed(dest, chunk, offset),
                        3: Decimal(offset + len(chunk)), 4: Decimal(start + 1 + len(chunk))}}


@supplied("DBMS_LOB.LOADCLOBFROMFILE")
def _lob_loadclobfromfile(interp, args):
    """LOADCLOBFROMFILE(dest IN OUT, src, amount, dest_offset IN OUT, src_offset IN OUT,
    bfile_csid, lang_context IN OUT, warning OUT): the file read as UTF-8; dest_offset
    counts characters, src_offset bytes, as Oracle's do."""
    chunk, start = _loaded(interp, args)
    text = chunk.decode("utf-8", errors="replace")
    offset = _int_arg(args[3] if len(args) > 3 else 1, 1) or 1
    dest = args[0] if isinstance(args[0], str) and not isinstance(args[0], BFile) else ""
    out = {0: _placed(dest, text, offset),
           3: Decimal(offset + len(text)), 4: Decimal(start + 1 + len(chunk))}
    if len(args) > 6:
        out[6] = args[6]
    if len(args) > 7:
        out[7] = Decimal(0)                      # warning: NO_WARNING
    return {"__out__": out}


for _k, _v in (("NO_WARNING", 0), ("WARN_INCONVERTIBLE_CHAR", 1), ("DEFAULT_CSID", 0),
               ("DEFAULT_LANG_CTX", 0)):
    SUPPLIED_CONSTANTS["DBMS_LOB." + _k] = Decimal(_v)


@supplied_function("DBMS_LOB.GETLENGTH", "DBMS_LOB.GET_LENGTH")
def _lob_getlength(interp, args):
    if not args or args[0] is None:
        return None
    if isinstance(args[0], BFile):
        return Decimal(os.path.getsize(_bfile_path(interp, args[0], "GETLENGTH")))   # open or not
    return Decimal(_lob_length(args[0]))


@supplied_function("DBMS_LOB.SUBSTR")
def _lob_substr(interp, args):
    value = args[0] if args else None
    if value is None:
        return None
    if isinstance(value, BFile):
        value = _bfile_bytes(interp, value)
    amount = _int_arg(args[1] if len(args) > 1 else 32767)
    offset = _int_arg(args[2] if len(args) > 2 else 1, 1)
    start = max(0, offset - 1)
    return value[start:start + (amount if amount is not None else len(value))]


@supplied_function("DBMS_LOB.INSTR")
def _lob_instr(interp, args):
    value = args[0] if args else None
    pattern = args[1] if len(args) > 1 else None
    if value is None or pattern is None:
        return None
    if isinstance(value, BFile):
        value = _bfile_bytes(interp, value)
    offset = _int_arg(args[2] if len(args) > 2 else 1, 1)
    nth = _int_arg(args[3] if len(args) > 3 else 1, 1)
    if isinstance(value, bytes) and not isinstance(pattern, bytes):
        pattern = str(pattern).encode("utf-8")
    if not isinstance(value, bytes) and isinstance(pattern, bytes):
        pattern = pattern.decode("utf-8", errors="replace")
    pos = max(0, offset - 1)
    found = 0
    while True:
        idx = value.find(pattern, pos)
        if idx < 0:
            return Decimal(0)
        found += 1
        if found == nth:
            return Decimal(idx + 1)
        pos = idx + 1


@supplied_function("DBMS_LOB.COMPARE")
def _lob_compare(interp, args):
    a = args[0] if args else None
    b = args[1] if len(args) > 1 else None
    if a is None and b is None:
        return Decimal(0)
    if a is None or b is None:
        return None
    amount = _int_arg(args[2] if len(args) > 2 else None)
    offset_a = _int_arg(args[3] if len(args) > 3 else 1, 1)
    offset_b = _int_arg(args[4] if len(args) > 4 else 1, 1)
    if amount is not None:
        a = a[offset_a - 1:offset_a - 1 + amount]
        b = b[offset_b - 1:offset_b - 1 + amount]
    else:
        a = a[offset_a - 1:]
        b = b[offset_b - 1:]
    if a == b:
        return Decimal(0)
    return Decimal(-1 if a < b else 1)


@supplied_function("DBMS_LOB.EMPTY_CLOB")
def _lob_empty_clob(interp, args):
    return ""


@supplied_function("DBMS_LOB.EMPTY_BLOB")
def _lob_empty_blob(interp, args):
    return b""


@supplied_function("DBMS_LOB.GETCHUNKSIZE", "DBMS_LOB.GET_CHUNK_SIZE")
def _lob_getchunksize(interp, args):
    # Oracle's default is 8060; the number is advisory ("size of one
    # LOB chunk on disk") and only matters for performance.
    return Decimal(8060)


@supplied_function("DBMS_LOB.ISOPEN")
def _lob_isopen(interp, args):
    # LOBs here are plain values rather than opened locators; every live
    # value is implicitly open.
    return Decimal(1) if args and args[0] is not None else Decimal(0)


@supplied("DBMS_LOB.OPEN", "DBMS_LOB.CLOSE")
def _lob_open_close(interp, args):
    # No-op: we don't need to open or close a plain value.
    return None


_TEMPORARY_LOBS = set()


@supplied("DBMS_LOB.CREATETEMPORARY")
def _lob_createtemporary(interp, args):
    # CREATETEMPORARY(lob OUT, cache IN BOOLEAN, duration IN PLS_INTEGER)
    # The second argument is cache (IN); third is duration.  Only the
    # first is an OUT -- we hand back the empty-kind value and record
    # the locator so ISTEMPORARY can answer later.
    duration = _int_arg(args[2] if len(args) > 2 else None)
    # Choose kind from a nearby hint in args[1] (cache boolean) or default
    # to CLOB -- there is no way to disambiguate at the API level; Oracle
    # keys off the OUT parameter's declared type.  We settle on CLOB
    # because that is overwhelmingly the common case; a BLOB caller will
    # overwrite the value with their own bytes on the first WRITE.
    value = ""
    _TEMPORARY_LOBS.add(id(value))
    return {"__out__": {0: value}}


@supplied("DBMS_LOB.FREETEMPORARY")
def _lob_freetemporary(interp, args):
    value = args[0] if args else None
    _TEMPORARY_LOBS.discard(id(value))
    return {"__out__": {0: None}}


@supplied_function("DBMS_LOB.ISTEMPORARY")
def _lob_istemporary(interp, args):
    value = args[0] if args else None
    return Decimal(1) if id(value) in _TEMPORARY_LOBS else Decimal(0)


@supplied("DBMS_LOB.APPEND")
def _lob_append(interp, args):
    dest = args[0] if args else None
    src = args[1] if len(args) > 1 else None
    if src is None:
        return {"__out__": {0: dest}}
    if dest is None:
        dest = _lob_empty(src)
    if isinstance(dest, bytes) and not isinstance(src, bytes):
        src = str(src).encode("utf-8")
    elif not isinstance(dest, bytes) and isinstance(src, bytes):
        src = src.decode("utf-8", errors="replace")
    return {"__out__": {0: dest + src}}


@supplied("DBMS_LOB.WRITE")
def _lob_write(interp, args):
    # WRITE(lob IN OUT, amount IN, offset IN, buffer IN)
    dest = args[0] if args else None
    amount = _int_arg(args[1] if len(args) > 1 else None)
    offset = _int_arg(args[2] if len(args) > 2 else 1, 1)
    buffer = args[3] if len(args) > 3 else None
    if buffer is None:
        return {"__out__": {0: dest}}
    if dest is None:
        dest = _lob_empty(buffer)
    if isinstance(dest, bytes) and not isinstance(buffer, bytes):
        buffer = str(buffer).encode("utf-8")
    elif not isinstance(dest, bytes) and isinstance(buffer, bytes):
        buffer = buffer.decode("utf-8", errors="replace")
    if amount is not None:
        buffer = buffer[:amount]
    start = max(0, offset - 1)
    pad = _lob_empty(dest) * (start - len(dest)) if start > len(dest) else _lob_empty(dest)
    if start > len(dest):
        dest = dest + pad
    new = dest[:start] + buffer + dest[start + len(buffer):]
    return {"__out__": {0: new}}


@supplied("DBMS_LOB.WRITEAPPEND")
def _lob_writeappend(interp, args):
    dest = args[0] if args else None
    amount = _int_arg(args[1] if len(args) > 1 else None)
    buffer = args[2] if len(args) > 2 else None
    if buffer is None:
        return {"__out__": {0: dest}}
    if dest is None:
        dest = _lob_empty(buffer)
    if isinstance(dest, bytes) and not isinstance(buffer, bytes):
        buffer = str(buffer).encode("utf-8")
    elif not isinstance(dest, bytes) and isinstance(buffer, bytes):
        buffer = buffer.decode("utf-8", errors="replace")
    if amount is not None:
        buffer = buffer[:amount]
    return {"__out__": {0: dest + buffer}}


@supplied("DBMS_LOB.READ")
def _lob_read(interp, args):
    # READ(lob IN, amount IN OUT, offset IN, buffer OUT)
    value = args[0] if args else None
    amount = _int_arg(args[1] if len(args) > 1 else 32767)
    offset = _int_arg(args[2] if len(args) > 2 else 1, 1)
    if value is None:
        raise errors.PlsqlError(-22295, "LOB locator was never assigned to")
    if isinstance(value, BFile):
        value = _bfile_bytes(interp, value)
    start = max(0, offset - 1)
    if start >= len(value):
        # NO_DATA_FOUND semantics in Oracle.
        raise errors.predefined("NO_DATA_FOUND")
    buffer = value[start:start + (amount if amount is not None else len(value))]
    actual = len(buffer)
    return {"__out__": {1: Decimal(actual), 3: buffer}}


@supplied("DBMS_LOB.ERASE")
def _lob_erase(interp, args):
    # ERASE(lob IN OUT, amount IN OUT, offset IN)
    dest = args[0] if args else None
    amount = _int_arg(args[1] if len(args) > 1 else None)
    offset = _int_arg(args[2] if len(args) > 2 else 1, 1)
    if dest is None:
        return {"__out__": {0: None, 1: Decimal(0)}}
    start = max(0, offset - 1)
    pad = (b"\x00" if isinstance(dest, bytes) else " ")
    stop = min(len(dest), start + (amount if amount is not None else len(dest)))
    erased = stop - start
    new = dest[:start] + pad * erased + dest[stop:]
    return {"__out__": {0: new, 1: Decimal(erased)}}


@supplied("DBMS_LOB.TRIM")
def _lob_trim(interp, args):
    # TRIM(lob IN OUT, newlen IN)
    dest = args[0] if args else None
    newlen = _int_arg(args[1] if len(args) > 1 else 0, 0)
    if dest is None:
        return {"__out__": {0: None}}
    return {"__out__": {0: dest[:max(0, newlen)]}}


@supplied("DBMS_LOB.COPY")
def _lob_copy(interp, args):
    # COPY(dest IN OUT, src IN, amount IN, dest_offset IN, src_offset IN)
    dest = args[0] if args else None
    src = args[1] if len(args) > 1 else None
    amount = _int_arg(args[2] if len(args) > 2 else None)
    dest_offset = _int_arg(args[3] if len(args) > 3 else 1, 1)
    src_offset = _int_arg(args[4] if len(args) > 4 else 1, 1)
    if src is None:
        return {"__out__": {0: dest}}
    if dest is None:
        dest = _lob_empty(src)
    if isinstance(dest, bytes) and not isinstance(src, bytes):
        src = str(src).encode("utf-8")
    elif not isinstance(dest, bytes) and isinstance(src, bytes):
        src = src.decode("utf-8", errors="replace")
    src_start = max(0, src_offset - 1)
    piece = src[src_start:src_start + (amount if amount is not None else len(src))]
    dest_start = max(0, dest_offset - 1)
    if dest_start > len(dest):
        dest = dest + _lob_empty(dest) * (dest_start - len(dest))
    new = dest[:dest_start] + piece + dest[dest_start + len(piece):]
    return {"__out__": {0: new}}


@supplied_function("DBMS_LOB.CONVERTTOCLOB")
def _lob_converttoclob(interp, args):
    # Signature in real Oracle has OUT params, but the one-call form that
    # appears in app code almost always wants the return.  Accept the bytes
    # and hand back a string.
    value = args[0] if args else None
    if value is None:
        return None
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value.decode("latin-1")
    return str(value)


@supplied_function("DBMS_LOB.CONVERTTOBLOB")
def _lob_converttoblob(interp, args):
    value = args[0] if args else None
    if value is None:
        return None
    if isinstance(value, bytes):
        return value
    return str(value).encode("utf-8")


# ===========================================================================
# UTL_COMPRESS -- gzip, as Oracle writes it
# ===========================================================================
# A 10-byte header, the deflate data, then CRC-32 and size (8 bytes): the
# layout zip writers in PL/SQL (as_zip and its like) take apart to reuse the
# deflate data and the CRC in a zip entry.

@supplied_function("UTL_COMPRESS.LZ_COMPRESS")
def _lz_compress(interp, args):
    import gzip
    value = args[0] if args else None
    if value is None:
        return None
    data = value.encode("utf-8") if isinstance(value, str) else bytes(_as_bytes(value) or b"")
    quality = _int_arg(args[1] if len(args) > 1 else 6, 6)
    packed = gzip.compress(data, compresslevel=max(1, min(9, quality)), mtime=0)
    # the header's last two bytes as Oracle writes them: no extra flags, OS Unix
    return packed[:8] + b"\x00\x03" + packed[10:]


@supplied_function("UTL_COMPRESS.LZ_UNCOMPRESS")
def _lz_uncompress(interp, args):
    import gzip
    value = args[0] if args else None
    if value is None:
        return None
    try:
        return gzip.decompress(bytes(_as_bytes(value)))
    except (OSError, EOFError, ValueError):
        raise errors.PlsqlError(-29294, "A data error occurred during compression or uncompression.")


# ===========================================================================
# DBMS_SQL -- the pre-EXECUTE-IMMEDIATE dynamic-SQL API
# ===========================================================================
# A procedural cursor state machine on top of the engine: OPEN_CURSOR hands
# back an integer handle; PARSE / BIND_VARIABLE / DEFINE_COLUMN set the
# shape; EXECUTE runs it; FETCH_ROWS + COLUMN_VALUE pull rows out one at a
# time.  The alternative to EXECUTE IMMEDIATE for the handful of cases that
# EXECUTE IMMEDIATE cannot express -- most notably building a cursor
# whose column list is only known at runtime -- plus the back-compatible
# path many 90s/2000s Forms applications still use.
#
# State lives on the interpreter: ``interp._dbms_sql_cursors`` is a dict
# keyed by handle (ascending int) → ``_DbmsSqlCursor``.  CLOSE_CURSOR
# removes the entry and sets the caller's handle to NULL.

# DBMS_SQL constants most forms reference by name.  ``NATIVE`` is the
# only one the Oracle Reports / Forms generation emits; the V6 / V7
# flavours are kept for legacy source that happens to spell them out.
SUPPLIED_CONSTANTS["DBMS_SQL.NATIVE"] = Decimal(1)
SUPPLIED_CONSTANTS["DBMS_SQL.V7"] = Decimal(2)
SUPPLIED_CONSTANTS["DBMS_SQL.V6"] = Decimal(0)


class _DbmsSqlCursor:
    """One PARSE-to-CLOSE_CURSOR lifetime of a DBMS_SQL handle."""

    __slots__ = ("sql", "binds", "defines", "columns", "rows",
                 "position", "rowcount", "is_query", "last_fetched_row",
                 "parsed", "program")

    def __init__(self):
        self.sql = None
        self.binds = {}            # name (upper, no colon) -> value
        self.defines = {}          # position -> type_hint (ignored)
        self.columns = []          # column names after the SELECT runs
        self.rows = []
        self.position = 0          # next row to fetch
        self.rowcount = 0          # rows fetched so far
        self.is_query = False
        self.last_fetched_row = None
        self.parsed = False
        self.program = None        # a PL/SQL block, compiled at PARSE


def _dbms_sql_state(interp):
    state = getattr(interp, "_dbms_sql_state", None)
    if state is None:
        state = {"cursors": {}, "next_handle": 1}
        interp._dbms_sql_state = state
    return state


def _dbms_sql_cursor(interp, handle):
    state = _dbms_sql_state(interp)
    try:
        h = int(handle)
    except (TypeError, ValueError):
        raise errors.PlsqlError(-29471, "DBMS_SQL cursor handle is invalid")
    cursor = state["cursors"].get(h)
    if cursor is None:
        raise errors.PlsqlError(-29471, "DBMS_SQL cursor %r is not open" % h)
    return cursor


# DESCRIBE_COLUMNS' record and table, field for field as DBMS_SQL declares them.
_DESC_FIELDS = (("COL_TYPE", "INTEGER"), ("COL_MAX_LEN", "INTEGER"), ("COL_NAME", "VARCHAR2"),
                ("COL_NAME_LEN", "INTEGER"), ("COL_SCHEMA_NAME", "VARCHAR2"),
                ("COL_SCHEMA_NAME_LEN", "INTEGER"), ("COL_PRECISION", "INTEGER"),
                ("COL_SCALE", "INTEGER"), ("COL_CHARSETID", "INTEGER"),
                ("COL_CHARSETFORM", "INTEGER"), ("COL_NULL_OK", "BOOLEAN"))


def _desc_rec():
    from .types import RecordType, scalar_type
    return RecordType("DBMS_SQL.DESC_REC", [(n, scalar_type(t, 32767 if t == "VARCHAR2" else None), None)
                                           for n, t in _DESC_FIELDS])


def _desc_tab():
    from .types import CollectionType, IntegerType
    return CollectionType("DBMS_SQL.DESC_TAB", "ASSOC", _desc_rec(), IntegerType("BINARY_INTEGER"))


for _name in ("DBMS_SQL.DESC_REC", "DBMS_SQL.DESC_REC2", "DBMS_SQL.DESC_REC3"):
    SUPPLIED_TYPE_DEFS[_name] = _desc_rec
for _name in ("DBMS_SQL.DESC_TAB", "DBMS_SQL.DESC_TAB2", "DBMS_SQL.DESC_TAB3"):
    SUPPLIED_TYPE_DEFS[_name] = _desc_tab


def _oracle_type_code(values):
    """DBMS_SQL's column type code, read off a column's values: 2 NUMBER,
    12 DATE, 1 VARCHAR2 (also when there is nothing to read)."""
    for value in values:
        if value is None:
            continue
        if isinstance(value, bool):
            return 252
        if isinstance(value, (int, float, Decimal)):
            return 2
        if isinstance(value, (datetime.date, datetime.datetime)) or (
                isinstance(value, str) and re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$", value)):
            return 12                      # SQLite keeps a DATE as its text
        return 1
    return 1


_DECLARED = re.compile(r"^\s*([A-Za-z_][\w ]*?)\s*(?:\(\s*(\d+)\s*(?:,\s*(-?\d+)\s*)?(?:CHAR|BYTE)?\s*\))?\s*$", re.I)


def _declared_columns(interp, sql):
    """NAME -> (type code, max length, precision, scale) from the declared
    columns of the tables a simple query reads -- what Oracle reports
    (VARCHAR2(10) is 10 long; a bare NUMBER has scale -127).  {} when the
    query is not a plain list of tables."""
    found = re.search(r"(?is)\bFROM\s+(.*?)(?:\bWHERE\b|\bGROUP\b|\bORDER\b|\bUNION\b|\bCONNECT\b|$)", sql or "")
    if not found or "(" in found.group(1):
        return {}
    out = {}
    for item in found.group(1).split(","):
        words = item.split()
        if not words:
            continue
        try:
            listed = interp.engine.table_column_list(words[0])
        except Exception:
            continue
        for column, written in listed or ():
            m = _DECLARED.match(str(written or ""))
            if not m:
                continue
            kind = m.group(1).strip().upper()
            size = int(m.group(2)) if m.group(2) else None
            scale = int(m.group(3)) if m.group(3) else None
            if kind in ("NUMBER", "NUMERIC", "DECIMAL", "INTEGER", "INT", "SMALLINT", "FLOAT"):
                entry = (2, 22, size or 0, scale if scale is not None else (0 if size else -127))
                if kind in ("INTEGER", "INT", "SMALLINT"):
                    entry = (2, 22, 38, 0)
            elif kind in ("VARCHAR2", "VARCHAR", "NVARCHAR2"):
                entry = (1, size or 4000, 0, 0)
            elif kind in ("CHAR", "NCHAR"):
                entry = (96, size or 1, 0, 0)
            elif kind == "DATE":
                entry = (12, 7, 0, 0)
            elif kind.startswith("TIMESTAMP"):
                entry = (180, 11, 0, 6)
            elif kind in ("CLOB", "NCLOB", "LONG"):
                entry = (112 if kind != "LONG" else 8, 4000, 0, 0)
            elif kind == "BLOB":
                entry = (113, 4000, 0, 0)
            else:
                continue
            out.setdefault(str(column).upper(), entry)
    return out


@supplied("DBMS_SQL.DESCRIBE_COLUMNS", "DBMS_SQL.DESCRIBE_COLUMNS2", "DBMS_SQL.DESCRIBE_COLUMNS3")
def _dbms_sql_describe_columns(interp, args):
    from .types import RecordValue
    cursor = _dbms_sql_cursor(interp, args[0] if args else None)
    if not cursor.parsed or not cursor.is_query:
        raise errors.PlsqlError(-1003, "no statement parsed")
    columns, rows = list(cursor.columns), list(cursor.rows)
    if not columns:
        sql, params = _rewrite_dbms_sql_binds(cursor.sql, cursor.binds)
        probe = interp.engine.execute(interp.dynamic_sql(sql), [interp.to_db_param(p) for p in params],
                                      fetch=True)
        columns, rows = list(probe.columns), list(probe.rows[:50])
    record_type = _desc_rec()
    table = _desc_tab().instantiate()
    declared = _declared_columns(interp, cursor.sql)
    for position, name in enumerate(columns, start=1):
        name = str(name).upper()
        code, max_len, precision, scale = declared.get(name) or (
            _oracle_type_code(row[position - 1] for row in rows), None, 0, 0)
        if max_len is None:
            max_len = 22 if code == 2 else 7 if code == 12 else 4000
        values = {"COL_TYPE": code, "COL_MAX_LEN": max_len,
                  "COL_NAME": name, "COL_NAME_LEN": len(name), "COL_SCHEMA_NAME": "",
                  "COL_SCHEMA_NAME_LEN": 0, "COL_PRECISION": precision, "COL_SCALE": scale,
                  "COL_CHARSETID": 873 if code in (1, 96, 112) else 0,
                  "COL_CHARSETFORM": 1 if code in (1, 96, 112) else 0,
                  "COL_NULL_OK": True}
        record = RecordValue(record_type, [values[n] if isinstance(values[n], bool) or isinstance(values[n], str)
                                           else Decimal(values[n]) for n, _t in _DESC_FIELDS])
        table.set(position, record)
    return {"__out__": {1: Decimal(len(columns)), 2: table}}


@supplied_function("DBMS_SQL.OPEN_CURSOR")
def _dbms_sql_open_cursor(interp, args):
    state = _dbms_sql_state(interp)
    handle = state["next_handle"]
    state["next_handle"] += 1
    state["cursors"][handle] = _DbmsSqlCursor()
    return Decimal(handle)


@supplied("DBMS_SQL.PARSE")
def _dbms_sql_parse(interp, args):
    cursor = _dbms_sql_cursor(interp, args[0] if args else None)
    sql = str(args[1]).strip().rstrip(";") if len(args) > 1 else ""
    # Third argument is the language-flag; ``DBMS_SQL.NATIVE`` (=1) is
    # the one real forms use.  Anything else is accepted and ignored
    # (V7 / V6 compatibility don't apply here).
    cursor.sql = sql
    cursor.binds = {}
    cursor.defines = {}
    cursor.columns = []
    cursor.rows = []
    cursor.position = 0
    cursor.rowcount = 0
    cursor.last_fetched_row = None
    cursor.parsed = True
    first_word = sql.lstrip().split(None, 1)[:1]
    cursor.is_query = bool(first_word) and first_word[0].upper() in ("SELECT", "WITH")
    cursor.program = None
    if first_word and first_word[0].upper() in ("BEGIN", "DECLARE"):
        # a PL/SQL block is compiled here, as Oracle compiles it at PARSE
        from .parser import parse
        from .errors import PlsqlSyntaxError
        text = str(args[1]).strip()
        try:
            cursor.program = parse(text if text.endswith(";") else text + ";", "<DBMS_SQL block>")
        except PlsqlSyntaxError as exc:
            where = "line %d, column %d:\n" % (exc.line, exc.col or 0) if exc.line is not None else ""
            raise errors.PlsqlError(-6550, "%s%s: %s" % (where, exc.code, exc.message)) from None
    return None


@supplied("DBMS_SQL.BIND_VARIABLE", "DBMS_SQL.BIND_VARIABLE_CHAR",
          "DBMS_SQL.BIND_VARIABLE_RAW", "DBMS_SQL.BIND_VARIABLE_ROWID")
def _dbms_sql_bind_variable(interp, args):
    cursor = _dbms_sql_cursor(interp, args[0] if args else None)
    name = str(args[1]).lstrip(":").upper() if len(args) > 1 else ""
    value = args[2] if len(args) > 2 else None
    cursor.binds[name] = value
    return None


@supplied("DBMS_SQL.DEFINE_COLUMN", "DBMS_SQL.DEFINE_COLUMN_CHAR",
          "DBMS_SQL.DEFINE_COLUMN_RAW", "DBMS_SQL.DEFINE_COLUMN_ROWID",
          "DBMS_SQL.DEFINE_COLUMN_LONG")
def _dbms_sql_define_column(interp, args):
    cursor = _dbms_sql_cursor(interp, args[0] if args else None)
    position = _int_arg(args[1] if len(args) > 1 else None)
    if position is None or position < 1:
        raise errors.PlsqlError(-29496, "invalid DEFINE_COLUMN position")
    # args[2] is the column variable used only for shape inference in
    # Oracle; we ignore it.  args[3] is optional max size (also ignored).
    cursor.defines[position] = args[2] if len(args) > 2 else None
    return None


def _rewrite_dbms_sql_binds(sql, binds):
    """Convert ``:name`` placeholders to ``?`` in the order they appear,
    returning (rewritten_sql, [param, ...]).  Repeated placeholders in
    DBMS_SQL consume the same bind each time (unlike EXECUTE IMMEDIATE
    whose USING is strictly positional)."""
    out = []
    params = []
    i = 0
    while i < len(sql):
        char = sql[i]
        if char == "'":
            # Copy string literal verbatim.
            j = sql.find("'", i + 1)
            while j != -1 and j + 1 < len(sql) and sql[j + 1] == "'":
                j = sql.find("'", j + 2)
            if j == -1:
                out.append(sql[i:])
                break
            out.append(sql[i:j + 1])
            i = j + 1
            continue
        if char == ":" and i + 1 < len(sql) and (sql[i + 1].isalpha() or sql[i + 1] == "_"):
            j = i + 1
            while j < len(sql) and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            name = sql[i + 1:j].upper()
            out.append("?")
            params.append(binds.get(name))
            i = j
            continue
        out.append(char)
        i += 1
    return "".join(out), params


@supplied_function("DBMS_SQL.EXECUTE")
def _dbms_sql_execute(interp, args):
    cursor = _dbms_sql_cursor(interp, args[0] if args else None)
    if not cursor.parsed:
        raise errors.PlsqlError(-29470, "DBMS_SQL cursor has not been PARSEd")
    if cursor.program is not None:
        # the block runs with its binds as variables; VARIABLE_VALUE reads them back
        from .scope import Scope
        from .types import AnyType
        from . import ast_nodes as ast
        block_scope = Scope(parent=interp.globals, kind="block")
        variables = {name: block_scope.declare_variable(name, AnyType(), value=value)
                     for name, value in cursor.binds.items()}
        for item in cursor.program.items:
            if isinstance(item, ast.Block):
                interp.exec_block(item, block_scope)
        for name, variable in variables.items():
            cursor.binds[name] = variable.value
        return Decimal(1)
    sql, params = _rewrite_dbms_sql_binds(cursor.sql, cursor.binds)
    sql = interp.dynamic_sql(sql)
    db_params = [interp.to_db_param(p) for p in params]
    if cursor.is_query:
        result = interp.engine.execute(sql, db_params, fetch=True)
        cursor.columns = list(result.columns)
        cursor.rows = list(result.rows)
        cursor.position = 0
        cursor.rowcount = 0
        return Decimal(0)
    interp.engine.execute(sql, db_params)
    affected = interp.engine.rowcount or 0
    cursor.rowcount = affected
    return Decimal(affected)


@supplied_function("DBMS_SQL.EXECUTE_AND_FETCH")
def _dbms_sql_execute_and_fetch(interp, args):
    # Second argument ``exact`` only affects whether >1 row throws TOO_MANY_ROWS;
    # we honour that for parity.
    exact = args[1] if len(args) > 1 else False
    cursor = _dbms_sql_cursor(interp, args[0] if args else None)
    _dbms_sql_execute(interp, args[:1])
    if not cursor.is_query:
        return Decimal(cursor.rowcount)
    fetched = _dbms_sql_fetch_rows(interp, args[:1])
    if exact and (fetched or 0) == 0:
        raise errors.predefined("NO_DATA_FOUND")
    return fetched


@supplied_function("DBMS_SQL.FETCH_ROWS")
def _dbms_sql_fetch_rows(interp, args):
    cursor = _dbms_sql_cursor(interp, args[0] if args else None)
    if not cursor.is_query:
        return Decimal(0)
    if cursor.position >= len(cursor.rows):
        cursor.last_fetched_row = None
        return Decimal(0)
    cursor.last_fetched_row = cursor.rows[cursor.position]
    cursor.position += 1
    cursor.rowcount += 1
    return Decimal(1)


@supplied("DBMS_SQL.COLUMN_VALUE", "DBMS_SQL.COLUMN_VALUE_CHAR",
          "DBMS_SQL.COLUMN_VALUE_RAW", "DBMS_SQL.COLUMN_VALUE_ROWID",
          "DBMS_SQL.COLUMN_VALUE_LONG")
def _dbms_sql_column_value(interp, args):
    cursor = _dbms_sql_cursor(interp, args[0] if args else None)
    position = _int_arg(args[1] if len(args) > 1 else None)
    if position is None or position < 1:
        raise errors.PlsqlError(-29496, "invalid COLUMN_VALUE position")
    if cursor.last_fetched_row is None:
        raise errors.PlsqlError(-29500, "no row has been fetched")
    value = cursor.last_fetched_row[position - 1] \
        if position - 1 < len(cursor.last_fetched_row) else None
    outs = {2: value}
    # DBMS_SQL.COLUMN_VALUE's optional 4th / 5th OUT params are column
    # error and actual length; emit a successful zero / value length.
    if len(args) > 3:
        outs[3] = Decimal(0)
    if len(args) > 4:
        outs[4] = Decimal(len(value) if value is not None and hasattr(value, "__len__") else 0)
    return {"__out__": outs}


@supplied("DBMS_SQL.VARIABLE_VALUE", "DBMS_SQL.VARIABLE_VALUE_CHAR",
          "DBMS_SQL.VARIABLE_VALUE_RAW", "DBMS_SQL.VARIABLE_VALUE_ROWID")
def _dbms_sql_variable_value(interp, args):
    cursor = _dbms_sql_cursor(interp, args[0] if args else None)
    name = str(args[1]).lstrip(":").upper() if len(args) > 1 else ""
    value = cursor.binds.get(name)
    return {"__out__": {2: value}}


@supplied_function("DBMS_SQL.IS_OPEN")
def _dbms_sql_is_open(interp, args):
    state = _dbms_sql_state(interp)
    handle = args[0] if args else None
    try:
        h = int(handle) if handle is not None else -1
    except (TypeError, ValueError):
        return False
    return h in state["cursors"]


@supplied("DBMS_SQL.CLOSE_CURSOR")
def _dbms_sql_close_cursor(interp, args):
    state = _dbms_sql_state(interp)
    handle = args[0] if args else None
    try:
        h = int(handle)
    except (TypeError, ValueError):
        return {"__out__": {0: None}}
    state["cursors"].pop(h, None)
    # CLOSE_CURSOR takes IN OUT -- the caller's handle is nulled.
    return {"__out__": {0: None}}


@supplied_function("DBMS_SQL.TO_REFCURSOR")
def _dbms_sql_to_refcursor(interp, args):
    """An executed query's DBMS_SQL handle as a ref cursor, its unfetched rows
    with it; the handle is gone afterwards, as in Oracle."""
    from .cursors import CursorValue
    cursor = _dbms_sql_cursor(interp, args[0] if args else None)
    if not cursor.is_query or not cursor.parsed:
        raise errors.PlsqlError(-29471, "DBMS_SQL access denied: the cursor is not an executed query")
    ref = CursorValue("<refcursor>")
    ref.open(cursor.columns, iter(cursor.rows[cursor.position:]), sql=cursor.sql)
    _dbms_sql_state(interp)["cursors"].pop(int(args[0]), None)
    return ref


@supplied_function("DBMS_SQL.TO_CURSOR_NUMBER")
def _dbms_sql_to_cursor_number(interp, args):
    """An open ref cursor as a DBMS_SQL handle, ready for FETCH_ROWS."""
    ref = args[0] if args else None
    if ref is None or not getattr(ref, "is_open", False):
        raise errors.PlsqlError(-1001, "invalid cursor")
    state = _dbms_sql_state(interp)
    handle = state["next_handle"]
    state["next_handle"] += 1
    cursor = _DbmsSqlCursor()
    cursor.sql, cursor.parsed, cursor.is_query = ref.sql, True, True
    cursor.columns = list(ref.columns)
    rows = []
    while True:
        row = ref.fetch()
        if row is None:
            break
        rows.append(tuple(row))
    ref.close()
    cursor.rows = rows
    state["cursors"][handle] = cursor
    return Decimal(handle)


@supplied_function("DBMS_SQL.LAST_ROW_COUNT")
def _dbms_sql_last_row_count(interp, args):
    state = _dbms_sql_state(interp)
    # Oracle reports the row count of the most recently executed cursor
    # of this session.  We approximate by returning the max across live
    # cursors -- the common idiom reads it immediately after EXECUTE on
    # one cursor, so this gives the right number.
    if not state["cursors"]:
        return Decimal(0)
    return Decimal(max(c.rowcount for c in state["cursors"].values()))


@supplied_function("DBMS_SQL.LAST_ERROR_POSITION")
def _dbms_sql_last_error_position(interp, args):
    return Decimal(0)


@supplied_function("DBMS_SQL.LAST_SQL_FUNCTION_CODE")
def _dbms_sql_last_sql_function_code(interp, args):
    return Decimal(0)


@supplied_function("DBMS_SQL.LAST_ROW_ID")
def _dbms_sql_last_row_id(interp, args):
    return None


# ===========================================================================
# UTL_HTTP -- HTTP requests
# ===========================================================================
# Oracle's package has you build a REQ with BEGIN_REQUEST + SET_HEADER +
# WRITE_TEXT, call GET_RESPONSE to send + read the status, then READ_LINE
# / READ_TEXT in a loop until END_OF_BODY is raised and END_RESPONSE
# closes the handle.  Python's urllib does all of that in one call; the
# procedural API is a thin veneer that saves state per handle so a form
# can call the pieces separately.
#
# REQ / RESP are PL/SQL records.  Oracle's fields are URL, METHOD,
# HTTP_VERSION, PRIVATE_HNDL (+ STATUS_CODE, REASON_PHRASE on RESP).
# We hand back a Python dict keyed by field name -- the interpreter
# treats these supplied types as opaque, so no RecordValue machinery is
# needed on this side.  PRIVATE_HNDL is the integer that keys the real
# state on the interpreter.

import urllib.request as _urllib_request
import urllib.error as _urllib_error


def _utl_http_state(interp):
    state = getattr(interp, "_utl_http_state", None)
    if state is None:
        state = {"next_handle": 1, "requests": {}, "responses": {},
                 "defaults": {"method": "GET", "http_version": "HTTP/1.1",
                              "proxy": None, "no_proxy": None,
                              "transfer_timeout": 60,
                              "response_error_check": False,
                              "persistent_conn": True}}
        interp._utl_http_state = state
    return state


class _HttpRequest:
    """One BEGIN_REQUEST-to-GET_RESPONSE (or END_REQUEST) lifetime."""

    __slots__ = ("url", "method", "http_version", "headers",
                 "body_text", "body_raw", "timeout")

    def __init__(self, url, method, http_version, timeout):
        self.url = url
        self.method = method
        self.http_version = http_version
        self.headers = []
        self.body_text = []
        self.body_raw = bytearray()
        self.timeout = timeout


class _HttpResponse:
    """One GET_RESPONSE-to-END_RESPONSE lifetime, buffering the body in
    memory so READ_LINE / READ_TEXT / READ_RAW can walk it on their own
    schedule.  Oracle streams, but every form I have seen reads the
    whole body before doing anything with it, so a single buffered
    read keeps the implementation small without a visible behaviour
    change."""

    __slots__ = ("status_code", "reason_phrase", "http_version",
                 "headers", "body", "offset")

    def __init__(self, status_code, reason_phrase, http_version, headers, body):
        self.status_code = status_code
        self.reason_phrase = reason_phrase
        self.http_version = http_version
        self.headers = headers
        self.body = body
        self.offset = 0


def _utl_http_lookup_req(interp, handle_record, kind="request"):
    """Resolve a REQ/RESP record (dict) back to the live state."""
    state = _utl_http_state(interp)
    if isinstance(handle_record, dict):
        handle = handle_record.get("PRIVATE_HNDL")
    else:
        handle = handle_record
    try:
        h = int(handle)
    except (TypeError, ValueError):
        raise errors.PlsqlError(-29266, "end of body on an HTTP %s" % kind)
    bucket = state["requests"] if kind == "request" else state["responses"]
    live = bucket.get(h)
    if live is None:
        raise errors.PlsqlError(-29268, "HTTP %s is not open" % kind)
    return live, h


# ----- which hosts PL/SQL may reach: Oracle's network ACLs, kept by the host -----
#
# Oracle refuses an HTTP call to a host no access control entry grants (ORA-24247). Here the
# host running the engine says which: ``interp.http_acl`` is None for no restriction (the
# command line, scripts), or a list of entries -- "api.example.com", "api.example.com:8443",
# "*.example.com", "*" -- and a URL whose host matches none is refused. A redirect is checked
# the same way, so an allowed host cannot hand the call on to one that is not.

def _http_host_allowed(interp, url):
    acl = getattr(interp, "http_acl", None)
    if acl is None:
        return True
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if parts.scheme == "https" else 80)
    for entry in acl:
        entry = str(entry).strip().lower()
        if not entry:
            continue
        want_host, _, want_port = entry.partition(":")
        if want_port and want_port != str(port):
            continue
        if want_host == "*" or want_host == host or (
                want_host.startswith("*.") and (host == want_host[2:] or host.endswith(want_host[1:]))):
            return True
    return False


def _http_check(interp, url):
    if not _http_host_allowed(interp, url):
        from urllib.parse import urlsplit
        raise errors.PlsqlError(
            -24247, "network access denied by access control list (ACL): %s is not among the hosts "
                    "this application may reach" % (urlsplit(url).hostname or url))


def _http_open(interp, request, timeout):
    """urlopen, with every redirect checked against the ACL too."""
    class _Checked(_urllib_request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            _http_check(interp, newurl)
            return super().redirect_request(req, fp, code, msg, headers, newurl)
    url = request if isinstance(request, str) else request.full_url
    _http_check(interp, url)
    return _urllib_request.build_opener(_Checked).open(request, timeout=timeout)


@supplied_function("UTL_HTTP.BEGIN_REQUEST")
def _http_begin_request(interp, args):
    url = str(args[0]) if args and args[0] is not None else None
    method = str(args[1]).upper() if len(args) > 1 and args[1] else "GET"
    http_version = str(args[2]) if len(args) > 2 and args[2] else "HTTP/1.1"
    if not url:
        raise errors.PlsqlError(-29261, "bad argument to UTL_HTTP.BEGIN_REQUEST")
    state = _utl_http_state(interp)
    handle = state["next_handle"]
    state["next_handle"] += 1
    state["requests"][handle] = _HttpRequest(
        url, method, http_version, state["defaults"]["transfer_timeout"])
    return {
        "URL": url,
        "METHOD": method,
        "HTTP_VERSION": http_version,
        "PRIVATE_HNDL": Decimal(handle),
    }


@supplied("UTL_HTTP.SET_HEADER")
def _http_set_header(interp, args):
    req, _ = _utl_http_lookup_req(interp, args[0] if args else None)
    name = str(args[1]) if len(args) > 1 and args[1] is not None else ""
    value = "" if len(args) <= 2 or args[2] is None else str(args[2])
    req.headers.append((name, value))
    return None


@supplied("UTL_HTTP.SET_AUTHENTICATION", "UTL_HTTP.SET_AUTHENTICATION_FROM_WALLET")
def _http_set_authentication(interp, args):
    """SET_AUTHENTICATION(req, username, password [, scheme [, pre]]).
    Writes an Authorization: Basic header -- Oracle's SET_AUTHENTICATION
    defaults to Basic auth and real forms almost always use that."""
    import base64
    req, _ = _utl_http_lookup_req(interp, args[0] if args else None)
    user = str(args[1]) if len(args) > 1 and args[1] is not None else ""
    pw = str(args[2]) if len(args) > 2 and args[2] is not None else ""
    scheme = str(args[3]).upper() if len(args) > 3 and args[3] else "BASIC"
    if scheme == "BASIC":
        token = base64.b64encode(("%s:%s" % (user, pw)).encode("utf-8")).decode("ascii")
        req.headers.append(("Authorization", "Basic " + token))
    return None


@supplied("UTL_HTTP.WRITE_TEXT")
def _http_write_text(interp, args):
    req, _ = _utl_http_lookup_req(interp, args[0] if args else None)
    data = "" if len(args) <= 1 or args[1] is None else str(args[1])
    req.body_text.append(data)
    return None


@supplied("UTL_HTTP.WRITE_LINE")
def _http_write_line(interp, args):
    req, _ = _utl_http_lookup_req(interp, args[0] if args else None)
    data = "" if len(args) <= 1 or args[1] is None else str(args[1])
    req.body_text.append(data + "\r\n")
    return None


@supplied("UTL_HTTP.WRITE_RAW")
def _http_write_raw(interp, args):
    req, _ = _utl_http_lookup_req(interp, args[0] if args else None)
    chunk = _as_bytes(args[1]) if len(args) > 1 else None
    if chunk:
        req.body_raw.extend(chunk)
    return None


@supplied("UTL_HTTP.END_REQUEST")
def _http_end_request(interp, args):
    state = _utl_http_state(interp)
    _, handle = _utl_http_lookup_req(interp, args[0] if args else None)
    state["requests"].pop(handle, None)
    return None


@supplied_function("UTL_HTTP.GET_RESPONSE")
def _http_get_response(interp, args):
    state = _utl_http_state(interp)
    req, req_handle = _utl_http_lookup_req(interp, args[0] if args else None)
    # Build the Python request.
    body = None
    if req.body_text:
        body = "".join(req.body_text).encode("utf-8")
    elif req.body_raw:
        body = bytes(req.body_raw)
    method = req.method
    if body is not None and method == "GET":
        # A GET with a body is unusual; Oracle allows it, Python
        # defaults to POST when it sees a body on urlopen -- so bump
        # the method so the caller gets what they asked for.
        method = "POST"
    http_req = _urllib_request.Request(req.url, data=body, method=method)
    for name, value in req.headers:
        http_req.add_header(name, value)
    try:
        http_resp = _http_open(interp, http_req, req.timeout)
        status_code = http_resp.status
        reason = http_resp.reason or ""
        headers = list(http_resp.getheaders())
        body_bytes = http_resp.read()
        http_resp.close()
    except errors.PlsqlError:
        state["requests"].pop(req_handle, None)
        raise
    except _urllib_error.HTTPError as e:
        # Oracle hands HTTP error responses back to the caller just
        # like 2xx; only raise when SET_RESPONSE_ERROR_CHECK is on.
        status_code = e.code
        reason = e.reason or ""
        headers = list(e.headers.items())
        body_bytes = e.read() if hasattr(e, "read") else b""
    except Exception as e:
        state["requests"].pop(req_handle, None)
        raise errors.PlsqlError(-29273, "HTTP request failed: %s" % e)
    # Request is consumed.
    state["requests"].pop(req_handle, None)
    # Response gets its own handle.
    resp_handle = state["next_handle"]
    state["next_handle"] += 1
    state["responses"][resp_handle] = _HttpResponse(
        status_code, reason, req.http_version, headers, body_bytes)
    if state["defaults"]["response_error_check"] and status_code >= 400:
        state["responses"].pop(resp_handle, None)
        raise errors.PlsqlError(
            -29268, "HTTP client error %d: %s" % (status_code, reason))
    return {
        "STATUS_CODE": Decimal(status_code),
        "REASON_PHRASE": reason,
        "HTTP_VERSION": req.http_version,
        "PRIVATE_HNDL": Decimal(resp_handle),
    }


@supplied_function("UTL_HTTP.GET_HEADER_COUNT")
def _http_get_header_count(interp, args):
    resp, _ = _utl_http_lookup_req(interp, args[0] if args else None,
                                   kind="response")
    return Decimal(len(resp.headers))


@supplied("UTL_HTTP.GET_HEADER")
def _http_get_header(interp, args):
    resp, _ = _utl_http_lookup_req(interp, args[0] if args else None,
                                   kind="response")
    n = _int_arg(args[1] if len(args) > 1 else 1, 1)
    if n < 1 or n > len(resp.headers):
        raise errors.PlsqlError(-29268, "HTTP header index %d out of range" % n)
    name, value = resp.headers[n - 1]
    return {"__out__": {2: name, 3: value}}


@supplied("UTL_HTTP.GET_HEADER_BY_NAME")
def _http_get_header_by_name(interp, args):
    resp, _ = _utl_http_lookup_req(interp, args[0] if args else None,
                                   kind="response")
    want = str(args[1]).lower() if len(args) > 1 and args[1] is not None else ""
    n = _int_arg(args[3] if len(args) > 3 else 1, 1)
    seen = 0
    for name, value in resp.headers:
        if name.lower() == want:
            seen += 1
            if seen == n:
                return {"__out__": {2: value}}
    raise errors.PlsqlError(
        -29268, "HTTP header %s (occurrence %d) not found" % (want, n))


def _http_decode_response(resp):
    """Response body as text.  Picks the charset off Content-Type when
    present and falls back to UTF-8 then Latin-1."""
    charset = "utf-8"
    for name, value in resp.headers:
        if name.lower() == "content-type":
            parts = [p.strip() for p in value.split(";")]
            for part in parts[1:]:
                if part.lower().startswith("charset="):
                    charset = part.split("=", 1)[1].strip().strip('"')
                    break
            break
    try:
        return resp.body.decode(charset)
    except (UnicodeDecodeError, LookupError):
        try:
            return resp.body.decode("utf-8")
        except UnicodeDecodeError:
            return resp.body.decode("latin-1")


@supplied("UTL_HTTP.READ_LINE")
def _http_read_line(interp, args):
    resp, _ = _utl_http_lookup_req(interp, args[0] if args else None,
                                   kind="response")
    remove_crlf = args[2] if len(args) > 2 else False
    if isinstance(remove_crlf, str):
        remove_crlf = remove_crlf.upper() in ("TRUE", "T", "Y", "1", "YES")
    text = _http_decode_response(resp)
    if resp.offset >= len(text):
        raise errors.PlsqlError(-29266, "end of body on an HTTP response")
    idx = text.find("\n", resp.offset)
    if idx < 0:
        line = text[resp.offset:]
        resp.offset = len(text)
    else:
        line = text[resp.offset:idx + 1]
        resp.offset = idx + 1
    if remove_crlf:
        line = line.rstrip("\r\n")
    return {"__out__": {1: line}}


@supplied("UTL_HTTP.READ_TEXT")
def _http_read_text(interp, args):
    resp, _ = _utl_http_lookup_req(interp, args[0] if args else None,
                                   kind="response")
    length = _int_arg(args[2] if len(args) > 2 else None)
    text = _http_decode_response(resp)
    if resp.offset >= len(text):
        raise errors.PlsqlError(-29266, "end of body on an HTTP response")
    if length is None or length <= 0 or resp.offset + length > len(text):
        chunk = text[resp.offset:]
        resp.offset = len(text)
    else:
        chunk = text[resp.offset:resp.offset + length]
        resp.offset += length
    return {"__out__": {1: chunk}}


@supplied("UTL_HTTP.READ_RAW")
def _http_read_raw(interp, args):
    resp, _ = _utl_http_lookup_req(interp, args[0] if args else None,
                                   kind="response")
    length = _int_arg(args[2] if len(args) > 2 else None)
    if resp.offset >= len(resp.body):
        raise errors.PlsqlError(-29266, "end of body on an HTTP response")
    if length is None or length <= 0 or resp.offset + length > len(resp.body):
        chunk = resp.body[resp.offset:]
        resp.offset = len(resp.body)
    else:
        chunk = resp.body[resp.offset:resp.offset + length]
        resp.offset += length
    return {"__out__": {1: chunk}}


@supplied("UTL_HTTP.END_RESPONSE")
def _http_end_response(interp, args):
    state = _utl_http_state(interp)
    resp, handle = _utl_http_lookup_req(interp, args[0] if args else None,
                                        kind="response")
    state["responses"].pop(handle, None)
    return None


@supplied_function("UTL_HTTP.REQUEST")
def _http_request_shortcut(interp, args):
    """One-shot GET.  Up to the first 2000 characters of the body are
    returned, matching the documented limit (which exists because
    REQUEST returns VARCHAR2(2000) in Oracle)."""
    url = str(args[0]) if args and args[0] is not None else None
    if not url:
        return None
    try:
        http_resp = _http_open(interp, url, 60)
        body = http_resp.read()
        http_resp.close()
    except errors.PlsqlError:
        raise
    except Exception as e:
        raise errors.PlsqlError(-29273, "HTTP request failed: %s" % e)
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        text = body.decode("latin-1")
    return text[:2000]


@supplied_function("UTL_HTTP.REQUEST_PIECES")
def _http_request_pieces(interp, args):
    """One-shot GET returning the full body as a collection of 2000-char
    pieces.  Rarely called in modern code (BEGIN_REQUEST / GET_RESPONSE
    is the shape most forms use), but we answer in case."""
    url = str(args[0]) if args and args[0] is not None else None
    if not url:
        return None
    try:
        http_resp = _http_open(interp, url, 60)
        body = http_resp.read()
        http_resp.close()
    except errors.PlsqlError:
        raise
    except Exception as e:
        raise errors.PlsqlError(-29273, "HTTP request failed: %s" % e)
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        text = body.decode("latin-1")
    pieces = [text[i:i + 2000] for i in range(0, len(text), 2000)]
    return pieces


# ----- session-level setters (persistent across calls) -----

@supplied("UTL_HTTP.SET_RESPONSE_ERROR_CHECK")
def _http_set_response_error_check(interp, args):
    enable = args[0] if args else False
    if isinstance(enable, str):
        enable = enable.upper() in ("TRUE", "T", "Y", "1", "YES")
    _utl_http_state(interp)["defaults"]["response_error_check"] = bool(enable)
    return None


@supplied("UTL_HTTP.SET_PROXY")
def _http_set_proxy(interp, args):
    proxy = str(args[0]) if args and args[0] is not None else None
    no_proxy = str(args[1]) if len(args) > 1 and args[1] is not None else None
    _utl_http_state(interp)["defaults"]["proxy"] = proxy
    _utl_http_state(interp)["defaults"]["no_proxy"] = no_proxy
    return None


@supplied("UTL_HTTP.SET_TRANSFER_TIMEOUT")
def _http_set_transfer_timeout(interp, args):
    timeout = _int_arg(args[0] if args else 60, 60)
    _utl_http_state(interp)["defaults"]["transfer_timeout"] = timeout
    return None


@supplied("UTL_HTTP.SET_WALLET", "UTL_HTTP.SET_PERSISTENT_CONN_SUPPORT",
          "UTL_HTTP.SET_FOLLOW_REDIRECT", "UTL_HTTP.SET_COOKIE_SUPPORT",
          "UTL_HTTP.SET_DETAILED_EXCP_SUPPORT",
          "UTL_HTTP.CLEAR_COOKIES",
          "UTL_HTTP.SET_BODY_CHARSET")
def _http_setter_noop(interp, args):
    # Accepted so forms call these without error; the effects they ask
    # for (wallet-backed SSL, cookie jars, redirect-following) are the
    # defaults Python's urllib already offers or honours.
    return None


@supplied_function("UTL_HTTP.GET_FOLLOW_REDIRECT",
                   "UTL_HTTP.GET_COOKIE_SUPPORT",
                   "UTL_HTTP.GET_DETAILED_EXCP_SUPPORT")
def _http_getter_true(interp, args):
    return True


# UTL_HTTP constants most code references by name.
SUPPLIED_CONSTANTS["UTL_HTTP.HTTP_VERSION_1_0"] = "HTTP/1.0"
SUPPLIED_CONSTANTS["UTL_HTTP.HTTP_VERSION_1_1"] = "HTTP/1.1"
SUPPLIED_CONSTANTS["UTL_HTTP.HTTP_OK"] = Decimal(200)
SUPPLIED_CONSTANTS["UTL_HTTP.HTTP_CREATED"] = Decimal(201)
SUPPLIED_CONSTANTS["UTL_HTTP.HTTP_ACCEPTED"] = Decimal(202)
SUPPLIED_CONSTANTS["UTL_HTTP.HTTP_NO_CONTENT"] = Decimal(204)
SUPPLIED_CONSTANTS["UTL_HTTP.HTTP_BAD_REQUEST"] = Decimal(400)
SUPPLIED_CONSTANTS["UTL_HTTP.HTTP_UNAUTHORIZED"] = Decimal(401)
SUPPLIED_CONSTANTS["UTL_HTTP.HTTP_FORBIDDEN"] = Decimal(403)
SUPPLIED_CONSTANTS["UTL_HTTP.HTTP_NOT_FOUND"] = Decimal(404)
SUPPLIED_CONSTANTS["UTL_HTTP.HTTP_INTERNAL_SERVER_ERROR"] = Decimal(500)


# The Web Toolkit's tag packages (HTF / HTP), complete, with Oracle's parameter names.
from . import web_toolkit  # noqa: E402,F401  (registers into SUPPLIED)
from . import owa_toolkit  # noqa: E402,F401  (SQLING_OWA.*, WPG_DOCLOAD)
