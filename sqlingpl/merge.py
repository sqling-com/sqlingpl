"""Oracle's MERGE, which neither engine takes as Oracle writes it.

DuckDB has a MERGE of its own and it is close, but four things differ, and
SQLite has no MERGE at all.  Rather than keep two translations honest, this
takes one statement apart and puts it back together as the UPDATE and INSERT
it always was underneath:

    MERGE INTO target t USING source s ON (t.id = s.id)
      WHEN MATCHED     THEN UPDATE SET t.name = s.name
      WHEN NOT MATCHED THEN INSERT (id, name) VALUES (s.id, s.name)

becomes

    UPDATE target AS t SET name = s.name FROM source AS s WHERE (t.id = s.id)
    INSERT INTO target (id, name) SELECT s.id, s.name FROM source AS s
      WHERE NOT EXISTS (SELECT 1 FROM target AS t WHERE (t.id = s.id))

which both engines run.  The UPDATE goes first: the INSERT's NOT EXISTS then
sees rows the UPDATE has already touched, and that is harmless because Oracle
forbids updating a column named in the ON condition, so an update can never
change which rows match.

What is deliberately not translated is Oracle's ``DELETE WHERE`` sub-clause.
Its rows are "the ones this MERGE updated", evaluated after the update, and
once an INSERT is in the same statement there is no order that is right: run
the delete first and the insert puts the rows back, run it second and it
reaps rows the insert just added.  Getting it right needs the matched rows
marked before anything is written, so it is refused instead of guessed at.
"""

import re

from .errors import PlsqlError


class MergeUnsupported(Exception):
    """A MERGE this module will not translate.  Carries an Oracle-ish message."""


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------

def _scan(sql):
    """Per character: is it code, and at what bracket depth?

    Keyword hunting has to ignore a WHEN inside a CASE expression, an ON in a
    string, and a USING inside a subquery's join.  Depth and code-ness are
    what tell those apart from the clause keywords of the statement itself.
    """
    code = [False] * len(sql)
    depth = [0] * len(sql)
    index = 0
    level = 0
    while index < len(sql):
        char = sql[index]
        if char == "'":
            index += 1
            while index < len(sql):
                if sql[index] == "'":
                    if sql[index + 1:index + 2] == "'":
                        index += 2
                        continue
                    break
                index += 1
            index += 1
            continue
        if char == '"':
            close = sql.find('"', index + 1)
            index = len(sql) if close < 0 else close + 1
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index)
            index = len(sql) if newline < 0 else newline
            continue
        if sql.startswith("/*", index):
            close = sql.find("*/", index)
            index = len(sql) if close < 0 else close + 2
            continue
        if char == "(":
            level += 1
        code[index] = True
        if char == ")":
            level -= 1
        depth[index] = level
        index += 1
    return code, depth


class _Text(object):
    """One statement, plus where its keywords and placeholders are."""

    def __init__(self, sql):
        self.sql = sql
        self.code, self.depth = _scan(sql)

    def find(self, pattern, start=0, end=None):
        end = len(self.sql) if end is None else end
        for match in pattern.finditer(self.sql, start, end):
            at = match.start()
            if self.code[at] and self.depth[at] == 0:
                return match
        return None

    def find_all(self, pattern, start=0, end=None):
        end = len(self.sql) if end is None else end
        found = []
        for match in pattern.finditer(self.sql, start, end):
            at = match.start()
            if self.code[at] and self.depth[at] == 0:
                found.append(match)
        return found

    def group_end(self, start):
        """The index just past the ``(`` group opening at ``start``."""
        level = 0
        for index in range(start, len(self.sql)):
            if not self.code[index]:
                continue
            if self.sql[index] == "(":
                level += 1
            elif self.sql[index] == ")":
                level -= 1
                if level == 0:
                    return index + 1
        raise MergeUnsupported("ORA-00907: missing right parenthesis")

    def placeholders(self, start, end):
        """How many bind placeholders sit in this span."""
        return sum(1 for index in range(start, end)
                   if self.code[index] and self.sql[index] == "?")

    def piece(self, start, end):
        return _Piece(self.sql[start:end].strip(),
                      self.placeholders(0, start),
                      self.placeholders(start, end))


class _Piece(object):
    """A span of the original statement, and the binds that belong to it.

    A decomposed MERGE uses some spans twice -- the ON condition appears in
    the UPDATE and again inside the INSERT's NOT EXISTS -- so a bind inside
    one has to be passed twice too.  Carrying the indices with the text is
    what makes that fall out for free.
    """

    __slots__ = ("text", "base", "count")

    def __init__(self, text, base, count):
        self.text = text
        self.base = base
        self.count = count

    @property
    def params(self):
        return list(range(self.base, self.base + self.count))


def render(parts):
    """Join literals and pieces into (sql, indices of the binds it needs)."""
    text = []
    params = []
    for part in parts:
        if isinstance(part, _Piece):
            text.append(part.text)
            params.extend(part.params)
        else:
            text.append(part)
    return " ".join(t for t in text if t), params


# ---------------------------------------------------------------------------
# Grammar
# ---------------------------------------------------------------------------

MERGE_HEAD = re.compile(r"^\s*MERGE\s+INTO\b", re.IGNORECASE)

_NAME = r'(?:"[^"]*"|[A-Za-z_][\w$#]*)'
_QUALIFIED = re.compile(r'\s*(%s(?:\s*\.\s*%s)?)' % (_NAME, _NAME))
# An alias is any name that is not the keyword which ends the clause.
_ALIAS = re.compile(r'\s*(?:AS\s+)?(?!(?:USING|ON|WHEN)\b)(%s)' % _NAME,
                    re.IGNORECASE)
_USING = re.compile(r"\bUSING\b", re.IGNORECASE)
_ON = re.compile(r"\bON\b", re.IGNORECASE)
# Pinned to the clause form, not a bare WHEN: the assignments of an UPDATE may
# hold a CASE expression, whose WHEN sits at bracket depth 0 too and would
# otherwise be read as the start of another MERGE clause.
_WHEN = re.compile(r"\bWHEN\s+(?:NOT\s+)?MATCHED\b", re.IGNORECASE)
_WHERE = re.compile(r"\bWHERE\b", re.IGNORECASE)
_DELETE_WHERE = re.compile(r"\bDELETE\s+WHERE\b", re.IGNORECASE)
_VALUES = re.compile(r"\bVALUES\b", re.IGNORECASE)

_MATCHED = re.compile(
    r"^\s*WHEN\s+MATCHED\s*(?:AND\s+(?P<and_>.*?))?\s*"
    r"THEN\s+UPDATE\s+SET\s+(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL)
_NOT_MATCHED = re.compile(
    r"^\s*WHEN\s+NOT\s+MATCHED\s*(?:BY\s+TARGET\s*)?(?:AND\s+(?P<and_>.*?))?\s*"
    r"THEN\s+INSERT\s*(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL)
_NOT_MATCHED_BY_SOURCE = re.compile(
    r"^\s*WHEN\s+NOT\s+MATCHED\s+BY\s+SOURCE\b", re.IGNORECASE)

# "SET t.name = ..." -- Oracle qualifies the target column and neither engine
# will take that in an UPDATE, so the qualifier is dropped. Only the column
# being assigned is touched; the right-hand side keeps its aliases.
_ASSIGN_TARGET = re.compile(
    r'(^|,)(\s*)%s\s*\.\s*(%s)(\s*=)' % (_NAME, _NAME))


def _strip_assignment_qualifiers(text, alias, target):
    """Drop ``t.`` from the left of each assignment, but only the target's."""
    names = {n.lower().strip('"') for n in (alias, target) if n}
    names |= {n.split(".")[-1].lower().strip('"') for n in (target,) if n}

    def replace(match):
        qualifier = match.group(0)[len(match.group(1)):].lstrip()
        qualifier = qualifier.split(".")[0].strip().strip('"').lower()
        if qualifier in names:
            return "%s%s%s%s" % (match.group(1), match.group(2),
                                 match.group(3), match.group(4))
        return match.group(0)

    return _ASSIGN_TARGET.sub(replace, text)


class Merge(object):
    """The parsed parts of one MERGE statement."""

    def __init__(self):
        self.target = None
        self.target_alias = None
        self.source = None
        self.source_alias = None
        self.on = None
        self.update = None          # dict: assignments, where
        self.insert = None          # dict: columns, values, where


def parse(sql):
    """Parse a MERGE.  Returns None when the statement is not one."""
    if not MERGE_HEAD.match(sql or ""):
        return None
    text = _Text(sql.rstrip().rstrip(";"))
    merge = Merge()

    head = MERGE_HEAD.match(text.sql)
    position = head.end()

    name = _QUALIFIED.match(text.sql, position)
    if not name:
        raise MergeUnsupported("ORA-00903: invalid table name")
    merge.target = name.group(1).strip()
    position = name.end()

    alias = _ALIAS.match(text.sql, position)
    if alias:
        merge.target_alias = alias.group(1)
        position = alias.end()

    using = text.find(_USING, position)
    if not using:
        raise MergeUnsupported("ORA-00905: missing USING keyword")
    position = using.end()

    # The source is a subquery or a table.
    rest = text.sql[position:]
    offset = len(rest) - len(rest.lstrip())
    if text.sql[position + offset:position + offset + 1] == "(":
        start = position + offset
        end = text.group_end(start)
        merge.source = text.piece(start, end)
        position = end
    else:
        name = _QUALIFIED.match(text.sql, position)
        if not name:
            raise MergeUnsupported("ORA-00903: invalid table name")
        merge.source = _Piece(name.group(1).strip(), 0, 0)
        position = name.end()

    alias = _ALIAS.match(text.sql, position)
    if alias:
        merge.source_alias = alias.group(1)
        position = alias.end()

    on = text.find(_ON, position)
    if not on:
        raise MergeUnsupported("ORA-00905: missing ON keyword")

    whens = text.find_all(_WHEN, on.end())
    first_when = whens[0].start() if whens else len(text.sql)
    merge.on = text.piece(on.end(), first_when)
    if not merge.on.text:
        raise MergeUnsupported("ORA-00905: missing ON condition")

    if not whens:
        raise MergeUnsupported("ORA-00905: missing WHEN clause")

    for index, when in enumerate(whens):
        start = when.start()
        end = whens[index + 1].start() if index + 1 < len(whens) else len(text.sql)
        _parse_when(text, merge, start, end)

    if merge.update is None and merge.insert is None:
        raise MergeUnsupported("ORA-00905: missing WHEN clause")
    return merge


def _parse_when(text, merge, start, end):
    clause = text.sql[start:end]

    if _NOT_MATCHED_BY_SOURCE.match(clause):
        raise MergeUnsupported(
            "ORA-00905: WHEN NOT MATCHED BY SOURCE is not supported")

    matched = _MATCHED.match(clause)
    if matched:
        if merge.update is not None:
            raise MergeUnsupported(
                "ORA-30926: only one WHEN MATCHED clause is supported")
        body_at = start + matched.start("rest")
        stop = end

        delete_where = text.find(_DELETE_WHERE, body_at, stop)
        if delete_where:
            raise MergeUnsupported(
                "ORA-00905: the DELETE clause of MERGE is not supported")

        where = text.find(_WHERE, body_at, stop)
        assignments_end = where.start() if where else stop
        assignments = text.piece(body_at, assignments_end)
        assignments.text = _strip_assignment_qualifiers(
            assignments.text, merge.target_alias, merge.target)

        merge.update = {
            "assignments": assignments,
            "where": _condition(text, merge, matched, start,
                                where.end() if where else None, stop),
        }
        return

    not_matched = _NOT_MATCHED.match(clause)
    if not_matched:
        if merge.insert is not None:
            raise MergeUnsupported(
                "ORA-30926: only one WHEN NOT MATCHED clause is supported")
        merge.insert = _parse_insert(text, merge, not_matched, start, end)
        return

    raise MergeUnsupported("ORA-00905: unsupported WHEN clause in MERGE")


def _condition(text, merge, match, start, where_end, stop):
    """The row filter of a clause: Oracle's WHERE, DuckDB's AND, or both."""
    parts = []
    if match.group("and_"):
        span = (start + match.start("and_"), start + match.end("and_"))
        parts.append(text.piece(*span))
    if where_end is not None:
        parts.append(text.piece(where_end, stop))
    return [p for p in parts if p.text]


def _parse_insert(text, merge, match, start, end):
    body_at = start + match.start("rest")
    rest = text.sql[body_at:end]
    offset = len(rest) - len(rest.lstrip())
    position = body_at + offset

    columns = None
    if text.sql[position:position + 1] == "(":
        close = text.group_end(position)
        columns = text.piece(position + 1, close - 1)
        position = close

    values = text.find(_VALUES, position, end)
    if not values:
        raise MergeUnsupported("ORA-00905: missing VALUES in MERGE INSERT")
    after = text.sql[values.end():end]
    offset = len(after) - len(after.lstrip())
    open_at = values.end() + offset
    if text.sql[open_at:open_at + 1] != "(":
        raise MergeUnsupported("ORA-00907: missing left parenthesis")
    close = text.group_end(open_at)
    exprs = text.piece(open_at + 1, close - 1)

    where = text.find(_WHERE, close, end)
    return {
        "columns": columns,
        "values": exprs,
        "where": _condition(text, merge, match, start,
                            where.end() if where else None, end),
    }


# ---------------------------------------------------------------------------
# Rewriting
# ---------------------------------------------------------------------------

def _aliased(name, alias):
    return "%s AS %s" % (name, alias) if alias else name


def plan(sql):
    """One MERGE, as the statements an engine will actually run.

    Returns a list of (sql, bind indices) in the order they must run, or None
    if this is not a MERGE at all.
    """
    merge = parse(sql)
    if merge is None:
        return None

    source = _aliased(merge.source.text, merge.source_alias)
    statements = []

    if merge.update is not None:
        parts = ["UPDATE", _aliased(merge.target, merge.target_alias),
                 "SET", merge.update["assignments"],
                 "FROM", _Piece(source, merge.source.base, merge.source.count),
                 "WHERE", _bracket(merge.on)]
        for extra in merge.update["where"]:
            parts += ["AND", _bracket(extra)]
        statements.append(render(parts))

    if merge.insert is not None:
        columns = merge.insert["columns"]
        parts = ["INSERT INTO", merge.target]
        if columns is not None:
            parts += ["(", columns, ")"]
        parts += ["SELECT", merge.insert["values"],
                  "FROM", _Piece(source, merge.source.base, merge.source.count),
                  "WHERE NOT EXISTS (SELECT 1 FROM",
                  _aliased(merge.target, merge.target_alias),
                  "WHERE", _bracket(merge.on), ")"]
        for extra in merge.insert["where"]:
            parts += ["AND", _bracket(extra)]
        statements.append(render(parts))

    return statements


def _bracket(piece):
    """Parenthesise a condition so it cannot rebind against a neighbouring AND."""
    text = piece.text.strip()
    if text.startswith("(") and text.endswith(")"):
        return _Piece(text, piece.base, piece.count)
    return _Piece("(%s)" % text, piece.base, piece.count)


_ORA_CODE = re.compile(r"^ORA-(\d+):\s*(.*)$", re.DOTALL)


def unsupported(exc):
    """Turn a MergeUnsupported into the PlsqlError the engine raises."""
    match = _ORA_CODE.match(str(exc))
    if match:
        return PlsqlError(-int(match.group(1)), match.group(2))
    return PlsqlError(-900, str(exc))
