"""Oracle's ``ALTER TABLE ... MODIFY``, which neither engine spells that way.

Oracle changes a column where it stands::

    ALTER TABLE orders MODIFY (created DEFAULT SYSDATE)
    ALTER TABLE orders MODIFY (amount NUMBER(12,2))
    ALTER TABLE orders MODIFY (name VARCHAR2(60) NOT NULL)
    ALTER TABLE orders MODIFY (a NUMBER(8), b VARCHAR2(30))

Neither engine has the word, so untranslated every one of those came back as a
syntax error on ``MODIFY`` and took the rest of the script with it.

**DuckDB** says the same things as ``ALTER COLUMN``, one clause at a time:
``SET DEFAULT``, ``TYPE``, ``SET NOT NULL``, and the drops. So a MODIFY becomes
one statement per column per property.

**SQLite** cannot say it at all. Its ALTER TABLE does RENAME, ADD COLUMN and
DROP COLUMN, and nothing else -- there is no form of it that changes a type, a
default or a nullability. What SQLite's own documentation prescribes instead is
to rebuild: create the table as it should be, copy the rows across, drop the
original, and put the new one in its place. That is what happens here, off the
table's own stored DDL, so everything the statement does not mention is carried
over exactly as written.

The three properties are modelled, and nothing else is. Oracle's MODIFY also
takes constraint states, LOB storage and partitions; those are refused by name
rather than half-applied, because a column that quietly kept its old type is
worse than a script that stops and says which line it could not do.
"""

import re

# _body_span and _pieces read a CREATE TABLE body: where it starts and ends,
# and how it divides on its own commas rather than the ones inside NUMBER(10,2)
# or CHECK (x IN (1,2)). Imported rather than copied -- two readers of the same
# grammar drift apart, and this one has to agree with the reordering pass about
# what a column definition is.
from .ddl_order import _body_span, _pieces
from .merge import _Text


# ALTER TABLE <table> MODIFY, up to whatever follows the word.
MODIFY_HEAD = re.compile(
    r"^\s*ALTER\s+TABLE\s+"
    r"(?P<table>(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)"
    r"(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$#]*))?)"
    r"\s+MODIFY\b", re.I)

# What can follow MODIFY that is not a column. Oracle reuses the word for
# constraint states and for storage, and none of those has an equivalent here.
_NOT_A_COLUMN = re.compile(
    r"^\s*(?:CONSTRAINT|PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK|LOB|"
    r"VARRAY|NESTED\s+TABLE|PARTITION|SUBPARTITION|SCOPE|"
    r"DEFAULT\s+ATTRIBUTES|OPAQUE)\b", re.I)

_NAME = re.compile(r"\s*(\"[^\"]+\"|[A-Za-z_][\w$#]*)")
_DEFAULT = re.compile(r"\bDEFAULT\b", re.I)
_NOT_NULL = re.compile(r"\bNOT\s+NULL\b", re.I)
_NULL = re.compile(r"\bNULL\b", re.I)

# Oracle lets a NOT NULL carry a constraint name: ``col CONSTRAINT c_nn
# NOT NULL``.  Postgres (and the native-ALTER path here) just want
# ``SET NOT NULL`` on the column -- there's no nameable constraint for
# a NOT NULL rule.  Strip the ``CONSTRAINT <name>`` fragment and let
# the type/default/not-null spans compute as if it wasn't there.
_CONSTRAINT_NAME = re.compile(
    r'\bCONSTRAINT\s+(?:"[^"]+"|[A-Za-z_][\w$#]*)\s*',
    re.I)
# Oracle's constraint-state tail: ``NOT NULL ENABLE`` / ``NOT NULL
# DISABLE`` / ``... VALIDATE`` / ``... NOVALIDATE``.  Not SQL on the
# other engines, dropped.
_CONSTRAINT_STATE_TAIL = re.compile(
    r'\s+(?:ENABLE|DISABLE|VALIDATE|NOVALIDATE)(?:\s+(?:ENABLE|DISABLE|VALIDATE|NOVALIDATE))*\s*$',
    re.I)


class Unsupported(Exception):
    """A MODIFY that cannot be carried out, with the reason in its message."""


class Change(object):
    """One column, and which of its properties this statement changes.

    ``None`` means "left as it is" for all three, which is the difference
    between ``MODIFY (c DEFAULT 0)`` -- change only the default -- and a
    rebuild that would silently reset the column's type and nullability too.
    """

    def __init__(self, column, type_text=None, default=None, not_null=None):
        self.column = column
        self.type_text = type_text
        # The default's text as Oracle wrote it, so SYSDATE and the like are
        # translated by the ordinary pipeline rather than a second time here.
        # "NULL" is Oracle for "remove the default".
        self.default = default
        self.not_null = not_null

    @property
    def clears_default(self):
        return self.default is not None and self.default.strip().upper() == "NULL"

    def __repr__(self):                                  # pragma: no cover
        return "Change(%r, type=%r, default=%r, not_null=%r)" % (
            self.column, self.type_text, self.default, self.not_null)


def _split(text, start, end):
    """The column list, divided on its own commas."""
    return [text.sql[a:b] for a, b in _pieces(text, start, end)]


def _read(piece):
    """One ``col [type] [DEFAULT expr] [NOT NULL|NULL]``, with its spans.

    The spans are what makes amending an existing definition possible without
    rewriting the parts of it that were not mentioned -- an inline CHECK, a
    COLLATE, a named constraint all have to survive.
    """
    # Oracle's named-NOT-NULL form: ``col CONSTRAINT c_nn NOT NULL
    # ENABLE``.  Strip the CONSTRAINT clause and the ENABLE / DISABLE
    # tail before the span logic: there's no nameable constraint for
    # NOT NULL on Postgres/DuckDB, so we drop the name and let the
    # usual SET NOT NULL path handle the rest.  Previously the span
    # logic treated ``CONSTRAINT "name"`` as the column's TYPE, which
    # produced ``ALTER COLUMN c TYPE CONSTRAINT ...`` -- a syntax
    # error at the first word of what should have been the type.
    text = _Text(piece)
    name = _NAME.match(text.sql)
    if name is None:
        raise Unsupported("cannot read a column name in %r" % piece.strip())
    name_end = name.end()
    # Strip only outside the column name and the quoted-string contents.
    # text.code masks out string literals; use it to confine the sub.
    def _rewrite_from(after_name_pos, pattern, replacement):
        before = piece[:after_name_pos]
        after = piece[after_name_pos:]
        return before + pattern.sub(replacement, after)
    piece = _rewrite_from(name_end, _CONSTRAINT_NAME, " ")
    piece = _rewrite_from(name_end, _CONSTRAINT_STATE_TAIL, "")
    text = _Text(piece)
    name = _NAME.match(text.sql)
    found = {
        "column": name.group(1).strip('"'),
        "name_end": name.end(),
        "type_span": None,
        "default_span": None,
        "not_null_span": None,
        "null_span": None,
    }

    default = text.find(_DEFAULT, name.end())
    not_null = text.find(_NOT_NULL, name.end())

    # A DEFAULT runs to the nullability that follows it, or to the end. Oracle
    # writes them in that order and so does everything that generates DDL.
    if default is not None:
        stop = len(text.sql)
        if not_null is not None and not_null.start() > default.start():
            stop = not_null.start()
        found["default_span"] = (default.start(), stop)
    if not_null is not None:
        found["not_null_span"] = (not_null.start(), not_null.end())
    else:
        # A bare NULL means "nullable again", but only if it is not the NULL of
        # a DEFAULT NULL -- which is about the default, not the column.
        for match in text.find_all(_NULL, name.end()):
            span = found["default_span"]
            if span and span[0] <= match.start() < span[1]:
                continue
            found["null_span"] = (match.start(), match.end())
            break

    # Whatever sits between the name and the first of those is the type.
    starts = [s[0] for s in (found["default_span"], found["not_null_span"],
                             found["null_span"]) if s]
    type_end = min(starts) if starts else len(text.sql)
    if text.sql[name.end():type_end].strip():
        found["type_span"] = (name.end(), type_end)
    return found


def parse(sql):
    """``(table, [Change])`` for a MODIFY, or None when `sql` is not one.

    Raises Unsupported for a MODIFY this does not model, naming the part it
    could not do.
    """
    text = _Text(sql)
    head = MODIFY_HEAD.match(text.sql)
    if head is None:
        return None
    table = head.group("table")

    at = head.end()
    while at < len(text.sql) and (not text.code[at] or text.sql[at].isspace()):
        at += 1
    rest = text.sql[at:]
    if not rest.strip():
        raise Unsupported("ALTER TABLE ... MODIFY names nothing to change")
    keyword = _NOT_A_COLUMN.match(rest)
    if keyword is not None:
        raise Unsupported(
            "ALTER TABLE ... MODIFY %s is not implemented"
            % " ".join(keyword.group(0).split()).upper())

    if text.sql[at] == "(":
        close = text.group_end(at) - 1        # index of the matching ")"
        pieces = _split(text, at + 1, close)
        trailing = text.sql[close + 1:].strip().rstrip(";").strip()
        if trailing:
            raise Unsupported("cannot read %r after the column list" % trailing)
    else:
        # Without brackets Oracle takes exactly one column.
        pieces = [rest.rstrip().rstrip(";")]

    changes = []
    for piece in pieces:
        if not piece.strip():
            continue
        found = _read(piece)
        type_span = found["type_span"]
        default_span = found["default_span"]
        default = None
        if default_span:
            # Past the DEFAULT keyword itself.
            default = piece[default_span[0]:default_span[1]]
            default = _DEFAULT.sub("", default, count=1).strip()
            if not default:
                raise Unsupported("DEFAULT with no value in %r" % piece.strip())
        not_null = None
        if found["not_null_span"]:
            not_null = True
        elif found["null_span"]:
            not_null = False
        changes.append(Change(
            found["column"],
            type_text=piece[type_span[0]:type_span[1]].strip() if type_span else None,
            default=default,
            not_null=not_null))
    if not changes:
        raise Unsupported("ALTER TABLE ... MODIFY names no columns")
    return table, changes


def _quoted(name):
    return '"%s"' % name.replace('"', '""')


def duckdb_statements(table, changes):
    """The ALTER COLUMN statements that carry out these changes.

    One per property, which is how DuckDB takes them. The default keeps
    Oracle's own text so the ordinary pipeline still turns SYSDATE into a call
    -- doing it here would be a second translation, out of step with the first.
    """
    out = []
    for change in changes:
        column = _quoted(change.column)
        if change.type_text:
            out.append("ALTER TABLE %s ALTER COLUMN %s TYPE %s"
                       % (table, column, change.type_text))
        if change.clears_default:
            out.append("ALTER TABLE %s ALTER COLUMN %s DROP DEFAULT"
                       % (table, column))
        elif change.default is not None:
            out.append("ALTER TABLE %s ALTER COLUMN %s SET DEFAULT %s"
                       % (table, column, change.default))
        if change.not_null is True:
            out.append("ALTER TABLE %s ALTER COLUMN %s SET NOT NULL"
                       % (table, column))
        elif change.not_null is False:
            out.append("ALTER TABLE %s ALTER COLUMN %s DROP NOT NULL"
                       % (table, column))
    return out


def _amend(definition, change):
    """One column definition with this change applied to it.

    Edited right to left so the spans measured against the original text stay
    valid as the string is cut about.
    """
    found = _read(definition)
    edits = []                                   # (start, end, replacement)

    if change.not_null is True:
        if found["not_null_span"] is None:
            where = found["null_span"] or (len(definition), len(definition))
            # Insert with a leading space so an insertion at the very
            # end of the definition doesn't join with the last token
            # (``NUMBER(10,0)NOT NULL`` -> sqlite reads ``0NOT`` as
            # one identifier and errors ``unrecognized token``).
            edits.append((where[0], where[1], " NOT NULL"))
    elif change.not_null is False:
        if found["not_null_span"]:
            edits.append((found["not_null_span"][0],
                          found["not_null_span"][1], ""))

    if change.default is not None:
        replacement = "" if change.clears_default else "DEFAULT %s" % change.default
        if found["default_span"]:
            edits.append((found["default_span"][0], found["default_span"][1],
                          replacement))
        elif replacement:
            # After the type, and before a NOT NULL that is already there --
            # "c NUMBER NOT NULL DEFAULT 0" is not valid in either engine.
            at = found["not_null_span"][0] if found["not_null_span"] else None
            if at is None:
                at = found["type_span"][1] if found["type_span"] \
                    else found["name_end"]
            edits.append((at, at, " %s " % replacement))

    if change.type_text:
        if found["type_span"]:
            edits.append((found["type_span"][0], found["type_span"][1],
                          " %s " % change.type_text))
        else:
            at = found["name_end"]
            edits.append((at, at, " %s " % change.type_text))

    out = definition
    for start, end, replacement in sorted(edits, reverse=True):
        out = out[:start] + replacement + out[end:]
    return " ".join(out.split())


def amend_create(create_sql, changes):
    """The table's stored CREATE TABLE, with these columns' definitions changed.

    Raises Unsupported when the body cannot be read or a named column is not in
    it -- either way there is nothing safe to rebuild from.
    """
    text = _Text(create_sql)
    span = _body_span(text)
    if span is None:
        raise Unsupported("cannot read the body of the existing table")
    start, end = span

    wanted = {c.column.upper(): c for c in changes}
    seen = set()
    out, at = [], start + 1
    for piece_start, piece_end in _pieces(text, start + 1, end):
        piece = text.sql[piece_start:piece_end]
        try:
            name = _read(piece)["column"].upper()
        except Unsupported:
            name = None                          # a table constraint, left alone
        replacement = piece
        if name in wanted:
            seen.add(name)
            # The rebuilt DDL is what the table is stored as from here on, so
            # the indentation the author wrote is kept rather than collapsed.
            lead = piece[:len(piece) - len(piece.lstrip())]
            replacement = lead + _amend(piece, wanted[name])
        out.append(text.sql[at:piece_start])
        out.append(replacement)
        at = piece_end
    out.append(text.sql[at:end])

    missing = sorted(set(wanted) - seen)
    if missing:
        raise Unsupported("no column %s in the table" % ", ".join(missing))
    # `out` spans the body only; the head and the tail are carried over as they
    # were, so a name, a quoting style or an IF NOT EXISTS is left untouched.
    return create_sql[:start + 1] + "".join(out) + create_sql[end:]
