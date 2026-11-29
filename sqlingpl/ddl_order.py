"""Column definitions and table constraints, in the order SQLite insists on.

Oracle's `relational_properties` takes column definitions and out-of-line
constraints in any order, and hand-written DDL interleaves them -- a column,
the constraint that belongs to it, the next column:

    CREATE TABLE contacts (
      WorkPhone NUMBER(10) NOT NULL,
      CONSTRAINT wtel_length CHECK (LENGTH(WorkPhone) = 10),
      HomePhone NUMBER(10) NOT NULL,          -- a column, after a constraint
      CONSTRAINT htel_length CHECK (LENGTH(HomePhone) = 10)
    )

SQLite's grammar does not: once a table constraint appears, everything after
it must be one too, so that stops at ``HomePhone`` with a syntax error and
takes the rest of the script with it.  This is SQLite alone -- Oracle allows
the interleaving and so does DuckDB -- which is what makes the fix free:
there is no engine on the other side of the trade.

So the body is reordered, columns first and constraints after, each group in
the order it was written.  Nothing about the table changes: SQLite attaches
no meaning to the order of constraints among themselves, and column order,
which does matter, is preserved exactly.

The rule is not "move the lines starting with CONSTRAINT", because a column
can carry a named constraint of its own and must stay where it is:

    WorkPhone NUMBER(10) CONSTRAINT wp_nn NOT NULL   -- a column
    CONSTRAINT wtel CHECK (LENGTH(WorkPhone) = 10)   -- a table constraint

What decides is how the piece *begins*: a table constraint opens with
``CONSTRAINT <name>`` followed by PRIMARY KEY, UNIQUE, FOREIGN KEY or CHECK,
or with one of those directly.  Anything else is a column definition, and
misreading one as a constraint would move a column and quietly change the
shape of the table -- so a piece that cannot be classified with confidence is
a column, and a body this cannot read at all is left alone.
"""

import re

from .merge import _Text


# CREATE TABLE <name> -- up to the bracket that opens the body.  Leading
# ``-- line comments`` are stepped over so a statement written as
#     -- 1.  ACCOUNTREQUEST
#     create table GRP1_ACCOUNTREQUEST (...)
# still reaches the reorder pass.  Without this, a comment-prefixed CREATE
# TABLE bypassed the constraint reorder and SQLite refused the interleaved
# body it needed.
_CREATE_TABLE_HEAD = re.compile(
    r"^(?:\s*--[^\n]*\n)*\s*"
    r"CREATE\s+(?:GLOBAL\s+TEMPORARY\s+|TEMP\s+|TEMPORARY\s+)?TABLE\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$#]*))?\s*",
    re.I)

# An out-of-line constraint, by how it begins.
_TABLE_CONSTRAINT = re.compile(
    r"^\s*(?:CONSTRAINT\s+(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)\s+)?"
    r"(?:PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK)\b", re.I)


def _body_span(text):
    """Where the table body starts and ends, or None.

    The first bracket after the table name opens it; a `CREATE TABLE ... AS
    SELECT` has no body and neither does an object table, and both come back
    as None rather than being taken apart.
    """
    head = _CREATE_TABLE_HEAD.match(text.sql)
    if head is None:
        return None
    at = head.end()
    while at < len(text.sql) and (not text.code[at] or text.sql[at].isspace()):
        at += 1
    if at >= len(text.sql) or text.sql[at] != "(":
        return None
    depth = 0
    for index in range(at, len(text.sql)):
        if not text.code[index]:
            continue
        if text.sql[index] == "(":
            depth += 1
        elif text.sql[index] == ")":
            depth -= 1
            if depth == 0:
                return at, index
    return None


def _pieces(text, start, end):
    """The body, split on its own commas.

    Depth decides, not the comma: `NUMBER(10,2)` and `CHECK (LENGTH(x) = 10)`
    both carry commas and brackets of their own.
    """
    spans, at, depth = [], start, 0
    for index in range(start, end):
        if not text.code[index]:
            continue
        char = text.sql[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            spans.append((at, index))
            at = index + 1
    spans.append((at, end))
    return [(a, b) for a, b in spans if text.sql[a:b].strip()]


def reorder(sql):
    """`sql` with the table body's constraints moved after its columns.

    Returned unchanged when the body is already in an order SQLite accepts,
    which is every table that was written that way -- so this costs a scan
    and nothing else for the statements it does not need to touch.
    """
    if "," not in sql or not _CREATE_TABLE_HEAD.match(sql):
        return sql
    text = _Text(sql)
    span = _body_span(text)
    if span is None:
        return sql
    open_at, close_at = span

    pieces = _pieces(text, open_at + 1, close_at)
    if len(pieces) < 2:
        return sql
    kinds = [bool(_TABLE_CONSTRAINT.match(text.sql[a:b])) for a, b in pieces]
    if not any(kinds) or all(kinds):
        return sql
    # Only worth rewriting when a column really does follow a constraint.
    first_constraint = kinds.index(True)
    if not any(not kind for kind in kinds[first_constraint:]):
        return sql

    columns = [text.sql[a:b].strip() for (a, b), kind in zip(pieces, kinds)
               if not kind]
    constraints = [text.sql[a:b].strip() for (a, b), kind in zip(pieces, kinds)
                   if kind]
    if not columns:
        return sql
    return "%s(%s)%s" % (sql[:open_at],
                         ",\n  ".join(columns + constraints),
                         sql[close_at + 1:])
