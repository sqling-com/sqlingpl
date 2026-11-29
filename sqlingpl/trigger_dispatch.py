"""Firing triggers.

``triggers.py`` reads a trigger's header for the sake of the dictionary.  This
module is where that header, plus the body Oracle stored underneath it, comes
together to actually run when a DML statement asks for it.

The interpreter consults one ``TriggerIndex`` per session, built lazily from
the catalog rows and invalidated whenever a CREATE / ALTER / DROP TRIGGER
changes them.  A DML asks the index which triggers match its table, event,
timing and level, and gets back ``TriggerEntry`` objects with the body already
parsed into an AST -- so a script that fires the same trigger a thousand times
parses it once.

The classifier is a simple regex sweep over the SQL text.  It only has to name
the DML shape (INSERT / UPDATE / DELETE / MERGE) and the target table; the
rest of the statement stays with the engine.  A statement the classifier does
not recognise fires nothing, which is the right default: a query has no
triggers to fire and unrecognised syntax is one the interpreter will hand to
the engine anyway.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from .triggers import firing_order


# ---------------------------------------------------------------------------
# Trigger type breakdown
# ---------------------------------------------------------------------------

# The strings USER_TRIGGERS publishes -- what triggers.parse produced -- come
# apart into three pieces the dispatcher wants separately: timing (BEFORE /
# AFTER / INSTEAD OF), level (ROW / STATEMENT), and whether it is a compound
# trigger (dispatched in Phase 4e).  A trigger without a legible type is
# unfireable but not an error: it stays in the dictionary, and the dispatcher
# skips it.
_TIMING = ("BEFORE", "AFTER", "INSTEAD OF")


def parse_trigger_type(type_string):
    """``("BEFORE", "ROW")`` from ``"BEFORE EACH ROW"``.

    Returns ``(timing, level)`` where timing is one of ``BEFORE``, ``AFTER``,
    ``INSTEAD OF`` (or ``None``) and level is one of ``ROW``, ``STATEMENT``,
    ``COMPOUND``, ``EVENT`` (or ``None``).
    """
    if not type_string:
        return None, None
    text = type_string.upper().strip()
    timing = None
    for candidate in _TIMING:
        if text.startswith(candidate):
            timing = candidate
            text = text[len(candidate):].strip()
            break
    if "EACH ROW" in text:
        return timing, "ROW"
    if "STATEMENT" in text:
        return timing, "STATEMENT"
    if "COMPOUND" in text:
        return timing, "COMPOUND"
    if "EVENT" in text:
        return timing, "EVENT"
    # INSTEAD OF in Oracle carries no explicit level; every INSTEAD OF trigger
    # is row-level.  Treat it as such so lookups by (timing, level) can find
    # them without a special case at every caller.
    if timing == "INSTEAD OF":
        return timing, "ROW"
    return timing, None


# ---------------------------------------------------------------------------
# DML classifier
# ---------------------------------------------------------------------------

# The interpreter already normalises the SQL by the time this sees it: leading
# whitespace and SQL*Plus comments have been stripped.  All this has to do is
# name the operation and the target table.  Owner-qualified names come back
# with the owner separately so the index can key on both together.
_DML_PATTERNS = [
    ("INSERT", re.compile(
        r"^\s*INSERT\s+(?:/\*.*?\*/\s+)?(?:INTO\s+)?"
        r"(?P<owner>\"?[A-Za-z_][\w$#]*\"?)"
        r"(?:\s*\.\s*(?P<table>\"?[A-Za-z_][\w$#]*\"?))?",
        re.IGNORECASE | re.DOTALL)),
    ("UPDATE", re.compile(
        r"^\s*UPDATE\s+(?!SET\b)"
        r"(?P<owner>\"?[A-Za-z_][\w$#]*\"?)"
        r"(?:\s*\.\s*(?P<table>\"?[A-Za-z_][\w$#]*\"?))?",
        re.IGNORECASE)),
    ("DELETE", re.compile(
        r"^\s*DELETE\s+(?:FROM\s+)?"
        r"(?P<owner>\"?[A-Za-z_][\w$#]*\"?)"
        r"(?:\s*\.\s*(?P<table>\"?[A-Za-z_][\w$#]*\"?))?",
        re.IGNORECASE)),
    ("MERGE", re.compile(
        r"^\s*MERGE\s+INTO\s+"
        r"(?P<owner>\"?[A-Za-z_][\w$#]*\"?)"
        r"(?:\s*\.\s*(?P<table>\"?[A-Za-z_][\w$#]*\"?))?",
        re.IGNORECASE)),
]


def classify_dml(sql):
    """``(event, owner, table)`` for a statement the dispatcher can act on.

    Returns ``(None, None, None)`` for anything else -- a query, DDL, a
    SQL*Plus command, or an INSERT whose target the regex could not find.
    A trigger that would have fired on an unrecognised INSERT is a smaller
    problem than a query that fires nothing at all: this classifier errs on
    the side of not firing.
    """
    if not sql:
        return None, None, None
    for event, pattern in _DML_PATTERNS:
        match = pattern.match(sql)
        if not match:
            continue
        owner = match.group("owner")
        table = match.group("table")
        if table is None:
            # Only one name -- it is the table, and the owner is the session's.
            return event, None, _strip_quotes(owner).upper()
        return event, _strip_quotes(owner).upper(), _strip_quotes(table).upper()
    return None, None, None


def _strip_quotes(name):
    return name[1:-1] if name and name.startswith('"') else name


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------

@dataclass
class TriggerEntry:
    """One trigger, ready to fire.

    ``events`` holds the set of events this trigger fires on (``INSERT``,
    ``UPDATE``, ``DELETE``): a trigger declared ``BEFORE INSERT OR UPDATE``
    matches either.  ``body_source`` is the text; ``body_ast`` is the parsed
    Block, populated on first fire and cached for the life of the entry.
    ``parse_error`` records a body that could not be parsed, so the
    dispatcher can report it once instead of trying every fire.
    """
    owner: str
    name: str
    table_owner: Optional[str]
    table_name: Optional[str]
    base_object_type: str
    events: frozenset
    timing: Optional[str]
    level: Optional[str]
    when_clause: Optional[str]
    referencing_names: Optional[str]
    body_source: str
    status: str = "ENABLED"
    body_ast: object = None
    parse_error: Optional[str] = None
    # A section of a COMPOUND trigger: the declarations its sections share
    # (made once for each statement that fires it -- see split_compound)
    compound_declarations: Optional[str] = None


class TriggerIndex:
    """Lookup over a session's declared triggers.

    Rebuilt on invalidation from the raw catalog rows.  Firing routes go
    ``index.for_dml(owner, table, event, timing, level)`` and get an ordered
    list of ``TriggerEntry`` back -- enabled only, in firing order: FOLLOWS /
    PRECEDES, else by name.
    """

    def __init__(self, rows, session_owner, orders=None):
        """``orders``: trigger NAME -> (follows, precedes), from the headers
        of the triggers that have a FOLLOWS or PRECEDES clause."""
        self.session_owner = session_owner.upper() if session_owner else ""
        self._entries = []
        # (table_owner, table_name, timing, level) -> [TriggerEntry], event set
        # filtered on lookup so one entry serves INSERT OR UPDATE OR DELETE.
        self._by_target = {}
        # (table_name, timing, level) -> [TriggerEntry].  Used for the
        # unqualified-DML fallback: Oracle exports (and oradump's SQL)
        # routinely declare a trigger as ``"OWNER".name`` while the
        # application does ``INSERT INTO <table>`` without the prefix;
        # the engine underneath has one effective schema, so a trigger
        # on a given table name applies regardless of the recorded
        # owner.
        self._by_table_only = {}
        # the COMPOUND triggers, whole: (table_owner, table_name) -> [TriggerEntry]
        # for the shared state each statement makes before its sections run
        self._compounds = {}
        self._compounds_by_table = {}
        built = []
        for row in rows:
            entry = self._build(row)
            if entry is None:
                continue
            if entry.level == "COMPOUND":
                declarations, sections = split_compound(entry.body_source)
                entry.compound_declarations = declarations
                self._compounds.setdefault((entry.table_owner, entry.table_name), []).append(entry)
                self._compounds_by_table.setdefault(entry.table_name, []).append(entry)
                for timing, level, body in sections:
                    built.append(TriggerEntry(
                        owner=entry.owner, name=entry.name, table_owner=entry.table_owner,
                        table_name=entry.table_name, base_object_type=entry.base_object_type,
                        events=entry.events, timing=timing, level=level,
                        when_clause=entry.when_clause, referencing_names=entry.referencing_names,
                        body_source=body, status=entry.status,
                        compound_declarations=declarations))
                continue
            built.append(entry)
        for entry in built:
            self._entries.append(entry)
            key = (entry.table_owner, entry.table_name, entry.timing,
                   entry.level)
            self._by_target.setdefault(key, []).append(entry)
            self._by_table_only.setdefault(
                (entry.table_name, entry.timing, entry.level), []
            ).append(entry)
        # Inside a bucket: FOLLOWS / PRECEDES, by name where they say nothing
        # (triggers.firing_order).
        orders = orders or {}
        for buckets in (self._by_target, self._by_table_only):
            for key, bucket in buckets.items():
                order = firing_order([(e.name,) + tuple(orders.get(e.name, ((), ()))) for e in bucket])
                rank = {name: k for k, name in enumerate(order)}
                bucket.sort(key=lambda e: rank[e.name])

    def _build(self, row):
        (owner, name, trigger_type, event_string, table_owner,
         base_object_type, table_name, when_clause, referencing_names,
         body_source, status) = row
        timing, level = parse_trigger_type(trigger_type)
        events = _events_from(event_string)
        return TriggerEntry(
            owner=(owner or "").upper(),
            name=(name or "").upper(),
            table_owner=(table_owner or "").upper() if table_owner else None,
            table_name=(table_name or "").upper() if table_name else None,
            base_object_type=(base_object_type or "TABLE").upper(),
            events=events,
            timing=timing,
            level=level,
            when_clause=when_clause,
            referencing_names=referencing_names,
            body_source=body_source or "",
            status=(status or "ENABLED").upper())

    def for_dml(self, owner, table, event, timing, level):
        """Enabled triggers matching this DML.

        ``owner`` of None means the DML had no schema qualifier
        (``INSERT INTO T``, not ``INSERT INTO X.T``).  We look up by
        table name alone in that case -- the engine underneath has a
        single effective schema, and Oracle exports routinely stamp a
        trigger with ``"OWNER".name`` even though the application
        inserts without any prefix.  A schema-qualified DML still
        matches only triggers recorded with that same owner.

        ``event`` is the DML shape ("INSERT" / "UPDATE" / "DELETE");
        a trigger declared as ``BEFORE INSERT OR UPDATE`` matches an
        ``INSERT`` and also matches an ``UPDATE``.
        """
        table_key = table.upper() if table else None
        if owner:
            key = (owner.upper(), table_key, timing, level)
            bucket = self._by_target.get(key, ())
        else:
            bucket = self._by_table_only.get(
                (table_key, timing, level), ())
        return [entry for entry in bucket
                if entry.status == "ENABLED" and event in entry.events]

    def compounds_for(self, owner, table, event):
        """The enabled COMPOUND triggers on this table and event, whole."""
        table_key = table.upper() if table else None
        bucket = (self._compounds.get((owner.upper(), table_key), ()) if owner
                  else self._compounds_by_table.get(table_key, ()))
        return [e for e in bucket if e.status == "ENABLED" and event in e.events]

    def all(self):
        return list(self._entries)


# A COMPOUND trigger's timing points: BEFORE STATEMENT IS ... END BEFORE STATEMENT;
_COMPOUND_SECTION = re.compile(
    r"(?is)\b(BEFORE|AFTER|INSTEAD\s+OF)\s+(STATEMENT|EACH\s+ROW)\s+IS\b")


def split_compound(body):
    """(shared declarations, [(timing, level, section block)]) of a COMPOUND
    trigger's body -- what follows COMPOUND TRIGGER: declarations its sections
    share, then each timing point's ``IS [declarations] BEGIN ... END <timing
    point>;``, then END [name]. Each section comes back as a block of its own;
    the declarations are made once for each statement that fires the trigger,
    and every section of that statement sees them (Oracle's rule)."""
    from .sql_engine import _strip_sql_noise
    scrubbed = _strip_sql_noise(body)
    heads = list(_COMPOUND_SECTION.finditer(scrubbed))
    if not heads:
        return body, []
    declarations = body[:heads[0].start()].strip()
    sections = []
    for k, head in enumerate(heads):
        timing = re.sub(r"\s+", " ", head.group(1).upper())
        level = "ROW" if "ROW" in head.group(2).upper() else "STATEMENT"
        stop = heads[k + 1].start() if k + 1 < len(heads) else len(body)
        text = body[head.end():stop]
        closing = re.compile(r"(?is)\bEND\s+%s\s+%s\s*;" % (
            head.group(1).replace(" ", r"\s+"), head.group(2).replace(" ", r"\s+")))
        found = None
        for found in closing.finditer(_strip_sql_noise(text)):
            pass
        if found is None:
            continue
        inner = text[:found.start()].strip()
        block = (inner if re.match(r"(?is)^BEGIN\b", inner) else "DECLARE " + inner) + " END;"
        sections.append((timing, level, block))
    return declarations, sections


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# INSERT shape parser
# ---------------------------------------------------------------------------
#
# For row-level triggers the dispatcher needs to *replay* an INSERT one row
# at a time -- fire BEFORE ROW with :NEW mutable, do a single-row INSERT with
# whatever :NEW came out as, fire AFTER ROW.  That means splitting an INSERT
# into three pieces the dispatcher can compose fresh:
#   * the target (owner, table),
#   * an optional explicit column list,
#   * the source: either a VALUES clause (which the engine can evaluate to
#     rows on its own) or a SELECT / WITH query (same).
#
# A parser that fails to recognise its input returns None; the dispatcher
# then falls back to running the DML unchanged, without firing row-level
# triggers on it.  Better than guessing wrong.

@dataclass
class InsertShape:
    table_owner: Optional[str]
    table_name: str
    columns: Optional[List[str]]                 # None means "use the table's"
    source: str                                  # a runnable query
    returning: Optional[str] = None              # RETURNING tail, if any


_INSERT_HEAD = re.compile(
    r"^\s*INSERT\s+INTO\s+"
    r"(?:(?P<owner>\"?[A-Za-z_][\w$#]*\"?)\s*\.\s*)?"
    r"(?P<table>\"?[A-Za-z_][\w$#]*\"?)"
    r"\s*",
    re.IGNORECASE)


def parse_insert(sql):
    """``InsertShape`` for an INSERT the dispatcher can replay, else ``None``.

    Understands ``INSERT INTO t [(c1, c2, ...)] {VALUES (...)[, (...)] |
    SELECT ... | WITH ...} [RETURNING ...]``.  Anything else (MERGE, an
    obscure INSERT hint, a broken statement) declines by returning None.
    """
    match = _INSERT_HEAD.match(sql)
    if not match:
        return None
    i = match.end()
    n = len(sql)

    columns = None
    if i < n and sql[i] == "(":
        end = _find_matching(sql, i)
        if end is None:
            return None
        columns = _split_top_level(sql[i + 1:end].strip(), ",")
        columns = [_strip_quotes(c.strip()).upper() for c in columns if c.strip()]
        i = end + 1

    # Skip whitespace.
    while i < n and sql[i].isspace():
        i += 1
    if i >= n:
        return None

    remainder = sql[i:]
    upper = remainder.upper().lstrip()
    if upper.startswith("VALUES"):
        source, returning = _split_off_returning(remainder)
    elif upper.startswith("SELECT") or upper.startswith("WITH"):
        source, returning = _split_off_returning(remainder)
    else:
        return None

    return InsertShape(
        table_owner=_strip_quotes(match.group("owner")).upper()
                    if match.group("owner") else None,
        table_name=_strip_quotes(match.group("table")).upper(),
        columns=columns,
        source=source.strip(),
        returning=returning)


@dataclass
class UpdateShape:
    table_owner: Optional[str]
    table_name: str
    # (column_name, value_expression_source) pairs, in declaration order.
    assignments: List[Tuple[str, str]]
    where_text: Optional[str]                    # without the WHERE keyword
    returning: Optional[str] = None


@dataclass
class DeleteShape:
    table_owner: Optional[str]
    table_name: str
    where_text: Optional[str]                    # without the WHERE keyword
    returning: Optional[str] = None


_UPDATE_HEAD = re.compile(
    r"^\s*UPDATE\s+"
    r"(?:(?P<owner>\"?[A-Za-z_][\w$#]*\"?)\s*\.\s*)?"
    r"(?P<table>\"?[A-Za-z_][\w$#]*\"?)"
    r"\s+SET\s+", re.IGNORECASE)
_DELETE_HEAD = re.compile(
    r"^\s*DELETE\s+(?:FROM\s+)?"
    r"(?:(?P<owner>\"?[A-Za-z_][\w$#]*\"?)\s*\.\s*)?"
    r"(?P<table>\"?[A-Za-z_][\w$#]*\"?)"
    r"(?:\s+|\s*$|\s*;)", re.IGNORECASE)
_WHERE_KW = re.compile(r"\bWHERE\b", re.IGNORECASE)


def parse_update(sql):
    """``UpdateShape`` for an UPDATE the dispatcher can replay, else None.

    Understands ``UPDATE [owner.]table SET c = e [, ...] [WHERE ...]
    [RETURNING ...]``.  Rejects the alias form (``UPDATE emp e SET
    e.sal = ...``) and subquery targets by requiring SET to immediately
    follow the table name -- the head regex asks for that.  Anything
    else declines by returning None; the caller then executes the DML
    unchanged and no row-level triggers fire.
    """
    match = _UPDATE_HEAD.match(sql)
    if not match:
        return None
    remainder = sql[match.end():]

    # Split off RETURNING (which may or may not exist).
    before_returning, returning = _split_off_returning(remainder)

    # Split off WHERE from the SET list.
    where_text = None
    where_at = _find_top_level_keyword(before_returning, _WHERE_KW)
    if where_at is not None:
        set_text = before_returning[:where_at]
        where_text = before_returning[where_at:].lstrip()
        # Drop the leading WHERE.
        where_text = re.sub(r"^WHERE\s+", "", where_text, count=1,
                             flags=re.IGNORECASE).rstrip().rstrip(";")
    else:
        set_text = before_returning.rstrip().rstrip(";")

    assignments = []
    for chunk in _split_top_level(set_text, ","):
        eq = _find_top_level_eq(chunk)
        if eq is None:
            return None                          # malformed / subquery form
        col = _strip_quotes(chunk[:eq].strip()).upper()
        expr = chunk[eq + 1:].strip()
        if not col or not expr:
            return None
        # ``SET (a, b) = (SELECT ...)`` and similar tuple assignments
        # are not supported by this fast path; the column half then
        # begins with ``(``, so bail.
        if col.startswith("(") or "." in col:
            return None
        assignments.append((col, expr))
    if not assignments:
        return None

    return UpdateShape(
        table_owner=_strip_quotes(match.group("owner")).upper()
                    if match.group("owner") else None,
        table_name=_strip_quotes(match.group("table")).upper(),
        assignments=assignments,
        where_text=where_text,
        returning=returning)


def parse_delete(sql):
    """``DeleteShape`` for a DELETE the dispatcher can replay, else None.

    Understands ``DELETE [FROM] [owner.]table [WHERE ...] [RETURNING
    ...]``.  Any alias, USING clause, or subquery target lands the head
    regex short of a valid capture and returns None.
    """
    match = _DELETE_HEAD.match(sql)
    if not match:
        return None
    remainder = sql[match.end():]

    before_returning, returning = _split_off_returning(remainder)
    where_text = None
    stripped = before_returning.strip().rstrip(";")
    if stripped:
        # After the table name, only WHERE is legal on this fast path.
        m = re.match(r"^WHERE\s+(.+)$", stripped, re.IGNORECASE | re.DOTALL)
        if not m:
            return None
        where_text = m.group(1).strip()

    return DeleteShape(
        table_owner=_strip_quotes(match.group("owner")).upper()
                    if match.group("owner") else None,
        table_name=_strip_quotes(match.group("table")).upper(),
        where_text=where_text,
        returning=returning)


def _find_top_level_keyword(text, pattern):
    """Position of a top-level regex match, or None.  Skips brackets and
    string literals so a ``WHERE`` inside a subquery does not win."""
    depth = 0
    i = 0
    n = len(text)
    quote = None
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote:
                if i + 1 < n and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0:
            match = pattern.match(text, i)
            if match:
                return i
        i += 1
    return None


def _find_top_level_eq(text):
    """Position of the first ``=`` at top level; skips ``:=`` and ``==``."""
    depth = 0
    i = 0
    n = len(text)
    quote = None
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "=" and depth == 0:
            # Not part of ``:=`` (PL/SQL assignment shouldn't appear here
            # but defence in depth) or ``==`` / ``!=`` / ``<=`` / ``>=``.
            prev = text[i - 1] if i else ""
            nxt = text[i + 1] if i + 1 < n else ""
            if prev not in ":<>!=" and nxt != "=":
                return i
        i += 1
    return None


def _find_matching(text, start):
    """Position of the ``)`` matching the ``(`` at ``start``, or None."""
    depth = 0
    i = start
    n = len(text)
    quote = None
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote:
                if i + 1 < n and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _split_top_level(text, delimiter):
    """Split ``text`` on ``delimiter`` at top-level paren depth.

    Used both for the explicit-column list ("a, b, c") and to walk value
    tuples where the caller wants the outer commas.
    """
    parts = []
    depth = 0
    start = 0
    quote = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote:
                if i + 1 < n and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == delimiter and depth == 0:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts


_RETURNING_KW = re.compile(r"\bRETURNING\b", re.IGNORECASE)


def _split_off_returning(text):
    """Return ``(prefix, returning_tail_or_None)`` at top-level RETURNING.

    A ``RETURNING`` inside brackets or a string is not the outer clause and
    stays with the prefix.
    """
    depth = 0
    i = 0
    n = len(text)
    quote = None
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote:
                if i + 1 < n and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and ch.upper() == "R":
            # Cheap check before the regex: the vast majority of statements
            # never start a word with R at top level.
            match = _RETURNING_KW.match(text, i)
            if match:
                return text[:i], text[i:]
        i += 1
    return text, None


def _events_from(event_string):
    """``frozenset({"INSERT", "UPDATE"})`` from ``"INSERT OR UPDATE"``.

    Whatever this does not recognise ends up in the set as-is -- system
    events (LOGON, DDL, ...) are stored so the dictionary keeps its answer,
    even though the DML dispatcher will never ask for them.
    """
    if not event_string:
        return frozenset()
    parts = [word.strip().upper()
             for word in re.split(r"\s+OR\s+", event_string, flags=re.IGNORECASE)]
    return frozenset(p for p in parts if p)


def count_placeholders(sql):
    """How many bind placeholders (``?`` or ``%s``) a piece of prepared SQL holds, outside
    quotes and comments: what a caller that moves SQL fragments around needs to move the
    matching parameters with them."""
    n, i, q = 0, 0, None
    while i < len(sql):
        c = sql[i]
        if q:
            if c == q:
                q = None
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = len(sql) if j == -1 else j
            continue
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = len(sql) if j == -1 else j + 2
            continue
        elif c in "'\"":
            q = c
        elif c == "?":
            n += 1
        elif c == "%" and sql[i + 1:i + 2] == "s":
            n += 1
            i += 1
        i += 1
    return n
