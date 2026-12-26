"""MariaDB backend, run in MariaDB's Oracle compatibility mode.

``sql_mode=ORACLE`` makes MariaDB take a good deal of Oracle SQL as written:
VARCHAR2 / NUMBER / CLOB / RAW column types, DATE that keeps its time,
NVL / NVL2 / DECODE, ``||`` and CONCAT that skip NULLs, DUAL, MINUS,
``seq.NEXTVAL``, TO_DATE / TO_CHAR on dates, ADD_MONTHS, LAST_DAY,
MONTHS_BETWEEN, TRUNC(date[, fmt]).  So the adapter has much less to
translate than the Postgres one.  What is left:

* Column types Oracle mode still refuses or gets wrong: NVARCHAR2, NCLOB,
  BINARY_DOUBLE, LONG RAW, FLOAT(126), TIMESTAMP WITH TIME ZONE, and bare
  NUMBER, which Oracle mode makes a DOUBLE -- lossy for money and for keys
  past 2^53 -- where Oracle keeps up to 38 exact digits.
* Functions that are missing (INITCAP, TRANSLATE, BITAND, REGEXP_LIKE,
  NEXT_DAY, ...) or take fewer arguments than Oracle's (INSTR,
  REGEXP_SUBSTR).  They are installed as stored functions in the
  ``sqlingpl_sys`` database, and calls are rewritten to name them there --
  an unqualified call only looks in the current database.
* Functions that silently answer NULL: TRUNC of a number, and TO_CHAR of
  a number raises.  TRUNC goes to TRUNCATE where the arguments say it is
  numeric; TO_CHAR goes to a stored function that formats either kind.
* ``SYSDATE + 1`` is digit arithmetic on 20261011235256, not a day; the
  engine's date-arithmetic rewrite turns it into INTERVAL arithmetic
  through ``day_offset_sql``.
* ``BEGIN`` opens a PL/SQL block in Oracle mode, so transactions start
  with START TRANSACTION.

All of that is applied to the final SQL text in ``_Connection.execute``,
so it covers the engine's own internal statements as well as the user's.

The server should run with ``lower_case_table_names=1``: Oracle code
writes EMP and emp for the same table, and MariaDB on Linux otherwise
keeps them apart.  The setting can only be chosen when the data
directory is created.
"""

from __future__ import annotations

import os
import re
from decimal import Decimal
from typing import List, Optional
from urllib.parse import unquote, urlparse

from . import errors
from .adapters import EngineAdapter, PostgresAdapter

#: The session sql_mode.  ORACLE is the point; strict mode is added because
#: Oracle refuses a value that does not fit (ORA-12899) where non-strict
#: MariaDB stores a truncated one and only warns.
#: NO_BACKSLASH_ESCAPES: in Oracle a backslash in a string is a backslash -- '50\%', a
#: Windows path -- where MariaDB would read it as an escape.
SQL_MODE = "ORACLE,STRICT_ALL_TABLES,ERROR_FOR_DIVISION_BY_ZERO,NO_BACKSLASH_ESCAPES"

_SERVER_DATABASES = ("information_schema", "mysql", "performance_schema", "sys")

#: The database holding the stored functions (and, with no database named,
#: the interpreter's tables).  Same name as SQLite's attached system database
#: and the Postgres schema.
SYSTEM = "sqlingpl_sys"


# ---------------------------------------------------------------------------
# Connection target
# ---------------------------------------------------------------------------

def catalog_for(database):
    """The database holding the interpreter's tables for ``database``.
    MariaDB names are at most 64 characters."""
    return ("%s_%s" % (SYSTEM, database.lower()))[:64]

def parse_target(database) -> dict:
    """pymysql.connect() arguments for an engine ``database`` string.

    Accepts a URL (``mariadb://user:pass@host:3306/db``, ``mysql://`` too),
    libpq-style ``key=value`` pairs (``host=... user=... dbname=...``), or a
    bare database name.  Whatever is not given comes from SQLINGPL_MARIADB_HOST
    / _PORT / _USER / _PASSWORD, then from 127.0.0.1:3306 and the login name.
    """
    target = {
        "host": os.environ.get("SQLINGPL_MARIADB_HOST", "127.0.0.1"),
        "port": int(os.environ.get("SQLINGPL_MARIADB_PORT", "3306")),
        "user": os.environ.get("SQLINGPL_MARIADB_USER")
                or os.environ.get("USER") or "root",
        "password": os.environ.get("SQLINGPL_MARIADB_PASSWORD", ""),
        "database": None,
    }
    text = (database or "").strip()
    if "://" in text:
        url = urlparse(text)
        if url.hostname:
            target["host"] = url.hostname
        if url.port:
            target["port"] = url.port
        if url.username:
            target["user"] = unquote(url.username)
        if url.password is not None:
            target["password"] = unquote(url.password)
        if url.path.strip("/"):
            target["database"] = unquote(url.path.strip("/"))
    elif "=" in text:
        aliases = {"dbname": "database", "db": "database", "passwd": "password"}
        for pair in text.split():
            key, _, value = pair.partition("=")
            key = aliases.get(key.lower(), key.lower())
            if key in target:
                target[key] = int(value) if key == "port" else value
    elif text:
        target["database"] = text
    return target


# ---------------------------------------------------------------------------
# SQL text helpers
# ---------------------------------------------------------------------------

def _skip_quoted(sql, i):
    """Index just past the quoted run that starts at ``sql[i]``."""
    quote = sql[i]
    i += 1
    while i < len(sql):
        if sql[i] == quote:
            if i + 1 < len(sql) and sql[i + 1] == quote:
                i += 2
                continue
            return i + 1
        if sql[i] == "\\" and quote == "'":
            i += 2
            continue
        i += 1
    return i


def _close_paren(sql, open_at):
    """Index of the ``)`` matching ``sql[open_at] == "("``, or -1."""
    depth = 0
    i = open_at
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


def _split_args(text):
    """Top-level comma split of an argument list."""
    args, depth, start, i = [], 0, 0, 0
    while i < len(text):
        ch = text[i]
        if ch in "'\"`":
            i = _skip_quoted(text, i)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            args.append(text[start:i])
            start = i + 1
        i += 1
    tail = text[start:]
    if tail.strip() or args:
        args.append(tail)
    return args


def _sub_outside_quotes(pattern, replacement, sql):
    """pattern.sub, but not where a match starts inside a quoted string.  The
    pattern sees the whole statement, so a lookahead can read past a quote:
    TIMESTAMP '2000-01-01' is a literal, not the type (matched a piece at a
    time between quotes, it was rewritten to DATETIME(6) '2000-01-01')."""
    quoted, i = [], 0
    while i < len(sql):
        if sql[i] in "'\"`":
            end = _skip_quoted(sql, i)
            quoted.append((i, end))
            i = end
            continue
        i += 1
    if not quoted:
        return pattern.sub(replacement, sql)

    def inside(at):
        return any(lo <= at < hi for lo, hi in quoted)

    def swap(match):
        if inside(match.start()):
            return match.group(0)
        return replacement(match) if callable(replacement) else match.expand(replacement)
    return pattern.sub(swap, sql)


# ---------------------------------------------------------------------------
# Calls rewritten onto the sqlingpl_sys stored functions
# ---------------------------------------------------------------------------

# name -> {argument count: (stored function, padding appended to the args)}.
# A count that is not listed is left alone, for MariaDB to accept or refuse.
_CALLS = {
    "next_day": {2: ("next_day", "")},
    "initcap": {1: ("initcap", "")},
    "regexp_like": {2: ("regexp_like", ", NULL"), 3: ("regexp_like", "")},
    "regexp_count": {2: ("regexp_count", "")},
    "regexp_substr": {3: ("regexp_substr", ", 1"), 4: ("regexp_substr", "")},
    "bitand": {2: ("bitand", "")},
    "translate": {3: ("translate", "")},
    "to_date": {1: ("to_date1", "")},
    "to_timestamp": {2: ("to_timestamp", "")},
    "to_timestamp_tz": {2: ("to_timestamp_tz", "")},
    "rtrim": {2: ("rtrim_set", "")},
    "ltrim": {2: ("ltrim_set", "")},
    "remainder": {2: ("remainder", "")},
    "to_clob": {1: ("to_clob", "")},
    "bfilename": {2: ("bfilename", "")},
    "to_nclob": {1: ("to_clob", "")},
    "vsize": {1: ("vsize", "")},
    "ora_hash": {1: ("ora_hash", ", NULL"), 2: ("ora_hash", "")},
    # DATABASE() inside a stored function is the function's own database,
    # so the caller's goes in as an argument.
    "sys_context": {2: ("sys_context", ", %(current_schema)s")},
    "sqlingpl_session_user": {0: ("sqlingpl_session_user", "")},
    "instr": {3: ("instr", ", 1"), 4: ("instr", "")},
    "to_char": {1: ("to_char", ", NULL"), 2: ("to_char", "")},
    "add_months": {2: ("add_months", "")},
    # BAR_CHART's defaults, and whether a symbol was given (omitted: the
    # block characters; NULL: an error).  A BOOLEAN is a number here, so
    # BAR_CHART(TRUE) takes a number's defaults.
    # DATEDIFF / DATEADD (modern_sql writes them under our names: MariaDB has
    # a DATEDIFF of its own) and the 23.9 UUID functions
    "sqlingpl_datediff": {3: ("sqlingpl_datediff", "")},
    "sqlingpl_dateadd": {3: ("sqlingpl_dateadd", "")},
    "is_uuid": {1: ("is_uuid", "")},
    "uuid_to_raw": {1: ("uuid_to_raw", "")},
    "raw_to_uuid": {1: ("raw_to_uuid", "")},
    "bar_chart": {1: ("bar_chart", ", 100, 0, 10, NULL, 0"), 2: ("bar_chart", ", 0, 10, NULL, 0"),
                  3: ("bar_chart", ", 10, NULL, 0"), 4: ("bar_chart", ", NULL, 0"),
                  5: ("bar_chart", ", 1")},
    "last_day": {1: ("last_day", "")},
    # Oracle truncates a fractional width; MariaDB's own rounds (LPAD('ab', 2.7) was '*ab')
    "lpad": {2: ("lpad", ", ' '"), 3: ("lpad", "")},
    "rpad": {2: ("rpad", ", ' '"), 3: ("rpad", "")},
    "utl_raw_cast_to_raw": {1: ("utl_raw_cast_to_raw", "")},
    "trunc_date": {1: ("trunc_date", ", 'DD'"), 2: ("trunc_date", "")},
    "round_date": {1: ("round_date", ", 'DD'"), 2: ("round_date", "")},
}

_CALL_HEAD = re.compile(
    r"(?<![\w.$#\"`])(" + "|".join(sorted(_CALLS, key=len, reverse=True))
    + r"|trunc|string_agg|ceil|floor)\s*\(", re.IGNORECASE)

_NUMBER_LITERAL = re.compile(r"^\s*[-+]?\d+(\.\d+)?\s*$")


def rewrite_calls(sql, rewritten=None, current_schema="DATABASE()"):
    """Point Oracle function calls MariaDB lacks at their stored versions.

    Works inside out: arguments are rewritten first, so a call nested in
    another call's argument list is handled as well.  ``rewritten``, when
    given, collects ``(new text, original text)`` for each call changed --
    the server labels an unaliased column with its text, and the labels
    are put back from these (see restore_labels).
    """
    if not _CALL_HEAD.search(sql):
        return sql
    out = []
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch in "'\"`":
            end = _skip_quoted(sql, i)
            out.append(sql[i:end])
            i = end
            continue
        m = _CALL_HEAD.match(sql, i)
        if m is None or (i and (sql[i - 1].isalnum() or sql[i - 1] in "_.$#")):
            out.append(ch)
            i += 1
            continue
        open_at = m.end() - 1
        close = _close_paren(sql, open_at)
        if close < 0:
            out.append(ch)
            i += 1
            continue
        name = m.group(1).lower()
        inner = rewrite_calls(sql[open_at + 1:close], rewritten, current_schema)
        args = _split_args(inner)
        replacement = _rewrite_one_call(name, m.group(1), inner, args, current_schema)
        if rewritten is not None and replacement != sql[i:close + 1]:
            rewritten.append((replacement, sql[i:close + 1]))
        out.append(replacement)
        i = close + 1
    return "".join(out)


_ORDER_BY = re.compile(r"\bORDER\s+BY\b", re.IGNORECASE)


def _rewrite_string_agg(spelled, inner, args):
    """The engine turns LISTAGG(x, sep) WITHIN GROUP (ORDER BY y) into
    string_agg(x, sep ORDER BY y); MariaDB's is GROUP_CONCAT."""
    if len(args) != 2:
        return "%s(%s)" % (spelled, inner)
    separator, ordering = args[1], ""
    m = _ORDER_BY.search(separator)
    if m is not None:
        separator, ordering = separator[:m.start()], " " + separator[m.start():].strip()
    return "GROUP_CONCAT(%s%s SEPARATOR %s)" % (
        args[0].strip(), ordering, separator.strip())


def _rewrite_one_call(name, spelled, inner, args, current_schema="DATABASE()"):
    if name == "trunc":
        return _rewrite_trunc(spelled, inner, args)
    if name == "string_agg":
        return _rewrite_string_agg(spelled, inner, args)
    if name in ("ceil", "floor"):
        # CEIL / FLOOR of a date (23ai) -- where the argument is plainly one; a
        # DATE column still reaches MariaDB's own, numeric, CEIL
        if len(args) == 1 and _is_date_call(args[0]):
            if name == "floor":
                return "%s.trunc_date(%s, 'DD')" % (SYSTEM, inner)
            return "%s.ceil_date(%s)" % (SYSTEM, inner)
        return "%s(%s)" % (spelled, inner)
    target = _CALLS[name].get(len(args))
    if target is None:
        return "%s(%s)" % (spelled, inner)
    function, padding = target
    return "%s.%s(%s%s)" % (SYSTEM, function, inner,
                            padding % {"current_schema": current_schema})


# An argument that is plainly a date: one of these calls, whole.
_DATE_CALL = re.compile(
    r"^\s*(?:SYSDATE(?:\s*\(\s*\))?|SYSTIMESTAMP|CURRENT_DATE"
    r"|CURRENT_TIMESTAMP(?:\s*\(\s*\d*\s*\))?"
    r"|(?:DATE|TIMESTAMP)\s*'[^']*'\s*$"
    r"|(?:TO_DATE|TO_TIMESTAMP|(?:sqlingpl_sys\.)?(?:LAST_DAY|ADD_MONTHS|next_day))\s*\()",
    re.IGNORECASE)


def _is_date_call(arg):
    m = _DATE_CALL.match(arg)
    if m is None:
        return False
    if not m.group(0).rstrip().endswith("("):
        return arg[m.end():].strip() == ""
    close = _close_paren(arg, m.end() - 1)
    return close >= 0 and arg[close + 1:].strip() == ""


def _rewrite_trunc(spelled, inner, args):
    """TRUNC in Oracle mode is for dates only: of a number it is NULL, or an
    error wherever strict mode applies (a write, a stored function).

    A second argument that is a quoted string is a date format, and a first
    that is plainly a date (SYSDATE, TO_DATE(...)) is one too: MariaDB's own
    TRUNC.  A numeric literal for the places, or a number to truncate, means
    TRUNCATE.  Anything else could be either -- a column, a variable -- and
    goes to sqlingpl_sys.trunc_any, which looks at the value it is given.
    """
    if len(args) not in (1, 2):
        return "%s(%s)" % (spelled, inner)
    first = args[0]
    second = args[1].strip() if len(args) == 2 else None
    if second is not None and second.startswith("'") or \
            second is None and _is_date_call(first):
        return "%s(%s)" % (spelled, inner)
    if second is not None and _NUMBER_LITERAL.match(second) or \
            second is None and _NUMBER_LITERAL.match(first):
        return "TRUNCATE(%s, %s)" % (first.strip(), second or "0")
    return "%s.trunc_any(%s, %s)" % (SYSTEM, first.strip(), second or "NULL")


# ---------------------------------------------------------------------------
# Column types
# ---------------------------------------------------------------------------

def _float_type(match):
    bits = int(match.group(1))
    return "FLOAT" if bits <= 24 else "DOUBLE"


def _timestamp_type(match):
    # Oracle keeps up to nine fraction digits; DATETIME stops at six
    precision = match.group(1)
    return "DATETIME(%d)" % (min(int(precision), 6) if precision is not None else 6)


# Bare NUMBER: Oracle keeps up to 38 significant digits at any scale.  The
# widest MariaDB DECIMAL holds 35 before the point and 30 after, which
# covers what real schemas store; fetched values lose the padding zeros.
BARE_NUMBER = "DECIMAL(65,30)"

_DDL_TYPES = [
    (re.compile(r"\bNVARCHAR2\s*\(", re.IGNORECASE), "VARCHAR("),
    (re.compile(r"\bNVARCHAR2\b", re.IGNORECASE), "VARCHAR(4000)"),
    (re.compile(r"\bNUMBER\b(?!\s*\()", re.IGNORECASE), BARE_NUMBER),
    (re.compile(r"\bNCLOB\b", re.IGNORECASE), "LONGTEXT"),
    (re.compile(r"\bLONG\s+RAW\b", re.IGNORECASE), "LONGBLOB"),
    (re.compile(r"\bBFILE\b", re.IGNORECASE), "VARCHAR(8001)"),     # DIRECTORY/file (BFILENAME)
    (re.compile(r"\bXMLTYPE\b(?!\s*\()(?!\s+(?:COLUMN\s+)?\S+\s+STORE\b)", re.IGNORECASE), "LONGTEXT"),
    (re.compile(r"\bBINARY_DOUBLE\b", re.IGNORECASE), "DOUBLE"),
    (re.compile(r"\bBINARY_FLOAT\b", re.IGNORECASE), "FLOAT"),
    (re.compile(r"\bFLOAT\s*\(\s*(\d+)\s*\)", re.IGNORECASE), _float_type),
    (re.compile(r"\b(?:PLS|BINARY)_INTEGER\b", re.IGNORECASE), "INT"),
    (re.compile(r"\bROWID\b", re.IGNORECASE), "VARCHAR(64)"),
    # a logical rowid (an index-organized table's) runs to 4000 bytes
    (re.compile(r"\bUROWID\b(?:\s*\(\s*\d+\s*\))?", re.IGNORECASE), "VARCHAR(4000)"),
    # TIMESTAMP is 1970..2038 in MariaDB and updates itself on some
    # versions; DATETIME is the type that behaves like Oracle's TIMESTAMP.
    # (applied to a column's type only: see _type_spans)
    (re.compile(r"\bTIMESTAMP\b(?:\s*\(\s*(\d+)\s*\))?"
                r"(?:\s+WITH\s+(?:LOCAL\s+)?TIME\s+ZONE)?",
                re.IGNORECASE), _timestamp_type),
]

# CAST(x AS NUMBER) / AS CLOB are refused in Oracle mode outside DDL too.
_CAST_TYPES = [
    (re.compile(r"(\bAS\s+)NUMBER\s*\(\s*(\d+)\s*\)", re.IGNORECASE),
     r"\1DECIMAL(\2,0)"),
    (re.compile(r"(\bAS\s+)NUMBER\s*\(", re.IGNORECASE), r"\1DECIMAL("),
    (re.compile(r"(\bAS\s+)NUMBER\b", re.IGNORECASE), r"\1" + BARE_NUMBER),
    (re.compile(r"(\bAS\s+)N?CLOB\b", re.IGNORECASE), r"\1CHAR"),
    (re.compile(r"(\bAS\s+)N?VARCHAR2\s*\(", re.IGNORECASE), r"\1VARCHAR("),
    # CAST(x AS VARCHAR) with no length is CHAR here.
    (re.compile(r"(\bCAST\s*\((?:[^()']|'[^']*'|\([^()]*\))*?\bAS\s+)N?VARCHAR2?\b(?!\s*\()",
                re.IGNORECASE), r"\1CHAR"),
]

_CREATE_OR_ALTER_TABLE = re.compile(
    r"^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:GLOBAL\s+)?(?:TEMPORARY\s+)?TABLE"
    r"|ALTER\s+TABLE)\b", re.IGNORECASE)
_BARE_VARCHAR = re.compile(r"\b(VARCHAR|TEXT)\b(?!\s*\()", re.IGNORECASE)
_KEY_LIST = re.compile(r"\b(?:PRIMARY\s+KEY|UNIQUE)\s*\(([^)]*)\)", re.IGNORECASE)

# A key column needs a length, and an InnoDB key is at most 3072 bytes --
# six utf8mb4 columns of 120 characters fit.  The catalog's widest key
# (grants) has six.
_KEY_VARCHAR = "VARCHAR(120)"


def _size_bare_varchars(sql):
    """The interpreter's own tables say VARCHAR with no length, which every
    other engine accepts.  MariaDB needs one: a key column gets a short
    VARCHAR, anything else LONGTEXT."""
    if not _BARE_VARCHAR.search(sql):
        return sql
    keys = set()
    for m in _KEY_LIST.finditer(sql):
        keys.update(part.strip().strip('"`').lower()
                    for part in m.group(1).split(","))
    open_at = sql.find("(")
    close = _close_paren(sql, open_at) if open_at >= 0 else -1
    if close < 0:
        return _sub_outside_quotes(_BARE_VARCHAR, "LONGTEXT", sql)
    items = []
    for item in _split_args(sql[open_at + 1:close]):
        if _BARE_VARCHAR.search(item):
            words = item.split()
            column = words[0].strip('"`').lower() if words else ""
            keyed = column in keys or re.search(
                r"\b(?:PRIMARY\s+KEY|UNIQUE)\b", item, re.IGNORECASE)
            # The type follows the column's name, which may itself be TEXT.
            name = re.match(r"\s*(?:\"[^\"]*\"|`[^`]*`|\S+)", item)
            item = item[:name.end()] + _sub_outside_quotes(
                _BARE_VARCHAR, _KEY_VARCHAR if keyed else "LONGTEXT",
                item[name.end():])
        items.append(item)
    return sql[:open_at + 1] + ",".join(items) + sql[close:]


def rewrite_types(sql):
    for pattern, replacement in _CAST_TYPES:
        if pattern.search(sql):
            sql = _sub_outside_quotes(pattern, replacement, sql)
    if not _CREATE_OR_ALTER_TABLE.match(sql):
        return sql
    # each column's type, and only its type, from the last so offsets hold
    from .ddl_columns import type_spans
    for lo, hi in sorted(type_spans(sql), reverse=True):
        written = sql[lo:hi]
        for pattern, replacement in _DDL_TYPES:
            written = pattern.sub(replacement, written)
        sql = sql[:lo] + written + sql[hi:]
    return _size_bare_varchars(sql)


def oracle_type(column_type):
    """A MariaDB column type as Oracle would name it, for DESCRIBE and for
    %ROWTYPE -- the reverse of rewrite_types."""
    text = (column_type or "").lower().replace(" unsigned", "").strip()
    m = re.match(r"^(\w+)(?:\((\d+)(?:,(\d+))?\))?$", text)
    if m is None:
        return (column_type or "").upper()
    base, size, scale = m.group(1), m.group(2), m.group(3)
    if base == "decimal":
        if (size, scale) == ("65", "30"):
            return "NUMBER"
        if scale in (None, "0"):
            return "NUMBER(%s)" % size
        return "NUMBER(%s,%s)" % (size, scale)
    if base in ("varchar", "nvarchar"):
        return "VARCHAR2(%s)" % size
    if base in ("char", "nchar"):
        return "CHAR(%s)" % (size or 1)
    if base in ("tinyint", "smallint", "mediumint", "int", "integer", "bigint"):
        return "INTEGER"
    if base == "double":
        return "BINARY_DOUBLE"
    if base == "float":
        return "BINARY_FLOAT"
    if base == "datetime":
        return "TIMESTAMP(%s)" % size if size and size != "0" else "DATE"
    if base == "timestamp":
        return "TIMESTAMP(%s)" % size if size else "TIMESTAMP"
    if base == "date":
        return "DATE"
    if base in ("longtext", "mediumtext", "text", "tinytext"):
        return "CLOB"
    if base in ("longblob", "mediumblob", "blob", "tinyblob"):
        return "BLOB"
    if base in ("varbinary", "binary"):
        return "RAW(%s)" % size
    return (column_type or "").upper()


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------

# col->>'$.a' and col->'$.a' are the SQLite / MySQL JSON shorthands the
# engine passes through to SQLite and DuckDB; MariaDB has neither operator.
_JSON_ARROW = re.compile(
    r"((?:[\w$#]+|\"[^\"]+\"|`[^`]+`)(?:\s*\.\s*(?:[\w$#]+|\"[^\"]+\"|`[^`]+`))*)"
    r"\s*(->>?)\s*('(?:[^']|'')*')")


def _json_arrow(match):
    function = "JSON_VALUE" if match.group(2) == "->>" else "JSON_QUERY"
    return "%s(%s, %s)" % (function, match.group(1), match.group(3))


def rewrite_json_arrows(sql):
    if "->" not in sql:
        return sql
    return _JSON_ARROW.sub(_json_arrow, sql)


# ---------------------------------------------------------------------------
# Sequences
# ---------------------------------------------------------------------------

# The engine spells seq.NEXTVAL as (nextval('seq')) -- Postgres's form, and
# what SQLite's and DuckDB's helpers answer to.  MariaDB names the sequence
# bare.  CURRVAL is LASTVAL there.
_SEQUENCE_CALL = re.compile(r"\b(nextval|currval)\s*\(\s*'([^']+)'\s*\)",
                            re.IGNORECASE)


def _sequence_call(match):
    function = "NEXTVAL" if match.group(1).lower() == "nextval" else "LASTVAL"
    return "%s(%s)" % (function, match.group(2))


_SEQUENCE_DDL = re.compile(r"^\s*(?:CREATE|ALTER)\s+(?:OR\s+REPLACE\s+)?SEQUENCE\b",
                           re.IGNORECASE)
_SEQUENCE_BOUND = re.compile(r"\b(MAXVALUE|MINVALUE)\s+(-?\d+)", re.IGNORECASE)
_LONGEST_SEQUENCE = 9223372036854775806


def _sequence_bound(match):
    value = int(match.group(2))
    if -_LONGEST_SEQUENCE - 1 <= value <= _LONGEST_SEQUENCE:
        return match.group(0)
    # Oracle's default bound (28 nines) is past a 64-bit sequence; the
    # server's own limit is the one that applies.
    return "NO" + match.group(1).upper()


def rewrite_sequences(sql):
    if _SEQUENCE_DDL.match(sql):
        # MariaDB spells the NO options as one word: NOCYCLE, not NO CYCLE.
        sql = re.sub(r"\bNO\s+(CYCLE|MINVALUE|MAXVALUE|CACHE)\b", r"NO\1",
                     sql, flags=re.IGNORECASE)
        sql = _SEQUENCE_BOUND.sub(_sequence_bound, sql)
        return re.sub(r"\s+(?:NO)?ORDER\b|\s+(?:NO)?KEEP\b|\s+(?:NO)?SCALE\b"
                      r"|\s+(?:NO)?EXTEND\b|\s+SESSION\b|\s+GLOBAL\b",
                      "", sql, flags=re.IGNORECASE)
    if "val" not in sql.lower():
        return sql
    return _SEQUENCE_CALL.sub(_sequence_call, sql)


# The identity rewrite borrowed from DuckDB puts CREATE SEQUENCE statements
# in front of the CREATE TABLE, separated by semicolons.  The driver sends
# one statement at a time.
_SEQUENCE_PRELUDE = re.compile(
    # with its options (START WITH, MAXVALUE ...): without them only a bare
    # identity was split off, and one with options reached the server as two
    # statements in one -- a syntax error
    r"^\s*(CREATE\s+SEQUENCE\s+IF\s+NOT\s+EXISTS\s+[\w$#.\"]+[^;]*?)\s*;\s*",
    re.IGNORECASE)


def split_prelude(sql):
    statements = []
    while True:
        m = _SEQUENCE_PRELUDE.match(sql)
        if m is None:
            break
        statements.append(m.group(1))
        sql = sql[m.end():]
    statements.append(sql)
    return statements


# DECODE comes from the engine as CASE WHEN (x) IS NOT DISTINCT FROM (y),
# standard SQL that MariaDB spells as its null-safe equals.
_ROUTINE_HEAD = re.compile(
    r"\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE|TRIGGER|PACKAGE)\b",
    re.IGNORECASE)
_NOT_DISTINCT = re.compile(r"\bIS\s+NOT\s+DISTINCT\s+FROM\b", re.IGNORECASE)


_UPDATE_SET = re.compile(r"^\s*UPDATE\s+([\"\w$#.]+(?:\s+(?!SET\b)[\w$#]+)?)\s+SET\s+", re.IGNORECASE)
_FROM_WORD = re.compile(r"\bFROM\b", re.IGNORECASE)
_WHERE_WORD = re.compile(r"\bWHERE\b", re.IGNORECASE)


def rewrite_update_from(sql):
    """23ai's UPDATE t SET ... FROM other WHERE ... as MariaDB's multi-table
    UPDATE: UPDATE t, other SET ... WHERE ..."""
    from .sql_engine import _find_top_level
    head = _UPDATE_SET.match(sql)
    if head is None or "FROM" not in sql.upper():
        return sql
    rest = sql[head.end():]
    froms = list(_find_top_level(_FROM_WORD, rest))
    if not froms:
        return sql
    sets, after = rest[:froms[0][0]], rest[froms[0][1]:]
    wheres = list(_find_top_level(_WHERE_WORD, after))
    sources, tail = (after[:wheres[0][0]], after[wheres[0][0]:]) if wheres else (after, "")
    # with more than one table named, a column set on its own name is ambiguous:
    # it is the updated table's
    from .sql_engine import _split_top_level
    owner = head.group(1).split()[-1]
    assignments = []
    for item in _split_top_level(sets):
        column, equals, value = item.partition("=")
        if equals and "." not in column and "(" not in column:
            item = "%s.%s =%s" % (owner, column.strip(), value)
        assignments.append(item.strip())
    return "UPDATE %s, %s SET %s %s" % (head.group(1), sources.strip(), ", ".join(assignments), tail)


def to_mariadb(sql, rewritten=None, current_schema="DATABASE()"):
    """The last translation step before the text reaches the server."""
    if sql.lstrip()[:6].upper() == "UPDATE":
        sql = rewrite_update_from(sql)
    if "DISTINCT" in sql.upper():
        sql = _sub_outside_quotes(_NOT_DISTINCT, "<=>", sql)
    if not _ROUTINE_HEAD.match(sql):
        # A routine's body is the backend's own text (sqlingpl.native.mariadb),
        # with SIGNAL SQLSTATE and READS SQL DATA where it means them.
        sql = quote_reserved(sql)
    sql = rewrite_sequences(sql)
    sql = rewrite_types(sql)
    sql = rewrite_json_arrows(sql)
    return rewrite_calls(sql, rewritten, current_schema)


_TRUNC_LABEL = re.compile(r"^\s*TRUNC\s*\(", re.IGNORECASE)
_NUMBER_TEXT = re.compile(r"^-?\d+(\.\d+)?$")
_DATETIME_TEXT = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


def restore_labels(columns, rewritten):
    """Column labels as the statement wrote them.  The outermost calls were
    recorded last, so they are put back first."""
    if not rewritten:
        return columns
    restored = []
    for label in columns:
        for new, old in reversed(rewritten):
            if new in label:
                label = label.replace(new, old)
        restored.append(label)
    return restored


def _row_converter(columns, rewritten):
    """A per-row conversion.  TRUNC(x) of unknown kind was sent to
    sqlingpl_sys.trunc_any, which answers in text -- give such a column its
    number, or its date, back."""
    numeric = [i for i, label in enumerate(columns)
               if rewritten and _TRUNC_LABEL.match(label)]

    def convert(row):
        values = [_from_db(v) for v in row]
        for i in numeric:
            if isinstance(values[i], str):
                if _NUMBER_TEXT.match(values[i]):
                    values[i] = Decimal(values[i])
                elif _DATETIME_TEXT.match(values[i]):
                    import datetime
                    values[i] = datetime.datetime.strptime(values[i], "%Y-%m-%d %H:%M:%S")
        return tuple(values)
    return convert


# ---------------------------------------------------------------------------
# MariaDB's reserved words, as Oracle names
# ---------------------------------------------------------------------------

# Reserved in MariaDB, ordinary names in Oracle, and never a keyword in any
# SQL that reaches the server from here: quoted wherever they appear (a table
# LINES, a column USAGE).  A word in call position -- followed by ( -- is
# left alone.
_ALWAYS_QUOTED = {
    "ACCESSIBLE", "DATABASES", "DELAYED", "DISTINCTROW", "DIV", "ENCLOSED",
    "ESCAPED", "FULLTEXT", "GENERAL", "HIGH_PRIORITY", "INFILE", "INOUT",
    "ITERATE", "KEYS", "KILL", "LEAVE", "LINEAR", "LINES", "LOAD",
    "LOW_PRIORITY", "MEDIUMINT", "OPTIMIZE", "OPTIONALLY", "OUTFILE",
    "PURGE", "READ_WRITE", "REQUIRE", "RLIKE", "SCHEMAS", "SENSITIVE",
    "SLOW", "SPATIAL", "SPECIFIC", "SQLEXCEPTION", "SQLWARNING", "SSL",
    "STARTING", "STRAIGHT_JOIN", "TERMINATED", "UNDO", "UNLOCK", "UNSIGNED",
    "USAGE", "UTC_DATE", "UTC_TIME", "UTC_TIMESTAMP", "WRITE", "XOR",
    "YEAR_MONTH", "ZEROFILL", "CHANGE", "MATCH",
}
# Reserved in MariaDB and sometimes a keyword in what is sent (PRIMARY KEY,
# RANGE BETWEEN, READ ONLY, RELEASE SAVEPOINT): quoted only where the text
# shows a name -- next to a dot, as a column in CREATE TABLE, or before a
# comma, a closing bracket or a comparison.
_QUOTED_AS_NAMES = {"KEY", "RANGE", "READ", "RELEASE", "CONDITION", "IGNORE",
                    "FORCE", "SIGNAL", "INTERVAL", "LIMIT", "REPEAT", "RETURN",
                    "OUT", "ANALYZE", "EXPLAIN", "SEPARATOR", "SQLSTATE"}
# IGNORE_SPACE (in SQL_MODE) makes the names of these built-ins reserved: a
# table called MID failed to be created.  Not the ones Oracle code writes bare
# as functions (SYSDATE, SESSION_USER, ...): quoting those would break them.
_QUOTED_AS_NAMES |= {"ADDDATE", "BIT_AND", "BIT_OR", "BIT_XOR", "CAST", "COUNT", "CURTIME",
                     "DATE_ADD", "DATE_SUB", "EXTRACT", "GROUP_CONCAT", "MAX", "MID", "MIN",
                     "NOW", "POSITION", "STD", "STDDEV", "STDDEV_POP", "STDDEV_SAMP", "SUBDATE",
                     "SUBSTR", "SUBSTRING", "SUM", "TRIM", "VARIANCE", "VAR_POP", "VAR_SAMP"}
_RESERVED_WORD = re.compile(
    r"(?<![\w$#\"`])(%s)(?![\w$#\"`])" % "|".join(
        sorted(_ALWAYS_QUOTED | _QUOTED_AS_NAMES, key=len, reverse=True)),
    re.IGNORECASE)


# MariaDB's own statements, which this adapter sends itself and which carry
# no Oracle names: SHOW DATABASES is not a table called DATABASES.
_ADMIN_STATEMENT = re.compile(
    r"^\s*(?:SHOW|USE|SET|FLUSH|KILL|LOAD|OPTIMIZE|ANALYZE|EXPLAIN|DESCRIBE|DESC|"
    r"START|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|LOCK|UNLOCK|PURGE|CHANGE|XA)\b",
    re.IGNORECASE)


def quote_reserved(sql):
    """Oracle names that MariaDB reserves, in double quotes (an identifier
    quote in Oracle mode)."""
    if not _RESERVED_WORD.search(sql) or _ADMIN_STATEMENT.match(sql):
        return sql
    code = _blank_literals(sql)
    column_starts = set()
    if _CREATE_OR_ALTER_TABLE.match(code):
        open_at = code.find("(")
        close = _close_paren(code, open_at) if open_at >= 0 else -1
        if close > 0:
            at = open_at + 1
            for item in _split_args(code[open_at + 1:close]):
                lead = len(item) - len(item.lstrip())
                column_starts.add(at + lead)
                at += len(item) + 1
    edits = []
    for m in _RESERVED_WORD.finditer(code):
        word = m.group(1).upper()
        after = code[m.end():].lstrip()
        before = code[:m.start()].rstrip()
        table_name = re.search(r"\b(?:TABLE|INTO|REFERENCES|ON|FROM|JOIN|UPDATE)$",
                               before, re.IGNORECASE) is not None
        if table_name and after.startswith("(") and re.search(r"\bFROM$", before, re.IGNORECASE):
            # EXTRACT(HOUR FROM CAST(...)), TRIM(BOTH FROM SUBSTR(...)): a call
            # after FROM, not a table -- quoting it made "CAST" a stored function
            table_name = False
        if after.startswith("(") and not table_name:
            continue                         # a call, or KEY (cols)
        if word == "KEY" and re.search(r"\b(?:PRIMARY|FOREIGN|UNIQUE)$", before,
                                       re.IGNORECASE):
            continue
        if word not in _ALWAYS_QUOTED and not table_name:
            named = (before.endswith(".") or after.startswith(".")
                     or m.start() in column_starts
                     or re.match(r"(?:,|\)|=|<|>|!=|$)", after) is not None)
            if not named:
                continue
        edits.append((m.start(), m.end()))
    for start, end in reversed(edits):
        sql = '%s"%s"%s' % (sql[:start], sql[start:end], sql[end:])
    return sql


# ---------------------------------------------------------------------------
# Schema map (sqlingpl.application)
# ---------------------------------------------------------------------------

_ALIAS_AFTER_TABLE = re.compile(
    r"\b(?:FROM|JOIN|UPDATE|INTO)\s+(?:[\w$#\"`]+\s*\.\s*)?[\w$#\"`]+"
    r"\s+(?:AS\s+)?([A-Za-z_][\w$#]*)|,\s*(?:[\w$#\"`]+\s*\.\s*)?[\w$#\"`]+"
    r"\s+(?:AS\s+)?([A-Za-z_][\w$#]*)", re.IGNORECASE)


class SchemaMap:
    """An application instance's schemas: the name the code uses for each
    (PURCH) and the database it is on this server (appco_test__purch).

    MariaDB has one namespace of databases for the whole server, so a copy
    of an application kept beside another gets databases of its own and the
    code's qualifiers are pointed at them (see sqlingpl.application).
    """

    def __init__(self, mapping):
        self.forward = {k.upper(): v for k, v in mapping.items()}
        self.reverse = {v.lower(): k for k, v in self.forward.items()}
        names = sorted(self.forward, key=len, reverse=True)
        self._qualifier = re.compile(
            r'(?<![\w$#."`])(?:"(%s)"|`(%s)`|(%s))(?=\s*\.)'
            % (("|".join(map(re.escape, names)),) * 3), re.IGNORECASE)

    def current_schema_sql(self):
        """SQL for the session's current schema by the code's name for it:
        SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') is SALES, not the
        workspace's database name."""
        cases = " ".join("WHEN '%s' THEN '%s'" % (physical.replace("'", "''"), logical)
                         for physical, logical in sorted(self.reverse.items()))
        return "(CASE DATABASE() %s ELSE DATABASE() END)" % cases

    def physical(self, name):
        """The database a schema name means here (unknown names unchanged)."""
        if not name:
            return name
        return self.forward.get(name.strip('"`').upper(), name)

    def logical(self, name):
        """The schema a database is, by the code's name for it."""
        return self.reverse.get(str(name).lower(), name)

    def table(self, table):
        """``PURCH.EMP`` as ``appco_test__purch.EMP``."""
        schema, dot, bare = str(table).rpartition(".")
        return "%s.%s" % (self.physical(schema), bare) if dot else table

    def apply(self, sql):
        """Every schema qualifier in ``sql`` pointed at its database.  A
        name the statement also uses as a table alias (FROM tbl fa ...
        fa.col) is the alias, and is left alone."""
        if not self._qualifier.search(sql):
            return sql
        code = _blank_literals(sql)
        aliases = {(m.group(1) or m.group(2)).upper()
                   for m in _ALIAS_AFTER_TABLE.finditer(code)
                   if (m.group(1) or m.group(2))}
        edits = []
        for m in self._qualifier.finditer(code):
            name = (m.group(1) or m.group(2) or m.group(3)).upper()
            # Where a table is named (FROM HR.EMP hr) the qualifier is the
            # schema even when the statement's alias is the same word.
            table_position = re.search(
                r"\b(?:FROM|JOIN|UPDATE|INTO|TABLE|REFERENCES|ON\s+TABLE)\s*$",
                code[:m.start()], re.IGNORECASE) is not None
            if m.group(3) and name in aliases and not table_position:
                continue
            edits.append((m.start(), m.end(), self.forward[name]))
        for start, end, physical in reversed(edits):
            sql = sql[:start] + physical + sql[end:]
        return sql


# ---------------------------------------------------------------------------
# Dictionary views
# ---------------------------------------------------------------------------

_FROM_OR_JOIN = re.compile(r"\b(?:FROM|JOIN)\s+", re.IGNORECASE)
_TABLE_NAME = re.compile(r"[A-Za-z_][\w$#]*(?:\s*\.\s*[A-Za-z_][\w$#]*)?")
_NOT_AN_ALIAS = {"WHERE", "JOIN", "ON", "USING", "LEFT", "RIGHT", "INNER", "OUTER",
                 "CROSS", "FULL", "NATURAL", "GROUP", "ORDER", "HAVING", "UNION",
                 "MINUS", "EXCEPT", "INTERSECT", "LIMIT", "OFFSET", "FETCH", "FOR",
                 "CONNECT", "START", "WINDOW", "SET", "VALUES", "SELECT", "WITH"}


def qualify_names(sql, names, catalog):
    """``FROM user_tables`` as ``FROM <catalog>.user_tables``, for each table
    named in ``names`` (upper-case) in FROM or JOIN position, comma lists
    included.  MariaDB has no search path: the dictionary views live in the
    session's catalog database, and an unqualified name finds only the
    current one's tables."""
    if not names or not _FROM_OR_JOIN.search(sql):
        return sql
    code = _blank_literals(sql)
    edits = []                               # (start, end, replacement)
    for m in _FROM_OR_JOIN.finditer(code):
        i = m.end()
        while True:
            while i < len(code) and code[i].isspace():
                i += 1
            if i < len(code) and code[i] == "(":
                close = _close_paren(code, i)
                if close < 0:
                    break
                i = close + 1
            else:
                t = _TABLE_NAME.match(code, i)
                if t is None or (i and code[i - 1] in ".`\""):
                    break
                if "." not in t.group(0) and t.group(0).upper() in names:
                    edits.append((t.start(), t.end(), "%s.%s" % (catalog, t.group(0))))
                i = t.end()
            # An alias, then a comma for another table.
            a = re.match(r"\s+(?:AS\s+)?([A-Za-z_][\w$#]*)", code[i:], re.IGNORECASE)
            if a and a.group(1).upper() not in _NOT_AN_ALIAS:
                i += a.end()
            c = re.match(r"\s*,", code[i:])
            if c is None:
                break
            i += c.end()
    for start, end, replacement in reversed(edits):
        sql = sql[:start] + replacement + sql[end:]
    return sql


# ---------------------------------------------------------------------------
# Numbers joined into text
# ---------------------------------------------------------------------------

_CONCAT_HEAD = re.compile(r"(?<![\w$#.\"`])CONCAT\s*\(", re.IGNORECASE)


# FROM dual / JOIN dual / , dual -- the name alone, not hr.dual or "dual"
_DUAL_REF = re.compile(r"(?<![\w$#.\"`])(\b(?:FROM|JOIN)\s+|,\s*)(DUAL)\b(?![\w$#.\"`])", re.IGNORECASE)
_DUAL_NEEDS_TABLE = re.compile(r"\bDUMMY\b|\bSELECT\s+(?:ALL\s+|DISTINCT\s+)?\*|\.\s*\*|\bDUAL\s*\.",
                               re.IGNORECASE)
_NOT_AN_ALIAS = {"WHERE", "GROUP", "ORDER", "CONNECT", "START", "UNION", "MINUS", "INTERSECT", "EXCEPT",
                 "HAVING", "FETCH", "OFFSET", "LIMIT", "FOR", "INTO", "WINDOW", "JOIN", "LEFT", "RIGHT",
                 "INNER", "OUTER", "CROSS", "FULL", "NATURAL", "ON", "USING", "RETURNING", "LOCK", "PARTITION"}


def qualify_dual(sql, system):
    """DUAL as the real one-row table, where a statement needs one.  MariaDB
    reads an unquoted DUAL as "no table": SELECT 1 FROM dual works, but
    SELECT * FROM dual is "No tables used", DUMMY an unknown column, and
    FROM dual d a syntax error.  Those -- the columns, a *, an alias -- are
    pointed at the DUAL the engine made (_create_dual); the rest keep
    MariaDB's own."""
    if "dual" not in sql.lower():
        return sql
    code = _blank_literals(sql)
    found = [m for m in _DUAL_REF.finditer(code)]
    if not found:
        return sql
    needs = bool(_DUAL_NEEDS_TABLE.search(code))
    out, last = [], 0
    for match in found:
        after = re.match(r"\s+(?:AS\s+)?([A-Za-z_][\w$#]*)", code[match.end():], re.IGNORECASE)
        aliased = after is not None and after.group(1).upper() not in _NOT_AN_ALIAS
        if not (needs or aliased):
            continue
        out.append(sql[last:match.start(2)])
        out.append("%s.dual" % system)
        last = match.end(2)
    if not out:
        return sql
    out.append(sql[last:])
    return "".join(out)


def _blank_literals(sql):
    """``sql`` with each quoted string's contents blanked, the same length,
    so positions found in it are positions in ``sql``."""
    out, i = [], 0
    while i < len(sql):
        if sql[i] == "'":
            end = _skip_quoted(sql, i)
            out.append("'" + " " * max(end - i - 2, 0) + ("'" if end - i >= 2 else ""))
            i = end
            continue
        out.append(sql[i])
        i += 1
    return "".join(out)


def _strip_literals(sql):
    """``sql`` with each quoted string emptied, so a scan of its words does
    not find them inside text."""
    out, i = [], 0
    while i < len(sql):
        if sql[i] == "'":
            end = _skip_quoted(sql, i)
            out.append("''")
            i = end
            continue
        out.append(sql[i])
        i += 1
    return "".join(out)


def wrap_number_concat(sql, is_number):
    """CONCAT(a, b, ...) with each argument ``is_number(text)`` says is a
    number put through TO_CHAR.  MariaDB writes a DECIMAL into text with
    every place it has (500.00); Oracle writes 500.  The engine turns || into
    CONCAT, so this is where both meet."""
    if not _CONCAT_HEAD.search(sql):
        return sql
    out, i = [], 0
    while i < len(sql):
        if sql[i] in "'\"`":
            end = _skip_quoted(sql, i)
            out.append(sql[i:end])
            i = end
            continue
        m = _CONCAT_HEAD.match(sql, i)
        if m is None or (i and (sql[i - 1].isalnum() or sql[i - 1] in "_.$#")):
            out.append(sql[i])
            i += 1
            continue
        close = _close_paren(sql, m.end() - 1)
        if close < 0:
            out.append(sql[i])
            i += 1
            continue
        args = []
        for arg in _split_args(sql[m.end():close]):
            arg = wrap_number_concat(arg, is_number)
            args.append("TO_CHAR(%s)" % arg.strip() if is_number(arg.strip()) else arg)
        out.append("%s%s)" % (sql[i:m.end()], ",".join(args)))
        i = close + 1
    return "".join(out)


# ---------------------------------------------------------------------------
# UPDATE ... RETURNING
# ---------------------------------------------------------------------------

_UPDATE_HEAD = re.compile(
    r"^\s*UPDATE\s+((?:`[^`]+`|\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:`[^`]+`|\"[^\"]+\"|[\w$#]+))?)"
    r"(?:\s+(?:AS\s+)?(?!SET\b)([\w$#]+))?\s+SET\b",
    re.IGNORECASE)


def _top_level_keyword(sql, word, start=0):
    """Position of ``word`` outside quotes and parentheses, or -1."""
    pattern = re.compile(r"\b%s\b" % word, re.IGNORECASE)
    depth, i = 0, start
    while i < len(sql):
        ch = sql[i]
        if ch in "'\"`":
            i = _skip_quoted(sql, i)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and pattern.match(sql, i) and (
                i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] in "_$#")):
            return i
        i += 1
    return -1


def _count_binds(sql):
    n, i = 0, 0
    while i < len(sql):
        if sql[i] in "'\"`":
            i = _skip_quoted(sql, i)
            continue
        if sql[i] == "?":
            n += 1
        i += 1
    return n


def set_assignments(update):
    """``{column: (expression, bind count before it, binds in it)}`` from an
    UPDATE's SET list, column names lower-cased and unqualified."""
    head = _UPDATE_HEAD.match(update)
    if head is None:
        return {}
    where_at = _top_level_keyword(update, "WHERE", head.end())
    set_list = update[head.end():where_at if where_at >= 0 else len(update)]
    out, before = {}, _count_binds(update[:head.end()])
    for item in _split_args(set_list):
        column, eq, expression = item.partition("=")
        if not eq:
            return {}                       # (a, b) = (SELECT ...): not taken apart
        name = column.strip().split(".")[-1].strip('"`').lower()
        binds = _count_binds(expression)
        out[name] = (expression.strip(), before, binds)
        before += binds
    return out


def split_update_returning(sql):
    """``(table, alias, update, where, returning)`` for an UPDATE with a
    RETURNING clause, else None.  ``update`` is the statement without the
    clause; ``where`` is the WHERE condition or ""."""
    head = _UPDATE_HEAD.match(sql)
    if head is None:
        return None
    at = _top_level_keyword(sql, "RETURNING", head.end())
    if at < 0:
        return None
    update, returning = sql[:at].rstrip(), sql[at + len("RETURNING"):].strip()
    # RETURNING a, b INTO :x, :y -- the INTO half is the interpreter's.
    into = _top_level_keyword(returning, "INTO")
    if into >= 0:
        returning = returning[:into].strip()
    where_at = _top_level_keyword(update, "WHERE", head.end())
    where = update[where_at + len("WHERE"):].strip() if where_at >= 0 else ""
    return head.group(1), head.group(2), update, where, returning


# ---------------------------------------------------------------------------
# Driver wrapper
# ---------------------------------------------------------------------------

def _from_db(value):
    """A driver value as the interpreter keeps it.  DECIMAL(65,30) comes
    back padded with thirty zeros; drop them, so 12.5 reads as 12.5."""
    from .sql_engine import _from_db as generic
    value = generic(value)
    if isinstance(value, Decimal) and value.is_finite():
        if value == value.to_integral_value():
            # not quantize: that stops at the context's 28 digits (1e300 from a
            # DOUBLE, or 10**30 in a DECIMAL(65,30), raised InvalidOperation)
            return value.to_integral_value()
        return value.normalize()
    return value


class _Connection:
    """pymysql behind the small connection surface the engine uses.

    The engine calls ``connection.execute(sql, params)`` with ``?``
    placeholders, the sqlite3 / psycopg shape; pymysql has cursors only,
    and formats with ``%s``.
    """

    def __init__(self, raw):
        self.raw = raw
        # (catalog database, upper-case view names): set by the adapter once
        # the dictionary exists, so FROM user_tables finds it (qualify_names).
        self.dictionary = None
        # An application instance's SchemaMap, or None (see SchemaMap).
        self.schema_map = None

    def execute(self, sql, params=None):
        params = list(params) if params else None
        cursor = self.raw.cursor()
        rewritten = []
        if self.schema_map is not None:
            sql = self.schema_map.apply(sql)
        if self.dictionary is not None:
            sql = qualify_names(sql, self.dictionary[1], self.dictionary[0])
            sql = qualify_dual(sql, self.dictionary[0])
        current = (self.schema_map.current_schema_sql() if self.schema_map is not None
                   else "DATABASE()")
        for statement in split_prelude(sql):
            text = PostgresAdapter._translate_placeholders(
                to_mariadb(statement, rewritten, current), params is not None)
            cursor.execute(text, params)
        cursor.sqlingpl_rewritten = rewritten
        return cursor

    def executemany(self, sql, rows):
        if self.schema_map is not None:
            sql = self.schema_map.apply(sql)
        cursor = self.raw.cursor()
        text = PostgresAdapter._translate_placeholders(to_mariadb(sql), True)
        cursor.executemany(text, [list(r) for r in rows])
        return cursor

    def cursor(self):
        return self.raw.cursor()

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()

    @property
    def in_transaction(self):
        # SERVER_STATUS_IN_TRANS is bit 0 of the status the server reports.
        return bool(getattr(self.raw, "server_status", 0) & 1)


# ---------------------------------------------------------------------------
# Stored functions
# ---------------------------------------------------------------------------

# Written in MariaDB's own dialect (installed with sql_mode cleared), not in
# its Oracle one: the default dialect is the documented one.  Each is
# (name, parameters, returns, characteristics, body).

# Names the stored date functions spell out (date_text, spell3).
def _sql_list(words):
    return ", ".join("'%s'" % w for w in words)


_ONES = _sql_list(["ZERO", "ONE", "TWO", "THREE", "FOUR", "FIVE", "SIX", "SEVEN", "EIGHT", "NINE",
                   "TEN", "ELEVEN", "TWELVE", "THIRTEEN", "FOURTEEN", "FIFTEEN", "SIXTEEN",
                   "SEVENTEEN", "EIGHTEEN", "NINETEEN"])
_TENS = _sql_list(["", "", "TWENTY", "THIRTY", "FORTY", "FIFTY", "SIXTY", "SEVENTY", "EIGHTY",
                   "NINETY"])
_MONTHS = _sql_list(["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST",
                     "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"])
_DAYS = _sql_list(["SUNDAY", "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"])
_ROMAN = _sql_list(["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII"])

_FUNCTIONS = [
    ("sqlingpl_session_user", "", "VARCHAR(128)", "NOT DETERMINISTIC",
     "RETURN UPPER(COALESCE(@sqlingpl_session_user, 'WEB_USER'))"),

    ("sys_context", "ns VARCHAR(64), attr VARCHAR(64), db VARCHAR(64)",
     "VARCHAR(255)",
     "NOT DETERMINISTIC",
     "RETURN CASE WHEN UPPER(ns) = 'USERENV' THEN CASE UPPER(attr) "
     " WHEN 'SESSION_USER' THEN UPPER(COALESCE(@sqlingpl_session_user, "
     "   SUBSTRING_INDEX(CURRENT_USER(), '@', 1))) "
     " WHEN 'CURRENT_USER' THEN UPPER(COALESCE(@sqlingpl_session_user, "
     "   SUBSTRING_INDEX(CURRENT_USER(), '@', 1))) "
     " WHEN 'CURRENT_SCHEMA' THEN UPPER(db) "
     " WHEN 'SESSION_SCHEMA' THEN UPPER(db) "
     " WHEN 'DB_NAME' THEN UPPER(db) "
     " WHEN 'DB_UNIQUE_NAME' THEN UPPER(db) "
     " WHEN 'SERVER_HOST' THEN @@hostname "
     " WHEN 'LANGUAGE' THEN 'AMERICAN_AMERICA.AL32UTF8' "
     " ELSE NULL END ELSE NULL END"),

    # VALIDATE_CONVERSION and DEFAULT ... ON CONVERSION ERROR (sql_engine.
    # rewrite_conversion_errors).  MariaDB's TO_NUMBER and TO_DATE give NULL with a
    # warning for what they cannot read, and some callers (TO_CHAR around them) turn
    # the warning into an error: the handler keeps it in here.
    ("sqlingpl_valid_number", "s VARCHAR(4000), f VARCHAR(255)", "INT", "DETERMINISTIC",
     "BEGIN DECLARE n DOUBLE; "
     "DECLARE EXIT HANDLER FOR SQLWARNING, SQLEXCEPTION RETURN 0; "
     "IF s IS NULL OR TRIM(s) = '' THEN RETURN 1; END IF; "
     "IF f IS NULL THEN SET n = TO_NUMBER(TRIM(s)); ELSE SET n = TO_NUMBER(TRIM(s), f); END IF; "
     "RETURN n IS NOT NULL; END"),
    ("sqlingpl_valid_date", "s VARCHAR(4000), f VARCHAR(255)", "INT", "DETERMINISTIC",
     "BEGIN DECLARE d DATETIME(6); "
     "DECLARE EXIT HANDLER FOR SQLWARNING, SQLEXCEPTION RETURN 0; "
     "IF s IS NULL OR TRIM(s) = '' THEN RETURN 1; END IF; "
     "IF f IS NULL THEN SET d = CAST(s AS DATETIME(6)); ELSE SET d = TO_DATE(s, f); END IF; "
     "RETURN d IS NOT NULL; END"),

    # Oracle numbers days 1=Sunday..7=Saturday, as DAYOFWEEK does; the
    # answer is strictly after d.
    ("next_day", "d DATETIME, day VARCHAR(20)", "DATETIME", "DETERMINISTIC",
     "RETURN d + INTERVAL (((CASE UPPER(LEFT(TRIM(day), 3)) "
     " WHEN 'SUN' THEN 1 WHEN 'MON' THEN 2 WHEN 'TUE' THEN 3 "
     " WHEN 'WED' THEN 4 WHEN 'THU' THEN 5 WHEN 'FRI' THEN 6 "
     " WHEN 'SAT' THEN 7 ELSE CAST(day AS INT) END) "
     " - DAYOFWEEK(d) + 6) % 7 + 1) DAY"),

    ("initcap", "s LONGTEXT", "LONGTEXT", "DETERMINISTIC",
     "BEGIN DECLARE i INT DEFAULT 1; DECLARE r LONGTEXT DEFAULT ''; "
     " DECLARE word INT DEFAULT 0; DECLARE c VARCHAR(1); "
     " IF s IS NULL THEN RETURN NULL; END IF; "
     " WHILE i <= CHAR_LENGTH(s) DO "
     "  SET c = SUBSTRING(s, i, 1); "
     "  SET r = CONCAT(r, IF(word, LOWER(c), UPPER(c))); "
     "  SET word = c REGEXP '^[[:alnum:]]$'; "
     "  SET i = i + 1; "
     " END WHILE; RETURN r; END"),

    ("translate", "s LONGTEXT, src LONGTEXT, dst LONGTEXT", "LONGTEXT",
     "DETERMINISTIC",
     "BEGIN DECLARE i INT DEFAULT 1; DECLARE r LONGTEXT DEFAULT ''; "
     " DECLARE p INT; DECLARE c VARCHAR(1); "
     " IF s IS NULL OR src IS NULL THEN RETURN NULL; END IF; "
     " SET dst = COALESCE(dst, ''); "
     " WHILE i <= CHAR_LENGTH(s) DO "
     "  SET c = SUBSTRING(s, i, 1); "
     "  SET p = LOCATE(c COLLATE utf8mb4_bin, src); "
     "  IF p = 0 THEN SET r = CONCAT(r, c); "
     "  ELSEIF p <= CHAR_LENGTH(dst) THEN SET r = CONCAT(r, SUBSTRING(dst, p, 1)); "
     "  END IF; "
     "  SET i = i + 1; "
     " END WHILE; RETURN r; END"),

    # Oracle's RTRIM / LTRIM with a set: every character in it comes off
    # that end (MariaDB's take one argument).
    ("rtrim_set", "s LONGTEXT, chars LONGTEXT", "LONGTEXT", "DETERMINISTIC",
     "BEGIN DECLARE n INT; "
     " IF s IS NULL OR chars IS NULL THEN RETURN NULL; END IF; "
     " SET n = CHAR_LENGTH(s); "
     " WHILE n > 0 AND LOCATE(SUBSTRING(s, n, 1) COLLATE utf8mb4_bin, chars) > 0 DO SET n = n - 1; END WHILE; "
     " RETURN IF(n = 0, NULL, LEFT(s, n)); END"),

    ("ltrim_set", "s LONGTEXT, chars LONGTEXT", "LONGTEXT", "DETERMINISTIC",
     "BEGIN DECLARE i INT DEFAULT 1; "
     " IF s IS NULL OR chars IS NULL THEN RETURN NULL; END IF; "
     " WHILE i <= CHAR_LENGTH(s) AND LOCATE(SUBSTRING(s, i, 1) COLLATE utf8mb4_bin, chars) > 0 DO SET i = i + 1; END WHILE; "
     " RETURN IF(i > CHAR_LENGTH(s), NULL, SUBSTRING(s, i)); END"),

    # TO_DATE(s) with no format: the session's default (ISO here); MariaDB's
    # own TO_DATE takes exactly two arguments.
    ("to_date1", "s VARCHAR(4000)", "DATETIME(6)", "DETERMINISTIC",
     "RETURN CAST(s AS DATETIME(6))"),

    # TO_TIMESTAMP is TO_DATE here: MariaDB's reads FF, keeping six digits.
    # TO_TIMESTAMP_TZ drops the zone (TZH:TZM / TZR) from the value and the
    # mask: a DATETIME has none, so it holds the local date and time.
    ("to_timestamp", "s VARCHAR(4000), f VARCHAR(4000)", "DATETIME(6)", "DETERMINISTIC",
     "RETURN TO_DATE(s, f)"),
    ("to_timestamp_tz", "s VARCHAR(4000), f VARCHAR(4000)", "DATETIME(6)", "DETERMINISTIC",
     "BEGIN DECLARE v VARCHAR(4000) DEFAULT s; DECLARE m VARCHAR(4000) DEFAULT f; "
     " IF s IS NULL OR f IS NULL THEN RETURN NULL; END IF; "
     " IF m REGEXP '(?i)TZ[HR]' THEN "
     "  SET v = REGEXP_REPLACE(v, '[[:space:]]*([+-][0-9]{1,2}(:[0-9]{2})?"
     "|[A-Za-z][A-Za-z0-9_/+-]*([[:space:]]+[A-Z]{3,5})?)[[:space:]]*$', ''); "
     "  SET m = REGEXP_REPLACE(m, '(?i)[[:space:]]*(TZH([[:space:]]*:[[:space:]]*TZM)?"
     "|TZR([[:space:]]+TZD)?)[[:space:]]*$', ''); "
     " END IF; "
     " RETURN TO_DATE(v, m); END"),

    ("bitand", "a BIGINT, b BIGINT", "BIGINT", "DETERMINISTIC",
     "RETURN CAST(a & b AS SIGNED)"),

    # Oracle rounds the quotient half to even here, where MOD truncates.
    ("remainder", "a DECIMAL(65,30), b DECIMAL(65,30)", "DECIMAL(65,30)",
     "DETERMINISTIC",
     "BEGIN DECLARE q DECIMAL(65,30); DECLARE n DECIMAL(65,0); "
     " IF a IS NULL OR b IS NULL THEN RETURN NULL; END IF; "
     " SET q = a / b; SET n = ROUND(q); "
     " IF ABS(q - TRUNCATE(q, 0)) = 0.5 AND MOD(n, 2) <> 0 THEN "
     "  SET n = n - SIGN(q); END IF; "
     " RETURN a - n * b; END"),

    ("to_clob", "v LONGTEXT", "LONGTEXT", "DETERMINISTIC", "RETURN v"),
    # BFILENAME: a BFILE here is the text DIRECTORY/file
    ("bfilename", "d VARCHAR(4000), f VARCHAR(4000)", "VARCHAR(8001)", "DETERMINISTIC", "RETURN CONCAT(d, '/', f)"),

    ("vsize", "v LONGTEXT", "INT", "DETERMINISTIC", "RETURN OCTET_LENGTH(v)"),

    ("utl_raw_cast_to_raw", "s LONGTEXT", "LONGBLOB", "DETERMINISTIC",
     "RETURN CAST(s AS BINARY)"),

    # Oracle's contract (same input, same bucket), not its numbers, which
    # are undocumented.
    ("ora_hash", "v LONGTEXT, buckets BIGINT", "BIGINT", "DETERMINISTIC",
     "RETURN IF(buckets IS NULL, "
     " CONV(LEFT(MD5(COALESCE(v, '')), 8), 16, 10), "
     " CONV(LEFT(MD5(COALESCE(v, '')), 8), 16, 10) % (buckets + 1))"),

    ("regexp_like", "s LONGTEXT, p LONGTEXT, flags VARCHAR(16)", "INT",
     "DETERMINISTIC",
     "RETURN IF(s IS NULL OR p IS NULL, NULL, "
     " IF(LOCATE('i', COALESCE(flags, '')) > 0, "
     "    s REGEXP CONCAT('(?i)', p), s REGEXP CONCAT('(?-i)', p)))"),

    ("regexp_count", "s LONGTEXT, p LONGTEXT", "INT", "DETERMINISTIC",
     "BEGIN DECLARE n INT DEFAULT 0; DECLARE pos INT; DECLARE m LONGTEXT; "
     " IF s IS NULL OR p IS NULL THEN RETURN NULL; END IF; "
     " LOOP "
     "  SET pos = REGEXP_INSTR(s, p); "
     "  IF pos = 0 THEN RETURN n; END IF; "
     "  SET n = n + 1; "
     "  SET m = REGEXP_SUBSTR(s, p); "
     "  SET s = SUBSTRING(s, pos + GREATEST(CHAR_LENGTH(m), 1)); "
     "  IF s = '' THEN RETURN n; END IF; "
     " END LOOP; END"),

    ("regexp_substr", "s LONGTEXT, p LONGTEXT, start_pos INT, occurrence INT",
     "LONGTEXT", "DETERMINISTIC",
     "BEGIN DECLARE pos INT; DECLARE m LONGTEXT; DECLARE k INT DEFAULT 1; "
     " IF s IS NULL OR p IS NULL THEN RETURN NULL; END IF; "
     " SET s = SUBSTRING(s, GREATEST(start_pos, 1)); "
     " LOOP "
     "  SET pos = REGEXP_INSTR(s, p); "
     "  IF pos = 0 THEN RETURN NULL; END IF; "
     "  SET m = REGEXP_SUBSTR(s, p); "
     "  IF k >= occurrence THEN RETURN m; END IF; "
     "  SET k = k + 1; "
     "  SET s = SUBSTRING(s, pos + GREATEST(CHAR_LENGTH(m), 1)); "
     "  IF s = '' THEN RETURN NULL; END IF; "
     " END LOOP; END"),

    # INSTR(s, sub, start, occurrence): Oracle's 1-based position, 0 when
    # absent; a negative start searches backwards from that far from the end.
    ("instr", "s LONGTEXT, sub LONGTEXT, start_pos INT, occurrence INT", "INT",
     "DETERMINISTIC",
     "BEGIN DECLARE p INT; DECLARE k INT DEFAULT 0; DECLARE i INT; "
     " IF s IS NULL OR sub IS NULL OR start_pos IS NULL THEN RETURN NULL; END IF; "
     " IF occurrence IS NULL OR occurrence < 1 THEN RETURN NULL; END IF; "
     " IF start_pos = 0 THEN RETURN 0; END IF; "
     " IF start_pos > 0 THEN "
     "  SET p = start_pos; "
     "  LOOP "
     "   SET p = LOCATE(sub, s, p); "
     "   IF p = 0 THEN RETURN 0; END IF; "
     "   SET k = k + 1; "
     "   IF k = occurrence THEN RETURN p; END IF; "
     "   SET p = p + 1; "
     "  END LOOP; "
     " END IF; "
     " SET i = CHAR_LENGTH(s) + start_pos + 1; "
     " WHILE i >= 1 DO "
     "  IF SUBSTRING(s, i, CHAR_LENGTH(sub)) = sub THEN "
     "   SET k = k + 1; "
     "   IF k = occurrence THEN RETURN i; END IF; "
     "  END IF; "
     "  SET i = i - 1; "
     " END WHILE; "
     " RETURN 0; END"),

    # TO_CHAR of a date, element by element, as formats.format_date does it:
    # MariaDB's own TO_CHAR knows a handful of Oracle's elements (no D, Q, WW,
    # IW, J, CC, RM, TH, SP, YEAR, DS, DL ...).  Numbers in words come from
    # the spell functions; MariaDB stored functions may not call themselves.
    ("spell3", "n INT", "VARCHAR(100)", "DETERMINISTIC",
     "BEGIN DECLARE out_ VARCHAR(100) DEFAULT ''; DECLARE r INT DEFAULT n MOD 100; "
     " IF n >= 100 THEN SET out_ = CONCAT(ELT(n DIV 100 + 1, " + _ONES + "), ' HUNDRED'); END IF; "
     " IF r > 0 THEN "
     "  SET out_ = CONCAT(out_, IF(out_ = '', '', ' '), IF(r < 20, ELT(r + 1, " + _ONES + "), "
     "   CONCAT(ELT(r DIV 10 + 1, " + _TENS + "), IF(r MOD 10 > 0, CONCAT('-', ELT(r MOD 10 + 1, " + _ONES + ")), '')))); "
     " END IF; "
     " RETURN out_; END"),
    ("spell", "n BIGINT", "VARCHAR(200)", "DETERMINISTIC",
     "BEGIN DECLARE out_ VARCHAR(200) DEFAULT ''; "
     " IF n IS NULL THEN RETURN NULL; END IF; "
     " IF n = 0 THEN RETURN 'ZERO'; END IF; "
     " IF n >= 1000000 THEN SET out_ = CONCAT(sqlingpl_sys.spell3(n DIV 1000000), ' MILLION'); END IF; "
     " IF (n DIV 1000) MOD 1000 > 0 THEN "
     "  SET out_ = CONCAT(out_, IF(out_ = '', '', ' '), sqlingpl_sys.spell3((n DIV 1000) MOD 1000), ' THOUSAND'); "
     " END IF; "
     " IF n MOD 1000 > 0 THEN SET out_ = CONCAT(out_, IF(out_ = '', '', ' '), sqlingpl_sys.spell3(n MOD 1000)); END IF; "
     " RETURN out_; END"),
    ("spell_ordinal", "n BIGINT", "VARCHAR(200)", "DETERMINISTIC",
     "BEGIN DECLARE w VARCHAR(200) DEFAULT sqlingpl_sys.spell(n); DECLARE last VARCHAR(40); "
     " SET last = REGEXP_SUBSTR(w, '[A-Z]+$'); "
     " RETURN CONCAT(LEFT(w, CHAR_LENGTH(w) - CHAR_LENGTH(last)), CASE last "
     "  WHEN 'ONE' THEN 'FIRST' WHEN 'TWO' THEN 'SECOND' WHEN 'THREE' THEN 'THIRD' "
     "  WHEN 'FIVE' THEN 'FIFTH' WHEN 'EIGHT' THEN 'EIGHTH' WHEN 'NINE' THEN 'NINTH' "
     "  WHEN 'TWELVE' THEN 'TWELFTH' "
     "  ELSE IF(RIGHT(last, 1) = 'Y', CONCAT(LEFT(last, CHAR_LENGTH(last) - 1), 'IETH'), CONCAT(last, 'TH')) END); "
     "END"),
    # Every word capitalised, Twenty-One: Oracle's Ddsp and Year.
    ("initcap_words", "s VARCHAR(400)", "VARCHAR(400)", "DETERMINISTIC",
     "BEGIN DECLARE out_ VARCHAR(400) DEFAULT ''; DECLARE i INT DEFAULT 1; DECLARE c VARCHAR(1); "
     " DECLARE up INT DEFAULT 1; "
     " WHILE i <= CHAR_LENGTH(s) DO "
     "  SET c = SUBSTRING(s, i, 1); "
     "  SET out_ = CONCAT(out_, IF(up, UPPER(c), LOWER(c))); "
     "  SET up = NOT (c REGEXP '[A-Za-z]'); SET i = i + 1; "
     " END WHILE; "
     " RETURN out_; END"),
    ("date_text", "d DATETIME(6), fmt VARCHAR(255)", "LONGTEXT", "DETERMINISTIC",
     "BEGIN DECLARE u VARCHAR(255) DEFAULT UPPER(fmt); DECLARE out_ LONGTEXT DEFAULT ''; "
     " DECLARE i INT DEFAULT 1; DECLARE k INT; DECLARE j INT; DECLARE fm INT DEFAULT 0; "
     " DECLARE t VARCHAR(8); DECLARE o VARCHAR(8); DECLARE r LONGTEXT; "
     " DECLARE sfx VARCHAR(4); DECLARE nval BIGINT; DECLARE h12 INT; DECLARE iso INT; "
     " IF d IS NULL THEN RETURN NULL; END IF; "
     " SET h12 = IF(HOUR(d) MOD 12 = 0, 12, HOUR(d) MOD 12); "
     # the ISO year is the year of the week's Thursday
     " SET iso = YEAR(DATE(d) + INTERVAL (3 - WEEKDAY(d)) DAY); "
     " WHILE i <= CHAR_LENGTH(fmt) DO "
     "  IF SUBSTRING(u, i, 2) IN ('FM', 'FX') THEN "
     "   IF SUBSTRING(u, i, 2) = 'FM' THEN SET fm = 1 - fm; END IF; "
     "   SET i = i + 2; "
     "  ELSEIF SUBSTRING(fmt, i, 1) = '\"' THEN "
     "   SET j = LOCATE('\"', fmt, i + 1); IF j = 0 THEN SET j = CHAR_LENGTH(fmt) + 1; END IF; "
     "   SET out_ = CONCAT(out_, SUBSTRING(fmt, i + 1, j - i - 1)); SET i = j + 1; "
     "  ELSE "
     "   SET k = CASE "
     "    WHEN FIND_IN_SET(SUBSTRING(u, i, 5), 'SSSSS,SYYYY,MONTH,SYEAR') THEN 5 "
     "    WHEN FIND_IN_SET(SUBSTRING(u, i, 4), 'YYYY,RRRR,IYYY,HH24,HH12,YEAR,A.M.,P.M.,B.C.,A.D.') THEN 4 "
     "    WHEN FIND_IN_SET(SUBSTRING(u, i, 3), 'DDD,DAY,MON,IYY,YYY,SCC,FF1,FF2,FF3,FF4,FF5,FF6,FF7,FF8,FF9') THEN 3 "
     "    WHEN FIND_IN_SET(SUBSTRING(u, i, 2), 'DY,AM,PM,BC,AD,YY,RR,MM,DD,HH,MI,SS,FF,WW,IW,CC,IY,RM,DS,DL') THEN 2 "
     "    WHEN FIND_IN_SET(SUBSTRING(u, i, 1), 'W,D,J,Q,Y,I') THEN 1 "
     "    ELSE 0 END; "
     "   IF k = 0 THEN "
     "    SET out_ = CONCAT(out_, SUBSTRING(fmt, i, 1)); SET i = i + 1; "
     "   ELSE "
     "    SET t = SUBSTRING(u, i, k); SET o = SUBSTRING(fmt, i, k); SET i = i + k; "
     "    SET r = CASE "
     "     WHEN t IN ('YYYY', 'RRRR') THEN IF(fm, YEAR(d), LPAD(YEAR(d), 4, '0')) "
     "     WHEN t = 'SYYYY' THEN CONCAT(IF(fm, '', ' '), IF(fm, YEAR(d), LPAD(YEAR(d), 4, '0'))) "
     "     WHEN t = 'IYYY' THEN IF(fm, iso, LPAD(iso, 4, '0')) "
     "     WHEN t IN ('IYY', 'IY', 'I') THEN IF(fm, iso MOD POW(10, k), LPAD(iso MOD POW(10, k), k, '0')) "
     "     WHEN t = 'YYY' THEN IF(fm, YEAR(d) MOD 1000, LPAD(YEAR(d) MOD 1000, 3, '0')) "
     "     WHEN t IN ('YY', 'RR') THEN IF(fm, YEAR(d) MOD 100, LPAD(YEAR(d) MOD 100, 2, '0')) "
     "     WHEN t = 'Y' THEN YEAR(d) MOD 10 "
     "     WHEN t IN ('CC', 'SCC') THEN CONCAT(IF(t = 'SCC' AND NOT fm, ' ', ''), "
     "      IF(fm, (YEAR(d) - 1) DIV 100 + 1, LPAD((YEAR(d) - 1) DIV 100 + 1, 2, '0'))) "
     "     WHEN t = 'MM' THEN IF(fm, MONTH(d), LPAD(MONTH(d), 2, '0')) "
     "     WHEN t = 'DD' THEN IF(fm, DAY(d), LPAD(DAY(d), 2, '0')) "
     "     WHEN t = 'DDD' THEN IF(fm, DAYOFYEAR(d), LPAD(DAYOFYEAR(d), 3, '0')) "
     "     WHEN t = 'D' THEN DAYOFWEEK(d) "
     "     WHEN t = 'HH24' THEN IF(fm, HOUR(d), LPAD(HOUR(d), 2, '0')) "
     "     WHEN t IN ('HH', 'HH12') THEN IF(fm, h12, LPAD(h12, 2, '0')) "
     "     WHEN t = 'MI' THEN IF(fm, MINUTE(d), LPAD(MINUTE(d), 2, '0')) "
     "     WHEN t = 'SS' THEN IF(fm, SECOND(d), LPAD(SECOND(d), 2, '0')) "
     "     WHEN t = 'SSSSS' THEN IF(fm, TIME_TO_SEC(TIME(d)) DIV 1, LPAD(TIME_TO_SEC(TIME(d)) DIV 1, 5, '0')) "
     "     WHEN t = 'Q' THEN QUARTER(d) "
     "     WHEN t = 'WW' THEN IF(fm, (DAYOFYEAR(d) - 1) DIV 7 + 1, LPAD((DAYOFYEAR(d) - 1) DIV 7 + 1, 2, '0')) "
     "     WHEN t = 'IW' THEN IF(fm, WEEK(d, 3), LPAD(WEEK(d, 3), 2, '0')) "
     "     WHEN t = 'W' THEN (DAY(d) - 1) DIV 7 + 1 "
     # TO_DAYS counts from year 0, a Julian day from 4712 BC
     "     WHEN t = 'J' THEN TO_DAYS(d) + 1721060 "
     "     ELSE NULL END; "
     "    IF r IS NULL THEN "
     "     SET r = CASE "
     "      WHEN t = 'MON' THEN LEFT(ELT(MONTH(d), " + _MONTHS + "), 3) "
     "      WHEN t = 'MONTH' THEN IF(fm, ELT(MONTH(d), " + _MONTHS + "), RPAD(ELT(MONTH(d), " + _MONTHS + "), 9, ' ')) "
     "      WHEN t = 'DY' THEN LEFT(ELT(DAYOFWEEK(d), " + _DAYS + "), 3) "
     "      WHEN t = 'DAY' THEN IF(fm, ELT(DAYOFWEEK(d), " + _DAYS + "), RPAD(ELT(DAYOFWEEK(d), " + _DAYS + "), 9, ' ')) "
     "      WHEN t IN ('AM', 'PM') THEN IF(HOUR(d) < 12, 'AM', 'PM') "
     "      WHEN t IN ('A.M.', 'P.M.') THEN IF(HOUR(d) < 12, 'A.M.', 'P.M.') "
     "      WHEN t IN ('BC', 'AD') THEN 'AD' "
     "      WHEN t IN ('B.C.', 'A.D.') THEN 'A.D.' "
     "      WHEN t = 'RM' THEN IF(fm, ELT(MONTH(d), " + _ROMAN + "), RPAD(ELT(MONTH(d), " + _ROMAN + "), 4, ' ')) "
     "      WHEN t IN ('YEAR', 'SYEAR') THEN IF(YEAR(d) MOD 100 >= 10 AND YEAR(d) >= 100, "
     "       CONCAT(sqlingpl_sys.spell(YEAR(d) DIV 100), ' ', sqlingpl_sys.spell(YEAR(d) MOD 100)), "
     "       sqlingpl_sys.spell(YEAR(d))) "
     "      WHEN t = 'DS' THEN CONCAT(MONTH(d), '/', DAY(d), '/', LPAD(YEAR(d), 4, '0')) "
     "      WHEN t = 'DL' THEN CONCAT(sqlingpl_sys.initcap_words(ELT(DAYOFWEEK(d), " + _DAYS + ")), ', ', "
     "       sqlingpl_sys.initcap_words(ELT(MONTH(d), " + _MONTHS + ")), ' ', LPAD(DAY(d), 2, '0'), ', ', "
     "       LPAD(YEAR(d), 4, '0')) "
     "      WHEN t LIKE 'FF%' THEN LEFT(LPAD(MICROSECOND(d), 6, '0'), IF(t = 'FF', 6, LEAST(CAST(RIGHT(t, 1) AS SIGNED), 6))) "
     "      ELSE o END; "
     # a name is cased as its element is: MONTH, Month, month; RM by its two letters
     "     IF t IN ('YEAR', 'SYEAR') THEN "
     "      IF CAST(LEFT(o, 2) AS BINARY) = CAST(UPPER(LEFT(o, 2)) AS BINARY) THEN SET r = UPPER(r); "
     "      ELSEIF CAST(LEFT(o, 1) AS BINARY) = CAST(UPPER(LEFT(o, 1)) AS BINARY) THEN SET r = sqlingpl_sys.initcap_words(r); "
     "      ELSE SET r = LOWER(r); END IF; "
     "     ELSEIF t NOT IN ('DS', 'DL') AND t NOT LIKE 'FF%' THEN "
     "      SET o = IF(t = 'RM', LEFT(o, 2), o); "
     "      IF CAST(o AS BINARY) = CAST(UPPER(o) AS BINARY) THEN SET r = UPPER(r); "
     "      ELSEIF CAST(o AS BINARY) = CAST(LOWER(o) AS BINARY) THEN SET r = LOWER(r); "
     "      ELSE SET r = CONCAT(UPPER(LEFT(r, 1)), LOWER(SUBSTRING(r, 2))); END IF; "
     "     END IF; "
     "    ELSE "
     # TH, SP, SPTH / THSP after a number: ordinal, spelled, spelled ordinal
     "     SET sfx = CASE WHEN SUBSTRING(u, i, 4) IN ('SPTH', 'THSP') THEN SUBSTRING(u, i, 4) "
     "                    WHEN SUBSTRING(u, i, 2) IN ('SP', 'TH') THEN SUBSTRING(u, i, 2) ELSE NULL END; "
     "     IF sfx IS NOT NULL THEN "
     "      SET nval = CAST(TRIM(r) AS SIGNED); SET i = i + CHAR_LENGTH(sfx); "
     "      IF sfx = 'TH' THEN "
     "       SET r = CONCAT(r, IF(nval MOD 100 BETWEEN 10 AND 13, 'TH', "
     "        ELT(LEAST(nval MOD 10, 4) + 1, 'TH', 'ST', 'ND', 'RD', 'TH'))); "
     "       IF NOT (CAST(LEFT(o, 2) AS BINARY) = CAST(UPPER(LEFT(o, 2)) AS BINARY)) THEN SET r = LOWER(r); END IF; "
     "      ELSE "
     "       SET r = IF(sfx = 'SP', sqlingpl_sys.spell(nval), sqlingpl_sys.spell_ordinal(nval)); "
     "       IF CAST(LEFT(o, 2) AS BINARY) = CAST(UPPER(LEFT(o, 2)) AS BINARY) THEN SET r = UPPER(r); "
     "       ELSEIF CAST(LEFT(o, 1) AS BINARY) = CAST(UPPER(LEFT(o, 1)) AS BINARY) THEN SET r = sqlingpl_sys.initcap_words(r); "
     "       ELSE SET r = LOWER(r); END IF; "
     "      END IF; "
     "     END IF; "
     "    END IF; "
     "    SET out_ = CONCAT(out_, r); "
     "   END IF; "
     "  END IF; "
     " END WHILE; "
     " RETURN out_; END"),
    # DATEDIFF / DATEADD (Oracle 26ai), the rules of sql_functions._datediff /
    # _dateadd: boundaries crossed, weeks from Sunday; n rounded half away from
    # zero, a month ending on its last day.  Microseconds since year 0 for the
    # time units (TO_SECONDS has no fraction).
    ("sqlingpl_datediff", "unit VARCHAR(20), a DATETIME(6), b DATETIME(6)", "BIGINT", "DETERMINISTIC",
     "BEGIN DECLARE u VARCHAR(20) DEFAULT UPPER(TRIM(unit)); DECLARE ua BIGINT; DECLARE ub BIGINT; "
     " IF unit IS NULL OR a IS NULL OR b IS NULL THEN RETURN NULL; END IF; "
     " IF u NOT IN ('YEAR', 'QUARTER', 'MONTH', 'WEEK', 'DAY', 'HOUR', 'MINUTE', 'SECOND', 'MILLISECOND', 'MICROSECOND', 'NANOSECOND') THEN SIGNAL SQLSTATE '45000' "
     "  SET MESSAGE_TEXT = 'ORA-03410: The time unit for DATEDIFF/TIMESTAMPDIFF or DATEADD is invalid.'; END IF; "
     " SET ua = TO_SECONDS(a) * 1000000 + MICROSECOND(a); SET ub = TO_SECONDS(b) * 1000000 + MICROSECOND(b); "
     " RETURN CASE u "
     "  WHEN 'YEAR' THEN YEAR(b) - YEAR(a) "
     "  WHEN 'QUARTER' THEN (YEAR(b) * 4 + QUARTER(b)) - (YEAR(a) * 4 + QUARTER(a)) "
     "  WHEN 'MONTH' THEN (YEAR(b) * 12 + MONTH(b)) - (YEAR(a) * 12 + MONTH(a)) "
     "  WHEN 'WEEK' THEN ((TO_DAYS(b) - DAYOFWEEK(b)) - (TO_DAYS(a) - DAYOFWEEK(a))) DIV 7 "
     "  WHEN 'DAY' THEN TO_DAYS(b) - TO_DAYS(a) "
     "  WHEN 'HOUR' THEN ub DIV 3600000000 - ua DIV 3600000000 "
     "  WHEN 'MINUTE' THEN ub DIV 60000000 - ua DIV 60000000 "
     "  WHEN 'SECOND' THEN ub DIV 1000000 - ua DIV 1000000 "
     "  WHEN 'MILLISECOND' THEN ub DIV 1000 - ua DIV 1000 "
     "  WHEN 'MICROSECOND' THEN ub - ua "
     "  ELSE (ub - ua) * 1000 END; "
     "END"),
    ("sqlingpl_dateadd", "unit VARCHAR(20), n DECIMAL(65,30), d DATETIME(6)", "DATETIME(6)", "DETERMINISTIC",
     "BEGIN DECLARE u VARCHAR(20) DEFAULT UPPER(TRIM(unit)); DECLARE k BIGINT; "
     " IF unit IS NULL OR n IS NULL OR d IS NULL THEN RETURN NULL; END IF; "
     " IF u NOT IN ('YEAR', 'QUARTER', 'MONTH', 'WEEK', 'DAY', 'HOUR', 'MINUTE', 'SECOND', 'MILLISECOND', 'MICROSECOND', 'NANOSECOND') THEN SIGNAL SQLSTATE '45000' "
     "  SET MESSAGE_TEXT = 'ORA-03410: The time unit for DATEDIFF/TIMESTAMPDIFF or DATEADD is invalid.'; END IF; "
     " SET k = ROUND(n); "
     " RETURN CASE u "
     "  WHEN 'YEAR' THEN d + INTERVAL k YEAR "
     "  WHEN 'QUARTER' THEN d + INTERVAL k QUARTER "
     "  WHEN 'MONTH' THEN d + INTERVAL k MONTH "
     "  WHEN 'WEEK' THEN d + INTERVAL k WEEK "
     "  WHEN 'DAY' THEN d + INTERVAL k DAY "
     "  WHEN 'HOUR' THEN d + INTERVAL k HOUR "
     "  WHEN 'MINUTE' THEN d + INTERVAL k MINUTE "
     "  WHEN 'SECOND' THEN d + INTERVAL k SECOND "
     "  WHEN 'MILLISECOND' THEN d + INTERVAL k * 1000 MICROSECOND "
     "  WHEN 'MICROSECOND' THEN d + INTERVAL k MICROSECOND "
     "  ELSE d + INTERVAL TRUNCATE(k / 1000, 0) MICROSECOND END; "
     "END"),
    # IS_UUID / UUID_TO_RAW / RAW_TO_UUID (Oracle 23.9): sql_functions._uuid_digits
    ("is_uuid", "s VARCHAR(100)", "INT", "DETERMINISTIC",
     "BEGIN DECLARE h VARCHAR(100); "
     " IF s IS NULL THEN RETURN NULL; END IF; "
     " IF NOT (LOWER(s) REGEXP '^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32})$' OR LOWER(s) REGEXP '^[{]([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32})[}]$') THEN RETURN 0; END IF; "
     " SET h = LOWER(REPLACE(REPLACE(REPLACE(s, '{', ''), '}', ''), '-', '')); "
     " RETURN h = REPEAT('0', 32) OR h = REPEAT('f', 32) "
     "  OR (SUBSTRING(h, 13, 1) IN ('4', '5', '7') AND SUBSTRING(h, 17, 1) IN ('8', '9', 'a', 'b')); "
     "END"),
    ("uuid_to_raw", "s VARCHAR(100)", "VARBINARY(16)", "DETERMINISTIC",
     "BEGIN DECLARE msg VARCHAR(200); "
     " IF s IS NULL THEN RETURN NULL; END IF; "
     " IF NOT sqlingpl_sys.is_uuid(s) THEN SET msg = CONCAT('ORA-62432: ', s, ' is not a valid UUID value.'); "
     "  SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = msg; END IF; "
     " RETURN UNHEX(REPLACE(REPLACE(REPLACE(s, '{', ''), '}', ''), '-', '')); "
     "END"),
    ("raw_to_uuid", "r VARBINARY(100)", "VARCHAR(36)", "DETERMINISTIC",
     "BEGIN DECLARE h VARCHAR(200); DECLARE msg VARCHAR(300); "
     " IF r IS NULL THEN RETURN NULL; END IF; "
     " SET h = LOWER(HEX(r)); "
     " IF LENGTH(r) <> 16 OR NOT sqlingpl_sys.is_uuid(h) THEN "
     "  SET msg = CONCAT('ORA-62432: ', UPPER(h), ' is not a valid UUID value.'); "
     "  SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = msg; END IF; "
     " RETURN CONCAT_WS('-', SUBSTRING(h, 1, 8), SUBSTRING(h, 9, 4), SUBSTRING(h, 13, 4), "
     "  SUBSTRING(h, 17, 4), SUBSTRING(h, 21, 12)); "
     "END"),
    # UUID() (23ai): a version 4 UUID as RAW(16), as Oracle's.  MariaDB's own
    # UUID() / SYS_GUID() are version 1, which IS_UUID and RAW_TO_UUID refuse;
    # UUID_v4() is 11.7+ only.  A hash of a version 1 UUID (unique) with the
    # version and variant digits set.
    ("uuid_v4_raw", "", "VARBINARY(16)", "NOT DETERMINISTIC",
     "BEGIN DECLARE h CHAR(32) DEFAULT MD5(CONCAT(UUID(), RAND())); "
     " RETURN UNHEX(CONCAT(SUBSTRING(h, 1, 12), '4', SUBSTRING(h, 14, 3), "
     "  ELT(1 + (CONV(SUBSTRING(h, 17, 1), 16, 10) & 3), '8', '9', 'a', 'b'), SUBSTRING(h, 18))); "
     "END"),
    # CEIL(date) (23ai): the next midnight unless it is one
    ("ceil_date", "d DATETIME(6)", "DATETIME", "DETERMINISTIC",
     "RETURN IF(d = DATE(d), DATE(d), DATE(d) + INTERVAL 1 DAY)"),
    # BAR_CHART (Oracle 26ai): sql_functions._bar_chart is the same rules in
    # Python, checked against Oracle.  The arguments _CALLS fills in give the
    # defaults.  Errors are signalled as their ORA- text (translate_error).
    ("bar_chart", "v DECIMAL(65,30), mx DECIMAL(65,30), mn DECIMAL(65,30), w DECIMAL(65,30), "
     "sym VARCHAR(10) CHARACTER SET utf8mb4, has_sym INT",
     "VARCHAR(4000) CHARACTER SET utf8mb4", "DETERMINISTIC",
     "BEGIN DECLARE units DECIMAL(65,30); DECLARE e DECIMAL(65,30); DECLARE full_ INT; DECLARE part INT; "
     " DECLARE bar VARCHAR(4000) CHARACTER SET utf8mb4; "
     " IF w IS NULL THEN SIGNAL SQLSTATE '45000' "
     "  SET MESSAGE_TEXT = 'ORA-60712: WIDTH value in BAR_CHART cannot be NULL.'; END IF; "
     " IF w < 1 OR w > 1000 THEN SIGNAL SQLSTATE '45000' "
     "  SET MESSAGE_TEXT = 'ORA-60714: WIDTH value in BAR_CHART function not between 1 and 1000.'; END IF; "
     " IF has_sym THEN "
     # a length, not sym = '': MariaDB compares ' ' = '' as true
     "  IF sym IS NULL OR CHAR_LENGTH(sym) = 0 THEN SIGNAL SQLSTATE '45000' "
     "   SET MESSAGE_TEXT = 'ORA-60711: SYMBOL parameter in BAR_CHART function cannot be NULL'; END IF; "
     "  IF TRIM(sym) = '' THEN SIGNAL SQLSTATE '45000' "
     "   SET MESSAGE_TEXT = 'ORA-60713: SYMBOL parameter in BAR_CHART function cannot be an empty string'; END IF; "
     "  IF CHAR_LENGTH(sym) <> 1 THEN SIGNAL SQLSTATE '45000' "
     "   SET MESSAGE_TEXT = 'ORA-60708: SYMBOL parameter in BAR_CHART not a single character'; END IF; "
     " END IF; "
     " IF v IS NULL OR mx IS NULL OR mn IS NULL OR mx <= mn THEN RETURN NULL; END IF; "
     " SET units = GREATEST(0, LEAST(1, (v - mn) / (mx - mn))) * w; "
     " IF has_sym THEN "
     "  SET bar = REPEAT(sym, FLOOR(units + 0.5)); "
     " ELSE "
     # whole blocks, then the rest to the nearest eighth -- none under one eighth
     "  SET full_ = FLOOR(units); SET e = (units - full_) * 8; "
     "  SET part = IF(e >= 1, FLOOR(e + 0.5), 0); "
     "  IF part = 8 THEN SET full_ = full_ + 1; SET part = 0; END IF; "
     "  SET bar = CONCAT(REPEAT(_utf8mb4 X'E29688', full_), "
     "   IF(part > 0, ELT(part, _utf8mb4 X'E2968F', _utf8mb4 X'E2968E', _utf8mb4 X'E2968D', "
     "    _utf8mb4 X'E2968C', _utf8mb4 X'E2968B', _utf8mb4 X'E2968A', _utf8mb4 X'E29689'), '')); "
     " END IF; "
     " RETURN RPAD(bar, GREATEST(CHAR_LENGTH(bar), FLOOR(w)), ' '); "
     "END"),
    # LAST_DAY and ADD_MONTHS keep the time of day, as Oracle's do; ADD_MONTHS
    # also takes a month's last day to the target month's last day (Feb 29 +
    # 1 month is Mar 31), which MariaDB's own does not.
    # LPAD / RPAD: the width truncated, as Oracle's is; 0 or less is NULL.  Not
    # NULLIF(x, ''): MariaDB pads when it compares, so nine spaces equal '' and the
    # Christmas tree lost its indent
    ("lpad", "s LONGTEXT, n DOUBLE, f LONGTEXT", "LONGTEXT", "DETERMINISTIC",
     "RETURN IF(n < 1 OR CHAR_LENGTH(LPAD(s, TRUNCATE(n, 0), f)) = 0, NULL, LPAD(s, TRUNCATE(n, 0), f))"),
    ("rpad", "s LONGTEXT, n DOUBLE, f LONGTEXT", "LONGTEXT", "DETERMINISTIC",
     "RETURN IF(n < 1 OR CHAR_LENGTH(RPAD(s, TRUNCATE(n, 0), f)) = 0, NULL, RPAD(s, TRUNCATE(n, 0), f))"),
    ("last_day", "d DATETIME(6)", "DATETIME", "DETERMINISTIC",
     "RETURN TIMESTAMP(LAST_DAY(d), TIME(d))"),
    ("add_months", "d DATETIME(6), n DECIMAL(20,6)", "DATETIME", "DETERMINISTIC",
     "RETURN IF(DATE(d) = LAST_DAY(d), "
     " TIMESTAMP(LAST_DAY(d + INTERVAL TRUNCATE(n, 0) MONTH), TIME(d)), "
     " d + INTERVAL TRUNCATE(n, 0) MONTH)"),

    # TO_CHAR for both kinds.  A date arrives as its ISO text and goes to
    # date_text; with no format it is YYYY-MM-DD, the session
    # default here (formats.DEFAULT_DATE_FORMAT).  A number with no format
    # is its shortest text.  A number format covers the common models:
    # 9 and 0 digits, D or . and G or , separators, FM, a leading $; the
    # width is the format's plus one for the sign, as Oracle pads it, and
    # a number too wide for the format is all #.
    ("to_char", "v LONGTEXT, fmt VARCHAR(255)", "LONGTEXT", "DETERMINISTIC",
     "BEGIN "
     " DECLARE f VARCHAR(255); DECLARE fm INT DEFAULT 0; "
     " DECLARE dot INT; DECLARE ip VARCHAR(255); DECLARE dp VARCHAR(255); "
     " DECLARE decimals INT DEFAULT 0; DECLARE n DECIMAL(65,30); "
     " DECLARE body LONGTEXT; DECLARE zero_at INT; DECLARE width INT; "
     " DECLARE int_digits INT; "
     " IF v IS NULL THEN RETURN NULL; END IF; "
     " IF v REGEXP '^[0-9]{4}-[0-9]{2}-[0-9]{2}"
     "( [0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?)?$' THEN "
     "  IF fmt IS NULL THEN RETURN LEFT(v, 10); END IF; "
     "  RETURN sqlingpl_sys.date_text(CAST(v AS DATETIME(6)), fmt); "
     " END IF; "
     " IF NOT v REGEXP '^ *[-+]?([0-9]+[.]?[0-9]*|[.][0-9]+)([eE][-+]?[0-9]+)? *$' THEN "
     "  RETURN v; "
     " END IF; "
     " SET n = CAST(v AS DECIMAL(65,30)); "
     " IF fmt IS NULL THEN "
     "  SET body = CAST(n AS CHAR); "
     "  IF LOCATE('.', body) > 0 THEN "
     "   SET body = TRIM(TRAILING '.' FROM TRIM(TRAILING '0' FROM body)); "
     "  END IF; "
     "  RETURN body; "
     " END IF; "
     " SET f = UPPER(fmt); "
     " IF LEFT(f, 2) = 'FM' THEN SET fm = 1; SET f = SUBSTRING(f, 3); END IF; "
     " SET f = REPLACE(f, '$', ''); "
     " SET dot = GREATEST(LOCATE('.', f), LOCATE('D', f)); "
     " IF dot > 0 THEN "
     "  SET ip = LEFT(f, dot - 1); SET dp = SUBSTRING(f, dot + 1); "
     "  SET decimals = CHAR_LENGTH(dp) - CHAR_LENGTH(REPLACE(REPLACE(dp, '9', ''), '0', '')); "
     " ELSE SET ip = f; SET dp = ''; END IF; "
     " SET n = ROUND(n, decimals); "
     " SET int_digits = CHAR_LENGTH(ip) - CHAR_LENGTH(REPLACE(REPLACE(ip, '9', ''), '0', '')); "
     " SET body = FORMAT(ABS(n), decimals, 'en_US'); "
     " IF LOCATE(',', ip) = 0 AND LOCATE('G', ip) = 0 THEN "
     "  SET body = REPLACE(body, ',', ''); END IF; "
     " IF CHAR_LENGTH(REPLACE(SUBSTRING_INDEX(body, '.', 1), ',', '')) > GREATEST(int_digits, 1) "
     "    AND NOT (int_digits = 0 AND ABS(n) < 1) THEN "
     "  RETURN REPEAT('#', CHAR_LENGTH(fmt) + 1 - 2 * fm); END IF; "
     " SET zero_at = LOCATE('0', REPLACE(REPLACE(ip, ',', ''), 'G', '')); "
     " IF zero_at > 0 THEN "
     "  SET body = CONCAT(LPAD(SUBSTRING_INDEX(body, '.', 1), "
     "    GREATEST(int_digits - zero_at + 1, "
     "             CHAR_LENGTH(SUBSTRING_INDEX(body, '.', 1))), '0'), "
     "    IF(LOCATE('.', body) > 0, CONCAT('.', SUBSTRING_INDEX(body, '.', -1)), '')); "
     " ELSEIF ABS(n) < 1 AND LEFT(body, 2) = '0.' THEN "
     "  SET body = SUBSTRING(body, 2); "
     " END IF; "
     " IF LOCATE('$', fmt) > 0 THEN SET body = CONCAT('$', body); END IF; "
     " IF n < 0 THEN SET body = CONCAT('-', body); END IF; "
     " IF fm THEN RETURN body; END IF; "
     " SET width = CHAR_LENGTH(fmt) + 1; "
     " RETURN LPAD(body, GREATEST(width, CHAR_LENGTH(body)), ' '); "
     "END"),

    # TRUNC(x[, n_or_fmt]) where the text does not say which kind x is (see
    # _rewrite_trunc).  A date arrives as its ISO text, a number as digits;
    # the answer is text, which the caller's context converts back.
    ("trunc_any", "v LONGTEXT, arg LONGTEXT", "LONGTEXT", "DETERMINISTIC",
     "BEGIN DECLARE t LONGTEXT; "
     " IF v IS NULL THEN RETURN NULL; END IF; "
     " IF v REGEXP '^[0-9]{4}-[0-9]{2}-[0-9]{2}( [0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?)?$' THEN "
     "  RETURN DATE_FORMAT(sqlingpl_sys.trunc_date(v, COALESCE(arg, 'DD')), "
     "                     '%Y-%m-%d %H:%i:%s'); "
     " END IF; "
     " SET t = CAST(TRUNCATE(CAST(v AS DECIMAL(65,30)), COALESCE(CAST(arg AS INT), 0)) AS CHAR); "
     " IF LOCATE('.', t) > 0 THEN SET t = TRIM(TRAILING '.' FROM TRIM(TRAILING '0' FROM t)); END IF; "
     " RETURN t; END"),

    # The engine's rewrite_round_date turns TRUNC(d, fmt) / ROUND(d, fmt)
    # into these where it can tell the argument is a date.  Every Oracle
    # format, by Oracle's rules (builtins.truncate_date / round_date).
    ("trunc_date", "d DATETIME(6), fmt VARCHAR(16)", "DATETIME", "DETERMINISTIC",
     "BEGIN DECLARE f VARCHAR(16) DEFAULT UPPER(COALESCE(fmt, 'DD')); DECLARE y INT; "
     " DECLARE jan4 DATE; DECLARE first DATE; "
     " IF d IS NULL THEN RETURN NULL; END IF; "
     " IF f IN ('CC', 'SCC') THEN RETURN MAKEDATE(FLOOR((YEAR(d) - 1) / 100) * 100 + 1, 1); END IF; "
     " IF f IN ('SYYYY', 'YYYY', 'YEAR', 'SYEAR', 'YYY', 'YY', 'Y') THEN RETURN MAKEDATE(YEAR(d), 1); END IF; "
     " IF f IN ('IYYY', 'IYY', 'IY', 'I') THEN "
     # the ISO year is the year of the week's Thursday
     "  SET y = YEAR(DATE(d) + INTERVAL (3 - WEEKDAY(d)) DAY); "
     "  SET jan4 = MAKEDATE(y, 4); "
     "  RETURN jan4 - INTERVAL WEEKDAY(jan4) DAY; "
     " END IF; "
     " IF f = 'Q' THEN RETURN MAKEDATE(YEAR(d), 1) + INTERVAL (QUARTER(d) - 1) QUARTER; END IF; "
     " IF f IN ('MONTH', 'MON', 'MM', 'RM') THEN RETURN DATE(d) - INTERVAL (DAY(d) - 1) DAY; END IF; "
     " IF f = 'IW' THEN RETURN DATE(d) - INTERVAL WEEKDAY(d) DAY; END IF; "
     " IF f IN ('WW', 'W') THEN "
     "  SET first = IF(f = 'WW', MAKEDATE(YEAR(d), 1), DATE(d) - INTERVAL (DAY(d) - 1) DAY); "
     "  RETURN DATE(d) - INTERVAL MOD(WEEKDAY(d) - WEEKDAY(first) + 7, 7) DAY; "
     " END IF; "
     " IF f IN ('DAY', 'DY', 'D') THEN RETURN DATE(d) - INTERVAL (DAYOFWEEK(d) - 1) DAY; END IF; "
     " IF f IN ('HH', 'HH12', 'HH24') THEN RETURN DATE_FORMAT(d, '%Y-%m-%d %H:00:00'); END IF; "
     " IF f = 'MI' THEN RETURN DATE_FORMAT(d, '%Y-%m-%d %H:%i:00'); END IF; "
     " RETURN DATE(d); "
     "END"),

    ("round_date", "d DATETIME(6), fmt VARCHAR(16)", "DATETIME", "DETERMINISTIC",
     "BEGIN DECLARE f VARCHAR(16) DEFAULT UPPER(COALESCE(fmt, 'DD')); DECLARE s DATETIME; DECLARE up DATETIME; "
     " IF d IS NULL THEN RETURN NULL; END IF; "
     " SET s = sqlingpl_sys.trunc_date(d, f); "
     " IF f IN ('CC', 'SCC') THEN RETURN IF(YEAR(d) - YEAR(s) >= 50, s + INTERVAL 100 YEAR, s); END IF; "
     " IF f IN ('SYYYY', 'YYYY', 'YEAR', 'SYEAR', 'YYY', 'YY', 'Y') THEN "
     "  RETURN IF(MONTH(d) >= 7, s + INTERVAL 1 YEAR, s); END IF; "
     " IF f IN ('IYYY', 'IYY', 'IY', 'I') THEN "
     "  RETURN IF(MONTH(d) >= 7, sqlingpl_sys.trunc_date(d + INTERVAL 12 MONTH, f), s); END IF; "
     " IF f = 'Q' THEN RETURN IF(d >= s + INTERVAL 1 MONTH + INTERVAL 15 DAY, s + INTERVAL 3 MONTH, s); END IF; "
     " IF f IN ('MONTH', 'MON', 'MM', 'RM') THEN RETURN IF(DAY(d) >= 16, s + INTERVAL 1 MONTH, s); END IF; "
     " IF f IN ('WW', 'IW', 'W', 'DAY', 'DY', 'D') THEN "
     # the next week from half way through this one -- but IW not into the next year
     "  SET up = s + INTERVAL 7 DAY; "
     "  RETURN IF(d >= s + INTERVAL 84 HOUR AND NOT (f = 'IW' AND YEAR(up) <> YEAR(d)), up, s); "
     " END IF; "
     " IF f IN ('HH', 'HH12', 'HH24') THEN RETURN DATE_FORMAT(d + INTERVAL 30 MINUTE, '%Y-%m-%d %H:00:00'); END IF; "
     " IF f = 'MI' THEN RETURN DATE_FORMAT(d + INTERVAL 30 SECOND, '%Y-%m-%d %H:%i:00'); END IF; "
     " RETURN DATE(d + INTERVAL 12 HOUR); "
     "END"),
]


# ---------------------------------------------------------------------------
# The adapter
# ---------------------------------------------------------------------------

class MariaDbAdapter(EngineAdapter):
    """MariaDB (10.6 or later; developed against 12.3) via ``pymysql``."""

    name = "mariadb"

    # A TEMPORARY table hides the permanent one of its name for this
    # connection, qualified or not, so nothing needs routing.
    temp_table_create = "CREATE TEMPORARY TABLE"

    def session_temp_table(self, engine, owner, name):
        # Not CREATE TEMPORARY TABLE t LIKE t: MariaDB refuses a source with
        # the new table's own name ("Not unique table/alias"). The table's own
        # CREATE, made TEMPORARY, keeps its keys and defaults as LIKE would.
        target = "%s.%s" % (owner, name) if owner else name
        rows = engine.execute("SHOW CREATE TABLE %s" % target, fetch=True, internal=True).rows
        if not rows or len(rows[0]) < 2:
            return None
        ddl = re.sub(r'^\s*CREATE\s+TABLE\s+(?:"[^"]+"|`[^`]+`|\S+)',
                     "CREATE TEMPORARY TABLE IF NOT EXISTS %s" % target, rows[0][1], count=1,
                     flags=re.IGNORECASE)
        return ddl, None

    def session_temp_drop(self, owner, name):
        return "DROP TEMPORARY TABLE IF EXISTS %s" % ("%s.%s" % (owner, name) if owner else name)
    label = "MariaDB"
    file_backed = False

    def __init__(self):
        # (function, error) for each stored function the server refused.
        self.install_failures = []
        # Where the interpreter's own tables go; see attach_system.
        self.catalog = SYSTEM

    # 7/2 is 3.5000 here, as in Oracle.
    integer_division_needs_float_lift = False
    needs_or_replace_view_workaround = False
    # No IDENTITY in MariaDB; the identity rewrite gives the column a
    # sequence default instead, as on DuckDB (see SqlEngine.rewrite_identity).
    rewrites_identity = False
    needs_explicit_recursive_with = True
    # No ROWID.  Row-trigger replay for UPDATE / DELETE declines, as on
    # Postgres.
    row_identifier = None

    supports_savepoints = True
    # BEGIN opens a PL/SQL block in Oracle mode.
    begin_transaction_sql = "START TRANSACTION"
    supports_native_alter_column = True
    supports_native_sequences = True
    supports_create_or_replace_view = True
    views_scope_lookup_to_schema = True
    supports_variadic_udfs = False
    # InnoDB rolls back only the failing statement, as Oracle does.
    aborts_transaction_on_constraint = False
    # VARCHAR2 / NUMBER(p,s) / CLOB / RAW are Oracle-mode types; the few
    # that are not are handled in rewrite_types, on the final text.
    needs_oracle_type_rewrite = False
    supports_schema_on_index_name = False
    supports_view_if_not_exists = True
    # Oracle mode's DATE is DATETIME.
    needs_date_to_timestamp = False
    supports_typed_datetime_literal = True
    # With lower_case_table_names=1 "EMP" and emp are the same table.
    strip_oracle_quotes = False

    bare_functions = {
        "SYSDATE": "SYSDATE()",
        "SYSTIMESTAMP": "CURRENT_TIMESTAMP(6)",
        "CURRENT_DATE": "SYSDATE()",
        "USER": "sqlingpl_session_user()",
        "SYS_GUID": "SYS_GUID()",
    }

    def truncate_table_sql(self, table, cascade=False):
        # MariaDB has no TRUNCATE ... CASCADE, and refuses TRUNCATE on a table
        # a foreign key references: DELETE lets the ON DELETE CASCADE keys act
        return ("DELETE FROM %s" if cascade else "TRUNCATE TABLE %s") % table

    def day_offset_sql(self, term, sign, amount):
        # Seconds, so a fraction of a day (d + 0.5) keeps its hours.
        return ("(%s %s INTERVAL ROUND((%s) * 86400) SECOND)"
                % (term, sign, amount))

    def day_diff_sql(self, later, earlier):
        return "(TIMESTAMPDIFF(SECOND, %s, %s) / 86400)" % (earlier, later)

    def other_engine_hint(self, engine):
        return "sqlite"

    def create_schema_hint(self):
        return "; MariaDB uses CREATE DATABASE <name>"

    # -- Connection ---------------------------------------------------

    def _import(self):
        try:
            import pymysql                              # noqa: F401
            return pymysql
        except ImportError as exc:
            raise errors.PlsqlError(
                -12154,
                "MariaDB engine requested but the 'pymysql' package is "
                "not installed (pip install pymysql)") from exc

    @classmethod
    def connect(cls, target, database=None, fresh=False):
        """A connection ready to hand to ``SqlEngine(connection=...)``: the
        session set up and ``database`` (else the target's own) made current
        -- created when missing, and with ``fresh`` dropped first, its
        catalog with it.  How formsrt gives each workspace a database of its
        own on a shared server."""
        pymysql = cls()._import()
        from pymysql.constants import CLIENT
        options = parse_target(target)
        database = database or options.pop("database")
        options.pop("database", None)
        raw = pymysql.connect(autocommit=True, charset="utf8mb4", connect_timeout=10,
                              client_flag=CLIENT.FOUND_ROWS, **options)
        connection = _Connection(raw)
        cls._prepare_session(connection)
        if database:
            name = database.replace("`", "``")
            if fresh:
                connection.execute("DROP DATABASE IF EXISTS `%s`" % name)
                connection.execute("DROP DATABASE IF EXISTS `%s`"
                                   % catalog_for(database).replace("`", "``"))
            connection.execute("CREATE DATABASE IF NOT EXISTS `%s` "
                               "CHARACTER SET utf8mb4 COLLATE utf8mb4_bin" % name)
            connection.execute("USE `%s`" % name)
        return connection

    @staticmethod
    def drop(connection, database):
        """Remove a database and its catalog (see connect)."""
        for name in (database, catalog_for(database)):
            connection.execute("DROP DATABASE IF EXISTS `%s`" % name.replace("`", "``"))

    def open(self, engine):
        pymysql = self._import()
        if engine.database in (":memory:", "", None):
            raise errors.PlsqlError(
                -12154,
                "MariaDB has no in-memory database. Pass a mariadb:// URL, "
                "host=... user=... dbname=... pairs, or a database name.")
        target = parse_target(engine.database)
        database = target.pop("database")
        # autocommit=True so no transaction is open behind our back: the
        # engine starts one before the first DML and DDL ends it, the same
        # discipline as on SQLite and Postgres.
        from pymysql.constants import CLIENT
        # FOUND_ROWS: an UPDATE reports the rows it matched, as Oracle's
        # SQL%ROWCOUNT does, not only the ones whose value changed.
        raw = pymysql.connect(autocommit=True, charset="utf8mb4",
                              connect_timeout=10,
                              client_flag=CLIENT.FOUND_ROWS, **target)
        connection = _Connection(raw)
        if getattr(engine, "schema_map", None):
            connection.schema_map = SchemaMap(engine.schema_map)
        self._prepare_session(connection)
        if database:
            self.catalog = catalog_for(database)
            # A database that is not there yet is made, as a SQLite file is.
            name = database.replace("`", "``")
            connection.execute(
                "CREATE DATABASE IF NOT EXISTS `%s` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_bin" % name)
            connection.execute("USE `%s`" % name)
        engine.connection = connection
        engine.cursor = raw.cursor()
        engine.attach_system()

    def adopt(self, engine, connection):
        if not isinstance(connection, _Connection):
            connection = _Connection(connection)
        if getattr(engine, "schema_map", None) and connection.schema_map is None:
            connection.schema_map = SchemaMap(engine.schema_map)
        self._prepare_session(connection)
        # The catalog belongs to the database the connection is in.
        try:
            current = connection.execute("SELECT DATABASE()").fetchone()[0]
        except Exception:
            current = None
        if current:
            self.catalog = catalog_for(current)
        engine.connection = connection
        engine.cursor = connection.cursor()
        engine.attach_system()

    @staticmethod
    def _prepare_session(connection):
        connection.execute("SET SESSION sql_mode = '%s'" % SQL_MODE)
        # Oracle compares strings byte for byte.  Columns take their
        # database's collation; this covers literals and variables.
        connection.execute("SET NAMES utf8mb4 COLLATE utf8mb4_bin")
        # GROUP_CONCAT (LISTAGG here) stops at 1024 bytes by default, and
        # says so only in a warning.
        connection.execute("SET SESSION group_concat_max_len = @@max_allowed_packet")
        # 1/3 to thirty places, MariaDB's most; the default four is far
        # short of Oracle's 38 digits.  Fetched values lose trailing zeros.
        connection.execute("SET SESSION div_precision_increment = 30")

    def engine_version(self, engine):
        try:
            row = engine.connection.execute("SELECT VERSION()").fetchone()
            return row[0] if row else ""
        except Exception:
            return ""

    def health_notes(self, engine):
        notes = []
        try:
            row = engine.connection.execute(
                "SELECT @@lower_case_table_names").fetchone()
            if row and int(row[0]) == 0:
                notes.append(
                    "lower_case_table_names is 0 on this server, so EMP and "
                    "emp are different tables; Oracle code expects one.  Set "
                    "it to 1 when the server's data directory is created.")
        except Exception:
            pass
        return notes

    def push_session_user(self, engine, name):
        """USER and SYS_CONTEXT read the name from a session variable, and
        CURRENT_SCHEMA is the default database."""
        escaped = str(name or "").replace("\\", "\\\\").replace("'", "''")
        try:
            engine.connection.execute(
                "SET @sqlingpl_session_user = '%s'" % escaped)
            self._pushed_user = (name or "").upper() or None
        except Exception:
            pass
        schema = str(name or "").strip().strip('"')
        if schema and schema.lower() in [n.lower() for n in self.attached_names(engine)]:
            schema = self._physical(schema).lower()
            try:
                engine.connection.execute(
                    "USE `%s`" % schema.replace("`", "``"))
            except Exception:
                pass

    # -- Execution ----------------------------------------------------

    @staticmethod
    def _fetch(cursor):
        rewritten = getattr(cursor, "sqlingpl_rewritten", None)
        columns = restore_labels(
            [d[0] for d in (cursor.description or [])], rewritten)
        convert = _row_converter(columns, rewritten)
        return columns, [convert(row) for row in cursor.fetchall()]

    def _primary_key(self, engine, table):
        where, params = self._which_table(table)
        try:
            rows = engine.connection.execute(
                "SELECT column_name FROM information_schema.key_column_usage"
                " WHERE constraint_name = 'PRIMARY' AND " + where +
                " ORDER BY ordinal_position", params).fetchall()
            return [row[0] for row in rows]
        except Exception:
            return []

    def _update_returning(self, engine, parts, params):
        """MariaDB has INSERT and DELETE ... RETURNING but not UPDATE.

        The rows the WHERE picks are found and locked first, by primary key;
        the UPDATE runs as written; the RETURNING list is then read back from
        those keys, in the same order.  Finding them first matters when the
        SET changes a column the WHERE tests.  A table with no primary key
        is read back through the WHERE itself, after the UPDATE.
        """
        table, alias, update, where, returning = parts
        params = list(params or [])
        update_binds = _count_binds(update)
        where_binds = _count_binds(where)
        where_params = params[update_binds - where_binds:update_binds]
        source = table + (" " + alias if alias else "")
        qualifier = (alias or table) + "."
        keys = self._primary_key(engine, table)
        found = None
        if keys:
            # The keys the rows will have once updated: a SET that assigns
            # a key column moves the row, and it is read back where it went.
            assigned = set_assignments(update)
            new_keys, new_params = [], []
            for k in keys:
                expression, before, binds = assigned.get(
                    k.lower(), (qualifier + k, 0, 0))
                new_keys.append(expression)
                new_params += params[before:before + binds]
            found = [row[len(keys):] for row in engine.connection.execute(
                "SELECT %s, %s FROM %s%s FOR UPDATE"
                % (", ".join(qualifier + k for k in keys), ", ".join(new_keys),
                   source, " WHERE " + where if where else ""),
                new_params + where_params).fetchall()]
        cursor = engine.connection.execute(update, params[:update_binds])
        rowcount = cursor.rowcount if cursor.rowcount not in (-1, None) else 0
        if found is None:
            cursor = engine.connection.execute(
                "SELECT %s FROM %s%s" % (returning, source,
                                         " WHERE " + where if where else ""),
                where_params)
        elif not found:
            cursor = engine.connection.execute(
                "SELECT %s FROM %s WHERE 1 = 0" % (returning, source))
        else:
            # One OR'd test per row keeps the order of ``found``.
            tuple_test = "(" + " AND ".join("%s = ?" % (qualifier + k)
                                            for k in keys) + ")"
            order = "CASE " + " ".join(
                "WHEN %s THEN %d" % (tuple_test, n)
                for n in range(len(found))) + " END"
            binds = [v for row in found for v in row]
            cursor = engine.connection.execute(
                "SELECT %s FROM %s WHERE %s ORDER BY %s"
                % (returning, source,
                   " OR ".join([tuple_test] * len(found)), order),
                binds + binds)
        columns, rows = self._fetch(cursor)
        return columns, rows, rowcount

    _TABLES = re.compile(
        r"\b(?:FROM|JOIN|UPDATE|INTO)\s+((?:[A-Za-z_][\w$#]*\s*\.\s*)?[A-Za-z_][\w$#]*)"
        r"(?:\s+(?:AS\s+)?(?!(?:WHERE|JOIN|ON|SET|VALUES|GROUP|ORDER|LEFT|RIGHT|INNER|"
        r"OUTER|CROSS|FULL|UNION|MINUS|EXCEPT|INTERSECT|HAVING|LIMIT|FOR|WITH|CONNECT|"
        r"START|SELECT)\b)([A-Za-z_][\w$#]*))?", re.IGNORECASE)

    def _number_concat(self, engine, sql):
        """``'x' || sal`` as Oracle writes it: 'x500', not 'x500.00'.  A
        CONCAT argument that is a numeric column of a table the statement
        names goes through TO_CHAR (see wrap_number_concat)."""
        cache = self.__dict__.setdefault("_numeric_columns", {})
        if re.match(r"\s*(CREATE|ALTER|DROP|RENAME|TRUNCATE)\b", sql, re.IGNORECASE):
            cache.clear()
            return sql
        if "CONCAT" not in sql.upper():
            return sql
        numeric = set()               # COL and ALIAS.COL, upper-case
        for m in self._TABLES.finditer(_strip_literals(sql)):
            table = re.sub(r"\s+", "", m.group(1))
            key = table.lower()
            if key not in cache:
                cache[key] = {name.upper() for name, kind in
                              self.table_column_list(engine, table)
                              if re.match(r"(NUMBER|INTEGER|BINARY_)", kind or "")}
            for column in cache[key]:
                numeric.add(column)
                numeric.add("%s.%s" % (table.rpartition(".")[2].upper(), column))
                if m.group(2):
                    numeric.add("%s.%s" % (m.group(2).upper(), column))
        if not numeric:
            return sql
        return wrap_number_concat(
            sql, lambda arg: re.sub(r'["`\s]', "", arg).upper() in numeric)

    def _sync_session_user(self, engine):
        """USER in SQL reads @sqlingpl_session_user (sqlingpl_session_user()).
        The interpreter's answer can change without a CONNECT -- a host such
        as formsrt registers a resolver for its logged-on user -- so it is
        sent whenever it differs from what the server last heard."""
        from .sql_functions import session_user
        try:
            name = session_user()
        except Exception:
            return
        if name == getattr(self, "_pushed_user", None):
            return
        try:
            engine.connection.execute(
                "SET @sqlingpl_session_user = '%s'"
                % str(name or "").replace("\\", "\\\\").replace("'", "''"))
            self._pushed_user = name
        except Exception:
            pass

    _BARE_REFERENCES = re.compile(r"(?i)\bREFERENCES\s+((?:[`\"]?[\w$#]+[`\"]?\.)?[`\"]?[\w$#]+[`\"]?)(?!\s*\()")

    def _complete_references(self, engine, sql):
        """Oracle's ``REFERENCES parent`` with no column list means the parent's primary
        key; MariaDB needs the columns named (errno 150, "Foreign key constraint is
        incorrectly formed").  They are read from the parent's PRIMARY KEY."""
        if not re.match(r"(?is)\s*(CREATE|ALTER)\s+TABLE\b", sql) or "REFERENCES" not in sql.upper():
            return sql

        def columns(match):
            name = match.group(1).replace("`", "").replace('"', "")
            schema, _, table = name.rpartition(".")
            rows = engine.connection.execute(
                "SELECT COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE "
                "WHERE CONSTRAINT_NAME = 'PRIMARY' AND LOWER(TABLE_NAME) = LOWER(?) "
                "AND TABLE_SCHEMA = COALESCE(?, DATABASE()) ORDER BY ORDINAL_POSITION",
                (table, schema or None)).fetchall()
            if not rows:
                return match.group(0)
            return "%s (%s)" % (match.group(0), ", ".join(r[0] for r in rows))
        return self._BARE_REFERENCES.sub(columns, sql)

    def execute_statement(self, engine, sql, params, fetch):
        self._sync_session_user(engine)
        sql = self._number_concat(engine, sql)
        sql = self._complete_references(engine, sql)
        parts = split_update_returning(sql) if "RETURNING" in sql.upper() else None
        if parts is not None:
            columns, rows, rowcount = self._update_returning(engine, parts, params)
            if fetch:
                return columns, rows, len(rows)
            return None, None, rowcount
        cursor = engine.connection.execute(sql, params)
        if fetch:
            columns, rows = self._fetch(cursor)
            return columns, rows, len(rows)
        rowcount = cursor.rowcount if cursor.rowcount not in (-1, None) else 0
        return None, None, rowcount

    def execute_many(self, engine, sql, rows):
        engine.connection.executemany(sql, rows)
        return len(rows)

    def open_cursor(self, engine, sql, params):
        self._sync_session_user(engine)
        sql = self._number_concat(engine, sql)
        columns, rows = self._fetch(engine.connection.execute(sql, params))
        return columns, iter(rows)

    def translate_error(self, engine, exc, sql=""):
        """The driver's error number says what happened more reliably than
        its English; return None to let the engine's text rules decide."""
        args = getattr(exc, "args", ())
        if not args or not isinstance(args[0], int):
            return None
        code, text = args[0], str(args[1]) if len(args) > 1 else str(exc)
        raised = re.match(r"ORA-(\d{5}):\s*(.*)", text)
        if code == 1644 and raised:
            # SIGNAL in one of our stored functions (BAR_CHART): the Oracle error it names
            return errors.PlsqlError(-int(raised.group(1)), raised.group(2))
        if 20000 <= code <= 20999:
            # RAISE_APPLICATION_ERROR in a database copy of a function
            # (sqlingpl.native.mariadb) signals with the code as MYSQL_ERRNO.
            return errors.application_error(-code, text)
        if code == 1062:
            return errors.predefined("DUP_VAL_ON_INDEX", text)
        if code in (1146, 1051, 4091):
            # The name as Oracle would give it, without the database the
            # session is in: NOSUCH, not 'app.nosuch'.
            m = re.search(r"'([^']+)'", text)
            name = m.group(1) if m else ""
            schema, _, bare = name.rpartition(".")
            try:
                current = engine.connection.execute("SELECT DATABASE()").fetchone()[0]
            except Exception:
                current = None
            if schema and current and schema.lower() == current.lower():
                name = bare
            return errors.PlsqlError(
                -942, "table or view does not exist%s (%s)"
                      % (": " + name.upper() if name else "", text))
        if code == 1049:
            schema = re.search(r"'([^']+)'", text)
            condition = errors.PlsqlError(
                -942, "table or view does not exist: there is no schema %s%s"
                      % ((schema.group(1).upper() if schema else "?"),
                         self.create_schema_hint()))
            condition.missing_schema = schema.group(1) if schema else ""
            return condition
        if code in (1054, 1305):
            m = re.search(r"(?:column|FUNCTION) '?([^' ]+)'?", text, re.IGNORECASE)
            name = m.group(1).split(".")[-1].upper() if m else ""
            return errors.PlsqlError(
                -904, "%sinvalid identifier (%s)"
                      % ('"%s": ' % name if name else "", text))
        if code in (1048, 1364):
            return errors.PlsqlError(-1400, "cannot insert NULL (%s)" % text)
        if code in (1216, 1452):
            return errors.PlsqlError(
                -2291, "integrity constraint violated - parent key not found (%s)" % text)
        if code in (1217, 1451):
            return errors.PlsqlError(
                -2292, "integrity constraint violated - child record found (%s)" % text)
        if code == 4025:
            return errors.PlsqlError(-2290, "check constraint violated (%s)" % text)
        if code == 1406:
            return errors.PlsqlError(-12899, "value too large for column (%s)" % text)
        if code == 1264:
            return errors.PlsqlError(
                -1438, "value larger than specified precision allowed for "
                       "this column (%s)" % text)
        if code == 1365:
            return errors.predefined("ZERO_DIVIDE")
        if code in (1050, 1007, 4089):
            return errors.PlsqlError(
                -955, "name is already used by an existing object (%s)" % text)
        if code == 4084:
            return errors.PlsqlError(-2289, "sequence does not exist (%s)" % text)
        if code == 4135:
            return errors.PlsqlError(
                -8004, "sequence exceeds its limit and cannot be "
                       "instantiated (%s)" % text)
        if code == 1442:
            return errors.PlsqlError(
                -4091, "table is mutating, trigger/function may not see it (%s)" % text)
        if code == 1205:
            return errors.PlsqlError(-30006, "resource busy; acquire with WAIT timeout expired (%s)" % text)
        if code == 1213:
            return errors.PlsqlError(-60, "deadlock detected while waiting for resource (%s)" % text)
        if code == 1064:
            return errors.PlsqlError(-900, "invalid SQL statement: %s" % text)
        if code in (1045, 2003, 2005, 2013):
            return errors.PlsqlError(-12154, "cannot connect to MariaDB (%s)" % text)
        return None

    # -- Catalog ------------------------------------------------------

    def attach_system(self, engine):
        self._map = getattr(engine.connection, "schema_map", None)
        self._attach_system(engine)

    def _attach_system(self, engine):
        """The stored functions live in ``sqlingpl_sys``, one copy for the
        server: they hold no state.  The interpreter's own tables -- the
        program catalog, views, grants -- belong to the database the session
        opened, as a SQLite file's sit beside it and a Postgres database's
        sit inside it, so they go in ``sqlingpl_sys_<database>``.  Without a
        database named, they share ``sqlingpl_sys``.
        """
        try:
            for name in sorted({SYSTEM, self.catalog}):
                engine.connection.execute(
                    "CREATE DATABASE IF NOT EXISTS `%s` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_bin" % name)
        except Exception:
            engine.system = ""
            return
        # Other code splits the qualifier on its dot, so it stays unquoted
        # whenever the name allows.
        plain = re.match(r"^[a-z_][a-z0-9_$]*$", self.catalog)
        engine.system = (self.catalog if plain else "`%s`" % self.catalog) + "."
        # The schema register: the ALL_ dictionary views read it, and MariaDB
        # checks a view's tables when the view is made.
        engine.registered_schemas()
        from .dictionary import VIEW_NAMES
        engine.connection.dictionary = (engine.system.rstrip("."),
                                        {n.upper() for n in VIEW_NAMES})
        self._install_functions(engine, SYSTEM)
        engine._create_dual()

    def _install_functions(self, engine, schema):
        """CREATE OR REPLACE each stored function, each on its own so one
        failure does not stop the rest.  Sent on the driver's own cursor:
        the bodies are MariaDB's dialect, not text for to_mariadb()."""
        raw = engine.connection.raw.cursor()
        # Once per server per version of the definitions, not per connection:
        # CREATE OR REPLACE FUNCTION waits on every connection with an open
        # transaction that has called the function, so on a shared server --
        # formsrt's workspaces -- each new session stalled behind the others.
        import hashlib
        stamp = hashlib.sha1(repr(_FUNCTIONS).encode("utf-8")).hexdigest()[:16]
        try:
            raw.execute("CREATE TABLE IF NOT EXISTS %s.sqlingpl_functions "
                        "(version VARCHAR(32))" % schema)
            raw.execute("SELECT version FROM %s.sqlingpl_functions" % schema)
            if (raw.fetchone() or [None])[0] == stamp:
                return
        except Exception:
            pass
        try:
            raw.execute("SET SESSION sql_mode = ''")
            for name, parameters, returns, traits, body in _FUNCTIONS:
                try:
                    raw.execute(
                        "CREATE OR REPLACE FUNCTION %s.%s(%s) RETURNS %s %s "
                        "SQL SECURITY INVOKER %s"
                        % (schema, name, parameters, returns, traits, body))
                except Exception as exc:
                    self.install_failures.append((name, str(exc)))
            if not self.install_failures:
                raw.execute("DELETE FROM %s.sqlingpl_functions" % schema)
                raw.execute("INSERT INTO %s.sqlingpl_functions VALUES ('%s')"
                            % (schema, stamp))
        finally:
            raw.execute("SET SESSION sql_mode = '%s'" % SQL_MODE)

    def attached_names(self, engine):
        """The schemas this session can name: by the code's names, where an
        application instance maps them."""
        try:
            rows = engine.connection.execute("SHOW DATABASES").fetchall()
        except Exception:
            return []
        names = [row[0] for row in rows if row[0] not in _SERVER_DATABASES
                 and not row[0].startswith(SYSTEM)]
        mapping = getattr(engine.connection, "schema_map", None)
        if mapping is not None:
            names = [mapping.logical(n) for n in names]
        return names

    def _physical(self, name):
        """A schema name as the database it is (see SchemaMap)."""
        mapping = getattr(self, "_map", None)
        return mapping.physical(name) if mapping is not None else name

    def create_schema(self, engine, name):
        name = self._physical(name)
        try:
            engine.connection.execute(
                "CREATE DATABASE IF NOT EXISTS `%s` CHARACTER SET utf8mb4 "
                "COLLATE utf8mb4_bin" % name.lower().replace("`", "``"))
            engine.register_schema(name, "")
            engine.invalidate_schema_cache()
            # Reported by the code's name for it (HR, not shop_a__hr).
            mapping = getattr(self, "_map", None)
            engine.created_schemas.append(
                (mapping.logical(name) if mapping is not None else name).upper())
            return True
        except Exception:
            return False

    # -- Introspection ------------------------------------------------

    def _which_table(self, table, prefix=""):
        """WHERE text and binds for one table in information_schema: its
        own database when qualified, else the current one -- or, for a name
        that is not there, the catalog, where the dictionary views live.
        Without that, USER_COL_COMMENTS had no columns as far as the engine
        could tell, and WHERE column_name = ... bound a PL/SQL variable of
        that name in place of the column."""
        schema, _, bare = table.rpartition(".")
        bare = bare.strip('"`').lower()
        if schema:
            return ("%stable_name = ? AND %stable_schema = ?" % (prefix, prefix),
                    [bare, self._physical(schema).strip('"`').lower()])
        return ("%stable_name = ? AND (%stable_schema = DATABASE() OR "
                "(%stable_schema = ? AND NOT EXISTS (SELECT 1 FROM "
                "information_schema.tables own WHERE own.table_schema = DATABASE() "
                "AND own.table_name = ?)))" % (prefix, prefix, prefix),
                [bare, self.catalog, bare])

    def table_columns(self, engine, table):
        where, params = self._which_table(table)
        try:
            rows = engine.connection.execute(
                "SELECT column_name FROM information_schema.columns WHERE "
                + where, params).fetchall()
            return {row[0].upper() for row in rows}
        except Exception:
            return set()

    def table_column_list(self, engine, table):
        where, params = self._which_table(table)
        try:
            rows = engine.connection.execute(
                "SELECT column_name, column_type FROM information_schema.columns"
                " WHERE " + where + " ORDER BY ordinal_position", params).fetchall()
            return [(row[0], oracle_type(row[1])) for row in rows]
        except Exception:
            return []

    def sequence_exists(self, engine, name):
        where, params = self._which_table(name)
        try:
            return bool(engine.connection.execute(
                "SELECT 1 FROM information_schema.tables WHERE " + where +
                " AND table_type = 'SEQUENCE'", params).fetchall())
        except Exception:
            return False

    def object_kind(self, engine, name):
        where, params = self._which_table(name)
        try:
            rows = engine.connection.execute(
                "SELECT table_type FROM information_schema.tables WHERE "
                + where, params).fetchall()
        except Exception:
            return None
        if not rows:
            return None
        kind = rows[0][0].upper()
        if "VIEW" in kind:
            return "VIEW"
        if "SEQUENCE" in kind:
            return None
        return "TABLE"

    def table_description(self, engine, table):
        where, params = self._which_table(table)
        try:
            rows = engine.connection.execute(
                "SELECT column_name, column_type, is_nullable, column_default,"
                " column_key FROM information_schema.columns WHERE " + where +
                " ORDER BY ordinal_position", params).fetchall()
        except Exception:
            return []
        return [{
            "name": name,
            "type": oracle_type(declared),
            "nullable": (nullable or "").upper() == "YES" and key != "PRI",
            "primary_key": key == "PRI",
            "default": None if default in (None, "NULL") else default,
        } for name, declared, nullable, default, key in rows]

    def table_constraints(self, engine, table):
        where, params = self._which_table(table, "tc.")
        try:
            rows = engine.connection.execute(
                "SELECT tc.constraint_type, GROUP_CONCAT(kcu.column_name "
                "  ORDER BY kcu.ordinal_position SEPARATOR ', ') "
                "FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu "
                "  ON tc.constraint_name = kcu.constraint_name "
                " AND tc.constraint_schema = kcu.constraint_schema "
                " AND tc.table_name = kcu.table_name "
                "WHERE " + where + " AND tc.constraint_type <> 'CHECK' "
                "GROUP BY tc.constraint_type, tc.constraint_name", params).fetchall()
            return [(kind, cols) for kind, cols in rows]
        except Exception:
            return []

    def table_indexes(self, engine, table):
        where, params = self._which_table(table)
        try:
            rows = engine.connection.execute(
                "SELECT index_name, MIN(non_unique), GROUP_CONCAT(column_name "
                "  ORDER BY seq_in_index SEPARATOR ', ') "
                "FROM information_schema.statistics WHERE " + where +
                " GROUP BY index_name", params).fetchall()
            return [(name, not int(non_unique), cols)
                    for name, non_unique, cols in rows]
        except Exception:
            return []

    def table_names(self, engine):
        try:
            rows = engine.connection.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_type <> 'SEQUENCE'"
            ).fetchall()
            return [row[0] for row in rows]
        except Exception:
            return []

    # -- DDL introspection for rebuild --------------------------------

    def table_ddl(self, engine, table):
        try:
            row = engine.connection.execute(
                "SHOW CREATE TABLE %s" % table).fetchone()
            return row[1] if row else None
        except Exception:
            return None

    def table_column_names_ordered(self, engine, table):
        return [name for name, _ in self.table_column_list(engine, table)]

    def table_extras(self, engine, table):
        """Secondary indexes, as CREATE INDEX statements.  The primary key
        and unique keys stay with their constraints."""
        where, params = self._which_table(table)
        try:
            rows = engine.connection.execute(
                "SELECT index_name, GROUP_CONCAT(column_name ORDER BY "
                "  seq_in_index SEPARATOR ', ') FROM information_schema.statistics"
                " WHERE " + where + " AND non_unique = 1 GROUP BY index_name",
                params).fetchall()
        except Exception:
            return []
        return [(name, "CREATE INDEX %s ON %s (%s)" % (name, table, cols))
                for name, cols in rows]
