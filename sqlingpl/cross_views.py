"""Views that read more than one schema, on SQLite.

sqlingpl keeps each Oracle schema in its own attached SQLite database, and
SQLite will not let a view stored in one of them read another ("view V
cannot reference objects in database stocks").  Stripping the schema prefixes
to get the CREATE accepted -- what was done before -- left a view of tables
its own schema does not have: PURCH.CONTRACT_DETAILS_V reads STOCKS.CONTRACTS_V,
PURCH.TBLREQUESTS_V and more, and was stored reading CONTRACTS_V,
TBLREQUESTS_V... in PURCH, which fail the moment it is queried.

A TEMP view may read any attached database, so such a view is made a temp
view with its SQL intact, and every ``OWNER.VIEW`` naming it is routed
there (sql_engine).  Temp views do not outlive the connection, so the
Oracle text is kept in the catalog and replayed whenever a database opens.

This module is the parsing: which schemas a view body reads tables from,
and where the CREATE VIEW head ends.
"""

import re

_TOKEN = re.compile(
    r"""('(?:[^']|'')*')            # string literal
      | (--[^\n]*)                  # line comment
      | (/\*.*?\*/)                 # block comment
      | ("(?:[^"]|"")+")            # quoted identifier
      | ([A-Za-z_][\w$#]*)          # identifier / keyword
      | (\.)|(,)|(\()|(\))
      | (\S)""", re.X | re.S)

# Keywords that end a FROM list at the depth they appear.
_FROM_ENDS = {"WHERE", "GROUP", "ORDER", "HAVING", "UNION", "MINUS", "INTERSECT",
              "EXCEPT", "CONNECT", "START", "WINDOW", "MODEL", "FETCH", "LIMIT"}
# After a table, these begin a join condition rather than another table.
_JOIN_COND = {"ON", "USING"}

HEAD = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?"
    r"(?:(?:(?:NO)?FORCE|(?:NON)?EDITIONABLE)\s+)*"
    r"VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:(?P<owner>\"[^\"]+\"|[A-Za-z_][\w$#]*)\s*\.\s*)?"
    r"(?P<name>\"[^\"]+\"|[A-Za-z_][\w$#]*)",
    re.IGNORECASE)


def _bare(ident):
    return ident.strip('"').upper() if ident.startswith('"') else ident.upper()


def table_schemas(sql):
    """The schemas a statement reads tables from: ``X`` of every ``X.Y`` in
    a FROM list or after a JOIN -- never ``alias.column`` in a select list
    or a condition, so ``C.PK`` is not mistaken for a schema called C."""
    tokens = []
    for m in _TOKEN.finditer(sql):
        if m.group(1) or m.group(2) or m.group(3):
            continue                      # strings and comments carry no names
        kind = ("q" if m.group(4) else "i" if m.group(5) else
                "." if m.group(6) else "," if m.group(7) else
                "(" if m.group(8) else ")" if m.group(9) else "x")
        tokens.append((kind, m.group(0)))
    schemas = set()
    # One frame per bracket depth: are we in a FROM list, and is the next
    # token a table position?
    stack = [{"from": False, "expect": False}]
    i = 0
    while i < len(tokens):
        kind, text = tokens[i]
        frame = stack[-1]
        if kind == "(":
            stack.append({"from": False, "expect": False})
            frame["expect"] = False
        elif kind == ")":
            if len(stack) > 1:
                stack.pop()
        elif kind == "i" and text.upper() == "FROM" and i > 0 \
                and tokens[i - 1][1].upper() == "DISTINCT":
            pass                          # IS [NOT] DISTINCT FROM: a comparison
        elif kind == "i" and text.upper() in ("FROM", "JOIN"):
            frame["from"] = True
            frame["expect"] = True
        elif kind == "i" and text.upper() in _FROM_ENDS:
            frame["from"] = frame["expect"] = False
        elif kind == "i" and text.upper() in _JOIN_COND:
            frame["expect"] = False
        elif kind == "," and frame["from"]:
            frame["expect"] = True
        elif frame["expect"] and kind in ("i", "q"):
            if i + 2 < len(tokens) and tokens[i + 1][0] == "." \
                    and tokens[i + 2][0] in ("i", "q"):
                schemas.add(_bare(text))
                i += 2
            frame["expect"] = False
        i += 1
    return schemas


def parse_head(sql):
    """(owner or None, name, end of the head) for a CREATE VIEW, else None."""
    m = HEAD.match(sql)
    if m is None:
        return None
    owner = _bare(m.group("owner")) if m.group("owner") else None
    return owner, _bare(m.group("name")), m.end()


def body(sql, head_end):
    """The view's query: everything after the top-level AS that follows the
    head (and its optional column list)."""
    depth = 0
    for m in _TOKEN.finditer(sql, head_end):
        text = m.group(0)
        if m.group(8):
            depth += 1
        elif m.group(9):
            depth -= 1
        elif depth == 0 and m.group(5) and text.upper() == "AS":
            return sql[m.end():]
    return ""
