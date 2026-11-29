"""Where the column names and column types are in a CREATE TABLE or an ALTER
TABLE ... ADD / MODIFY.

Type rewrites (NUMBER -> NUMERIC, BINARY_DOUBLE -> DOUBLE PRECISION, TIMESTAMP
-> DATETIME(6)) are spellings of types, and in a column definition the type is
what follows the name -- only that.  A name is not a type whatever word it is
(PLAN_TABLE's TIMESTAMP column, a TEXT or BINARY_DOUBLE column), and neither is
a DEFAULT (TIMESTAMP '2000-01-01') or a CHECK.  ``columns(sql)`` gives each
definition's (name span, type span) so a rewrite can keep to the right one.
"""
import re

_NAME = re.compile(r'\s*("[^"]*"|`[^`]*`|[A-Za-z_][\w$#]*)')
_TYPE = re.compile(
    r"(?:LONG\s+RAW|DOUBLE\s+PRECISION"
    r"|INTERVAL\s+(?:YEAR|DAY)(?:\s*\(\s*\d+\s*\))?\s+TO\s+(?:MONTH|SECOND)(?:\s*\(\s*\d+\s*\))?"
    r"|[A-Za-z_][\w$#.]*(?:\s*\([^()]*\))?(?:\s+WITH\s+(?:LOCAL\s+)?TIME\s+ZONE)?)",
    re.IGNORECASE)
# after a name when the definition gives no type (MODIFY (c NOT NULL),
# MODIFY c DEFAULT 0, c AS (expr)), and the heads of what is not a column
_NO_TYPE = {"NOT", "NULL", "DEFAULT", "CONSTRAINT", "CHECK", "PRIMARY", "UNIQUE",
            "REFERENCES", "AS", "GENERATED", "ENABLE", "DISABLE", "VISIBLE",
            "INVISIBLE", "COLLATE", "ENCRYPT", "DECRYPT"}
_NOT_A_COLUMN = {"CONSTRAINT", "PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "SUPPLEMENTAL",
                 "PERIOD", "LIKE", "INDEX", "KEY"}
_HEAD = re.compile(r"^\s*(?:CREATE\b|ALTER\s+TABLE\b)", re.IGNORECASE)
_ALTER_COLUMNS = re.compile(r"\b(ADD|MODIFY)\b\s*", re.IGNORECASE)


def _skip_quoted(sql, i):
    quote = sql[i]
    j = i + 1
    while j < len(sql):
        if sql[j] == quote:
            if quote == "'" and sql[j + 1:j + 2] == "'":
                j += 2
                continue
            return j + 1
        j += 1
    return len(sql)


def _close(sql, open_at):
    depth, i = 0, open_at
    while i < len(sql):
        ch = sql[i]
        if ch in "'\"`":
            i = _skip_quoted(sql, i)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _parts(sql, start, end):
    """(start, end) of each top-level comma-separated part of sql[start:end]."""
    out, depth, i, at = [], 0, start, start
    while i < end:
        ch = sql[i]
        if ch in "'\"`":
            i = _skip_quoted(sql, i)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append((at, i))
            at = i + 1
        i += 1
    out.append((at, end))
    return out


def _definition(sql, start, end):
    """(name span, type span or None) for one column definition, or None."""
    m = _NAME.match(sql, start, end)
    if not m or m.group(1).upper() in _NOT_A_COLUMN:
        return None
    name = (m.start(1), m.end(1))
    at = m.end()
    while at < end and sql[at].isspace():
        at += 1
    t = _TYPE.match(sql, at, end)
    if not t or re.split(r"[\s(]", t.group(0))[0].upper() in _NO_TYPE:
        return name, None
    return name, (t.start(), t.end())


def columns(sql):
    """[(name span, type span or None)] for the column definitions of a CREATE
    TABLE (its column list) or an ALTER TABLE ... ADD / MODIFY."""
    if not _HEAD.match(sql):
        return []
    found = []

    def take(start, end):
        for lo, hi in _parts(sql, start, end):
            d = _definition(sql, lo, hi)
            if d:
                found.append(d)

    if re.match(r"\s*CREATE\b", sql, re.IGNORECASE):
        if not re.match(r"\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:GLOBAL|PRIVATE)\s+TEMPORARY\s+)?TABLE\b",
                        sql, re.IGNORECASE):
            return []
        open_at = sql.find("(")
        if open_at < 0 or re.search(r"\bAS\s*$", sql[:open_at], re.IGNORECASE):
            return []
        close = _close(sql, open_at)
        if close > 0:
            take(open_at + 1, close)
        return found
    for m in _ALTER_COLUMNS.finditer(sql):
        if any(n[0] <= m.start() < (t or n)[1] for n, t in found):
            continue
        rest = m.end()
        if sql[rest:rest + 1] == "(":
            close = _close(sql, rest)
            if close > 0:
                take(rest + 1, close)
        else:
            d = _definition(sql, rest, len(sql))
            if d:
                found.append(d)
    return found


def name_spans(sql):
    return [n for n, _t in columns(sql)]


def type_spans(sql):
    return [t for _n, t in columns(sql) if t]
