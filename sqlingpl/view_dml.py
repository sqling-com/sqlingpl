"""Updatable-view support: route INSERT/UPDATE/DELETE on a view to its base.

Oracle treats a view as updatable when the SELECT behind it is a simple
projection off a single table -- no join, no DISTINCT, no aggregation.
The INSERT then lands in the base table, with values provided for columns
that happen to project out as NULL or a constant quietly ignored.
SQLite and Postgres have no automatic rule for this: an INSERT into a
view is refused outright unless the user wrote an INSTEAD OF trigger.

This module recognises the simple shape at CREATE VIEW time and, when a
later statement targets the view, rewrites it to target the base table
before it reaches the engine.  Complex views are left alone -- they
still need an INSTEAD OF trigger to be writable.
"""

from __future__ import annotations

import re
from typing import NamedTuple, Optional


class ViewMapping(NamedTuple):
    """What a simple view's columns refer to in its base table.

    ``base_table`` is the base's qualified or bare name as the view wrote
    it, so the rewritten statement reaches the same relation.
    ``columns`` is uppercase-keyed: ``view_column -> base_column`` for
    projected columns, or ``view_column -> None`` for virtual columns
    (NULL / a literal / an expression that is not a plain column
    reference).  ``where_clause`` is the view's filter, if any; a DML
    against the view AND's it onto its own WHERE.
    """
    base_table: str
    columns: dict           # {VIEW_COL_UPPER: BASE_COL_UPPER_OR_None}
    where_clause: Optional[str]


# ----------------------------------------------------------------------
# CREATE VIEW parsing
# ----------------------------------------------------------------------

_HEADER = re.compile(
    r"""^\s*CREATE\s+(?:OR\s+REPLACE\s+)?
        (?:FORCE\s+|NOFORCE\s+)?
        (?:EDITIONABLE\s+|NONEDITIONABLE\s+)?
        VIEW\s+
        (?:\"?([^"\s().]+)\"?\s*\.\s*)?       # optional schema
        \"?([^"\s().]+)\"?                     # view name
        (?:\s*\(([^)]+)\))?                    # optional column list
        \s+AS\s+
    """,
    re.IGNORECASE | re.VERBOSE | re.DOTALL)


def view_name_of(sql):
    """Just the view name, upper-case, from a CREATE VIEW -- for cases
    where parsing the body failed but we still need the name (to drop a
    stale updatable mapping on a re-create that is no longer simple).
    """
    header = _HEADER.match(sql)
    if header is None:
        return None
    return header.group(2).upper()


def parse_simple_view(sql):
    """Return a (view_name_upper, ViewMapping) if ``sql`` is a simple
    single-table CREATE VIEW; None otherwise.

    The view is "simple" when the SELECT is a flat projection off one
    table -- no joins, no set operations, no aggregation, no DISTINCT,
    no window functions.  An optional WHERE is allowed and travels onto
    every DML the rewrite emits.
    """
    header = _HEADER.match(sql)
    if header is None:
        return None
    view_name = header.group(2)
    view_cols_decl = header.group(3)
    body = sql[header.end():]

    body = body.lstrip()
    if not re.match(r"SELECT\b", body, re.IGNORECASE):
        return None
    body = body[len("SELECT"):].lstrip()

    # DISTINCT / UNIQUE / set operators / aggregates / window: not simple.
    if re.match(r"DISTINCT\b|UNIQUE\b", body, re.IGNORECASE):
        return None

    from_pos = _top_level_keyword(body, "FROM")
    if from_pos is None:
        return None
    select_items_text = body[:from_pos]
    rest = body[from_pos + 4:].lstrip()      # past "FROM"

    # Set operators or GROUP BY / HAVING / joins are complex.
    if re.search(r"\b(?:UNION|INTERSECT|MINUS|EXCEPT|JOIN|GROUP\s+BY|"
                 r"HAVING|CONNECT\s+BY)\b", rest, re.IGNORECASE):
        return None

    # FROM "schema"."table" [AS? alias] [WHERE ...] [ORDER BY ...] [;]
    from_match = re.match(
        r"""(?:\"?([^"\s().,]+)\"?\s*\.\s*)?
            \"?([^"\s().,]+)\"?
            (?:\s*,\s*\"?[^"\s().]+\"?)*                 # extra tables?
            (?:\s+(?:AS\s+)?\"?([^"\s().,]+)\"?)?         # alias
            (?:\s+WHERE\s+(.+?))?
            (?:\s+ORDER\s+BY\s+.+?)?
            \s*;?\s*$
        """,
        rest, re.IGNORECASE | re.VERBOSE | re.DOTALL)
    if from_match is None:
        return None
    # Multiple tables in the FROM reads as a Cartesian join -- not simple.
    if re.search(r",", from_match.group(0).split(" WHERE", 1)[0]
                 .split("WHERE", 1)[0]):
        return None
    base_schema = from_match.group(1)
    base_table = from_match.group(2)
    alias_raw = from_match.group(3)
    where = from_match.group(4)
    base_prefix = (alias_raw or base_table).lower()

    # Pick apart the SELECT items.  The grammar is intentionally narrow:
    # each item is either ``[alias.]col [AS alias]`` or ``NULL [AS alias]``
    # or a literal.  Anything else -- function call, arithmetic, CASE --
    # means the view is not a simple projection.
    items = _split_top_level(select_items_text, ",")
    if not items:
        return None

    if view_cols_decl is not None:
        declared = [c.strip().strip('"').upper()
                    for c in _split_top_level(view_cols_decl, ",")]
        if len(declared) != len(items):
            return None
    else:
        declared = None

    mapping = {}
    for index, item in enumerate(items):
        item = item.strip()
        parsed = _parse_select_item(item, base_prefix)
        if parsed is None:
            return None
        base_col, explicit_alias = parsed
        if declared is not None:
            view_col = declared[index]
        elif explicit_alias is not None:
            view_col = explicit_alias.upper()
        elif base_col is not None:
            view_col = base_col
        else:
            return None            # NULL / literal with no alias -- no name
        mapping[view_col] = base_col

    qualified_base = (base_schema + "." if base_schema else "") + base_table
    return view_name.upper(), ViewMapping(
        base_table=qualified_base,
        columns=mapping,
        where_clause=(where.strip() if where else None))


_COLREF = re.compile(
    r"""^(?:\"?([^"\s().,]+)\"?\s*\.\s*)?
         \"?([^"\s().,]+)\"?
         (?:\s+(?:AS\s+)?\"?([^"\s().,]+)\"?)?
         \s*$
    """,
    re.IGNORECASE | re.VERBOSE)

_LITERAL_NULL = re.compile(
    r"^NULL(?:\s+(?:AS\s+)?\"?([^\"\s().,]+)\"?)?\s*$",
    re.IGNORECASE)

_LITERAL_VALUE = re.compile(
    r"""^(?:'(?:[^']|'')*'|-?\d+(?:\.\d+)?)
         (?:\s+(?:AS\s+)?\"?([^"\s().,]+)\"?)?
         \s*$
    """,
    re.VERBOSE | re.IGNORECASE)


def _parse_select_item(item, base_prefix):
    """Return (base_col_upper_or_None, alias_or_None) if simple, else None."""
    match = _LITERAL_NULL.match(item)
    if match is not None:
        return None, match.group(1)
    match = _LITERAL_VALUE.match(item)
    if match is not None:
        return None, match.group(1)
    match = _COLREF.match(item)
    if match is None:
        return None
    prefix, name, alias = match.group(1), match.group(2), match.group(3)
    if prefix is not None and prefix.lower() != base_prefix.lower():
        return None
    return name.upper(), alias


# ----------------------------------------------------------------------
# DML rewriting
# ----------------------------------------------------------------------

_INSERT_WITH_COLS = re.compile(
    r"""^\s*INSERT\s+INTO\s+
        (?:\"?[^"\s().]+\"?\s*\.\s*)?\"?([^"\s().]+)\"?
        \s*\(\s*([^)]+?)\s*\)
        \s*VALUES\s*\(\s*(.+)\s*\)\s*;?\s*$
    """,
    re.IGNORECASE | re.VERBOSE | re.DOTALL)

_INSERT_NO_COLS = re.compile(
    r"""^\s*INSERT\s+INTO\s+
        (?:\"?[^"\s().]+\"?\s*\.\s*)?\"?([^"\s().]+)\"?
        \s*VALUES\s*\(\s*(.+)\s*\)\s*;?\s*$
    """,
    re.IGNORECASE | re.VERBOSE | re.DOTALL)

# UPDATE / DELETE [schema.]view [[AS] alias]: group 1 the schema, 2 the view, 3 the alias
_UPDATE_HEAD = re.compile(
    r"""^\s*UPDATE\s+
        (?:\"?([^"\s().]+)\"?\s*\.\s*)?\"?([^"\s().]+)\"?
        (?:\s+(?:AS\s+)?(?!SET\b)\"?([A-Za-z_][\w$#]*)\"?)?
        \s+SET\s+
    """,
    re.IGNORECASE | re.VERBOSE)

_DELETE_HEAD = re.compile(
    r"""^\s*DELETE\s+(?:FROM\s+)?
        (?:\"?([^"\s().]+)\"?\s*\.\s*)?\"?([^"\s().]+)\"?
        (?:\s+(?:AS\s+)?(?!WHERE\b)\"?([A-Za-z_][\w$#]*)\"?)?
        (?=\s|;|$)
    """,
    re.IGNORECASE | re.VERBOSE)


def _qualifier(head, text):
    """The name the rewritten statement keeps its target under, and ``text`` with the view's own qualifiers moved onto it.

    The DML's alias if it gave one; else, when it qualifies columns with the view's name --
    ``WHERE PURCH.TBLREQUESTS_V.EID IN (...)``, as Forms code writes when a subquery names
    other tables -- the view's bare name, now standing for the base table.  None when the
    statement needs no qualifier at all, which rewrites as it always did.
    """
    schema, view, alias = head.group(1), head.group(2), head.group(3)
    names = [re.escape(view)] + ([re.escape(schema) + r"\s*\.\s*" + re.escape(view)] if schema else [])
    pattern = re.compile(r'(?<![\w$#."])(?:%s)\s*\.\s*(?=[A-Za-z_"])' % "|".join(sorted(names, key=len, reverse=True)), re.IGNORECASE)
    qualifier = alias or (view if pattern.search(_unquoted(text)) else None)
    if qualifier and pattern.search(_unquoted(text)):
        text = _outside_quotes(text, lambda chunk: pattern.sub(qualifier + ".", chunk))
    return qualifier, text


def _map_qualified(text, qualifier, mapping):
    """``qualifier.view_col`` -> ``qualifier.base_col`` for the columns a view renames."""
    if not qualifier:
        return text
    def one(m):
        base = mapping.columns.get(m.group(2).strip('"').upper())
        return m.group(1) + (base or m.group(2))
    rx = re.compile(r'(?<![\w$#.])(%s\s*\.\s*)("?[A-Za-z_][\w$#]*"?)' % re.escape(qualifier), re.IGNORECASE)
    return _outside_quotes(text, lambda chunk: rx.sub(one, chunk))


def _unquoted(text):
    return re.sub(r"'(?:[^']|'')*'", "''", text)


def _outside_quotes(text, fn):
    """Apply ``fn`` to the parts of ``text`` outside string literals."""
    parts = re.split(r"('(?:[^']|'')*')", text)
    return "".join(p if i % 2 else fn(p) for i, p in enumerate(parts))


class VirtualColumnError(ValueError):
    """A DML tried to put a non-NULL value into a view's virtual column.

    A view that projects ``NULL AS c`` has no base column to carry ``c``;
    an INSERT with a column list naming ``c`` can be routed only if the
    value supplied is NULL, which Oracle silently drops.  Any other
    value has nowhere to go.
    """


def rewrite_insert(sql, mapping):
    """Rewrite ``INSERT INTO view (cols) VALUES (vals)`` onto the base.

    Returns a new SQL string targeting the mapping's base table.  Column
    references map through ``mapping.columns``: real base columns stay,
    virtual (NULL-mapped) columns are dropped from the column list and
    their values dropped from the VALUES list -- but only if the value
    is literally NULL; a non-NULL value for a virtual column raises
    VirtualColumnError.
    """
    match = _INSERT_WITH_COLS.match(sql)
    if match is not None:
        cols = [c.strip().strip('"').upper()
                for c in _split_top_level(match.group(2), ",")]
        values = _split_top_level(match.group(3), ",")
    else:
        match = _INSERT_NO_COLS.match(sql)
        if match is None:
            return None
        # Positional VALUES: the view's declared column order is the
        # column list, including virtual columns.  Python dict order
        # preserves CREATE VIEW order; use it as the column list.
        cols = list(mapping.columns.keys())
        values = _split_top_level(match.group(2), ",")
    if len(cols) != len(values):
        return None
    keep_cols = []
    keep_vals = []
    for col, val in zip(cols, values):
        base = mapping.columns.get(col)
        if base is None:
            # Virtual column: either not in the view at all, or NULL-mapped.
            if col in mapping.columns:
                if val.strip().upper() != "NULL":
                    raise VirtualColumnError(
                        "view column %s does not map to a base column; "
                        "only NULL may be inserted for it" % col)
                continue
            # Column not in the view at all -- let the engine complain
            # about it with its own error.
            return None
        keep_cols.append(base)
        keep_vals.append(val)
    if not keep_cols:
        return None
    return "INSERT INTO %s (%s) VALUES (%s)" % (
        mapping.base_table,
        ", ".join(keep_cols),
        ", ".join(keep_vals))


def rewrite_update(sql, mapping):
    """Rewrite ``UPDATE view SET ...`` onto the base.

    SET targets are mapped through ``mapping.columns``; a WHERE on the
    UPDATE is AND-combined with the view's own WHERE (if any).
    """
    head = _UPDATE_HEAD.match(sql)
    if head is None:
        return None
    qualifier, rest = _qualifier(head, sql[head.end():])
    set_text, where_part = _split_set_where(rest)
    if where_part:
        where_part = _map_qualified(where_part, qualifier, mapping)
    if set_text is None:
        return None
    assignments = _split_top_level(set_text, ",")
    rewritten_pairs = []
    for pair in assignments:
        split = _split_top_level(pair, "=", limit=1)
        if len(split) != 2:
            return None
        # SET c.col = ...: the target is a column of the one table updated; no engine takes it qualified
        col = split[0].strip().split(".")[-1].strip().strip('"').upper()
        expr = _map_qualified(split[1].strip(), qualifier, mapping)
        base = mapping.columns.get(col)
        if base is None:
            if col in mapping.columns:
                raise VirtualColumnError(
                    "view column %s does not map to a base column; "
                    "it cannot be updated" % col)
            return None
        rewritten_pairs.append("%s = %s" % (base, expr))
    where = _combine_where(mapping.where_clause, where_part)
    tail = " WHERE %s" % where if where else ""
    target = mapping.base_table + (" " + qualifier if qualifier else "")
    return "UPDATE %s SET %s%s" % (target, ", ".join(rewritten_pairs), tail)


def rewrite_delete(sql, mapping):
    """Rewrite ``DELETE FROM view [WHERE ...]`` onto the base.

    The view's WHERE (if any) is AND-combined with the DELETE's WHERE.
    """
    head = _DELETE_HEAD.match(sql)
    if head is None:
        return None
    qualifier, rest = _qualifier(head, sql[head.end():])
    rest = _map_qualified(rest, qualifier, mapping).strip().rstrip(";").rstrip()
    user_where = None
    if rest.upper().startswith("WHERE"):
        user_where = rest[len("WHERE"):].strip()
    elif rest:
        return None
    where = _combine_where(mapping.where_clause, user_where)
    tail = " WHERE %s" % where if where else ""
    target = mapping.base_table + (" " + qualifier if qualifier else "")
    return "DELETE FROM %s%s" % (target, tail)


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------

def _top_level_keyword(text, keyword):
    """Index of a top-level ``keyword`` in ``text``, respecting quotes and
    parentheses; -1 if not found.
    """
    upper = text.upper()
    needle = keyword.upper()
    length = len(text)
    depth = 0
    in_string = False
    quote = ""
    position = 0
    while position < length:
        char = text[position]
        if in_string:
            if char == quote:
                in_string = False
            position += 1
            continue
        if char in "'\"":
            in_string = True
            quote = char
            position += 1
            continue
        if char == "(":
            depth += 1
            position += 1
            continue
        if char == ")":
            depth -= 1
            position += 1
            continue
        if depth == 0 and upper.startswith(needle, position):
            before = text[position - 1] if position > 0 else " "
            after = text[position + len(needle):position + len(needle) + 1]
            if (not before.isalnum() and before not in "_$#"
                    and (not after or not after.isalnum() and after not in "_$#")):
                return position
        position += 1
    return None


def _split_top_level(text, delimiter, limit=None):
    """Split ``text`` on ``delimiter`` at depth 0, respecting quotes.

    ``limit`` caps the number of splits; the remainder is returned
    uncut as the final element.
    """
    out = []
    buf = []
    depth = 0
    in_string = False
    quote = ""
    for char in text:
        if in_string:
            buf.append(char)
            if char == quote:
                in_string = False
            continue
        if char in "'\"":
            in_string = True
            quote = char
            buf.append(char)
            continue
        if char == "(":
            depth += 1
            buf.append(char)
            continue
        if char == ")":
            depth -= 1
            buf.append(char)
            continue
        if char == delimiter and depth == 0:
            if limit is not None and len(out) >= limit:
                buf.append(char)
                continue
            out.append("".join(buf))
            buf = []
            continue
        buf.append(char)
    out.append("".join(buf))
    return out


def _split_set_where(text):
    """Return (set_text, where_clause_or_None) for the body after UPDATE SET."""
    pos = _top_level_keyword(text, "WHERE")
    text = text.rstrip().rstrip(";").rstrip()
    if pos is None:
        return text, None
    return text[:pos], text[pos + len("WHERE"):].strip()


def _combine_where(view_where, user_where):
    """AND the view's filter onto the DML's own, with parens for safety."""
    if view_where and user_where:
        return "(%s) AND (%s)" % (view_where, user_where)
    return view_where or user_where
