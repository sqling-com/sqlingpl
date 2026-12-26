"""Database access: SQLite and DuckDB behind one interface.

Adapted from DbBasic's ``_execute_sql`` / ``_init_db``, with three changes that
PL/SQL requires:

1. **DuckDB is imported lazily.**  SQLite always works; DuckDB engages only if
   the package is installed.  DbBasic imported both at module scope, so the
   whole interpreter failed to start without DuckDB present.
2. **Bare identifiers can be bound.**  PL/SQL lets you write
   ``WHERE dept = v_dept`` with no ``:`` prefix.  Resolving that needs the
   symbol table *and* the table's real columns, because Oracle resolves an
   ambiguous name as the column, not the variable.  See ``prepare``.
3. **Decimal round-trips.**  PL/SQL NUMBER is ``decimal.Decimal``; adapters
   convert on the way in and back on the way out so precision is not silently
   lost through the driver.
"""

from __future__ import annotations

import os
import re
import sqlite3
from decimal import Decimal

from . import adapters as _adapters
from . import oracle_text as _oracle_text
from . import errors
from . import merge as merge_sql
from . import multitable as multitable_sql
from . import outer_join
from . import rename
from . import sql_calls
from . import formats as _formats
from . import object_types
from . import ddl_order
from . import alter_modify
from . import db_links
from .sequences import SequenceStore
from .sql_functions import (register_duckdb_functions,
                            register_sqlite_functions, session_user)

# Words that introduce a table name.  An identifier directly after one of these
# is never a bind variable.
_TABLE_POSITION = {"FROM", "JOIN", "INTO", "UPDATE", "TABLE"}

# "CREATE TABLE IF NOT EXISTS t" and "DROP TABLE IF EXISTS t" put three words
# between TABLE and the table name.  Without skipping them the name is no
# longer in table position, so a PL/SQL variable that happens to share it --
# a record named after the table, which is exactly what an application binding
# blocks to records produces -- captures it and the DDL fails.
_EXISTENCE_CLAUSE = {"IF", "NOT", "EXISTS"}


class _Span:
    """One group of a match, as its own text and offsets."""
    __slots__ = ("start", "end", "text")

    def __init__(self, match, group):
        self.start, self.end = match.start(group), match.end(group)
        self.text = match.group(group)

    def __repr__(self):
        return "_Span(%r at %d)" % (self.text, self.start)

# SQL keywords that must never be mistaken for a PL/SQL variable reference.
_SQL_WORDS = {
    "SELECT", "FROM", "WHERE", "AND", "OR", "NOT", "NULL", "IS", "IN", "EXISTS",
    "GROUP", "BY", "ORDER", "HAVING", "LIMIT", "OFFSET", "AS", "ON", "JOIN",
    "LEFT", "RIGHT", "INNER", "OUTER", "FULL", "CROSS", "NATURAL", "USING",
    "UNION", "ALL", "INTERSECT", "EXCEPT", "MINUS", "DISTINCT", "INSERT",
    "INTO", "VALUES", "UPDATE", "SET", "DELETE", "MERGE", "WHEN", "MATCHED",
    "THEN", "CASE", "ELSE", "END", "CREATE", "TABLE", "VIEW", "INDEX", "DROP",
    "ALTER", "ADD", "COLUMN", "PRIMARY", "KEY", "FOREIGN", "REFERENCES",
    "UNIQUE", "CHECK", "DEFAULT", "CONSTRAINT", "ASC", "DESC", "BETWEEN",
    "LIKE", "ESCAPE", "WITH", "RECURSIVE", "OVER", "PARTITION", "ROWS",
    "RANGE", "PRECEDING", "FOLLOWING", "UNBOUNDED", "CURRENT", "ROW", "DUAL",
    "TRUE", "FALSE", "CAST", "RETURNING", "NULLS", "FIRST", "LAST", "FETCH",
    "NEXT", "ONLY", "TIES", "PERCENT", "REPLACE", "IF", "TEMP", "TEMPORARY",
    "EXCLUDE", "FILTER", "WINDOW", "QUALIFY", "SAMPLE", "PIVOT", "UNPIVOT",
}

# Oracle pseudo-columns written without parentheses (SYSDATE, USER, ...)
# are engine-specific and now live on the EngineAdapter -- reached as
# ``self.adapter.bare_functions``.

SYSTEM_SCHEMA = "sqlingpl_sys"
SCHEMA_TABLE = "sqlingpl_schema"


def default_system_database(database):
    """Where the system database sits when nobody says otherwise.

    Beside the database it describes, so the pair travel together: app.db is
    accompanied by app_system.db.  An in-memory session keeps its system
    tables in memory too. A non-string argument -- pgLite's bridge object,
    a Postgres DSN that isn't a file, an adopted connection handle -- has
    no file system to place a companion beside; the system tables share
    the main connection.
    """
    if database in (":memory:", "", None) or not isinstance(database, str):
        return ":memory:"
    if "=" in database or "://" in database:
        return ":memory:"
    folder = os.path.dirname(os.path.abspath(database))
    stem = os.path.splitext(os.path.basename(database))[0]
    return os.path.join(folder, "%s_system.db" % stem)


# Oracle supplied-package calls that reach SQL as ``PKG.FUNC(args)``;
# no backend here parses the dot form.  Each such call is rewritten to
# a flat ``pkg_func(args)`` the adapter's own CREATE FUNCTION then
# resolves.  Expand this list as more corpus scripts surface more
# names.  Case-insensitive; whitespace inside / between the parts is
# tolerated.
_UTL_RAW_CAST_TO_RAW = re.compile(
    r"\bUTL_RAW\s*\.\s*CAST_TO_RAW\s*\(", re.IGNORECASE)


# Column type that looks like a user object / varray / spatial type:
# an identifier ending ``_TYP`` or ``_LIST_TYP``, or an MDSYS-namespaced
# name (Oracle Spatial).  Matched inside a CREATE TABLE column list
# where a single whitespace precedes the type -- the leading space
# distinguishes a type position from a bare identifier in an expression.
_OBJECT_COLUMN_TYPE = re.compile(
    r"\s(?:MDSYS\s*\.\s*)?[A-Za-z_][\w$#]*_(?:LIST_)?TYP\b|"
    r"\sMDSYS\s*\.\s*[A-Za-z_][\w$#]*|"
    # ``INTERVAL YEAR [(precision)] TO MONTH`` and
    # ``INTERVAL DAY [(precision)] TO SECOND [(fsecs)]`` -- Oracle's
    # ANSI interval types; sqlingpl stores the serialised form as
    # text so the ingest doesn't drop the row.
    r"\sINTERVAL\s+YEAR(?:\s*\(\d+\))?\s+TO\s+MONTH|"
    r"\sINTERVAL\s+DAY(?:\s*\(\d+\))?\s+TO\s+SECOND(?:\s*\(\d+\))?|"
    # ``VECTOR [(dims, format[, SPARSE])]`` (23ai): its text, '[1.5,-2,3]'
    r"\sVECTOR(?:\s*\([^)]*\))?(?=\s*(?:[,)]|NOT\b|NULL\b|DEFAULT\b|CONSTRAINT\b|$))",
    re.IGNORECASE)

# Call-site ``TYP_NAME(args)`` / ``MDSYS.X(args)`` in SQL -- the type's
# constructor.  Replaced with NULL so the row still inserts.  The
# balanced-paren consume happens inside _sub_outside_quotes via a
# single regex that uses ``\(.*?\)`` with DOTALL off (good enough for
# the single-level constructors Oracle's data files use); nested
# constructors are rare in INSERT data and worth the simplification.
_OBJECT_CONSTRUCTOR = re.compile(
    r"\b(?:MDSYS\s*\.\s*)?[A-Za-z_][\w$#]*_(?:LIST_)?TYP\s*\([^()]*\)|"
    r"\bMDSYS\s*\.\s*[A-Za-z_][\w$#]*\s*\([^()]*\)",
    re.IGNORECASE)


_IDENT_RE = re.compile(
    r'"[^"]*"'                           # "quoted identifier"
    r'|\'(?:[^\']|\'\')*\''               # 'string literal'
    r'|--[^\n]*'                          # -- line comment
    r'|/\*.*?\*/'                         # /* block comment */
    r'|[A-Za-z_][A-Za-z0-9_$#]*'          # identifier
    r'|:[\w$#]+'                          # :bind variable (:CG$CTRL ...)
    r'|.',                                # single-character fallback
    re.DOTALL)

# Schema-defining DDL -- the statements whose "bare identifier" positions
# name objects being defined rather than PL/SQL variables being referenced.
# prepare() uses this to skip its bare-name resolver: a column named STATUS
# inside CREATE TABLE ... must not be bound as ? because the caller's PL/SQL
# scope happens to hold a variable of the same name.  CREATE VIEW / CREATE
# MATERIALIZED VIEW are excluded because their ``AS SELECT`` body is a real
# query where bare-name resolution is correct.  CREATE TRIGGER / FUNCTION /
# PROCEDURE reach sqlingpl via their own compile paths, not prepare().
_IS_SCHEMA_DDL = re.compile(
    r"\s*(?:CREATE\s+(?:TABLE|INDEX|UNIQUE\s+INDEX|SEQUENCE|SYNONYM|TYPE|"
    r"DOMAIN)|ALTER\s+(?:TABLE|INDEX|SEQUENCE)|DROP\s+(?:TABLE|VIEW|INDEX|"
    r"SEQUENCE|MATERIALIZED\s+VIEW|SYNONYM|TYPE|DOMAIN)|TRUNCATE\s+TABLE|"
    r"COMMENT\s+ON)\b",
    re.IGNORECASE)

_DELETE_WITHOUT_FROM = re.compile(
    r'^(\s*DELETE(?:\s*/\*.*?\*/)?)\s+(?!FROM\b)(?=["A-Za-z_])', re.IGNORECASE | re.S)

# UPDATE emp x SET ... / DELETE FROM emp x WHERE ...: Oracle takes a table
# alias without AS here; SQLite only with it.  The alias is the word after
# the table name that is not a keyword of the statement.
# INSERT INTO t (cols) (SELECT ...): Oracle takes the query in brackets; SQLite's grammar
# has no place for them.
_INSERT_PAREN_QUERY = re.compile(
    r'^(\s*INSERT\s+INTO\s+(?:"[^"]+"|[\w$#]+)(?:\s*\.\s*(?:"[^"]+"|[\w$#]+))?'
    r'(?:\s+(?!\(|SELECT\b|WITH\b|VALUES\b)[A-Za-z_][\w$#]*)?'      # an alias
    r'(?:\s*\([^()]*\))?\s*)\(\s*(?=(?:SELECT|WITH)\b)', re.IGNORECASE)
_UPDATE_TARGET = re.compile(
    r'^\s*UPDATE\s+(?:"[^"]+"|[\w$#]+)(?:\s*\.\s*(?:"[^"]+"|[\w$#]+))?(?:\s+(?:AS\s+)?(?!SET\b)("[^"]+"|[A-Za-z_][\w$#]*))?\s+SET\s+',
    re.IGNORECASE)


_INSERT_ALIAS = re.compile(
    r'^(\s*INSERT\s+INTO\s+(?:"[^"]+"|[\w$#]+)(?:\s*\.\s*(?:"[^"]+"|[\w$#]+))?)'
    r'\s+(?!(?:SELECT|WITH|VALUES|RETURNING|PARTITION)\b)([A-Za-z_][\w$#]*)'
    r'(?=\s*(?:\(|(?:SELECT|WITH|VALUES)\b))', re.IGNORECASE)


def _strip_insert_alias(sql):
    """``INSERT INTO t p (p.a, b) VALUES ...``: Oracle takes a table alias
    there, no engine here does; the alias goes, with it as a qualifier in the
    column list."""
    m = _INSERT_ALIAS.match(sql)
    if not m:
        return sql
    alias, rest = m.group(2), sql[m.end():]
    stripped = rest.lstrip()
    if stripped.startswith("("):
        at = len(rest) - len(stripped)
        close = _matching_paren(rest, at)
        if close is not None and not re.match(r"\s*(?:SELECT|WITH)\b", rest[at + 1:], re.IGNORECASE):
            columns = re.sub(r'(?<![\w$#."])%s\s*\.\s*' % re.escape(alias), "",
                             rest[at:close + 1], flags=re.IGNORECASE)
            rest = rest[:at] + columns + rest[close + 1:]
    return m.group(1) + " " + rest.lstrip()


def oracle_dml_forms(sql):
    """Two Oracle DML spellings no engine here takes, written as they do.

    ``UPDATE t c SET c.col = ...`` -- the SET target qualified by the table or its alias --
    loses the qualifier (an UPDATE has one target table); ``INSERT INTO t (cols)
    (SELECT ...)`` loses the brackets round its query.
    """
    head = sql[:12].lstrip()[:6].upper()
    if head == "INSERT":
        sql = _strip_insert_alias(sql)
        m = _INSERT_PAREN_QUERY.match(sql)
        if m:
            depth, i, n = 0, m.end() - 1, len(sql)
            j = i - 1
            while j + 1 < n:                               # the bracket matching the query's
                j += 1
                c = sql[j]
                if c == "'":                               # a string: skip to its end ('' is a quote inside it)
                    k = sql.find("'", j + 1)
                    while k != -1 and sql[k + 1:k + 2] == "'":
                        k = sql.find("'", k + 2)
                    if k == -1:
                        return sql
                    j = k
                    continue
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        if sql[j + 1:].strip().rstrip(";").strip():
                            return sql                    # something follows: not the whole query in brackets
                        return sql[:i] + sql[i + 1:j] + sql[j + 1:]
            return sql
    elif head == "UPDATE":
        m = _UPDATE_TARGET.match(sql)
        if m and "." in sql[m.end():]:
            names = [n for n in (m.group(1),) if n] + re.findall(r'(?:"[^"]+"|[\w$#]+)(?=\s*(?:\s+(?:AS\s+)?(?!SET\b)\S+)?\s+SET\b)', sql[:m.end()], re.IGNORECASE)[-1:]
            set_part, rest = _split_set_list(sql[m.end():])
            fixed = []
            for item in set_part:
                target, eq, expr = item.partition("=")
                t = target.strip()
                if "." in t and not t.startswith("(") and t.split(".")[0].strip().strip('"').upper() in {x.strip('"').upper() for x in names}:
                    target = target.replace(t, t.split(".")[-1].strip())
                fixed.append(target + eq + expr)
            return sql[:m.end()] + ",".join(fixed) + rest
    return sql


def _split_set_list(text):
    """The SET list's assignments (split on top-level commas), and what follows it (WHERE ...)."""
    parts, depth, start, i, n, q = [], 0, 0, 0, len(text), None
    while i < n:
        c = text[i]
        if q:
            if c == q:
                q = None
        elif c in "'\"":
            q = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif depth == 0 and c == ",":
            parts.append(text[start:i]); start = i + 1
        elif depth == 0 and re.match(r"(WHERE|RETURNING)\b", text[i:i + 9], re.IGNORECASE) and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in "_$#")):
            parts.append(text[start:i])
            return parts, text[i:]
        i += 1
    parts.append(text[start:])
    return parts, ""


_DML_ALIAS = re.compile(
    r'^(\s*(?:UPDATE|DELETE\s+FROM)\s+(?:"[^"]+"|[\w$#]+)(?:\s*\.\s*(?:"[^"]+"|[\w$#]+))?)'
    r'\s+(?!(?:AS|SET|WHERE|RETURNING|PARTITION|SUBPARTITION|LOG)\b)("[^"]+"|[A-Za-z_][\w$#]*)'
    r'(?=\s+(?:SET|WHERE|RETURNING)\b|\s*;?\s*$)', re.IGNORECASE)

_IS_VIEW_DDL = re.compile(
    r"\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NO)?FORCE\s+|(?:NON)?EDITIONABLE\s+)*"
    r"(?:MATERIALIZED\s+)?VIEW\b", re.IGNORECASE)

# Tables and views the interpreter keeps for itself.  Oracle does not list its
# dictionary in USER_TABLES either, and a script that asked what tables exist
# did not mean these.
def _is_internal_object(name):
    # Asked of the dictionary rather than kept here: two lists of the same
    # thing drift, and this one already had, leaking the sequence and stamp
    # tables into SHOW TABLES after they were added.
    from .dictionary import HIDDEN, VIEW_NAMES
    upper = (name or "").upper()
    return upper != "DUAL" and (upper in HIDDEN or upper in VIEW_NAMES)


# Quoted text of either kind: a string literal, or a quoted identifier -- and
# comments, which are left as they are too: an apostrophe in "-- its first
# column's name" is no string, and taken for one it hid the next lines of a
# CREATE TABLE from the type rewrite (VARCHAR2(400) reached Postgres).
_QUOTED_RE = re.compile(r'"[^"]*"|\'(?:[^\']|\'\')*\'|--[^\n]*|/\*.*?\*/', re.DOTALL)

# The runs of a statement where a "/" is not a division operator: a string, a
# quoted identifier, a block comment (an optimiser hint is one) or a line
# comment.  Ordered so that a "/" opening a comment is consumed as a comment.
_NOT_DIVISION = re.compile(
    r"'(?:[^']|'')*'"       # string literal, '' being an escaped quote
    r'|"[^"]*"'             # quoted identifier
    r"|/\*.*?\*/"           # block comment, including /*+ hints */
    r"|--[^\n]*",           # line comment
    re.DOTALL)


# "emp_seq.NEXTVAL" -- Oracle's spelling of a function call both engines
# write as nextval('emp_seq').  Each name part can be plain or quoted
# ("SCHEMA"."SEQ_NAME".NEXTVAL -- or even "NEXTVAL" with quotes, which is
# how Oracle SQL Developer's DDL export writes it).  The trailing
# NEXTVAL/CURRVAL may itself be quoted and is only matched case-
# insensitively when unquoted; a quoted "NEXTVAL" preserves case per
# Oracle rules but, by convention, is always written in upper case too.
_SEQUENCE_NAME_PART = r'(?:[A-Za-z_][\w$#]*|"[^"]+")'
_SEQUENCE_REFERENCE = re.compile(
    r"(?<![\w.\"])"
    r"((?:" + _SEQUENCE_NAME_PART + r"\s*\.\s*)?"
    + _SEQUENCE_NAME_PART + r")"
    r"\s*\.\s*(?:(NEXTVAL|CURRVAL)\b|\"(NEXTVAL|CURRVAL)\")",
    re.IGNORECASE)


# ROUND(<date>, '<fmt>') is Oracle's date rounding; ROUND(<number>, n) is the
# engine's own, and TRUNC is the same story.  A regex cannot tell them apart:
# the first argument may hold commas and parentheses of its own --
# ROUND(TO_DATE(x, 'YYYY'), 'MM') -- so the arguments are scanned rather than
# matched.
#
# Only the two-argument form needs this.  ROUND(<date>) and TRUNC(<date>) are
# handled by the engines themselves: SQLite by the function registered under
# that name, DuckDB by an overload taking a timestamp, which leaves its own
# numeric versions to do the numbers.
_DATE_ROUNDING = {"ROUND": "round_date", "TRUNC": "trunc_date"}
_ROUND_CALL = re.compile(r"(?<![\w.])(ROUND|TRUNC)\s*\(", re.IGNORECASE)


def rewrite_round_date(sql, backend=None):
    """Send ROUND(date, 'fmt') and TRUNC(date, 'fmt') to the Oracle ones.

    On Postgres, also wrap the numeric form ``ROUND(x, n)`` in a
    ``::numeric`` cast on the first argument: Postgres has
    ``ROUND(numeric, integer)`` and ``ROUND(double precision)`` but
    not ``ROUND(double precision, integer)``, so an aggregate /
    analytic that returns double (PERCENT_RANK, AVG over integer,
    etc.) can't be rounded to a precision without the cast.
    """
    out = []
    at = 0
    while True:
        found = _ROUND_CALL.search(sql, at)
        if found is None:
            out.append(sql[at:])
            return "".join(out)
        inner, close = _balanced(sql, found.end() - 1)
        if inner is None:
            out.append(sql[at:found.end()])
            at = found.end()
            continue
        arguments = _split_arguments(inner)
        verb = found.group(1).upper()
        # A quoted second argument means a format model, so a date is meant.
        if len(arguments) == 2 and arguments[1].strip().startswith("'"):
            out.append(sql[at:found.start()])
            out.append("%s(%s, %s)" % (_DATE_ROUNDING[verb],
                                       arguments[0], arguments[1]))
            at = close
        elif len(arguments) == 2 and backend in ("postgres", "pglite") \
                and verb == "ROUND":
            # Numeric two-argument ROUND on Postgres needs its first
            # argument coerced to numeric.
            out.append(sql[at:found.start()])
            out.append("ROUND(CAST(%s AS NUMERIC), %s)" % (
                arguments[0].strip(), arguments[1].strip()))
            at = close
        else:
            out.append(sql[at:close])
            at = close


# Oracle's REPLACE takes two or three arguments; the two-argument form strips
# the second string from the first. Both target engines have only the three-arg
# form, and DuckDB refuses to shadow a built-in with a user macro of the same
# name -- so a text rewrite is the honest home for this. Report code carries it
# constantly, notably REPLACE(text, chr(10)) to strip newlines out of PL/SQL.
_REPLACE_CALL = re.compile(r"(?<![\w.])REPLACE\s*\(", re.IGNORECASE)

_NVL_CALL = re.compile(r"(?<![\w.])NVL\s*\(", re.IGNORECASE)
_NVL2_CALL = re.compile(r"(?<![\w.])NVL2\s*\(", re.IGNORECASE)
_DECODE_CALL = re.compile(r"(?<![\w.])DECODE\s*\(", re.IGNORECASE)
_TO_DATE_CALL = re.compile(r"(?<![\w.])TO_DATE\s*\(", re.IGNORECASE)
_TO_TIMESTAMP_CALL = re.compile(r"(?<![\w.])TO_TIMESTAMP\s*\(", re.IGNORECASE)

# Oracle-standard row-limit clauses.  SQL:2008 shape, understood by Postgres
# and DuckDB natively but not by SQLite -- rewritten to the ``LIMIT n [OFFSET
# n]`` form every supported engine accepts.
_FETCH_FIRST = re.compile(
    r"\bFETCH\s+(?:FIRST|NEXT)\s+(\d+)\s+ROWS?\s+ONLY\b", re.IGNORECASE)
_OFFSET_ROWS = re.compile(r"\bOFFSET\s+(\d+)\s+ROWS?\b", re.IGNORECASE)


_OFFSET_THEN_LIMIT = re.compile(
    r"\bOFFSET\s+(\d+)\s+LIMIT\s+(\d+)\b", re.IGNORECASE)
_LIMIT_KW = re.compile(r"\bLIMIT\b", re.IGNORECASE)
_LONE_OFFSET = re.compile(
    r"\bOFFSET\s+(\d+)(?=\s*(?:;|\)|$))", re.IGNORECASE)


# Terminators that end an operand of ``||``.  A ``||`` chain runs to the
# nearest one of these at its own paren depth: commas, closing parens,
# semicolons, and every SQL keyword that starts a clause or joins two
# expressions.  Ordering matches Oracle's precedence rules (comparison
# and logical operators have lower precedence than ``||`` so they end
# the chain).
_CONCAT_STOP_KEYWORDS = frozenset({
    "SELECT", "FROM", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "OFFSET",
    "FETCH", "UNION", "INTERSECT", "EXCEPT", "MINUS", "WITH", "INTO", "AS",
    "AND", "OR", "NOT", "WHEN", "THEN", "ELSE", "END", "CASE", "ON", "USING",
    "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "FULL", "CROSS", "NATURAL",
    "SET", "VALUES", "RETURNING", "BETWEEN", "IN", "IS", "LIKE",
    "COLLATE", "PARTITION", "OVER", "ROWS", "RANGE", "GROUPS",
    "PRECEDING", "FOLLOWING", "UNBOUNDED", "CURRENT", "BY",
    # SELECT DISTINCT a || b: the keyword is the select list's, not the operand's
    "DISTINCT", "UNIQUE", "ALL",
})


_SET_OPERATOR = r"(?:UNION(?:\s+ALL)?|INTERSECT|MINUS|EXCEPT)\b"
# A bracket holding a query, also through more brackets: ``MINUS ((SELECT ...))``.
_QUERY_PAREN = re.compile(r"\(\s*(?=(?:\(\s*)*(?:SELECT|WITH)\b)", re.IGNORECASE)
_ENDS_WITH_SET_OP = re.compile(r"\b" + _SET_OPERATOR + r"\s*$", re.IGNORECASE)
_ENDS_WITH_OPENER = re.compile(r"(?:^|\bAS|\()\s*$", re.IGNORECASE)
_STARTS_WITH_SET_OP = re.compile(r"\s*" + _SET_OPERATOR, re.IGNORECASE)


def rewrite_parenthesized_set_operand(sql):
    """``(q1) UNION ALL (q2)`` -> ``SELECT * FROM (q1) UNION ALL SELECT * FROM (q2)``.

    Oracle takes a bracketed query on either side of a set operator;
    SQLite's grammar takes neither.  Read as a subquery in FROM, the bracket
    gives the same rows.  A bracket on the left is only taken where a query
    starts -- after AS, an opening bracket, or at the start -- so that
    ``a IN (SELECT ...) UNION ...`` is left alone.  LEDGER export views
    RK_V and TITLE_OBJECT_CODES_V were refused for these.
    """
    if "(" not in sql:
        return sql
    inserts = []
    for match in _QUERY_PAREN.finditer(sql):
        open_at = match.start()
        if _inside_quote(sql, open_at):
            continue
        before = sql[:open_at]
        if _ENDS_WITH_SET_OP.search(before):
            inserts.append(open_at)
            continue
        if not _ENDS_WITH_OPENER.search(before):
            continue
        close_at = _matching_paren(sql, open_at)
        if close_at is not None and _STARTS_WITH_SET_OP.match(sql, close_at + 1):
            inserts.append(open_at)
    for at in reversed(inserts):
        sql = sql[:at] + "SELECT * FROM " + sql[at:]
    return sql


def _matching_paren(sql, open_at):
    depth, quote = 0, None
    for i in range(open_at, len(sql)):
        ch = sql[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
    return None


_MINUS = re.compile(r"\bMINUS(?=\s*(?:\(|SELECT\b|WITH\b))", re.IGNORECASE)


def rewrite_minus(sql):
    """Oracle's ``MINUS`` is ``EXCEPT`` to every other engine."""
    if "minus" not in sql.lower():
        return sql
    return _MINUS.sub(
        lambda m: m.group(0) if _inside_quote(sql, m.start()) else "EXCEPT", sql)


_EMPTY_LOB = re.compile(r"\bEMPTY_([CB])LOB\s*\(\s*\)", re.IGNORECASE)


def rewrite_empty_lobs(sql, engine_name):
    """``EMPTY_CLOB()`` / ``EMPTY_BLOB()``: a LOB that is there and has no
    length -- not NULL -- which every engine writes as an empty literal."""
    if "empty_" not in sql.lower():
        return sql
    blob = "''::bytea" if engine_name in ("postgres", "pglite") else "X''"
    return _EMPTY_LOB.sub(
        lambda m: m.group(0) if _inside_quote(sql, m.start())
        else ("''" if m.group(1).upper() == "C" else blob), sql)


def _inside_quote(sql, at):
    """Is offset ``at`` inside a '...' literal?  Doubled quotes balance."""
    return sql.count("'", 0, at) % 2 == 1


def rewrite_string_concat(sql):
    """``a || b || c`` -> ``CONCAT(a, b, c)`` for Oracle-null semantics.

    Oracle's ``||`` treats NULL as an empty string: ``'x' || NULL`` yields
    ``'x'``.  Every SQL engine sqlingpl supports follows the SQL-standard
    rule instead: any NULL operand produces NULL.  Rewriting to ``CONCAT``
    -- Postgres, DuckDB, and SQLite (sqlingpl registers a Python UDF on
    older builds; native as of 3.44) all treat NULL as empty here --
    restores Oracle's behaviour on every engine at once.

    Nesting is handled recursively.  ``'x' || ('a' || NULL)`` needs the
    inner chain to become ``CONCAT('a', NULL)`` before the outer chain
    turns into ``CONCAT('x', CONCAT('a', NULL))``.  We rewrite the
    contents of each top-level ``()`` group first, then handle the
    depth-0 chains of the surrounding text.  A chain inside
    ``UPPER(a || b)`` is caught by the same recursion -- the paren group
    is the chain's context, and the recursive step processes it.
    """
    if "||" not in sql:
        return sql               # every statement goes through here; most have none
    return _apply_depth_zero_concats(_rewrite_in_parens(sql))


def _rewrite_in_parens(sql):
    """Rewrite each top-level ``()`` group's content, leaving the surroundings.

    A parenthesised expression is a self-contained scope -- ``||`` chains
    inside it never span the group boundary -- so recursing lets the
    top-level scan of ``sql`` deal only with depth-0 chains.  Protected
    regions (strings, quoted identifiers, comments) are copied through
    verbatim.
    """
    protected = _protected_regions(sql)
    out = []
    i = 0
    n = len(sql)
    while i < n:
        skip = _skip_protected(protected, i)
        if skip is not None:
            out.append(sql[i:skip])
            i = skip
            continue
        ch = sql[i]
        if ch == "(":
            end = _find_matching_paren(sql, i, protected)
            if end is None:
                out.append(ch)
                i += 1
                continue
            inner = sql[i + 1:end]
            out.append("(")
            out.append(rewrite_string_concat(inner))
            out.append(")")
            i = end + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _find_matching_paren(sql, start, protected):
    """The offset of the ``)`` matching the ``(`` at ``start``, or None."""
    depth = 0
    i = start
    n = len(sql)
    while i < n:
        skip = _skip_protected(protected, i)
        if skip is not None:
            i = skip
            continue
        ch = sql[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _apply_depth_zero_concats(sql):
    """Substitute depth-0 ``||`` chains in ``sql`` with ``CONCAT()``.

    Nested chains have already been dealt with by ``_rewrite_in_parens``,
    so any ``||`` this pass sees at depth 0 belongs to a top-level chain.
    """
    protected = _protected_regions(sql)
    pipes = []
    depth = 0
    i = 0
    n = len(sql)
    while i < n:
        skip = _skip_protected(protected, i)
        if skip is not None:
            i = skip
            continue
        ch = sql[i]
        if ch == "(":
            depth += 1
            i += 1
        elif ch == ")":
            depth -= 1
            i += 1
        elif depth == 0 and ch == "|" and i + 1 < n and sql[i + 1] == "|":
            pipes.append((i, 0))
            i += 2
        else:
            i += 1

    if not pipes:
        return sql

    chains = _group_pipe_chains(sql, pipes, protected)
    if not chains:
        return sql

    out = list(sql)
    for chain in reversed(chains):
        start, end, splits = chain
        args = []
        cursor = start
        for pos in splits:
            args.append(sql[cursor:pos].strip())
            cursor = pos + 2
        args.append(sql[cursor:end].strip())
        out[start:end] = _concat_call(args)
    return "".join(out)


_CONCAT_MOST = 100           # Postgres: "cannot pass more than 100 arguments"


def _concat_call(args):
    """CONCAT of the operands, nested once there are more than one call takes
    (a long CLOB comes as a TO_CLOB('...') || TO_CLOB('...') ... of pieces)."""
    while len(args) > _CONCAT_MOST:
        args = ["CONCAT(%s)" % ", ".join(args[i:i + _CONCAT_MOST])
                for i in range(0, len(args), _CONCAT_MOST)]
    return "CONCAT(%s)" % ", ".join(args)


def _protected_regions(sql):
    """List of ``(start, end)`` byte spans the concat pass must not touch.

    Covers string literals, quoted identifiers, and ``-- ...`` /
    ``/* ... */`` comments.  Sorted by start position so a binary
    search / linear walk can look up whether a position sits inside one.
    """
    regions = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            regions.append((i, j))
            i = j
        elif ch == '"':
            j = i + 1
            while j < n and sql[j] != '"':
                j += 1
            regions.append((i, j + 1))
            i = j + 1
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i)
            j = n if j == -1 else j
            regions.append((i, j))
            i = j
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            j = n if j == -1 else j + 2
            regions.append((i, j))
            i = j
        else:
            i += 1
    return regions


def _skip_protected(regions, pos):
    """The end of a protected region covering ``pos``, or None.

    Linear scan is enough here -- the count of protected regions in any
    single SQL statement is small compared to statement length.
    """
    for start, end in regions:
        if start <= pos < end:
            return end
        if start > pos:
            return None
    return None


def _group_pipe_chains(sql, pipes, protected):
    """Group adjacent ``||`` operator positions into chains.

    Two ``||``s belong to the same chain when they sit at the same paren
    depth and the text between them is one operand -- meaning it contains
    no chain-terminator (comma, semicolon, stop keyword) at that depth.

    Returns a list of ``(start, end, [pipe_positions])`` covering the whole
    chain in the source SQL, including its outermost operands.
    """
    chains = []
    i = 0
    while i < len(pipes):
        # Start of a new chain: walk right through consecutive same-depth
        # ``||``s.
        depth = pipes[i][1]
        chain = [pipes[i][0]]
        j = i + 1
        while j < len(pipes):
            here_pos, here_depth = pipes[j]
            if here_depth != depth:
                break
            # Anything between the previous ``||`` and this one that is a
            # chain-terminator at ``depth`` breaks the chain.
            between_start = chain[-1] + 2
            between_end = here_pos
            if _has_terminator(sql, between_start, between_end, protected):
                break
            chain.append(here_pos)
            j += 1
        # Extend to the left operand and the right operand.
        chain_start = _operand_start(sql, chain[0], protected)
        chain_end = _operand_end(sql, chain[-1] + 2, protected)
        if chain_end > chain_start:
            chains.append((chain_start, chain_end, chain))
        i = j
    return chains


def _has_terminator(sql, start, end, protected):
    """Whether an operand-terminating token appears in ``sql[start:end]``."""
    depth = 0
    i = start
    while i < end:
        skip = _skip_protected(protected, i)
        if skip is not None:
            i = min(skip, end)
            continue
        ch = sql[i]
        if ch == "(":
            depth += 1
            i += 1
        elif ch == ")":
            depth -= 1
            i += 1
        elif depth == 0 and ch in ",;":
            return True
        elif depth == 0 and ch in "<>=!":
            # Comparison operators have lower precedence than || and end
            # the operand.  ``!=``, ``<=``, ``>=``, ``<>`` each cover the
            # single-character form too, so a single scan suffices.
            return True
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            word_end = i
            while word_end < end and (sql[word_end].isalnum()
                                       or sql[word_end] == "_"):
                word_end += 1
            upper = sql[i:word_end].upper()
            # A CASE expression at depth 0 is one operand, not a
            # chain terminator; walk through to its END.
            if upper == "CASE":
                inner = _match_case_end(sql, word_end, protected)
                if 0 < inner <= end:
                    i = inner
                    continue
            if upper in _CONCAT_STOP_KEYWORDS:
                return True
            i = word_end
        else:
            i += 1
    return False


def _operand_start(sql, pipe_pos, protected):
    """Walk left from ``pipe_pos`` to find the start of the operand."""
    i = pipe_pos - 1
    # Skip whitespace directly before the ``||``.
    while i >= 0 and sql[i].isspace():
        i -= 1
    if i < 0:
        return 0
    end_of_operand = i + 1
    depth = 0
    while i >= 0:
        skip = _protected_covers(protected, i)
        if skip is not None:
            i = skip - 1
            continue
        ch = sql[i]
        if ch == ")":
            depth += 1
            i -= 1
        elif ch == "(":
            if depth == 0:
                return i + 1
            depth -= 1
            i -= 1
        elif depth == 0 and ch in ",;":
            return i + 1
        elif depth == 0 and ch in "<>=!":
            # Comparison / assignment operators end the operand: the LHS
            # of ``SET x = ENAME || ' end'`` is ``ENAME || ' end'``, not
            # ``x = ENAME``.
            return i + 1
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            word_start = i
            while word_start > 0 and (sql[word_start - 1].isalnum()
                                       or sql[word_start - 1] == "_"):
                word_start -= 1
            upper = sql[word_start:i + 1].upper()
            # The END of a CASE expression on the left of ``||`` is
            # part of the same operand; walk left through to the
            # matching CASE instead of stopping at the END keyword.
            if upper == "END":
                case_start = _match_case_start(sql, word_start, protected)
                if case_start > 0:
                    i = case_start - 1
                    continue
            if upper in _CONCAT_STOP_KEYWORDS:
                return i + 1 + 1     # move past this keyword
            i = word_start - 1
        else:
            i -= 1
    return 0


def _match_case_start(sql, end_pos, protected):
    """Walk left from an ``END`` token's start to find the matching
    ``CASE``.  Returns the index of the ``CASE`` keyword, or 0 if
    nothing matched."""
    depth = 0
    i = end_pos - 1
    while i >= 0:
        skip = _protected_covers(protected, i)
        if skip is not None:
            i = skip - 1
            continue
        ch = sql[i]
        if ch == ")":
            depth += 1
            i -= 1
            continue
        if ch == "(":
            if depth == 0:
                return 0
            depth -= 1
            i -= 1
            continue
        if ch.isalpha() or ch == "_":
            word_start = i
            while word_start > 0 and (sql[word_start - 1].isalnum()
                                       or sql[word_start - 1] == "_"):
                word_start -= 1
            upper = sql[word_start:i + 1].upper()
            if depth == 0 and upper == "END":
                inner = _match_case_start(sql, word_start, protected)
                if inner <= 0:
                    return 0
                i = inner - 1
                continue
            if depth == 0 and upper == "CASE":
                return word_start
            i = word_start - 1
            continue
        i -= 1
    return 0


def _match_case_end(sql, after_case, protected):
    """Return the index past the matching END of a CASE expression
    that starts at ``after_case`` (positioned right after ``CASE``).
    Returns 0 if no matching END is found."""
    depth = 0
    i = after_case
    n = len(sql)
    while i < n:
        skip = _skip_protected(protected, i)
        if skip is not None:
            i = skip
            continue
        ch = sql[i]
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            if depth == 0:
                return 0
            depth -= 1
            i += 1
            continue
        if ch.isalpha() or ch == "_":
            word_end = i
            while word_end < n and (sql[word_end].isalnum()
                                     or sql[word_end] == "_"):
                word_end += 1
            upper = sql[i:word_end].upper()
            if depth == 0 and upper == "CASE":
                inner = _match_case_end(sql, word_end, protected)
                if inner <= 0:
                    return 0
                i = inner
                continue
            if depth == 0 and upper == "END":
                return word_end
            i = word_end
            continue
        i += 1
    return 0


def _operand_end(sql, after_pipe, protected):
    """Walk right from just after the last ``||`` to find operand end.

    The returned position sits at the first character that does NOT belong
    to the operand -- but with any trailing whitespace stepped back over,
    so the surrounding text keeps its own spacing (``... CONCAT(a,b) FROM
    t``, not ``... CONCAT(a,b)FROM t``).
    """
    i = after_pipe
    n = len(sql)
    while i < n and sql[i].isspace():
        i += 1
    depth = 0
    end = n
    # True once a leading operand word has been read at depth 0.  A
    # bare identifier that follows whitespace after another identifier
    # is a column alias (``db.vend_num_seq vendor_id``) and ends the
    # operand; without this the CONCAT rewrite consumed the alias
    # into its own arguments.
    after_word = False
    while i < n:
        ch = sql[i]
        # A quoted identifier at depth 0 after an operand is a column
        # alias (``x.y "COMMODITY_CODE"``).  Check before consulting
        # ``_skip_protected`` -- protected regions include quoted
        # identifiers, and skipping past one silently would swallow
        # the alias into the operand.
        if depth == 0 and ch == '"' and after_word:
            end = i
            break
        skip = _skip_protected(protected, i)
        if skip is not None:
            # A comment is not part of the operand -- ``a || -- why\n b`` still
            # concatenates b -- so only a literal or a quoted name counts as the
            # operand's word.  Counting the comment made b look like an alias:
            # the operand ended at the comment and swallowed the closing ``)``.
            if not sql.startswith(("--", "/*"), i):
                after_word = True
            i = skip
            continue
        if ch == "(":
            depth += 1
            i += 1
        elif ch == ")":
            if depth == 0:
                end = i
                break
            depth -= 1
            i += 1
            after_word = True
        elif depth == 0 and ch in ",;":
            end = i
            break
        elif depth == 0 and ch in "<>=!":
            end = i
            break
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            word_end = i
            while word_end < n and (sql[word_end].isalnum()
                                     or sql[word_end] == "_"):
                word_end += 1
            upper = sql[i:word_end].upper()
            # CASE ... END is one operand; walk through it so the
            # bare CASE token doesn't look like a chain terminator.
            if upper == "CASE" and not after_word:
                end_pos = _match_case_end(sql, word_end, protected)
                if end_pos > 0:
                    i = end_pos
                    after_word = True
                    continue
            if upper in _CONCAT_STOP_KEYWORDS:
                end = i
                break
            if after_word:
                # A second identifier at depth 0 following whitespace
                # after a completed operand is an alias.  ``x.y AS a``
                # would have hit the AS stop keyword; a bare-alias
                # form (``x.y a``) never does.
                end = i
                break
            after_word = True
            i = word_end
        elif depth == 0 and ch == '"':
            # A quoted identifier at depth 0 after an operand is a
            # column alias (``x.y "COMMODITY_CODE"``).  Stop before it.
            if after_word:
                end = i
                break
            close = sql.find('"', i + 1)
            if close < 0:
                end = i
                break
            after_word = True
            i = close + 1
        elif ch == ".":
            # A dot chains identifiers -- ``db.vend_num`` -- so the
            # next word is still part of the same operand, not an alias.
            after_word = False
            i += 1
        else:
            i += 1
    # Step back over any trailing whitespace so the space stays outside
    # the CONCAT.
    while end > after_pipe and sql[end - 1].isspace():
        end -= 1
    return end


def _protected_covers(regions, pos):
    """Whether ``pos`` sits inside a protected region; returns its start."""
    for start, end in regions:
        if start <= pos < end:
            return start
        if start > pos:
            return None
    return None


def rewrite_fetch_first(sql, bare_offset_needs_limit=False):
    """``FETCH FIRST/NEXT n ROWS ONLY`` and ``OFFSET n ROWS`` -> ``LIMIT n``
    and ``OFFSET n``.

    Applied universally: LIMIT / OFFSET are standard everywhere sqlingpl
    supports, and applying the shape on Postgres or DuckDB is a no-op in
    behaviour.  ``PERCENT`` and ``WITH TIES`` are not handled -- both are
    Postgres-only extensions (LIMIT PERCENT is not standard) and no engine
    sqlingpl targets accepts them universally.

    Oracle spells the two clauses ``OFFSET n ROWS FETCH FIRST m ROWS ONLY``
    (OFFSET first).  After the piece-wise rewrite that leaves
    ``OFFSET n LIMIT m``, which SQLite refuses -- it insists on
    ``LIMIT m OFFSET n``.  A final swap normalises the order.  A bare
    OFFSET with no following LIMIT / FETCH also breaks on SQLite; we
    prepend ``LIMIT -1`` so it accepts the clause -- but only when the
    statement has no LIMIT of its own yet, so a second pass over
    already-rewritten SQL is a no-op.
    """
    upper = sql.upper()
    if "FETCH" not in upper and "OFFSET" not in upper:
        return sql
    sql = _sub_outside_quotes(_FETCH_FIRST, r"LIMIT \1", sql)
    sql = _sub_outside_quotes(_OFFSET_ROWS, r"OFFSET \1", sql)
    sql = _sub_outside_quotes(_OFFSET_THEN_LIMIT, r"LIMIT \2 OFFSET \1", sql)
    # OFFSET n at end without a preceding LIMIT anywhere in the statement.
    # SQLite is the only engine that refuses a bare OFFSET; Postgres and
    # DuckDB accept it and reject a LIMIT -1 in turn.  Gated by the caller.
    if bare_offset_needs_limit and not _LIMIT_KW.search(sql):
        sql = _sub_outside_quotes(_LONE_OFFSET, r"LIMIT -1 OFFSET \1", sql)
    return sql


# Oracle 12.2's conversion-error forms:
#   TO_NUMBER(x DEFAULT d ON CONVERSION ERROR [, fmt [, nls]])  -- and TO_DATE,
#   TO_TIMESTAMP, TO_BINARY_DOUBLE / FLOAT, CAST(x AS type DEFAULT d ON CONVERSION ERROR [, fmt])
#   VALIDATE_CONVERSION(x AS type [, fmt [, nls]])  -- 1 when x converts (or is NULL), else 0
# Each becomes a test of whether x converts, then the plain conversion of x or of d.
_CONVERSION_CALL = re.compile(
    r"(?<![\w$#.])(TO_NUMBER|TO_BINARY_DOUBLE|TO_BINARY_FLOAT|TO_DATE|TO_TIMESTAMP|CAST|VALIDATE_CONVERSION)\s*\(",
    re.IGNORECASE)
_ON_CONVERSION_ERROR = re.compile(r"(?is)^(.*?)\s+DEFAULT\s+(.*?)\s+ON\s+CONVERSION\s+ERROR\s*$")
_AS_TYPE = re.compile(r"(?is)^(.*)\s+AS\s+([A-Z_][\w\s(),]*?)\s*$")
_NUMBER_TYPES = re.compile(r"(?i)^(NUMBER|NUMERIC|DECIMAL|DEC|INTEGER|INT|SMALLINT|FLOAT|REAL|DOUBLE\s+PRECISION|BINARY_DOUBLE|BINARY_FLOAT)\b")
_DATE_TYPES = re.compile(r"(?i)^(DATE|TIMESTAMP)\b")
_DATE_NOW = re.compile(r"(?i)^(SYSDATE|SYSTIMESTAMP|CURRENT_DATE|CURRENT_TIMESTAMP|LOCALTIMESTAMP)$")


def _blank_strings(text):
    return re.sub(r"'(?:[^']|'')*'|\"[^\"]*\"", lambda m: "_" * len(m.group(0)), text)


def _conversion_kind(type_text):
    if _NUMBER_TYPES.match(type_text.strip()):
        return "number"
    if _DATE_TYPES.match(type_text.strip()):
        return "date"
    return None


def _converts(kind, value, fmt, backend):
    """SQL that is 1 when ``value`` converts to ``kind`` with ``fmt`` (or is NULL), else 0."""
    if backend == "mariadb":
        return "sqlingpl_sys.sqlingpl_valid_%s(%s, %s)" % (kind, value, "NULL" if fmt is None else fmt)
    return "sqlingpl_valid_%s(CAST(%s AS %s), %s)" % (
        kind, value, "TEXT" if backend != "duckdb" else "VARCHAR",
        "NULL" if fmt is None else "CAST(%s AS %s)" % (fmt, "TEXT" if backend != "duckdb" else "VARCHAR"))


def _convert(kind, value, fmt, backend=None):
    if backend == "mariadb":
        if kind == "number" and fmt is None:
            value = "TRIM(%s)" % value          # MariaDB's TO_NUMBER refuses ' 12 '
        elif fmt is None:
            return "CAST(%s AS DATETIME(6))" % value   # it has no one-argument TO_DATE
    function = "TO_NUMBER" if kind == "number" else "TO_DATE"
    return "%s(%s)" % (function, value if fmt is None else "%s, %s" % (value, fmt))


def _check_literal_default(kind, default, fmt):
    """Oracle converts the default before it knows whether it is needed: TO_NUMBER('12'
    DEFAULT 'zz' ON CONVERSION ERROR) is ORA-01722.  The default can only be a literal or
    a bind (ORA-43907), so a literal one is checked here."""
    from . import formats
    literal = re.fullmatch(r"'((?:[^']|'')*)'", default)
    if literal is None or (fmt is not None and not re.fullmatch(r"'(?:[^']|'')*'", fmt)):
        return
    text = literal.group(1).replace("''", "'")
    mask = None if fmt is None else fmt[1:-1].replace("''", "'")
    if text == "":
        return
    if kind == "number":
        if formats.parse_number(text, mask) in (None, formats._INVALID):
            raise errors.PlsqlError(-1722, "invalid number: unable to convert string value %r to a number" % text)
    elif formats.parse_date(text, mask) is None:
        raise errors.PlsqlError(-1861, "literal does not match format string (%r)" % text)


_SELECT_UNIQUE = re.compile(r"(?i)\bSELECT(\s+)UNIQUE\b")


def rewrite_select_unique(sql):
    """``SELECT UNIQUE`` is Oracle's older spelling of ``SELECT DISTINCT``, still
    accepted -- and in every SQL*Forms 3 list of values that wanted no repeats.
    None of the engines here know it."""
    if "UNIQUE" not in sql.upper():
        return sql
    return _sub_outside_quotes(_SELECT_UNIQUE, r"SELECT\1DISTINCT", sql)


def rewrite_conversion_errors(sql, backend):
    if not re.search(r"(?i)\bCONVERSION\b|VALIDATE_CONVERSION", sql):
        return sql

    def replace(name):
        def build(arguments):
            name_upper = name.upper()
            first = arguments[0] if arguments else ""
            masked = _blank_strings(first)
            original = "%s(%s)" % (name, ", ".join(a.strip() for a in arguments))
            fmt = arguments[1].strip() if len(arguments) > 1 else None
            if name_upper == "VALIDATE_CONVERSION":
                found = _AS_TYPE.match(masked)
                kind = found and _conversion_kind(found.group(2))
                if not kind:
                    return original
                return _converts(kind, first[:found.end(1)].strip(), fmt, backend)
            found = _ON_CONVERSION_ERROR.match(masked)
            if found is None:
                return original
            value = first[:found.end(1)].strip()
            default = first[found.start(2):found.end(2)].strip()
            if name_upper == "CAST":
                typed = _AS_TYPE.match(_blank_strings(value))
                kind = typed and _conversion_kind(typed.group(2))
                if not kind:
                    return original
                value = value[:typed.end(1)].strip()
            else:
                kind = "date" if name_upper in ("TO_DATE", "TO_TIMESTAMP") else "number"
            _check_literal_default(kind, default, fmt)
            if default.upper() == "NULL":
                fallback = "NULL"
            elif kind == "date" and _DATE_NOW.match(default):
                fallback = default
            elif kind == "number" and re.fullmatch(r"[-+]?\s*(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?", default):
                fallback = default
            else:
                fallback = _convert(kind, default, fmt, backend)
            check = _converts(kind, value, fmt, backend)
            if backend == "mariadb":
                # MariaDB works out the THEN branch of a CASE on constants even when the test
                # fails, and TO_DATE('2024-02-30') under TO_CHAR is then an error: hand the
                # conversion NULL instead of the value it would refuse.
                value = "CASE WHEN %s = 1 THEN %s END" % (check, value)
            return "(CASE WHEN %s = 1 THEN %s ELSE %s END)" % (
                check, _convert(kind, value, fmt, backend), fallback)
        return build

    matchers = []
    for name in ("TO_NUMBER", "TO_BINARY_DOUBLE", "TO_BINARY_FLOAT", "TO_DATE", "TO_TIMESTAMP",
                 "CAST", "VALIDATE_CONVERSION"):
        matchers.append((re.compile(r"(?<![\w$#.])%s\s*\(" % name, re.IGNORECASE), replace(name)))
    return _rewrite_nested(sql, matchers)


def rewrite_to_date_to_timestamp(sql):
    """``TO_DATE(str, fmt)`` -> ``TO_TIMESTAMP(str, fmt)::TIMESTAMP``.

    Applied on engines whose native ``DATE`` drops the time component.
    Oracle's ``DATE`` carries a time, and ``TO_DATE`` returns one of those;
    Postgres's ``to_date`` returns a day-only ``date``, so the wrapper
    cast keeps the time part the caller expects.

    Nested calls are rewritten inside-out: ``TO_DATE(TO_CHAR(SYSDATE,
    'YYYY-MM-DD'), 'YYYY-MM-DD')`` becomes ``TO_TIMESTAMP(TO_CHAR(...),
    ...)`` with the cast on the outer call.
    """
    return _rewrite_nested(sql, [(_TO_DATE_CALL, _to_date_replacement),
                                 (_TO_TIMESTAMP_CALL, _to_timestamp_replacement)])


_BANG = re.compile(r"!(?!=)")


def _refuse_factorial_operator(sql):
    """Oracle's only ! is the one in != : SELECT 3! FROM dual is ORA-00927.
    DuckDB reads n! as a factorial, and how a * b! binds changed between its
    versions (1.5 and 2.0), so passing it through gave each DuckDB its own
    answer where Oracle has an error.  Strings, comments and quoted names may
    hold a ! of their own."""
    if "!" not in sql:
        return
    code = re.sub(r'"[^"]*"', lambda m: " " * len(m.group(0)), _strip_sql_noise(sql))
    if _BANG.search(code):
        raise errors.PlsqlError(-927, "missing equal sign")


_TO_CHAR_CALL = re.compile(r"(?<![\w.])TO_CHAR\s*\(", re.IGNORECASE)
# Oracle date elements Postgres's to_char does not have (or spells otherwise).
_PG_MISSING_DATE_ELEMENTS = re.compile(
    r"RR|SYYYY|SCC|SSSSS|SP|YEAR|\bDS\b|\bDL\b|^DS|^DL|DS$|DL$", re.IGNORECASE)


def rewrite_to_char_masks(sql):
    """``TO_CHAR(d, 'literal mask')`` for Postgres, whose to_char reads most of
    Oracle's date elements but not RR / RRRR, SYYYY / SCC, a padded SSSSS,
    spelled numbers (DDSP, DDSPTH), YEAR, DS or DL.  A mask with one of those
    becomes the parts Postgres can do joined to the parts it cannot, each
    worked out from the date: TO_CHAR(d, 'Year DS') is
    sqlingpl_spell_year(...) || to_char(d, ' ') || to_char(d, 'FMMM/FMDD/YYYY').
    Any other mask -- and every number mask -- is left to Postgres as it was."""
    return _rewrite_nested(sql, [(_TO_CHAR_CALL, _to_char_replacement)])


def _to_char_replacement(arguments):
    plain = "TO_CHAR(%s)" % ",".join(arguments)
    if len(arguments) != 2:
        return plain
    found = re.fullmatch(r"\s*'((?:[^']|'')*)'\s*", arguments[1])
    if found is None:
        return plain
    unquoted = re.sub(r'"[^"]*"', "", found.group(1))
    # FM in a date mask: Oracle's holds until the next FM, Postgres's covers
    # one element.  A 9 or 0 makes it a number mask (FM999D99), left alone.
    date_fm = "FM" in unquoted.upper() and not re.search(r"[09]", unquoted)
    if not date_fm and not _PG_MISSING_DATE_ELEMENTS.search(found.group(1)):
        return plain
    from .formats import FM_TOGGLE, _NUMERIC_TOKENS, _tokenize_mask
    value, mask = arguments[0], found.group(1).replace("''", "'")
    pieces = list(_tokenize_mask(mask))
    parts, pending, fm = [], [], False

    def flush():
        if pending:
            # qualified, so a second pass over the statement leaves it be
            parts.append("pg_catalog.to_char(%s, '%s')" % (value, "".join(pending).replace("'", "''")))
            del pending[:]

    def cased(token, expression):
        if token[:2].isupper():
            return expression
        return ("initcap(%s)" if token[0].isupper() else "lower(%s)") % expression

    i = 0
    while i < len(pieces):
        is_token, text = pieces[i]
        i += 1
        if not is_token and text == FM_TOGGLE:
            # Oracle's FM holds until the next one; Postgres's covers the one
            # element after it, so it is written before each while it holds
            fm = not fm
            continue
        if not is_token:
            # literal text, as Postgres reads it: double quotes keep it whole
            pending.append('"%s"' % text.replace('"', '') if text.strip() and not text.isspace()
                           and any(ch.isalpha() for ch in text) else text)
            continue
        upper = text.upper()
        follow = "".join(t for tok, t in pieces[i:i + 4] if not tok).upper()
        spelled = next((s for s in ("SPTH", "THSP", "SP", "TH") if follow.startswith(s)
                        and all(not tok for tok, _ in pieces[i:i + len(s)])), None)
        if upper in _NUMERIC_TOKENS and spelled == "TH":
            # Postgres's own ordinal suffix, cased as formats._suffix_case does
            element = {"RRRR": "YYYY", "RR": "YY"}.get(upper, text)
            pending.append(("FM" if fm else "") + element + ("TH" if text[:2].isupper() else "th"))
            i += 2
        elif upper in _NUMERIC_TOKENS and spelled:
            flush()
            number = "pg_catalog.to_char(%s, '%s')::bigint" % (value, {"RRRR": "YYYY", "RR": "YY"}.get(upper, upper))
            word = "sqlingpl_spell(%s)" if spelled == "SP" else "sqlingpl_spell_ordinal(%s)"
            parts.append(cased(text, word % number))
            i += len(spelled)
        elif upper == "RRRR":
            pending.append("YYYY")
        elif upper == "RR":
            pending.append("YY")
        elif upper in ("SYYYY", "SCC"):
            # signed: a space where a BC year has its minus sign
            pending.append(("" if fm else '" "') + upper[1:])
        elif upper == "SSSSS":
            flush()
            parts.append("lpad(pg_catalog.to_char(%s, 'SSSS'), 5, '0')" % value)
        elif upper in ("YEAR", "SYEAR"):
            flush()
            parts.append(cased(text, "sqlingpl_spell_year(extract(year FROM %s)::int)" % value))
        elif upper == "DS":
            pending.append("FMMM/FMDD/YYYY")
        elif upper == "DL":
            pending.append("FMDay, FMMonth DD, YYYY")
        else:
            pending.append(("FM" if fm else "") + text)
    flush()
    return "(" + " || ".join(parts) + ")" if parts else plain


_BAR_CHART_CALL = re.compile(r"(?<![\w.])BAR_CHART\s*\(", re.IGNORECASE)


def rewrite_bar_chart_boolean(sql):
    """``BAR_CHART(TRUE)`` on an engine whose BOOLEAN is a number (SQLite,
    MariaDB): a literal TRUE or FALSE takes a BOOLEAN's defaults -- maximum 1,
    width 1 -- where 1 would otherwise be taken as 1 out of 100.  Only a
    literal can be told apart; a BOOLEAN column there is a number."""
    if not _BAR_CHART_CALL.search(sql):
        return sql
    return _rewrite_nested(sql, [(_BAR_CHART_CALL, _bar_chart_boolean_replacement)])


def _bar_chart_boolean_replacement(arguments):
    defaults = ["1", "0", "1"]                 # maximum, minimum, width
    if arguments and arguments[0].strip().upper() in ("TRUE", "FALSE") and len(arguments) < 4:
        arguments = arguments + defaults[len(arguments) - 1:]
    return "BAR_CHART(%s)" % ",".join(arguments)


def _to_date_replacement(arguments):
    if len(arguments) >= 2:
        # A mask: read the Oracle way (sqlingpl_to_timestamp in adapters --
        # Postgres's own to_timestamp ignores RR and dated rows came out in
        # 1 BC).  A third, NLS argument has nothing to say here.
        return "sqlingpl_to_timestamp(%s, %s)" % (arguments[0], arguments[1])
    # No mask: the session's default, which is ISO here.  Postgres's own
    # one-argument to_timestamp reads a number of seconds since 1970, so
    # TO_DATE('2025-01-31') failed, and Oracle's '' is NULL.
    return "CAST(NULLIF(CAST(%s AS TEXT), '') AS TIMESTAMP)" % arguments[0]


def _to_timestamp_replacement(arguments):
    if len(arguments) >= 2:
        return "sqlingpl_to_timestamp(%s, %s)" % (arguments[0], arguments[1])
    return "TO_TIMESTAMP(%s)" % ", ".join(arguments)

# ``col->>'$.a.b'`` is JSON-path shorthand SQLite and DuckDB both accept.
# Postgres uses ``jsonb->>'key'`` for a top-level string, or ``jsonb#>>'{a,b}'``
# for a nested one -- and it expects the LHS to be JSON, not TEXT.  Loaders
# store the JSON as TEXT so an explicit ::jsonb cast is folded in as well.
_ORACLE_JSONPATH = re.compile(
    r"([A-Za-z_][\w]*(?:\s*\.\s*[A-Za-z_][\w]*)?)\s*->>\s*'\$\.([^']+)'",
    re.IGNORECASE)


def rewrite_oracle_jsonpath(sql):
    """``col->>'$.a.b'`` -> ``(col)::jsonb#>>'{a,b}'`` (or ``->>`` for one key).

    Applied on Postgres/pgLite paths only.  Preserves whatever came before
    the operator (including qualified ``t.col`` references) and wraps the
    left-hand side in parentheses so it survives a preceding function call
    or an alias like ``t.item``.
    """
    def sub(match):
        col = match.group(1).strip()
        path = match.group(2).strip()
        parts = _split_jsonpath(path)
        if len(parts) == 1:
            return "(%s)::jsonb->>'%s'" % (col, parts[0])
        return "(%s)::jsonb #>> '{%s}'" % (col, ",".join(parts))
    return _ORACLE_JSONPATH.sub(sub, sql)


# Case-sensitive by design: Oracle users write SQL/JSON builtins in
# upper case (``JSON_VALUE(...)``) and the backend-native equivalents
# we emit are lower case (``json_extract(...)`` / ``jsonb_build_object(...)``)
# -- a case-insensitive match would re-process the output on every
# subsequent pipeline pass (open_cursor + execute + prepare each run
# their own rewrites) and double every argument.
_JSON_FN_CALL = re.compile(
    r"(?<![\w.])(JSON_VALUE|JSON_QUERY|JSON_EXISTS|JSON_OBJECT|JSON_ARRAY"
    r"|JSON_OBJECTAGG|JSON_ARRAYAGG|JSON_MERGEPATCH|JSON_SERIALIZE)"
    r"\s*\(")

# ``<expr> IS [NOT] JSON [STRICT|LAX] [WITH[OUT] UNIQUE KEYS]`` -- the
# expression is a string literal (what forms test by hand), a bind,
# an identifier, a function call, or any dotted-column reference, so
# accept them all and recover the full LHS by stepping back from the
# ``IS`` keyword.
_IS_JSON_PREDICATE = re.compile(
    r"\bIS\s+(NOT\s+)?JSON\b"
    r"(?:\s+(?:STRICT|LAX))?"
    r"(?:\s+WITH(?:OUT)?\s+UNIQUE\s+KEYS?)?",
    re.IGNORECASE)


def _match_close_paren(sql, open_pos):
    """Return the position of the ``)`` that pairs with the ``(`` at
    ``open_pos``, respecting string literals + nested parens."""
    depth = 0
    i = open_pos
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            end = i + 1
            while end < len(sql):
                if sql[end] == "'":
                    if end + 1 < len(sql) and sql[end + 1] == "'":
                        end += 2
                        continue
                    break
                end += 1
            i = end + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_top_level(text):
    """Split ``text`` on commas at paren-depth zero, honouring string
    literals.  Used to walk the argument list of a JSON_* call."""
    parts = []
    depth = 0
    start = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            end = i + 1
            while end < len(text):
                if text[end] == "'":
                    if end + 1 < len(text) and text[end + 1] == "'":
                        end += 2
                        continue
                    break
                end += 1
            i = end + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _strip_json_tail(arg_text):
    """Return the text with Oracle's ``RETURNING <type>`` / ``NULL ON
    ERROR`` / ``WITH WRAPPER`` tails removed.  Our engines don't honour
    the type coercion; the string / number value they emit is what the
    caller gets."""
    for marker in ("RETURNING", "NULL ON", "ERROR ON", "DEFAULT",
                   "WITH WRAPPER", "WITHOUT WRAPPER", "WITH CONDITIONAL"):
        pos = re.search(r"\b" + marker.replace(" ", r"\s+") + r"\b",
                        arg_text, re.IGNORECASE)
        if pos:
            arg_text = arg_text[:pos.start()].rstrip()
    return arg_text


def _rewrite_json_object_args(args_text, agg=False):
    """Oracle's JSON_OBJECT: ``KEY k VALUE v, ...`` or ``k VALUE v, ...``
    or ``'k' VALUE v, ...``.  Returns a flat key/value list.

    ``agg`` differentiates JSON_OBJECTAGG (key is a per-row expression,
    pass through verbatim) from JSON_OBJECT (bare identifier means
    the literal string key, wrap in quotes).  Oracle itself keys off
    which function is being called; here, the caller tells us.
    """
    pairs = []
    for part in _split_top_level(args_text):
        s = part
        # Trim leading KEY.
        m = re.match(r"\s*KEY\s+", s, re.IGNORECASE)
        if m:
            s = s[m.end():]
        # key VALUE value  OR  key : value
        m = re.search(r"\s+VALUE\s+", s, re.IGNORECASE)
        if not m:
            m = re.search(r":", s)
        if not m:
            # Oracle's shorthand (``k`` means ``'k' VALUE k`` for OBJECT,
            # ``k VALUE k`` for OBJECTAGG).
            if agg:
                pairs.append((s.strip(), s.strip()))
            else:
                key = s.strip()
                if not (key.startswith("'") and key.endswith("'")):
                    key = "'%s'" % key.replace("'", "''")
                pairs.append((key, s.strip()))
            continue
        key = s[:m.start()].strip()
        val = s[m.end():].strip()
        if not agg and not (key.startswith("'") and key.endswith("'")):
            key = "'%s'" % key.replace("'", "''")
        pairs.append((key, val))
    # Oracle allows a trailing ``ABSENT ON NULL`` / ``NULL ON NULL`` /
    # ``WITH UNIQUE KEYS`` after the last pair; drop it (none of the
    # backends understand the clause and the default behaviour --
    # include the pair -- is what every form means).
    if pairs:
        last_k, last_v = pairs[-1]
        last_v = re.sub(
            r"\s*(ABSENT\s+ON\s+NULL|NULL\s+ON\s+NULL"
            r"|WITH\s+(?:UNIQUE|NO)\s+KEYS)\s*$",
            "", last_v, flags=re.IGNORECASE)
        last_v = re.sub(
            r"\s*(?:RETURNING\s+\w+(?:\s*\([^)]*\))?)\s*$",
            "", last_v, flags=re.IGNORECASE)
        pairs[-1] = (last_k, last_v.strip())
    out = []
    for k, v in pairs:
        out.append(k)
        out.append(v)
    return ", ".join(out)


def _json_fn_body(sql, i, name):
    """Starting at ``i`` (position of ``(``), return (inner_text, end_pos)
    so a sub-rewrite can replace the whole call."""
    close = _match_close_paren(sql, i)
    if close < 0:
        return None, None
    return sql[i + 1:close], close + 1


def rewrite_oracle_json_functions(sql, backend, nested=False):
    """Convert Oracle's SQL/JSON surface to the backend's JSON surface.

    ``backend`` picks the engine's spelling: SQLite + DuckDB share
    ``json_*`` function names; Postgres uses ``jsonb_*`` + path operators.
    The leading ``RETURNING <type>`` / ``NULL ON ERROR`` tails are
    stripped -- our engines don't enforce the type that Oracle's return
    clause requests.  Returns the sql unchanged when nothing matches.

    ``nested`` is set by the recursive calls below when the rewrite is
    producing an expression that will itself be embedded in another
    JSON builder (``JSON_OBJECT`` / ``_OBJECTAGG`` / ``_ARRAYAGG`` with
    a VALUE expression that calls ``JSON_ARRAYAGG`` etc.).  On Postgres
    the outer ``::text`` cast is suppressed so the inner stays as
    jsonb -- otherwise ``jsonb_build_object`` would stringify it, and
    the final JSON would carry a quoted array where a bare array
    belongs.
    """
    out = []
    i = 0
    while True:
        match = _JSON_FN_CALL.search(sql, i)
        if match is None:
            out.append(sql[i:])
            break
        out.append(sql[i:match.start()])
        name = match.group(1).upper()
        body, end = _json_fn_body(sql, match.end() - 1, name)
        if body is None:
            out.append(sql[match.start():])
            break
        body, absent = _json_on_null(body, name)
        args = [_strip_json_tail(a) for a in _split_top_level(body)]
        rewritten = _rewrite_one_json_call(name, args, backend, nested=nested, absent=absent)
        if rewritten is None:
            out.append(sql[match.start():end])
        else:
            out.append(rewritten)
        i = end
    return "".join(out)


_JSON_ON_NULL = re.compile(r"\s+(NULL|ABSENT)\s+ON\s+NULL\b", re.IGNORECASE)


def _json_on_null(body, name):
    """(body without its NULL ON NULL / ABSENT ON NULL, absent?) for the JSON
    generation functions -- Oracle's default is ABSENT for JSON_ARRAY and
    JSON_ARRAYAGG, NULL for JSON_OBJECT and JSON_OBJECTAGG. The clause is the
    one at the call's own level, not one inside a nested call."""
    default = name in ("JSON_ARRAY", "JSON_ARRAYAGG")
    if name not in ("JSON_OBJECT", "JSON_ARRAY", "JSON_OBJECTAGG", "JSON_ARRAYAGG"):
        return body, default
    for found in _JSON_ON_NULL.finditer(body):
        before = body[:found.start()]
        if before.count("(") == before.count(")") and before.count("'") % 2 == 0:
            return body[:found.start()] + body[found.end():], found.group(1).upper() == "ABSENT"
    return body, default


def _rewrite_one_json_call_mariadb(name, args, nested, absent):
    """MariaDB has Oracle's JSON generation functions under their own names;
    JSON_COMPACT writes the result minified, as Oracle does (MariaDB puts a
    space after each ',' and ':'). A nested call stays JSON for its caller. The
    names go out in lower case, as every rewrite here writes them, so that the
    next pass (_JSON_FN_CALL is case-sensitive) does not take them for Oracle's."""
    def text(expr):
        return expr if nested else "json_compact(%s)" % expr
    if name == "JSON_OBJECT":
        inner = rewrite_oracle_json_functions(_rewrite_json_object_args(", ".join(args)), "mariadb", nested=True)
        return text("json_object(%s)" % inner)
    if name == "JSON_ARRAY":
        return text("json_array(%s)" % rewrite_oracle_json_functions(", ".join(args), "mariadb", nested=True))
    if name == "JSON_ARRAYAGG":
        return text("json_arrayagg(%s)" % rewrite_oracle_json_functions(", ".join(args), "mariadb", nested=True))
    if name == "JSON_OBJECTAGG":
        pairs = _rewrite_json_object_args(", ".join(args), agg=True)
        return text("json_objectagg(%s)" % rewrite_oracle_json_functions(pairs, "mariadb", nested=True))
    if name == "JSON_QUERY" and len(args) >= 2:
        return text("json_extract(%s, %s)" % (args[0], args[1]))
    if name == "JSON_MERGEPATCH" and len(args) >= 2:
        return text("json_merge_patch(%s, %s)" % (args[0], args[1]))
    if name == "JSON_SERIALIZE" and args:
        return "json_compact(%s)" % args[0]
    if name == "JSON_VALUE" and len(args) >= 2:
        return "json_value(%s, %s)" % (args[0], args[1])
    if name == "JSON_EXISTS" and len(args) >= 2:
        return "(json_exists(%s, %s) = 1)" % (args[0], args[1])
    return None


def _pg_json_text(expr):
    """JSON text as Oracle writes it, minified (sqlingpl_json_compact). Built with
    Postgres's json functions, not jsonb's: jsonb sorts an object's keys, and
    Oracle keeps them in the order they were given."""
    return "sqlingpl_json_compact((%s)::text)" % expr


def _rewrite_one_json_call(name, args, backend, nested=False, absent=False):
    if backend == "mariadb":
        return _rewrite_one_json_call_mariadb(name, args, nested, absent)
    # pgLite is Postgres compiled to WASM -- same JSON surface
    # (jsonb_*, ::jsonb cast, path operators) as a native Postgres.
    pg = (backend in ("postgres", "pglite"))
    if name == "JSON_VALUE":
        if len(args) < 2:
            return None
        doc, path = args[0], args[1]
        if pg:
            parts = _split_jsonpath(path.strip("'").lstrip("$").lstrip("."))
            if len(parts) == 1:
                return "(%s)::jsonb->>'%s'" % (doc, parts[0])
            return "(%s)::jsonb #>> '{%s}'" % (doc, ",".join(parts))
        if backend == "duckdb":
            # json_extract returns a JSON blob on DuckDB ("Alice",
            # with the quotes); json_extract_string unwraps it the
            # way SQLite's json_extract does for scalars.
            return "json_extract_string(%s, %s)" % (doc, path)
        return "json_extract(%s, %s)" % (doc, path)
    if name == "JSON_QUERY":
        if len(args) < 2:
            return None
        doc, path = args[0], args[1]
        if pg:
            parts = _split_jsonpath(path.strip("'").lstrip("$").lstrip("."))
            # jsonb -> ... returns jsonb; psycopg decodes it to a
            # Python object (list/dict).  Cast to text so DBMS_OUTPUT
            # / || / CAST see a JSON string, matching Oracle.
            if len(parts) == 1:
                return _pg_json_text("(%s)::json->'%s'" % (doc, parts[0]))
            return _pg_json_text("(%s)::json #> '{%s}'" % (doc, ",".join(parts)))
        return "json_extract(%s, %s)" % (doc, path)
    if name == "JSON_EXISTS":
        if len(args) < 2:
            return None
        doc, path = args[0], args[1]
        if pg:
            return "jsonb_path_exists((%s)::jsonb, %s)" % (doc, path)
        return "(json_extract(%s, %s) IS NOT NULL)" % (doc, path)
    if name == "JSON_OBJECT":
        inner = _rewrite_json_object_args(", ".join(args))
        # Recurse: a VALUE expression can itself contain
        # ``JSON_ARRAYAGG(...)`` or any other Oracle SQL/JSON name,
        # and the outer-call rewrite above consumes JSON_OBJECT whole
        # -- the inner call never meets its own rewriter unless we
        # hand the processed args back through.  ``nested=True`` so
        # the inner Postgres cast stays as jsonb instead of ::text,
        # which would make jsonb_build_object stringify it.
        inner = rewrite_oracle_json_functions(inner, backend, nested=True)
        if pg:
            built = "json_build_object(%s)" % inner
            if absent:
                # the members that are not null, in their order
                built = ("(SELECT COALESCE(json_object_agg(e.key, e.value ORDER BY e.n), '{}'::json)"
                         " FROM json_each(%s) WITH ORDINALITY AS e(key, value, n)"
                         " WHERE json_typeof(e.value) <> 'null')" % built)
            if nested:
                return built
            # Return TEXT so DBMS_OUTPUT / || / CAST read a JSON
            # string, not psycopg's Python-dict decoding of jsonb.
            return _pg_json_text(built)
        if absent and backend == "sqlite":
            # merged into {}, a member whose value is null is left out (RFC 7396)
            return "json_patch('{}', json_object(%s))" % inner
        return "json_object(%s)" % inner
    if name == "JSON_ARRAY":
        joined = rewrite_oracle_json_functions(", ".join(args), backend, nested=True)
        if pg:
            built = "json_build_array(%s)" % joined
            if absent:
                built = ("(SELECT COALESCE(json_agg(e.value ORDER BY e.n), '[]'::json)"
                         " FROM json_array_elements(%s) WITH ORDINALITY AS e(value, n)"
                         " WHERE json_typeof(e.value) <> 'null')" % built)
            if nested:
                return built
            return _pg_json_text(built)
        if absent and backend == "sqlite":
            # the elements that are not null, each kept as the JSON it was
            return ("(SELECT json_group_array(CASE type WHEN 'true' THEN json('true')"
                    " WHEN 'false' THEN json('false') WHEN 'object' THEN json(value)"
                    " WHEN 'array' THEN json(value) ELSE value END)"
                    " FROM json_each(json_array(%s)) WHERE type <> 'null')" % joined)
        return "json_array(%s)" % joined
    if name == "JSON_OBJECTAGG":
        pairs = _rewrite_json_object_args(", ".join(args), agg=True)
        kv = pairs.split(", ", 1)
        if len(kv) < 2:
            return None
        key, rest = kv[0], kv[1]
        # ``ORDER BY ...`` is Oracle-valid at the aggregate; peel it
        # off the value side so the backend rewrites can place it
        # correctly (DuckDB's macro refuses it inline; Postgres and
        # SQLite's aggregates accept it right after the args).
        order_m = re.search(r"\s+ORDER\s+BY\b", rest, re.IGNORECASE)
        if order_m is not None:
            value, order = (
                rest[:order_m.start()].rstrip(),
                rest[order_m.start():].strip())
        else:
            value, order = rest, ""
        # Recurse into both key and value: either side can embed a
        # nested JSON function the outer-call rewriter won't see.
        key = rewrite_oracle_json_functions(key, backend, nested=True)
        value = rewrite_oracle_json_functions(value, backend, nested=True)
        keep = " FILTER (WHERE (%s) IS NOT NULL)" % value if absent and backend in (
            "postgres", "pglite", "sqlite") else ""
        if pg:
            # jsonb_object_agg is a real aggregate; serialise so
            # psycopg doesn't decode to a Python dict (unless we are
            # ourselves nested, in which case our caller does the cast).
            agg = "json_object_agg(%s, %s%s)%s" % (
                key, value, (" " + order) if order else "", keep)
            if nested:
                return agg
            return _pg_json_text(agg)
        if backend == "duckdb":
            # DuckDB's DECIMAL(38,10) alias for NUMBER keeps trailing
            # zeros when cast to VARCHAR, which puts "1.0000000000" in
            # the JSON key.  Strip the fractional tail if it is just
            # zeros, so an integer-valued NUMBER key reads as "1".
            key = ("regexp_replace(regexp_replace(CAST(%s AS VARCHAR),"
                   " '\\.\\d*?0+$', ''), '\\.$', '')") % key
            # json_group_object is a Macro Function here; ORDER BY has
            # to live inside array_agg + map_from_entries instead.
            agg = ("to_json(map_from_entries(array_agg("
                   "{'k': %s, 'v': %s}%s)))") % (
                key, value, (" " + order) if order else "")
            return agg
        return "json_group_object(%s, %s%s)%s" % (
            key, value, (" " + order) if order else "", keep)
    if name == "JSON_ARRAYAGG":
        inner = rewrite_oracle_json_functions(", ".join(args), backend, nested=True)
        element = re.split(r"(?i)\s+ORDER\s+BY\s+", inner, 1)[0]
        keep = " FILTER (WHERE (%s) IS NOT NULL)" % element if absent and backend in (
            "postgres", "pglite", "sqlite") else ""
        if pg:
            if nested:
                return "json_agg(%s)%s" % (inner, keep)
            # Serialise jsonb so DBMS_OUTPUT / || / CAST see a JSON
            # string, not psycopg's Python-list decoding.
            return _pg_json_text("json_agg(%s)%s" % (inner, keep))
        if backend == "duckdb":
            # DuckDB's json_group_array is a macro, not an aggregate,
            # so it rejects ORDER BY / DISTINCT / FILTER.  Use
            # ``to_json(array_agg(...))`` which is a real aggregate
            # and honours the Oracle ``JSON_ARRAYAGG(x ORDER BY y)``
            # shape.
            return "to_json(array_agg(%s))" % inner
        return "json_group_array(%s)%s" % (inner, keep)
    if name == "JSON_MERGEPATCH":
        if len(args) < 2:
            return None
        if pg:
            return _pg_json_text("sqlingpl_json_mergepatch((%s)::jsonb, (%s)::jsonb)" % (args[0], args[1]))
        if backend == "duckdb":
            # DuckDB spells RFC 7396 merge-patch as json_merge_patch.
            return "json_merge_patch(%s, %s)" % (args[0], args[1])
        return "json_patch(%s, %s)" % (args[0], args[1])
    if name == "JSON_SERIALIZE":
        if not args:
            return None
        if pg:
            return _pg_json_text("(%s)::json" % args[0])
        if backend == "sqlite":
            # json() writes it minified, as Oracle's JSON_SERIALIZE does
            return "json(%s)" % args[0]
        return "CAST(%s AS TEXT)" % args[0]
    return None


_JSON_TABLE_HEAD = re.compile(r"\bJSON_TABLE\s*\(")

# Oracle overloads EXTRACT: the datetime form ``EXTRACT(YEAR FROM d)``
# and the XML form ``EXTRACT(xml, '/path')``.  The datetime form has a
# bare field name + ``FROM`` + value, no comma; the XML form has a
# comma argument list and the second argument is a string literal.
# Rename the XML variant to a non-reserved UDF so our registered
# function picks it up without clashing with the datetime builtin.
_EXTRACT_XML_HEAD = re.compile(r"\bEXTRACT\s*\(")


_XMLATTR_HEAD = re.compile(r"\b(XMLATTRIBUTES|XMLFOREST)\s*\(", re.IGNORECASE)
_XMLELEMENT_HEAD = re.compile(r"\bXMLELEMENT\s*\(", re.IGNORECASE)
_EXTRACTVALUE_HEAD = re.compile(r"\bEXTRACTVALUE\s*\(", re.IGNORECASE)
_EXISTSNODE_HEAD = re.compile(r"\bEXISTSNODE\s*\(", re.IGNORECASE)
_XMLTYPE_HEAD = re.compile(r"\bXMLTYPE\s*\(", re.IGNORECASE)
_XMLCDATA_HEAD = re.compile(r"\bXMLCDATA\s*\(", re.IGNORECASE)


def rewrite_oracle_xml_for_postgres(sql, backend="postgres"):
    """On Postgres, every Oracle SQL/XML name has a native equivalent
    with close-but-not-identical syntax.  Pass XMLATTRIBUTES / XMLFOREST
    / XMLCONCAT / XMLAGG / XMLCOMMENT / XMLSERIALIZE / XMLTABLE through
    verbatim (same spelling in both dialects) and translate the rest:

    * ``XMLELEMENT("tag", ...)`` -> ``XMLELEMENT(NAME "tag", ...)``.
      Postgres requires the ``NAME`` keyword before the identifier;
      Oracle allows it to be optional.
    * ``XMLTYPE(x)`` -> ``x::xml``.
    * ``EXTRACTVALUE(xml, 'xp')`` -> ``(xpath('xp/text()', xml::xml)
      ::text[])[1]``.
    * ``EXTRACT(xml, 'xp')`` (the XML overload, after
      ``rewrite_oracle_extract_xml`` renamed it to ``EXTRACT_XML``) ->
      ``(xpath('xp', xml::xml))[1]::text``.
    * ``EXISTSNODE(xml, 'xp')`` -> ``xpath_exists('xp', xml::xml)::int``.
    * ``XMLCDATA(x)`` has no Postgres native; stays as our Python UDF
      ``xmlcdata`` -- but Postgres has no way to register it, so a
      form that calls XMLCDATA on Postgres gets ORA-00904 unless the
      app installs the function.  Documented limitation.

    The JSON_TABLE / XMLTABLE rewrites run first and emit a derived
    SELECT over ``json_each``; that step is the SQLite / DuckDB
    shape.  On Postgres we skip those two translators and let
    Postgres's native JSON_TABLE / XMLTABLE handle them -- same
    Oracle-copied syntax.
    """
    # XMLELEMENT("tag", ...) -> XMLELEMENT(NAME "tag", ...).
    #
    # Real Postgres accepts both ``NAME "Emp"`` (quoted, case preserved
    # in the output) and ``NAME emp`` (bare, folded to lowercase).
    # pgLite's WASM parser only accepts the bare form -- the quoted
    # form fails with ``syntax error at or near "'tag'"`` -- and when
    # the identifier is all lowercase to begin with there's nothing
    # the quotes are protecting, so strip them on pgLite.  If the Oracle
    # writer used mixed/upper case to preserve it (``"Emp"``), we leave
    # the quotes in on pgLite and the result is a parse error there --
    # the right answer is a pgLite upstream fix, and the diagnostic
    # error is better than silently losing case.
    def _xmlelement_sub(sql):
        out = []
        i = 0
        while True:
            m = _XMLELEMENT_HEAD.search(sql, i)
            if m is None:
                out.append(sql[i:])
                break
            close = _match_close_paren(sql, m.end() - 1)
            if close < 0:
                out.append(sql[i:])
                break
            body = sql[m.end():close]
            # Insert NAME before the first argument when it isn't
            # already there.  The first arg is either a quoted
            # identifier (``"tag"``) or a bare identifier.
            head = body.lstrip()
            if not re.match(r"NAME\s+", head, re.IGNORECASE):
                lead = body[:len(body) - len(head)]
                # On pgLite: drop ``"lowercase_word"`` quotes --
                # harmless (no case to preserve) and the only form
                # pgLite's parser accepts after NAME.
                stripped = head
                if backend == "pglite":
                    tag_match = re.match(r'"([a-z_][a-z0-9_$#]*)"', head)
                    if tag_match:
                        stripped = tag_match.group(1) + head[tag_match.end():]
                body = lead + "NAME " + stripped
            # Recurse into the body so nested XMLELEMENTs also get NAME.
            body = _xmlelement_sub(body)
            out.append(sql[i:m.end()])
            out.append(body)
            out.append(")")
            i = close + 1
        return "".join(out)
    sql = _xmlelement_sub(sql)

    # XMLTYPE(x) -> (x)::xml.
    def _xmltype_sub(sql):
        out = []
        i = 0
        while True:
            m = _XMLTYPE_HEAD.search(sql, i)
            if m is None:
                out.append(sql[i:])
                break
            close = _match_close_paren(sql, m.end() - 1)
            if close < 0:
                out.append(sql[i:])
                break
            body = sql[m.end():close]
            out.append(sql[i:m.start()])
            out.append("(%s)::xml" % body)
            i = close + 1
        return "".join(out)
    sql = _xmltype_sub(sql)

    # EXTRACTVALUE(xml, 'xp') -> (xpath('xp/text()', xml::xml)::text[])[1]
    def _extractvalue_sub(sql):
        out = []
        i = 0
        while True:
            m = _EXTRACTVALUE_HEAD.search(sql, i)
            if m is None:
                out.append(sql[i:])
                break
            close = _match_close_paren(sql, m.end() - 1)
            if close < 0:
                out.append(sql[i:])
                break
            body = sql[m.end():close]
            parts = _split_top_level(body)
            if len(parts) < 2:
                out.append(sql[i:close + 1])
                i = close + 1
                continue
            xml_expr, path = parts[0], parts[1].strip()
            # Append /text() only for element paths; an @attr path
            # already returns the attribute's text value.
            path_text = path
            if (path_text.startswith("'") and path_text.endswith("'")
                    and not path_text.endswith("text()'")
                    and "@" not in path_text[path_text.rfind("/") + 1:]):
                path_text = path_text[:-1] + "/text()'"
            out.append(sql[i:m.start()])
            out.append("((xpath(%s, (%s)::xml))::text[])[1]"
                       % (path_text, xml_expr))
            i = close + 1
        return "".join(out)
    sql = _extractvalue_sub(sql)

    # EXTRACT_XML(xml, 'xp') -> (xpath('xp', xml::xml))[1]::text
    # (The datetime EXTRACT keeps its own name.)
    _EXTRACT_XML_HEAD_RW = re.compile(r"\bEXTRACT_XML\s*\(", re.IGNORECASE)
    def _extractxml_sub(sql):
        out = []
        i = 0
        while True:
            m = _EXTRACT_XML_HEAD_RW.search(sql, i)
            if m is None:
                out.append(sql[i:])
                break
            close = _match_close_paren(sql, m.end() - 1)
            if close < 0:
                out.append(sql[i:])
                break
            body = sql[m.end():close]
            parts = _split_top_level(body)
            if len(parts) < 2:
                out.append(sql[i:close + 1])
                i = close + 1
                continue
            xml_expr, path = parts[0], parts[1].strip()
            out.append(sql[i:m.start()])
            out.append("((xpath(%s, (%s)::xml))[1])::text"
                       % (path, xml_expr))
            i = close + 1
        return "".join(out)
    sql = _extractxml_sub(sql)

    # XMLCDATA(x) -> '<![CDATA[' || replace(x, ']]>', ']]]]><![CDATA[>') || ']]>'
    # Postgres has no xmlcdata builtin.  The replace() emulates
    # Oracle's embedded-"]]>" guard so a value that itself contains
    # the CDATA terminator still produces a well-formed section.
    def _xmlcdata_sub(sql):
        out = []
        i = 0
        while True:
            m = _XMLCDATA_HEAD.search(sql, i)
            if m is None:
                out.append(sql[i:])
                break
            close = _match_close_paren(sql, m.end() - 1)
            if close < 0:
                out.append(sql[i:])
                break
            body = sql[m.end():close].strip()
            out.append(sql[i:m.start()])
            out.append(
                "('<![CDATA[' || replace(%s, ']]>', ']]]]><![CDATA[>') "
                "|| ']]>')" % body)
            i = close + 1
        return "".join(out)
    sql = _xmlcdata_sub(sql)

    # EXISTSNODE(xml, 'xp') -> xpath_exists('xp', xml::xml)::int
    def _existsnode_sub(sql):
        out = []
        i = 0
        while True:
            m = _EXISTSNODE_HEAD.search(sql, i)
            if m is None:
                out.append(sql[i:])
                break
            close = _match_close_paren(sql, m.end() - 1)
            if close < 0:
                out.append(sql[i:])
                break
            body = sql[m.end():close]
            parts = _split_top_level(body)
            if len(parts) < 2:
                out.append(sql[i:close + 1])
                i = close + 1
                continue
            xml_expr, path = parts[0], parts[1].strip()
            out.append(sql[i:m.start()])
            out.append("(xpath_exists(%s, (%s)::xml))::int"
                       % (path, xml_expr))
            i = close + 1
        return "".join(out)
    sql = _existsnode_sub(sql)

    return sql
_XMLAGG_HEAD = re.compile(r"\bXMLAGG\s*\(", re.IGNORECASE)


def rewrite_xmlagg_order_by(sql):
    """``XMLAGG(expr ORDER BY k)`` -- SQLite aggregates don't honour an
    ORDER BY per aggregate; strip the clause so the aggregate still
    runs.  The emitted output is the concatenation of the group's
    values in the engine's natural order (which is typically rowid
    order on SQLite), close enough for a form that uses XMLAGG for
    "render these rows as one XML blob"."""
    out = []
    i = 0
    while True:
        m = _XMLAGG_HEAD.search(sql, i)
        if m is None:
            out.append(sql[i:])
            break
        close = _match_close_paren(sql, m.end() - 1)
        if close < 0:
            out.append(sql[i:])
            break
        body = sql[m.end():close]
        # Strip an ORDER BY at paren-depth zero inside the body.
        depth = 0
        order_idx = None
        j = 0
        while j < len(body):
            c = body[j]
            if c == "'":
                k = j + 1
                while k < len(body):
                    if body[k] == "'":
                        if k + 1 < len(body) and body[k + 1] == "'":
                            k += 2
                            continue
                        break
                    k += 1
                j = k + 1
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            elif c.upper() == "O" and depth == 0 and \
                    body[j:j + 8].upper() == "ORDER BY":
                order_idx = j
                break
            j += 1
        out.append(sql[i:m.end()])
        out.append(body if order_idx is None else body[:order_idx].rstrip())
        out.append(")")
        i = close + 1
    return "".join(out)


_XMLROOT_HEAD = re.compile(r"\bXMLROOT\s*\(", re.IGNORECASE)


def rewrite_xmlroot_body(sql, backend):
    """``XMLROOT(xml, VERSION 'v' [, STANDALONE YES|NO|NO VALUE])`` ->
    ``XMLROOT(xml, 'v' [, 'YES'|'NO'|''])`` on SQLite / DuckDB where
    the UDF receives bare arguments.  Postgres has the keywords
    natively, so pass through there.
    """
    if backend in ("postgres", "pglite"):
        return sql
    out = []
    i = 0
    while True:
        m = _XMLROOT_HEAD.search(sql, i)
        if m is None:
            out.append(sql[i:])
            break
        close = _match_close_paren(sql, m.end() - 1)
        if close < 0:
            out.append(sql[i:])
            break
        body = sql[m.end():close]
        parts = _split_top_level(body)
        for idx, part in enumerate(parts):
            t = part.strip()
            v = re.match(
                r"VERSION\s+(.+)$", t, re.IGNORECASE | re.DOTALL)
            if v:
                parts[idx] = v.group(1).strip()
                continue
            s = re.match(
                r"STANDALONE\s+(YES|NO|NO\s+VALUE)\b",
                t, re.IGNORECASE)
            if s:
                token = s.group(1).upper()
                if token == "NO VALUE":
                    parts[idx] = "''"
                else:
                    parts[idx] = "'%s'" % token
                continue
        out.append(sql[i:m.end()])
        out.append(", ".join(parts))
        out.append(")")
        i = close + 1
    return "".join(out)


_XMLSERIALIZE_HEAD = re.compile(r"\bXMLSERIALIZE\s*\(", re.IGNORECASE)


def rewrite_xmlserialize_body(sql, backend):
    """Oracle's XMLSERIALIZE wraps the value with keywords neither
    SQLite nor DuckDB parse: ``[CONTENT|DOCUMENT] expr [AS type]
    [ENCODING ...] [VERSION ...] [[NO] INDENT [SIZE n]]``.  The
    Python UDF just needs the value, so strip the Oracle rails to
    just the expression.

    On Postgres the native XMLSERIALIZE honours this surface, but
    ``AS VARCHAR2(n)`` isn't a known type -- normalise VARCHAR2 to
    VARCHAR inside the AS clause so a form ported from Oracle works
    unmodified.
    """
    out = []
    i = 0
    while True:
        m = _XMLSERIALIZE_HEAD.search(sql, i)
        if m is None:
            out.append(sql[i:])
            break
        close = _match_close_paren(sql, m.end() - 1)
        if close < 0:
            out.append(sql[i:])
            break
        body = sql[m.end():close]
        new_body = _rewrite_xmlserialize_one(body, backend)
        out.append(sql[i:m.end()])
        out.append(new_body)
        out.append(")")
        i = close + 1
    return "".join(out)


def _rewrite_xmlserialize_one(body, backend):
    text = body.strip()
    # Drop the leading CONTENT / DOCUMENT keyword if present -- the
    # Python UDF treats both the same, and SQLite's parser rejects
    # the bare keyword entirely.
    m = re.match(r"(?:CONTENT|DOCUMENT)\s+", text, re.IGNORECASE)
    leader_stripped = False
    if m:
        text = text[m.end():]
        leader_stripped = True
    # Find a trailing tail of Oracle options at paren-depth zero:
    # AS <type>, ENCODING ..., VERSION ..., NO INDENT, INDENT [SIZE n].
    # Walk the top level once and remember the earliest keyword start.
    depth = 0
    j = 0
    tail_start = None
    tail_as = None
    while j < len(text):
        c = text[j]
        if c == "'":
            k = _match_single_quote(text, j)
            j = (k + 1) if k >= 0 else len(text)
            continue
        if c == "(":
            depth += 1
            j += 1
            continue
        if c == ")":
            depth -= 1
            j += 1
            continue
        if depth != 0:
            j += 1
            continue
        # Match a keyword start, case-insensitive, word-boundary.
        if j > 0 and text[j - 1].isalnum():
            j += 1
            continue
        rest_upper = text[j:j + 20].upper()
        if rest_upper.startswith("AS "):
            if tail_as is None:
                tail_as = j
            if tail_start is None or j < tail_start:
                tail_start = j
            break
        for kw in ("ENCODING ", "VERSION ", "NO INDENT", "INDENT "):
            if rest_upper.startswith(kw):
                if tail_start is None or j < tail_start:
                    tail_start = j
                break
        else:
            j += 1
            continue
        break
    if backend in ("postgres", "pglite"):
        # Keep the native syntax; just translate VARCHAR2 inside AS.
        rebuilt = text
        if tail_as is not None:
            as_match = re.compile(
                r"(AS\s+)VARCHAR2(\s*\(\s*\d+\s*\))?",
                re.IGNORECASE).match(text, tail_as)
            if as_match:
                replacement = "%sVARCHAR%s" % (
                    as_match.group(1), as_match.group(2) or "")
                rebuilt = (text[:tail_as] + replacement
                           + text[as_match.end():])
        prefix = "CONTENT " if leader_stripped else ""
        return prefix + rebuilt
    # SQLite / DuckDB: strip the Oracle tail entirely.
    if tail_start is not None:
        text = text[:tail_start].rstrip()
    return text


_DUCKDB_XML_RESERVED = re.compile(
    r"\b(XMLELEMENT|XMLATTRIBUTES|XMLFOREST|XMLCONCAT|XMLSERIALIZE"
    r"|XMLPI|XMLROOT|XMLEXISTS)\s*\(",
    re.IGNORECASE)


def rewrite_xml_names_for_duckdb(sql):
    """DuckDB reserves XMLELEMENT / XMLATTRIBUTES / XMLFOREST /
    XMLCONCAT / XMLSERIALIZE as grammar keywords (SQL/XML standard),
    so a UDF cannot be registered under those names -- the parser
    rejects them before catalog lookup.  Rename each call site to
    the ``_ora_`` prefix under which the Python UDFs are installed.
    """
    def repl(m):
        return "_ora_" + m.group(1).lower() + "("
    return _DUCKDB_XML_RESERVED.sub(repl, sql)


_XMLAGG_RW_HEAD = re.compile(r"\bXMLAGG\s*\(", re.IGNORECASE)


def rewrite_xmlagg_to_string_agg(sql):
    """``XMLAGG(expr [ORDER BY k])`` -> ``string_agg(CAST(expr AS
    VARCHAR), '' [ORDER BY k])``.  DuckDB has no UDAF hook, so the
    Python _XmlAggregate class registered on SQLite can't ride along;
    string_agg is DuckDB-native and takes the per-group values in the
    same order.  Oracle allows ``XMLAGG(expr ORDER BY k)`` with the
    ORDER BY *inside* the aggregate -- DuckDB's string_agg accepts
    the same shape (ORDER BY after the separator), so an Oracle form
    that depends on order keeps it on this engine."""
    out = []
    i = 0
    while True:
        m = _XMLAGG_RW_HEAD.search(sql, i)
        if m is None:
            out.append(sql[i:])
            break
        close = _match_close_paren(sql, m.end() - 1)
        if close < 0:
            out.append(sql[i:])
            break
        body = sql[m.end():close]
        # Split off a trailing ORDER BY at paren-depth zero -- the
        # same tokenising rewrite_xmlagg_order_by uses, but kept here
        # so the clause moves across string_agg's separator.
        depth = 0
        order_idx = None
        j = 0
        while j < len(body):
            c = body[j]
            if c == "'":
                k = j + 1
                while k < len(body):
                    if body[k] == "'":
                        if k + 1 < len(body) and body[k + 1] == "'":
                            k += 2
                            continue
                        break
                    k += 1
                j = k + 1
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            elif c.upper() == "O" and depth == 0 and \
                    body[j:j + 8].upper() == "ORDER BY":
                order_idx = j
                break
            j += 1
        if order_idx is None:
            value = body.strip()
            order = ""
        else:
            value = body[:order_idx].rstrip()
            order = " " + body[order_idx:].strip()
        out.append(sql[i:m.start()])
        out.append(
            "string_agg(CAST(%s AS VARCHAR), ''%s)" % (value, order))
        i = close + 1
    return "".join(out)


_XMLTABLE_HEAD = re.compile(r"\bXMLTABLE\s*\(", re.IGNORECASE)


def rewrite_xmltable(sql):
    """``XMLTABLE('/xpath' PASSING xml COLUMNS col TYPE PATH 'xp', ...)``
    rewrites to a derived SELECT over ``json_each(_xmltable_rows(xml,
    '/xpath'), '$') _r`` + a projected ``EXTRACTVALUE(_r.value, 'xp')
    AS col`` per column.  Same shape as JSON_TABLE's rewrite -- the
    helper UDF materialises the per-row XML fragments as a JSON
    array; json_each unpacks them.

    Covered: PASSING <expr>, COLUMNS (col TYPE PATH '…'), ``col FOR
    ORDINALITY``.  Not covered: nested COLUMNS, DEFAULT 'val' ON
    MISSING, path references with namespace prefixes, and the
    correlated form (same caveat as JSON_TABLE).
    """
    out = []
    i = 0
    while True:
        m = _XMLTABLE_HEAD.search(sql, i)
        if m is None:
            out.append(sql[i:])
            break
        out.append(sql[i:m.start()])
        close = _match_close_paren(sql, m.end() - 1)
        if close < 0:
            out.append(sql[m.start():])
            break
        body = sql[m.end():close]
        rewritten = _rewrite_one_xmltable(body)
        if rewritten is None:
            out.append(sql[m.start():close + 1])
        else:
            out.append(rewritten)
        i = close + 1
    return "".join(out)


def _rewrite_one_xmltable(body):
    """body is ``'xpath' PASSING xml_expr COLUMNS (col TYPE PATH 'p',
    ...)``.  Returns the rewritten derived SELECT or None if the
    shape isn't the one we handle."""
    # The row-XPath is a leading string literal.
    stripped = body.lstrip()
    offset = len(body) - len(stripped)
    if not stripped.startswith("'"):
        return None
    end = _match_single_quote(stripped, 0)
    if end < 0:
        return None
    row_xpath = stripped[1:end]
    tail = stripped[end + 1:].lstrip()
    # Optional PASSING clause.
    passing_m = re.match(r"PASSING\s+", tail, re.IGNORECASE)
    if not passing_m:
        return None
    tail = tail[passing_m.end():]
    # Oracle's XMLTABLE column list sits after a ``COLUMNS`` keyword
    # with no outer parens (unlike JSON_TABLE, which does wrap it).
    cols_kw = re.search(r"\bCOLUMNS\b", tail, re.IGNORECASE)
    if cols_kw is None:
        return None
    xml_expr = tail[:cols_kw.start()].rstrip()
    xml_expr = re.sub(r"\s+AS\s+\"[^\"]+\"\s*$", "", xml_expr, flags=re.IGNORECASE)
    cols_body = tail[cols_kw.end():].strip()
    # Accept the optional parens-wrapped form too.
    if cols_body.startswith("("):
        close_rel = _match_close_paren(cols_body, 0)
        if close_rel < 0:
            return None
        cols_body = cols_body[1:close_rel]
    columns = []
    for entry in _split_top_level(cols_body):
        e = entry.strip()
        if not e:
            continue
        parsed = _parse_xmltable_column(e)
        if parsed is None:
            return None
        columns.append(parsed)
    if not columns:
        return None
    projections = []
    for name, kind, path in columns:
        if kind == "ORDINALITY":
            # json_each returns .key as VARCHAR on DuckDB and INTEGER
            # on SQLite; cast makes "+ 1" a numeric op on both.
            projections.append(
                '(CAST(_r.key AS INTEGER) + 1) AS "%s"' % name)
        else:
            projections.append(
                "EXTRACTVALUE(_r.value, '%s') AS \"%s\"" % (path, name))
    return (
        "(SELECT %s FROM json_each(_XMLTABLE_ROWS(%s, '%s'), '$') _r)"
        % (", ".join(projections), xml_expr, row_xpath))


def _match_single_quote(text, pos):
    """Position of the closing quote of the string literal that
    starts at ``pos`` in ``text``.  Honours doubled quotes.  Returns
    -1 if unterminated."""
    i = pos + 1
    while i < len(text):
        if text[i] == "'":
            if i + 1 < len(text) and text[i + 1] == "'":
                i += 2
                continue
            return i
        i += 1
    return -1


def _parse_xmltable_column(entry):
    """Parse one XMLTABLE COLUMNS entry.  Shape is like JSON_TABLE's
    but the PATH tokens are XPath, not JSONPath."""
    text = entry.strip()
    ordinal = re.match(
        r"\s*([A-Za-z_][\w$#]*)\s+FOR\s+ORDINALITY\b", text, re.IGNORECASE)
    if ordinal:
        return (ordinal.group(1), "ORDINALITY", None)
    path_match = re.search(r"\bPATH\s+('(?:[^']|'')*')\s*$", text,
                            re.IGNORECASE)
    if path_match:
        path = path_match.group(1)[1:-1]
        head = text[:path_match.start()].rstrip()
    else:
        path = None
        head = text
    name_match = re.match(r"\s*([A-Za-z_][\w$#]*)", head)
    if name_match is None:
        return None
    name = name_match.group(1)
    if path is None:
        path = name
    return (name, "COLUMN", path)


_XMLELEMENT_HEAD_RW = re.compile(
    r"\b(XMLELEMENT|XMLPI)\s*\(", re.IGNORECASE)


def rewrite_xmlelement_name(sql):
    """``XMLELEMENT("Tag", ...)`` / ``XMLELEMENT(NAME "Tag", ...)`` ->
    ``XMLELEMENT('Tag', ...)``.  Applies to XMLPI as well -- both
    take their first argument as a quoted-identifier element /
    target name.  Oracle takes the element name as a
    quoted-identifier (optionally after ``NAME``); the UDFs we register
    on SQLite / DuckDB take variadic pairs, so the name has to arrive
    as a string literal rather than get bound as a column reference.
    SQLite's historical "quoted literal" quirk masked this on that
    engine, but DuckDB enforces identifier binding properly, so
    without this rewrite ``XMLELEMENT("Emp", ...)`` errors out when
    no column ``Emp`` is in scope -- or worse, picks one up silently
    when there is.

    Postgres has native XMLELEMENT; the Postgres rewrite re-wraps the
    name back as ``NAME "Tag"``, which is what the native parser
    expects.
    """
    out = []
    i = 0
    while True:
        m = _XMLELEMENT_HEAD_RW.search(sql, i)
        if m is None:
            out.append(sql[i:])
            break
        close = _match_close_paren(sql, m.end() - 1)
        if close < 0:
            out.append(sql[i:])
            break
        body = sql[m.end():close]
        parts = _split_top_level(body)
        if not parts:
            out.append(sql[i:close + 1])
            i = close + 1
            continue
        head = parts[0].strip()
        name = re.match(
            r"(?:NAME\s+)?\"([^\"]+)\"\s*$", head, re.IGNORECASE)
        if name is not None:
            parts[0] = "'%s'" % name.group(1).replace("'", "''")
        else:
            # Already a bare identifier / expression; no change.
            pass
        # Recurse into every remaining argument so nested
        # XMLELEMENT("tag", ...) calls inside XMLAGG / XMLATTRIBUTES /
        # XMLFOREST get the same treatment.  Without this, the outer
        # name became ``'tag'`` while every inner ``"tag"`` stayed as
        # a quoted identifier -- DuckDB and strict Postgres then
        # resolved it as a column reference and the whole statement
        # failed with "no such column".  SQLite's lax parsing used to
        # mask this -- it accepts a double-quoted literal as a string
        # when the identifier doesn't resolve -- but we shouldn't
        # rely on that.
        for k in range(1, len(parts)):
            parts[k] = rewrite_xmlelement_name(parts[k])
        out.append(sql[i:m.end()])
        out.append(", ".join(parts))
        out.append(")")
        i = close + 1
    return "".join(out)


def rewrite_xml_alias_args(sql):
    """``XMLATTRIBUTES(expr AS "name", ...)`` / ``XMLFOREST`` -- the
    ``AS "name"`` syntax is Oracle-specific and the backends don't
    accept it inside a function call.  Rewrite each ``expr AS "name"``
    pair to two bare arguments ``expr, 'name'`` so our registered
    UDFs (which take variadic pairs) can consume them positionally."""
    out = []
    i = 0
    while True:
        m = _XMLATTR_HEAD.search(sql, i)
        if m is None:
            out.append(sql[i:])
            break
        close = _match_close_paren(sql, m.end() - 1)
        if close < 0:
            out.append(sql[i:])
            break
        body = sql[m.end():close]
        pieces = []
        for part in _split_top_level(body):
            alias = re.search(
                r"\s+AS\s+(\"([^\"]+)\"|'([^']+)'|([A-Za-z_][\w$#]*))\s*$",
                part, re.IGNORECASE)
            if alias:
                value = part[:alias.start()].strip()
                name = alias.group(2) or alias.group(3) or alias.group(4)
                pieces.append("%s, '%s'" % (value, name.replace("'", "''")))
            else:
                pieces.append(part)
        out.append(sql[i:m.end()])
        out.append(", ".join(pieces))
        out.append(")")
        i = close + 1
    return "".join(out)


def rewrite_oracle_extract_xml(sql):
    out = []
    i = 0
    while True:
        m = _EXTRACT_XML_HEAD.search(sql, i)
        if m is None:
            out.append(sql[i:])
            break
        open_pos = m.end() - 1
        close = _match_close_paren(sql, open_pos)
        if close < 0:
            out.append(sql[i:])
            break
        body = sql[m.end():close]
        parts = _split_top_level(body)
        # XML shape: at least two comma-separated args, with a string
        # literal second arg (the XPath).  Datetime shape: one arg
        # containing ``<field> FROM <value>``, no top-level comma.
        is_xml = (len(parts) >= 2
                  and parts[1].lstrip().startswith("'"))
        out.append(sql[i:m.start()])
        if is_xml:
            out.append("EXTRACT_XML(")
            out.append(body)
            out.append(")")
        else:
            out.append(sql[m.start():close + 1])
        i = close + 1
    return "".join(out)


def rewrite_json_table(sql, backend):
    """Translate ``JSON_TABLE(doc, '$.path[*]' COLUMNS (col TYPE PATH
    '$.a', ...)) [alias]`` into a derived SELECT.  SQLite / DuckDB
    expose ``json_each(doc, '$.path') _j`` as a table-valued function
    + a projected ``json_extract(_j.value, '$.a') AS col`` per column.

    Covered: simple top-level COLUMNS list with ``col TYPE PATH '…'``
    entries + ``col FOR ORDINALITY`` (position in the array, 1-indexed).
    Not covered: nested COLUMNS, FORMAT JSON RETURNING, ``ERROR ON
    ERROR`` / default-on-error tails, exists-column form, and the
    correlated form where ``doc`` references an outer table column
    (SQLite's TVF-in-FROM correlates, but our subquery wrapper is a
    separate scope -- a future lateral-rewrite would need to touch
    the whole statement).  A JSON_TABLE call we don't translate is
    left unchanged -- the engine then reports its own error.
    """
    out = []
    i = 0
    while True:
        m = _JSON_TABLE_HEAD.search(sql, i)
        if m is None:
            out.append(sql[i:])
            break
        out.append(sql[i:m.start()])
        close = _match_close_paren(sql, m.end() - 1)
        if close < 0:
            out.append(sql[m.start():])
            break
        body = sql[m.end():close]
        rewritten = _rewrite_one_json_table(body, backend)
        if rewritten is None:
            out.append(sql[m.start():close + 1])
        else:
            out.append(rewritten)
        i = close + 1
    return "".join(out)


_JSON_COLUMNS_HEAD = re.compile(r"\bCOLUMNS\s*\(", re.IGNORECASE)
_JSON_COLUMN_ENTRY = re.compile(
    r"\s*([A-Za-z_][\w$#]*)"           # col name
    r"(?:\s+(.+?))?"                   # optional type / FOR ORDINALITY
    r"(?:\s+PATH\s+('(?:[^']|'')*'))?" # optional PATH clause
    r"\s*$",
    re.IGNORECASE | re.DOTALL)


def _rewrite_one_json_table(body, backend):
    # Native Postgres gets JSON_TABLE through verbatim: 17+ has it with
    # Oracle-compatible syntax, and we have no Python UDFs registered
    # on a libpq connection to fall back to on 16.  pgLite is Postgres
    # 16 built to WASM -- JSON_TABLE isn't native and no UDFs either,
    # so write out an explicit jsonb_array_elements SELECT instead.
    if backend in ("postgres", "mariadb"):
        # MariaDB has JSON_TABLE too (10.6), with the same syntax
        return None
    # body is "doc, 'path' COLUMNS (col TYPE PATH 'path', …)".  The doc
    # and the root path split on the first top-level comma.
    parts = _split_top_level(body)
    if len(parts) < 2:
        return None
    doc = parts[0]
    rest = ",".join(parts[1:])
    cols_m = _JSON_COLUMNS_HEAD.search(rest)
    if cols_m is None:
        return None
    # The root path is everything before COLUMNS.
    root_path = rest[:cols_m.start()].strip()
    # Strip surrounding quotes to normalise.
    if (root_path.startswith("'") and root_path.endswith("'")
            and len(root_path) >= 2):
        root_path_text = root_path[1:-1]
    else:
        return None
    # The COLUMNS (...) body ends at the matching paren of the
    # ``COLUMNS (`` call.  Find it inside ``rest``, offsetting back
    # to absolute indices in the original body.
    cols_open = cols_m.end() - 1
    close_rel = _match_close_paren(rest, cols_open)
    if close_rel < 0:
        return None
    cols_body = rest[cols_m.end():close_rel]
    columns = []
    for entry in _split_top_level(cols_body):
        e = entry.strip()
        if not e:
            continue
        parsed = _parse_json_table_column(e)
        if parsed is None:
            return None
        columns.append(parsed)
    if not columns:
        return None
    # Root path for json_each: trailing ``[*]`` strips to the array.
    each_path = root_path_text
    if each_path.endswith("[*]"):
        each_path = each_path[:-3]
    if backend == "pglite":
        return _emit_pglite_json_table(doc, each_path, columns)
    projections = []
    for col_name, col_kind, col_path in columns:
        if col_kind == "ORDINALITY":
            # json_each exposes the index as "key" for arrays.  DuckDB
            # types it VARCHAR (SQLite INTEGER); cast makes "+1" numeric
            # on both engines.
            projections.append(
                '(CAST(_j.key AS INTEGER) + 1) AS "%s"' % col_name)
        elif col_path in ("$", ""):
            # The whole element -- for a scalar array (``["a","b"]``)
            # json_each.value is already the scalar on SQLite;
            # json_extract(scalar, '$') errors because the atom isn't
            # valid JSON on its own.  DuckDB's json_each keeps the
            # value JSON-encoded ("a" with quotes), so unwrap it.
            if backend == "duckdb":
                projections.append(
                    "json_extract_string(_j.value, '$') AS \"%s\""
                    % col_name)
            else:
                projections.append('_j.value AS "%s"' % col_name)
        else:
            # SQLite's json_extract returns scalars already unwrapped;
            # DuckDB's returns the JSON-encoded form ("Alice" instead
            # of Alice) so a VARCHAR column keeps the outer quotes.
            # json_extract_string unwraps on DuckDB and matches SQLite's
            # behaviour.
            extract = ("json_extract_string" if backend == "duckdb"
                       else "json_extract")
            projections.append(
                "%s(_j.value, '%s') AS \"%s\""
                % (extract, col_path, col_name))
    return "(SELECT %s FROM json_each(%s, '%s') _j)" % (
        ", ".join(projections), doc, each_path)


def _emit_pglite_json_table(doc, each_path, columns):
    """Write Oracle's ``JSON_TABLE(doc, '$[*]' COLUMNS (...))`` as a
    ``jsonb_array_elements(doc::jsonb) WITH ORDINALITY`` SELECT for
    pgLite (Postgres 16, no native JSON_TABLE and no Python UDFs to
    shim with).  Column paths map to ``_j.value#>>'{a,b,c}'`` reads
    with the Oracle type's text/numeric/boolean cast on top.
    """
    projections = []
    for col_name, col_kind, col_path in columns:
        if col_kind == "ORDINALITY":
            projections.append('_j.ord AS "%s"' % col_name)
            continue
        if col_path in ("$", ""):
            # The whole element -- a scalar array like ``["a","b"]``.
            projections.append('(_j.value #>> \'{}\') AS "%s"' % col_name)
            continue
        # ``$.a.b`` -> {a,b}.  The ``$.`` and ``$`` leaders fall off
        # the walker; anything that doesn't start with ``$`` is read
        # as-is for the rare un-rooted path a hand-written statement
        # might carry.
        trimmed = col_path
        if trimmed.startswith("$."):
            trimmed = trimmed[2:]
        elif trimmed.startswith("$"):
            trimmed = trimmed[1:]
        parts = [p for p in re.split(r"[.\[\]]+", trimmed) if p != ""]
        if not parts:
            projections.append('(_j.value #>> \'{}\') AS "%s"' % col_name)
            continue
        path_literal = "{%s}" % ",".join(parts)
        projections.append(
            "(_j.value #>> '%s') AS \"%s\"" % (path_literal, col_name))
    # jsonb_array_elements wants the array itself: strip a trailing
    # ``$`` / ``$.`` leader off ``each_path`` for the (rare) case of a
    # nested array root; the common ``$`` just means "the whole doc".
    root = each_path
    if root.startswith("$."):
        root = root[2:]
    elif root == "$" or root == "":
        root = None
    else:
        root = root.lstrip("$").lstrip(".")
    doc_expr = "(%s)::jsonb" % doc
    if root:
        parts = [p for p in re.split(r"[.\[\]]+", root) if p != ""]
        doc_expr = "%s#>'{%s}'" % (doc_expr, ",".join(parts))
    return (
        "(SELECT %s FROM jsonb_array_elements(%s) WITH ORDINALITY"
        " AS _j(value, ord))" % (", ".join(projections), doc_expr))


def _parse_json_table_column(entry):
    """Return (col_name, kind, path) where kind is ``ORDINALITY`` or
    the column's type string, and path is the JSON path when present
    or ``$.col_name`` as the default."""
    text = entry.strip()
    ordinal = re.match(
        r"\s*([A-Za-z_][\w$#]*)\s+FOR\s+ORDINALITY\b", text, re.IGNORECASE)
    if ordinal:
        return (ordinal.group(1), "ORDINALITY", None)
    # Pull the PATH clause (optional) off the tail so the type can be
    # anything (NUMBER, VARCHAR2(30), DATE, EXISTS, FORMAT JSON ...).
    path_match = re.search(r"\bPATH\s+('(?:[^']|'')*')\s*$", text,
                            re.IGNORECASE)
    if path_match:
        path = path_match.group(1)[1:-1]
        head = text[:path_match.start()].rstrip()
    else:
        path = None
        head = text
    # First token is the column name; the rest is a type or option
    # string we don't enforce.
    name_match = re.match(r"\s*([A-Za-z_][\w$#]*)", head)
    if name_match is None:
        return None
    name = name_match.group(1)
    if path is None:
        path = "$." + name
    return (name, "COLUMN", path)


def rewrite_is_json(sql, backend):
    """``expr IS [NOT] JSON [STRICT|LAX] [WITH[OUT] UNIQUE KEYS]`` -- a
    predicate that returns TRUE when the expression parses as JSON.
    Rewritten to a backend-native check: SQLite / DuckDB expose
    ``json_valid``; Postgres has no direct equivalent, so we test with
    a ``jsonb`` cast guarded by ``jsonb_typeof``."""
    out = []
    pos = 0
    for m in _IS_JSON_PREDICATE.finditer(sql):
        # Walk backwards from the ``IS`` keyword to recover the LHS.
        start = m.start()
        # Skip whitespace between the LHS and IS.
        j = start - 1
        while j >= 0 and sql[j].isspace():
            j -= 1
        lhs_end = j + 1
        if j < 0:
            # No LHS -- leave the predicate alone.
            out.append(sql[pos:m.end()])
            pos = m.end()
            continue
        # String literal?
        if sql[j] == "'":
            k = j - 1
            while k >= 0:
                if sql[k] == "'":
                    if k > 0 and sql[k - 1] == "'":
                        k -= 2
                        continue
                    break
                k -= 1
            lhs_start = k
        elif sql[j] == ")":
            # Walk back to the matching open paren.
            depth = 1
            k = j - 1
            while k >= 0 and depth > 0:
                if sql[k] == ")":
                    depth += 1
                elif sql[k] == "(":
                    depth -= 1
                k -= 1
            # Include any name immediately preceding the open paren.
            while k >= 0 and (sql[k].isalnum() or sql[k] in "_.$#"):
                k -= 1
            lhs_start = k + 1
        else:
            # Identifier / dotted-column.
            k = j
            while k >= 0 and (sql[k].isalnum() or sql[k] in "_.$#:"):
                k -= 1
            lhs_start = k + 1
        col = sql[lhs_start:lhs_end].strip()
        is_not = m.group(1) is not None
        if backend in ("postgres", "pglite"):
            # Postgres 16 has the predicate itself, and it does not raise on
            # text that is not JSON, as a cast does
            replacement = "(%s) IS %sJSON" % (col, "NOT " if is_not else "")
        else:
            replacement = "json_valid(%s)" % col + (" = 0" if is_not else " = 1")
        out.append(sql[pos:lhs_start])
        out.append(replacement)
        pos = m.end()
    out.append(sql[pos:])
    return "".join(out)


def _split_jsonpath(path):
    """``a.b[0].c`` -> ``['a', 'b', '0', 'c']``.

    Postgres's ``#>>`` takes an ordered path array, so an integer index and
    a string key sit in the same list -- both look like strings to it.  A
    path that only carries one segment is returned as a single-item list so
    the caller can decide whether to use ``->>`` or ``#>>``.
    """
    parts = []
    for chunk in path.split("."):
        current = ""
        i = 0
        while i < len(chunk):
            if chunk[i] == "[":
                if current:
                    parts.append(current)
                    current = ""
                end = chunk.find("]", i)
                if end == -1:
                    current = chunk[i:]
                    break
                parts.append(chunk[i + 1:end])
                i = end + 1
                continue
            current += chunk[i]
            i += 1
        if current:
            parts.append(current)
    return parts


def rewrite_decode(sql, backend=None):
    """``DECODE(a, k1, v1, k2, v2, ..., default)`` -> a CASE expression.

    Oracle's DECODE compares the first argument against each key in turn
    and returns the paired value when they match; a trailing odd argument
    is the default.  DECODE also treats two NULLs as equal (Postgres
    ``=`` on nulls is null), so the emitted CASE spells that out
    explicitly on each pair.

    Postgres has a *different* function of the same name (bytea decoding
    from hex / base64 / escape), and search_path resolution picks it
    first for those signatures.  Rewriting the text sidesteps the name
    collision entirely and works on every engine.
    """
    return _rewrite_nested(sql, [(_DECODE_CALL, lambda arguments: _decode_replacement(arguments, backend))])


def _decode_replacement(arguments, backend=None):
    if len(arguments) < 3:
        return "DECODE(%s)" % ", ".join(arguments)
    target = arguments[0]
    # Odd number of trailing args after the target means the last is the
    # default; even means the last pair is (key, value) with no default.
    pairs, default = _decode_pairs(arguments[1:])
    binds_only = not re.search(r"[A-Za-z_][\w$#]*\s*(?![\w$#(\s])", re.sub(r"'(?:[^']|'')*'", "", target))
    if backend in ("postgres", "pglite") and re.match(r"^\s*\(*\s*\?\s*\)*\s*$", target):
        # a bind alone has no type there: the first literal key gives it one
        literal = next((k.strip() for k, _v in pairs if k.strip().upper() != "NULL"
                        and re.match(r"^(?:'(?:[^']|'')*'|-?\d+(?:\.\d+)?)$", k.strip())), None)
        target = "CAST(%s AS %s)" % (
            target.strip(), "NUMERIC" if literal is not None and not literal.startswith("'") else "TEXT")
    if "?" in _strip_sql_noise(target) and len(pairs) > 1:
        # A bound target written once per WHEN would need its value once per
        # WHEN, and the binds were counted before this rewrite: evaluated
        # once instead, in a one-row table when it is binds and literals only
        # (NULL still matching NULL), else as a simple CASE.
        if binds_only:
            inner = " ".join(["CASE"] + ["WHEN sqlingpl_d.v IS NOT DISTINCT FROM (%s) THEN (%s)" % (k, v)
                                         for k, v in pairs]
                             + ["ELSE (%s) END" % (default if default is not None else "NULL")])
            return "(SELECT %s FROM (SELECT (%s) AS v) sqlingpl_d)" % (inner, target)
        return " ".join(["CASE (%s)" % target] + ["WHEN (%s) THEN (%s)" % (k, v) for k, v in pairs]
                        + ["ELSE (%s) END" % (default if default is not None else "NULL")])
    parts = ["CASE"]
    for key, value in pairs:
        # Oracle's DECODE: two NULLs match.  ``a IS NOT DISTINCT FROM b``
        # is Postgres-standard SQL for that; SQLite and DuckDB parse it too.
        parts.append("WHEN (%s) IS NOT DISTINCT FROM (%s) THEN (%s)"
                     % (target, key, value))
    parts.append("ELSE (%s) END" % (default if default is not None else "NULL"))
    return " ".join(parts)


def _decode_pairs(tail):
    pairs = []
    i = 0
    while i + 1 < len(tail):
        pairs.append((tail[i], tail[i + 1]))
        i += 2
    default = tail[i] if i < len(tail) else None
    return pairs, default


def rewrite_nvl(sql):
    """``NVL(a, b)`` -> ``COALESCE(a, b)``, ``NVL2(a, b, c)`` -> ``CASE WHEN``.

    NVL and NVL2 are Oracle-only spellings for what standard SQL calls
    COALESCE and CASE.  Rewriting them at the text layer lets a Postgres
    engine work with mixed argument types (a signed SQL function with
    ``anyelement`` parameters would demand a single unifying type, so
    ``NVL(sal, 0)`` -- numeric column, integer literal -- rejects).
    SQLite and DuckDB accept the rewrite too because COALESCE / CASE are
    standard SQL; their own NVL handling is now dead code for statement
    text this touches, but stays for calls originating deeper in.

    A call whose bracket does not close is left as it was rather than
    partially rewritten: the engine's own error message is a better guide
    than a mangled one from here.
    """
    return _rewrite_nested(
        sql,
        [(_NVL2_CALL, _nvl2_replacement), (_NVL_CALL, _nvl_replacement)])


def _nvl_replacement(arguments):
    if len(arguments) != 2:
        return "NVL(%s)" % ", ".join(arguments)
    return "COALESCE(%s, %s)" % (arguments[0], arguments[1])


def _nvl2_replacement(arguments):
    if len(arguments) != 3:
        return "NVL2(%s)" % ", ".join(arguments)
    return ("CASE WHEN (%s) IS NOT NULL THEN (%s) ELSE (%s) END"
            % (arguments[0], arguments[1], arguments[2]))


_INSERT_VALUES = re.compile(r"\bVALUES\s*\(", re.IGNORECASE)


_INSERT_COLUMNS = re.compile(
    r'^\s*INSERT\s+INTO\s+(?:"[^"]+"|[\w$#]+)(?:\s*\.\s*(?:"[^"]+"|[\w$#]+))?'
    r'(?:\s+(?!(?:VALUES|SELECT|WITH)\b)[A-Za-z_][\w$#]*)?\s*\((?!\s*(?:SELECT|WITH)\b)', re.IGNORECASE)


def _insert_columns_span(sql):
    """(start, end) of a plain INSERT's column list, else None."""
    match = _INSERT_COLUMNS.match(sql)
    if match is None:
        return None
    inner, close = _balanced(sql, match.end() - 1)
    if inner is None:
        return None
    return match.end(), close


def _insert_values_span(sql):
    """(start, end) of the VALUES list of a plain INSERT, else None."""
    if sql.lstrip()[:6].upper() != "INSERT":
        return None
    at = 0
    while True:
        match = _INSERT_VALUES.search(sql, at)
        if match is None:
            return None
        if _string_literal_covering(sql, match.start(), 0) is None:
            break
        at = match.end()
    inner, close = _balanced(sql, match.end() - 1)
    if inner is None:
        return None
    return match.end(), close


def _rewrite_nested(sql, matchers):
    """Generic depth-and-quote-aware call rewrite over multiple patterns.

    ``matchers`` is a list of ``(compiled_regex, replacement_fn)`` pairs.
    Each replacement_fn receives the already-recursively-rewritten list of
    argument strings and returns the whole replacement text.  A regex that
    starts inside a string literal is skipped like in rewrite_replace_two_arg.
    """
    out = []
    at = 0
    n = len(sql)
    while at < n:
        best = None
        for pattern, fn in matchers:
            m = pattern.search(sql, at)
            if m is None:
                continue
            if best is None or m.start() < best[0].start():
                best = (m, fn)
        if best is None:
            out.append(sql[at:])
            break
        match, fn = best
        literal_end = _string_literal_covering(sql, match.start(), at)
        if literal_end is not None:
            out.append(sql[at:literal_end])
            at = literal_end
            continue
        inner, close = _balanced(sql, match.end() - 1)
        if inner is None:
            out.append(sql[at:match.end()])
            at = match.end()
            continue
        arguments = [_rewrite_nested(a, matchers) for a in _split_arguments(inner)]
        out.append(sql[at:match.start()])
        replacement = fn(arguments)
        # The call's ``)`` separated it from what follows; a replacement
        # ending in a word (CASE ... END) does not.  Oracle takes
        # ``decode(...)as status``; ``ENDas status`` is one identifier.
        if (replacement[-1:].isalnum() or replacement[-1:] in "_$#") and \
                close < n and (sql[close].isalnum() or sql[close] in "_$#\"'"):
            replacement += " "
        out.append(replacement)
        at = close
    return "".join(out)


# SQLite treats these words as the start of a JOIN modifier when
# they follow a table reference -- so ``FROM t inner`` reads as
# ``FROM t INNER JOIN`` and errors.  Oracle happily accepts them as
# a table alias.  Kept narrow: only join-modifier words go here.
# General clause keywords (WHERE, ORDER, GROUP, UNION, ...) never
# appear as an alias in the first place and would never reach the
# regex below as one.
_SQLITE_RESERVED_ALIASES = frozenset({
    "INNER", "OUTER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL",
})
# Clause keywords that end an alias-candidate scan.  The regex below
# reads the token after ``FROM t`` as an alias; when the token is one
# of these it isn't -- it's the next clause.
_ALIAS_STOP_KEYWORDS = frozenset({
    "WHERE", "GROUP", "ORDER", "HAVING", "UNION", "INTERSECT",
    "MINUS", "EXCEPT", "LIMIT", "OFFSET", "FETCH", "FOR",
    "WITH", "CONNECT", "START", "RETURNING", "ON", "USING",
    "JOIN", "SET", "VALUES", "WHEN", "THEN", "ELSE", "END",
    "AND", "OR", "AS",
})

# ``FROM <table>[ AS] <alias>`` or ``JOIN <table>[ AS] <alias>``,
# capturing the alias if present.  Only fires at depth 0 (subquery
# FROMs are handled by the recursive walk below).
_FROM_JOIN_ALIAS = re.compile(
    r"(?<![\w$#])(?P<kw>FROM|JOIN)\b\s+"
    r"(?:(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)\s*\.\s*)?"
    r"(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)"
    r"(?:\s+(?:AS\s+)?"
    r"(?P<alias>[A-Za-z_][\w$#]*))?",
    re.IGNORECASE)


def _quote_reserved_aliases(sql):
    """Quote any FROM / JOIN alias that clashes with a SQLite keyword,
    then quote every ``<alias>.<col>`` reference downstream too.

    Naive but effective for the Oracle-export shapes we see (``FROM
    ledger.expansion_option_v inner WHERE ...``): find the alias
    positions, note which are reserved words, then substitute
    ``<alias>`` -> ``"<alias>"`` in the whole statement where the
    identifier appears at a word boundary.  A reference already
    quoted is left alone.
    """
    reserved = set()
    for m in _FROM_JOIN_ALIAS.finditer(sql):
        alias = m.group("alias")
        if not alias:
            continue
        upper = alias.upper()
        if upper in _ALIAS_STOP_KEYWORDS:
            # Not an alias -- the next clause keyword.
            continue
        if upper in _SQLITE_RESERVED_ALIASES:
            reserved.add(alias)
    if not reserved:
        return sql
    for alias in reserved:
        pattern = re.compile(
            r"(?<![\w$#.\"])" + re.escape(alias) + r"(?![\w$#\"])")
        sql = pattern.sub('"%s"' % alias, sql)
    return sql


def rewrite_replace_two_arg(sql):
    """``REPLACE(x, y)`` -> ``REPLACE(x, y, '')``, honouring depth and quotes.

    Arguments are rewritten first, so a nested two-argument REPLACE inside a
    REPLACE gets its own fix -- ``REPLACE(REPLACE(nm, ','), ';')`` becomes
    ``REPLACE(REPLACE(nm, ',', ''), ';', '')`` in one pass. Report code chains
    two or three of these together to strip a handful of punctuation.

    String literals are stepped over, so a query whose data contains the text
    ``REPLACE(x, y)`` is not mistaken for a call.
    """
    out = []
    at = 0
    while at < len(sql):
        found = _REPLACE_CALL.search(sql, at)
        if found is None:
            out.append(sql[at:])
            break
        # A match that starts inside a string literal is not a call. Skip to
        # the end of the enclosing literal and continue.
        literal_end = _string_literal_covering(sql, found.start(), at)
        if literal_end is not None:
            out.append(sql[at:literal_end])
            at = literal_end
            continue
        inner, close = _balanced(sql, found.end() - 1)
        if inner is None:
            out.append(sql[at:found.end()])
            at = found.end()
            continue
        arguments = [rewrite_replace_two_arg(a) for a in _split_arguments(inner)]
        out.append(sql[at:found.start()])
        if len(arguments) == 2:
            out.append("REPLACE(%s, %s, '')" % (arguments[0], _null_as_empty(arguments[1])))
        elif len(arguments) == 3:
            # Oracle reads a NULL search or replacement as '' -- REPLACE(t,
            # '[X]', NULL) removes the placeholder -- where SQLite and Postgres
            # return NULL for the whole thing.  A template filled field by field
            # came back empty as soon as one field was.
            out.append("REPLACE(%s, %s, %s)" % (arguments[0], _null_as_empty(arguments[1]),
                                                _null_as_empty(arguments[2])))
        else:
            out.append("REPLACE(%s)" % ", ".join(arguments))
        at = close
    return "".join(out)


_PAD_CALL = re.compile(r"(?<![\w.$#])([LR]PAD)\s*\(", re.IGNORECASE)


def rewrite_pad_for_duckdb(sql):
    """Oracle's LPAD / RPAD on DuckDB, whose own take a string and an INTEGER width
    and three arguments, nothing else.  Oracle's width is any number -- LENGTH(c) + 2
    is a BIGINT there, 2.7 a DECIMAL, both refused -- the pad is ' ' when left off,
    the string may be a number or a date (LPAD(id, 6, '0')), and a width of 0 or
    less is NULL, not ''.  So: TO_CHAR of the string, TRUNC of the width as an
    INTEGER, the pad filled in.  Literals are stepped over, as in
    rewrite_replace_two_arg."""
    if not _PAD_CALL.search(sql):
        return sql
    out, at = [], 0
    while at < len(sql):
        found = _PAD_CALL.search(sql, at)
        if found is None:
            out.append(sql[at:])
            break
        literal_end = _string_literal_covering(sql, found.start(), at)
        if literal_end is not None:
            out.append(sql[at:literal_end])
            at = literal_end
            continue
        if sql[max(0, found.start() - 7):found.start()] == "NULLIF(" and found.group(1).islower():
            out.append(sql[at:found.end()])          # rewritten already: prepare() and execute() both run this
            at = found.end()
            continue
        inner, close = _balanced(sql, found.end() - 1)
        if inner is None:
            out.append(sql[at:found.end()])
            at = found.end()
            continue
        arguments = [rewrite_pad_for_duckdb(a) for a in _split_arguments(inner)]
        out.append(sql[at:found.start()])
        if len(arguments) in (2, 3):
            text = arguments[0].strip()
            if not re.fullmatch(r"'(?:[^']|'')*'", text):
                text = "to_char(%s)" % text
            fill = arguments[2] if len(arguments) == 3 else "' '"
            out.append("NULLIF(%s(%s, CAST(trunc(%s) AS INTEGER), %s), '')"
                       % (found.group(1).lower(), text, arguments[1].strip(), fill.strip()))
        else:
            out.append("%s(%s)" % (found.group(1), ", ".join(arguments)))
        at = close
    return "".join(out)


_REGEXP_REPLACE_CALL = re.compile(r"(?<![\w.$#])(REGEXP_REPLACE)\s*\(", re.IGNORECASE)


def rewrite_regexp_replace(sql, backend):
    """Oracle's REGEXP_REPLACE replaces every match unless an occurrence says which;
    Postgres's and DuckDB's own replace the first.  REGEXP_REPLACE('a1b2', '[0-9]', '#')
    was 'a#b2' on both, and a Christmas tree's ornaments stopped after one.

    Postgres: onto its start / N form, N 0 being every match (PostgreSQL 16+).
    DuckDB: the 'g' option for the plain forms; with a position or occurrence, the
    Oracle-exact Python one SQLite uses.  A NULL replacement removes the matches, as
    in Oracle -- Postgres's and DuckDB's return NULL.  Six arguments (a match
    parameter) are left to each engine as before."""
    if not _REGEXP_REPLACE_CALL.search(sql):
        return sql
    out, at = [], 0
    while at < len(sql):
        found = _REGEXP_REPLACE_CALL.search(sql, at)
        if found is None:
            out.append(sql[at:])
            break
        literal_end = _string_literal_covering(sql, found.start(), at)
        if literal_end is not None:
            out.append(sql[at:literal_end])
            at = literal_end
            continue
        if found.group(1).islower() and sql[max(0, found.start() - 9):found.start()].upper().endswith("SQLINGPL_"):
            out.append(sql[at:found.end()])
            at = found.end()
            continue
        inner, close = _balanced(sql, found.end() - 1)
        if inner is None:
            out.append(sql[at:found.end()])
            at = found.end()
            continue
        args = [rewrite_regexp_replace(a, backend).strip() for a in _split_arguments(inner)]
        if found.group(1) == "regexp_replace" and (
                len(args) == 3 and backend == "mariadb" and args[2].startswith("COALESCE(")
                or len(args) == 4 and args[3] == "'g'" and args[2].startswith("COALESCE(")
                or len(args) == 5 and args[3].startswith("CAST(") and args[4].startswith("CAST(")):
            out.append(sql[at:close])            # this rewrite's own output: prepare() and execute() both run it
            at = close
            continue
        out.append(sql[at:found.start()])
        if backend == "duckdb" and len(args) == 6:
            # a match parameter: DuckDB's options are not Oracle's ('n', 'x')
            repl = "COALESCE(%s, '')" % (args[2] if args[2].upper() != "NULL" else "''")
            out.append("sqlingpl_regexp_replace(%s)" % ", ".join([args[0], args[1], repl] + args[3:]))
        elif len(args) in (2, 3, 4, 5):
            src, pat = args[0], args[1]
            # always COALESCE(...): the form this rewrite knows as its own on a second pass
            repl = "COALESCE(%s, '')" % (args[2] if len(args) > 2 and args[2].upper() != "NULL" else "''")
            if backend == "mariadb":
                # MariaDB's takes exactly three and replaces every match; a start position
                # is the part before it kept as is.  A given occurrence it cannot do.
                position = args[3] if len(args) > 3 else "1"
                occurrence = args[4] if len(args) > 4 else "0"
                if occurrence.strip() != "0":
                    out.append("%s(%s)" % (found.group(1), ", ".join(args)))
                elif position.strip() == "1":
                    out.append("regexp_replace(%s, %s, %s)" % (src, pat, repl))
                else:
                    out.append("CONCAT(SUBSTR(%s, 1, %s - 1), regexp_replace(SUBSTR(%s, %s), %s, %s))"
                               % (src, position, src, position, pat, repl))
            elif backend == "duckdb":
                if len(args) <= 3:
                    out.append("regexp_replace(%s, %s, %s, 'g')" % (src, pat, repl))
                else:
                    out.append("sqlingpl_regexp_replace(%s)" % ", ".join([src, pat, repl] + args[3:]))
            else:
                position = args[3] if len(args) > 3 else "1"
                occurrence = args[4] if len(args) > 4 else "0"
                out.append("regexp_replace(%s, %s, %s, CAST(%s AS INTEGER), CAST(%s AS INTEGER))"
                           % (src, pat, repl, position, occurrence))
        else:
            out.append("%s(%s)" % (found.group(1), ", ".join(args)))
        at = close
    return "".join(out)


_NON_EMPTY_LITERAL = re.compile(r"\s*(?:'(?:[^']|'')+'|-?\d+(?:\.\d+)?)\s*\Z")


def _null_as_empty(argument):
    """``x`` -> ``COALESCE(x, '')`` unless it cannot be NULL (a non-empty literal)."""
    if _NON_EMPTY_LITERAL.match(argument):
        return argument
    return "COALESCE(%s, '')" % argument.strip()


def _string_literal_covering(sql, position, since):
    """The end index of the string literal that covers ``position``, or None.

    Walks from ``since`` -- the last known code position -- to ``position``
    tracking whether we are inside a ``'...'`` literal, and if so returns the
    index past its closing quote so a caller can jump over it. `''` inside a
    literal is an escaped quote, not two adjacent literals.
    """
    in_string = False
    at = since
    while at < position:
        if sql[at] == "'":
            if in_string and at + 1 < len(sql) and sql[at + 1] == "'":
                at += 2                     # escaped quote
                continue
            in_string = not in_string
        at += 1
    if not in_string:
        return None
    # Find the closing quote.
    while at < len(sql):
        if sql[at] == "'":
            if at + 1 < len(sql) and sql[at + 1] == "'":
                at += 2
                continue
            return at + 1
        at += 1
    return len(sql)


def _split_arguments(text):
    """Split an argument list on its top-level commas."""
    parts, depth, current, quote = [], 0, [], None
    for char in text:
        if quote:
            current.append(char)
            if char == quote:
                quote = None
            continue
        if char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return parts


# LISTAGG(expr, sep) WITHIN GROUP (ORDER BY ...) -- both engines can order an
# aggregate, they just spell it differently from Oracle.
_LISTAGG = re.compile(r"(?<![\w.])LISTAGG\s*\(", re.IGNORECASE)
_WITHIN_GROUP = re.compile(r"\s*WITHIN\s+GROUP\s*\(", re.IGNORECASE)


def rewrite_listagg(sql, sqlite=True):
    """``LISTAGG(x, ',') WITHIN GROUP (ORDER BY y)`` into ``string_agg``."""
    out = []
    at = 0
    while True:
        found = _LISTAGG.search(sql, at)
        if found is None:
            out.append(sql[at:])
            return "".join(out)
        inner, close = _balanced(sql, found.end() - 1)
        if inner is None:
            out.append(sql[at:found.end()])
            at = found.end()
            continue
        out.append(sql[at:found.start()])

        ordering = ""
        after = _WITHIN_GROUP.match(sql, close)
        if after is not None:
            clause, close = _balanced(sql, after.end() - 1)
            if clause is not None:
                ordering = " " + clause.strip()
        # ON OVERFLOW TRUNCATE ['...'] [WITH | WITHOUT COUNT] / ON OVERFLOW ERROR
        # (12.2): the engines here have no 4000- or 32767-byte limit to overflow
        inner = re.sub(r"(?is)\s+ON\s+OVERFLOW\s+(?:ERROR|TRUNCATE(?:\s+'(?:[^']|'')*')?"
                       r"(?:\s+WITH(?:OUT)?\s+COUNT)?)\s*$", "", inner)
        arguments = _split_arguments(inner)
        if len(arguments) == 1:
            # Oracle's one-argument form joins with nothing between.
            arguments.append("''")
        distinct = re.match(r"(?is)^\s*DISTINCT\s+", arguments[0])
        if distinct and sqlite:
            # LISTAGG (DISTINCT x, sep) (19c): SQLite takes DISTINCT only in an
            # aggregate of one argument -- sqlingpl_listagg_distinct, ordered as
            # the WITHIN GROUP asks (by the value, the only order DISTINCT allows)
            out.append("sqlingpl_listagg_distinct(%s, %s, %d)" % (
                arguments[0][distinct.end():].strip(), arguments[1].strip(),
                bool(re.search(r"(?i)\bDESC\b", ordering))))
            at = close
            continue
        out.append("string_agg(%s, %s%s)"
                   % (arguments[0].strip(), arguments[1].strip(), ordering))
        at = close


# agg(x) KEEP (DENSE_RANK FIRST|LAST ORDER BY key [ASC|DESC]) -- Oracle's
# "the value from the first row by key". SQLite has no such clause; its
# aggregate sqlingpl_keep (sql_functions._KeepAggregate) does the same.
_KEEP = re.compile(r"\)\s*KEEP\s*\(\s*DENSE_RANK\s+(FIRST|LAST)\s+ORDER\s+BY\s+", re.IGNORECASE)
_KEEP_FUNCTIONS = ("MAX", "MIN", "SUM", "COUNT", "AVG")


def rewrite_keep(sql, backend="sqlite"):
    """``MAX(x) KEEP (DENSE_RANK FIRST ORDER BY y DESC)`` into
    ``sqlingpl_keep('MAX', x, y, 0, 1)`` on SQLite. One ordering key; anything
    else is left as written.

    On Postgres, the aggregate over the group's rows whose key is the first
    (or last) one, ties and all -- the key found by ordering the group's keys
    with Oracle's NULL placing (NULLS LAST ascending, FIRST descending)::

        (SELECT MAX(u.v) FROM (SELECT unnest(array_agg(x)) AS v, unnest(array_agg(y)) AS k) u
          WHERE u.k IS NOT DISTINCT FROM (array_agg(y ORDER BY y DESC NULLS FIRST))[1])

    (an aggregate may not sit in a FROM function, but may in a subquery's select list)
    """
    out, at = [], 0
    while True:
        found = _KEEP.search(sql, at)
        if found is None:
            out.append(sql[at:])
            return "".join(out)
        close_call = found.start()                     # the aggregate's ")"
        depth, open_call = 0, -1
        for k in range(close_call, -1, -1):
            if sql[k] == ")":
                depth += 1
            elif sql[k] == "(":
                depth -= 1
                if depth == 0:
                    open_call = k
                    break
        name = re.search(r"([A-Za-z_]+)\s*$", sql[:open_call]) if open_call > 0 else None
        clause_open = found.group(0).index("(") + found.start()
        clause, clause_close = _balanced(sql, clause_open)
        if name is None or name.group(1).upper() not in _KEEP_FUNCTIONS or clause is None:
            out.append(sql[at:found.end()])
            at = found.end()
            continue
        order = sql[found.end():clause_close - 1].strip()
        direction = re.search(r"\s+(ASC|DESC)\s*$", order, re.IGNORECASE)
        key = order[:direction.start()] if direction else order
        if len(_split_arguments(key)) != 1 or re.search(r"\bNULLS\b", key, re.IGNORECASE):
            out.append(sql[at:found.end()])
            at = found.end()
            continue
        value = sql[open_call + 1:close_call].strip()
        if value == "*":
            value = "1"
        last = found.group(1).upper() == "LAST"
        descending = bool(direction and direction.group(1).upper() == "DESC")
        out.append(sql[at:name.start()])
        if backend in ("postgres", "pglite"):
            # the first key of the order Oracle ranks by; LAST is the first of the reverse
            first_desc = descending != last
            if sql[open_call + 1:close_call].strip() == "*":
                # COUNT(*): an array_agg of a constant belongs to the subquery
                # (one row); one of the outer key, never NULL, counts the group's
                value = "(%s) IS NULL" % key.strip()
            out.append("(SELECT %s(u.v) FROM (SELECT unnest(array_agg(%s)) AS v, unnest(array_agg(%s)) AS k) u"
                       " WHERE u.k IS NOT DISTINCT FROM (array_agg(%s ORDER BY %s %s))[1])" % (
                           name.group(1).upper(), value, key.strip(), key.strip(), key.strip(),
                           "DESC NULLS FIRST" if first_desc else "ASC NULLS LAST"))
        else:
            out.append("sqlingpl_keep('%s', %s, %s, %d, %d)" % (
                name.group(1).upper(), value, key.strip(), 1 if last else 0, 1 if descending else 0))
        at = clause_close


# RATIO_TO_REPORT(expr) OVER (window) -> (expr / NULLIF(SUM(expr) OVER
# (window), 0)).  Oracle computes a row's share of its partition total;
# none of SQLite / DuckDB / Postgres carry the name, so expand to the
# explicit division.  NULLIF around the SUM so a partition that sums to
# zero reports NULL rather than division-by-zero.
_RATIO_TO_REPORT = re.compile(
    r"(?<![\w.])RATIO_TO_REPORT\s*\(", re.IGNORECASE)
_OVER_HEAD = re.compile(r"\s*OVER\s*\(", re.IGNORECASE)


def rewrite_ratio_to_report(sql):
    out = []
    at = 0
    while True:
        found = _RATIO_TO_REPORT.search(sql, at)
        if found is None:
            out.append(sql[at:])
            return "".join(out)
        close = _match_close_paren(sql, found.end() - 1)
        if close < 0:
            out.append(sql[at:found.end()])
            at = found.end()
            continue
        expr = sql[found.end():close]
        over = _OVER_HEAD.match(sql, close + 1)
        if over is None:
            out.append(sql[at:close + 1])
            at = close + 1
            continue
        over_close = _match_close_paren(sql, over.end() - 1)
        if over_close < 0:
            out.append(sql[at:over.end()])
            at = over.end()
            continue
        window = sql[over.end() - 1:over_close + 1]  # "(...)"
        out.append(sql[at:found.start()])
        out.append("((%s) / NULLIF(SUM(%s) OVER %s, 0))"
                   % (expr.strip(), expr.strip(), window))
        at = over_close + 1


# ROWNUM: a filter on it becomes a row limit, and a bare mention becomes the
# row's number.  Oracle numbers rows *before* ORDER BY, so a query that both
# orders and limits gets a different answer here -- see the README.
_ROWNUM_PREDICATE = re.compile(
    r"(?<![\w.])ROWNUM\s*(<=|<|=)\s*(\d+)", re.IGNORECASE)
_ROWNUM_BARE = re.compile(r"(?<![\w.])ROWNUM(?![\w(])", re.IGNORECASE)
_ROWNUM_SELECT_ITEM = re.compile(
    r"((?:\bSELECT|,)\s*)SQLINGPL\$ROWNUM(\s*(?:,|\bFROM\b))", re.IGNORECASE)
_HAS_LIMIT = re.compile(r"(?<![\w.])(LIMIT|FETCH)\s", re.IGNORECASE)


_ORDER_BY_KW = re.compile(r"(?i)\bORDER\s+BY\b")
_ORDER_END_KW = re.compile(r"(?i)\b(LIMIT|OFFSET|FETCH|FOR|UNION|INTERSECT|EXCEPT|MINUS|ROWS|RANGE|GROUPS|SEPARATOR)\b")


def _innermost_open_paren(text, position):
    """Where the parenthesis enclosing ``position`` opens, or None at the top level."""
    depth = 0
    for i in range(position - 1, -1, -1):
        if text[i] == ")":
            depth += 1
        elif text[i] == "(":
            if depth == 0:
                return i
            depth -= 1
    return None


def _select_aliases(masked, sql, start, end):
    """The select list's ``alias -> expression`` for the query whose text runs from
    ``start`` to ``end`` (its first top-level SELECT ... FROM)."""
    depth, i, select_at, from_at = 0, start, None, None
    while i < end:
        c = masked[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif depth == 0 and (i == 0 or not (masked[i - 1].isalnum() or masked[i - 1] in "_$#.")):
            if select_at is None and re.match(r"(?i)SELECT\b", masked[i:]):
                select_at = i + 6
            elif select_at is not None and re.match(r"(?i)FROM\b", masked[i:]):
                from_at = i
                break
        i += 1
    if select_at is None or from_at is None:
        return {}
    aliases, depth, item_start = {}, 0, select_at
    for i in range(select_at, from_at + 1):
        c = masked[i] if i < from_at else ","
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "," and depth == 0:
            found = re.fullmatch(r"(?is)\s*(.*?\S)\s+(?:AS\s+)?([A-Za-z_][\w$#]*)\s*",
                                 masked[item_start:i])
            if found and "(" in found.group(1):
                aliases[found.group(2).lower()] = sql[item_start + found.start(1):item_start + found.end(1)]
            item_start = i + 1
    return aliases


def rewrite_oracle_null_ordering(sql, spell=True):
    """Oracle sorts NULLs last ascending and first descending; SQLite and MariaDB the other
    way round.  Each ORDER BY item that does not say NULLS FIRST / LAST -- in a query or an
    OVER (ORDER BY ...) -- gets Oracle's default: spelled out where the engine has the
    syntax (SQLite), or as a sort on ``expr IS NULL`` first where it has not (MariaDB;
    a positional item, ORDER BY 1, is left as it is)."""
    if not _ORDER_BY_KW.search(sql):
        return sql
    masked = re.sub(r"'(?:[^']|'')*'|\"[^\"]*\"", lambda m: "_" * len(m.group(0)), sql)
    inserts = []                                          # (position, text)
    for m in _ORDER_BY_KW.finditer(masked):
        # An aggregate's own ORDER BY -- string_agg(x, ',' ORDER BY x), GROUP_CONCAT,
        # LISTAGG ... WITHIN GROUP -- orders values whose NULLs the aggregate drops, and
        # a later rewrite expects it as written.
        opener = _innermost_open_paren(masked, m.start())
        if opener is not None and re.search(r"(?i)(string_agg|group_concat|listagg|xmlagg|within\s+group)\s*$",
                                            masked[:opener]):
            continue
        depth, i, item_start, items = 0, m.end(), m.end(), []
        while i < len(masked):
            c = masked[i]
            if c == "(":
                depth += 1
            elif c == ")":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and c == ";":
                break
            elif depth == 0 and c == ",":
                items.append((item_start, i))
                item_start = i + 1
            elif depth == 0 and (i == 0 or not (masked[i - 1].isalnum() or masked[i - 1] in "_$#")):
                if _ORDER_END_KW.match(masked, i):
                    break
            i += 1
        items.append((item_start, i))
        aliases = None
        for start, end in items:
            item = masked[start:end]
            if not item.strip() or re.search(r"(?i)\bNULLS\s+(FIRST|LAST)\b", item):
                continue
            stripped_end = start + len(item.rstrip())
            desc = re.search(r"(?i)\bDESC\s*$", item.rstrip())
            if spell:
                inserts.append((stripped_end, " NULLS FIRST" if desc else " NULLS LAST"))
                continue
            first = start + (len(item) - len(item.lstrip()))
            expr = re.sub(r"(?i)\s+(ASC|DESC)\s*$", "", sql[first:stripped_end])
            if re.fullmatch(r"\s*\d+\s*", expr):
                continue
            # MariaDB will not test an alias of an aggregate (``payroll IS NULL`` for
            # ``SUM(sal) AS payroll``): sort on the expression the alias names.
            if re.fullmatch(r"[A-Za-z_][\w$#]*", expr.strip()):
                if aliases is None:
                    aliases = _select_aliases(masked, sql, 0 if opener is None else opener + 1, m.start())
                expr = aliases.get(expr.strip().lower(), expr)
            inserts.append((first, "(%s) IS NULL%s, " % (expr, " DESC" if desc else "")))
    for pos, text in sorted(inserts, reverse=True):
        sql = sql[:pos] + text + sql[pos:]
    return sql


_CONNECT_BY_ROWNUM = re.compile(r"(?is)(\bCONNECT\s+BY\s+(?:NOCYCLE\s+)?)((?:(?!\bORDER\b|\bGROUP\b|\bHAVING\b|\bSTART\b)[^()])*)")


def _connect_by_rownum_as_level(sql):
    """In a CONNECT BY condition with no PRIOR -- the row generator -- ROWNUM counts the
    rows being made, which is LEVEL: ``CONNECT BY ROWNUM <= 5`` is ``CONNECT BY LEVEL <= 5``.
    Renamed before the ROWNUM-to-LIMIT rewrite, which would otherwise take it."""
    def fix(m):
        cond = m.group(2)
        if re.search(r"(?i)\bPRIOR\b", cond):
            return m.group(0)
        return m.group(1) + re.sub(r"(?i)(?<![\w$#.])ROWNUM\b", "LEVEL", cond)
    return _CONNECT_BY_ROWNUM.sub(fix, sql)


def rewrite_rownum(sql):
    """``WHERE ROWNUM <= n`` into ``LIMIT n``; a bare ROWNUM into its number."""
    if not _ROWNUM_BARE.search(sql):
        return sql
    sql = _connect_by_rownum_as_level(sql)
    if not _ROWNUM_BARE.search(sql):
        return sql

    limit = [None]
    # Positions are taken on the whole statement, string literals blanked:
    # matched piece by piece between literals (as _sub_outside_quotes
    # does), a position is relative to its piece, and a subquery's
    # ``ROWNUM = 1`` after a literal looked top-level -- PURCH.UV1's two
    # look-ups made the whole view ``LIMIT 1``.
    masked = re.sub(r"'(?:[^']|'')*'", lambda m: "'" + " " * (len(m.group(0)) - 2) + "'", sql)
    edits = []                            # (start, end, replacement)
    for match in _ROWNUM_PREDICATE.finditer(masked):
        count = int(match.group(2))
        if match.group(1) == "<":
            count -= 1
        edits.append((match.start(), match.end(), "1 = 1"))   # WHERE stays well formed
        # The query the filter belongs to: the nearest enclosing bracket
        # that opens a SELECT, or the statement itself -- a bracket around a
        # condition (formsrt's ``WHERE (ROWNUM <= 1)``) is not a query.
        open_at, at = None, match.start()
        while True:
            depth, found = 0, None
            for i in range(at - 1, -1, -1):
                if masked[i] == ")":
                    depth += 1
                elif masked[i] == "(":
                    if depth == 0:
                        found = i
                        break
                    depth -= 1
            if found is None:
                break
            if re.match(r"\s*(SELECT|WITH)\b", masked[found + 1:], re.IGNORECASE):
                open_at = found
                break
            at = found
        if open_at is None:
            limit[0] = count if limit[0] is None else min(limit[0], count)
            continue
        # A subquery's own filter -- ``(SELECT id ... WHERE ... AND ROWNUM =
        # 1)``, a scalar look-up -- limits that subquery: LIMIT goes before
        # its closing bracket.  Left as ROWNUM it became row_number() in a
        # WHERE clause, which SQLite refuses.
        close_at = _match_close_paren(masked, open_at)
        if close_at < 0 or _HAS_LIMIT.search(masked[open_at:close_at]):
            continue
        edits.append((close_at, close_at, " LIMIT %d" % count))
    rewritten = sql
    for start, end, text in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        rewritten = rewritten[:start] + text + rewritten[end:]
    # A select-list item that is ROWNUM alone keeps the name Oracle gives the
    # column -- a cursor's record reads it as rec.rownum.
    rewritten = _sub_outside_quotes(_ROWNUM_BARE, "SQLINGPL$ROWNUM", rewritten)
    rewritten = _sub_outside_quotes(_ROWNUM_SELECT_ITEM, r"\1SQLINGPL$ROWNUM AS rownum\2",
                                    rewritten)
    rewritten = rewritten.replace("SQLINGPL$ROWNUM", "row_number() OVER ()")
    if limit[0] is not None and not _HAS_LIMIT.search(rewritten):
        rewritten = "%s LIMIT %d" % (rewritten.rstrip().rstrip(";"), limit[0])
    return rewritten


def _depth_at(sql, position):
    """Parenthesis depth at an offset, ignoring quoted text."""
    depth, quote = 0, None
    for char in sql[:position]:
        if quote:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
    return depth


# ``SELECT ... FOR UPDATE`` and ``SELECT ... FOR UPDATE OF <cols> [NOWAIT |
# WAIT n | SKIP LOCKED]`` are Oracle locking hints -- the caller is about to
# UPDATE the row the cursor is parked on, and Oracle holds a row lock until
# COMMIT.  Neither engine underneath has the clause (SQLite's own locking is
# at BEGIN EXCLUSIVE and whole-connection; DuckDB has no row locks at all)
# and sqlingpl runs one session at a time anyway, so no other transaction is
# racing it.  Strip the clause and let the SELECT run as a plain query --
# the following UPDATE still happens inside the same transaction, which is
# what Oracle's lock was buying.
_FOR_UPDATE = re.compile(
    r"\bFOR\s+UPDATE\b"
    r"(?:\s+OF\s+[A-Za-z_][\w$#]*(?:\s*\.\s*[A-Za-z_][\w$#]*)*"
    r"(?:\s*,\s*[A-Za-z_][\w$#]*(?:\s*\.\s*[A-Za-z_][\w$#]*)*)*)?"
    r"(?:\s+(?:NOWAIT|SKIP\s+LOCKED|WAIT\s+\d+))?",
    re.IGNORECASE)


# Oracle's alternative-quoted string: ``q'<delim>...<delim>'`` and the
# ``N`` / ``n`` NCHAR variants (``nq'...'``).  The delimiter is one char
# -- a bracket (``[`` ``(`` ``{`` ``<``, which closes with its mate) or
# any other character, which closes with itself.  Oracle writes this
# shape so a literal that contains apostrophes does not have to double
# them: ``q'[don't]'`` is the string ``don't``.  Neither SQLite nor
# DuckDB knows the form; rewritten to a standard SQL literal before the
# SQL reaches the engine, with embedded apostrophes doubled on the way.
_PAIRED_Q_DELIM = {"[": "]", "(": ")", "{": "}", "<": ">"}


# Oracle literal forms no engine underneath reads: ``N'text'`` (a national
# character literal -- the engines' strings are all Unicode already), a
# BINARY_FLOAT / BINARY_DOUBLE number ``1.5f`` / ``2.5e-3d`` and the named
# BINARY_*_NAN / _INFINITY constants.  Matched on code only, never in quotes.
_NATIONAL_PREFIX_RE = re.compile(r"(?<![\w$#])[nN]$")
_TYPED_NUMBER_RE = re.compile(r"(?<![\w$#.])(\d+(?:\.\d*)?|\.\d+)((?:[eE][+-]?\d+)?)[fFdD](?![\w$#])")
_BINARY_CONSTANT_RE = re.compile(r"(?<![\w$#.])BINARY_(?:FLOAT|DOUBLE)_(NAN|INFINITY)(?![\w$#])", re.I)
_BINARY_CONSTANTS = {
    # Postgres and pgLite have both; SQLite has an infinity (a REAL past its
    # range) but no NaN; MariaDB's DOUBLE holds neither.
    "postgres": {"NAN": "CAST('NaN' AS DOUBLE PRECISION)", "INFINITY": "CAST('Infinity' AS DOUBLE PRECISION)"},
    "pglite": {"NAN": "CAST('NaN' AS DOUBLE PRECISION)", "INFINITY": "CAST('Infinity' AS DOUBLE PRECISION)"},
    "sqlite": {"NAN": "NULL", "INFINITY": "9e999"},
}


# ``INTERVAL '1-6' YEAR TO MONTH`` / ``INTERVAL '4 05:06:07' DAY(3) TO SECOND``:
# the interval types are stored as this text (see _OBJECT_COLUMN_TYPE), so as
# a value the literal is its string.  In + / - arithmetic it is left alone --
# there the string would be read as a number of days.
_INTERVAL_LITERAL = re.compile(
    r"\bINTERVAL\s*('(?:[^']|'')*')\s*(?:YEAR(?:\s*\(\s*\d+\s*\))?\s+TO\s+MONTH"
    r"|DAY(?:\s*\(\s*\d+\s*\))?\s+TO\s+SECOND(?:\s*\(\s*\d+\s*\))?)(?![\w$#])", re.I)


def _interval_literals_as_text(sql):
    if not re.search(r"INTERVAL\s*'", sql, re.I):
        return sql
    quoted = [m.span() for m in _QUOTED_RE.finditer(sql)]
    out, last = [], 0
    for m in _INTERVAL_LITERAL.finditer(sql):
        if any(a <= m.start() < b for a, b in quoted):
            continue
        before = sql[:m.start()].rstrip()[-1:]
        after = re.match(r"\s*[+-](?!-)", sql[m.end():])
        if before in ("+", "-") or after:
            continue
        out.append(sql[last:m.start()])
        out.append(m.group(1))
        last = m.end()
    out.append(sql[last:])
    return "".join(out)


def rewrite_oracle_literals(sql, engine=None):
    """Drop the N of ``N'...'`` and the f / d of ``1.5d``; spell the binary
    NaN and infinity constants as the engine does (NULL where it has none)."""
    if not ("'" in sql or re.search(r"\d[fFdD]|BINARY_", sql, re.I)):
        return sql
    sql = _interval_literals_as_text(sql)
    names = _BINARY_CONSTANTS.get(engine, {})

    def code(part, before_string=False):
        if before_string:
            part = _NATIONAL_PREFIX_RE.sub("", part)
        part = _TYPED_NUMBER_RE.sub(r"\1\2", part)
        return _BINARY_CONSTANT_RE.sub(lambda m: names.get(m.group(1).upper(), "NULL"), part)

    out, last = [], 0
    for quoted in _QUOTED_RE.finditer(sql):
        out.append(code(sql[last:quoted.start()], quoted.group(0).startswith("'")))
        out.append(quoted.group(0))
        last = quoted.end()
    out.append(code(sql[last:]))
    return "".join(out)


def rewrite_q_strings(sql):
    """Convert ``q'[body]'`` / ``nq'<body>'`` / ``q'!body!'`` to a plain
    ``'body'`` literal, doubling any apostrophe in the body."""
    if "q'" not in sql and "Q'" not in sql:
        return sql
    out = []
    i = 0
    n = len(sql)
    while i < n:
        char = sql[i]
        # Skip over standard string literals verbatim -- a q-literal
        # nested inside one is data, not syntax.
        if char == "'":
            match = _STRING_LITERAL_RE.match(sql, i)
            if match:
                out.append(match.group(0))
                i = match.end()
                continue
            out.append(char)
            i += 1
            continue
        # Match ``q'`` or ``Q'`` or ``nq'`` / ``nQ'`` / ``Nq'`` / ``NQ'``,
        # but only when the previous character is not word-ish (so a
        # column name ending in ``q`` is left alone).
        prefix_len = 0
        if (char in "qQ"
                and i + 1 < n and sql[i + 1] == "'"
                and (i == 0 or not sql[i - 1].isalnum() and sql[i - 1] != "_")):
            prefix_len = 2
        elif (char in "nN" and i + 2 < n and sql[i + 1] in "qQ"
                and sql[i + 2] == "'"
                and (i == 0 or not sql[i - 1].isalnum() and sql[i - 1] != "_")):
            prefix_len = 3
        if not prefix_len:
            out.append(char)
            i += 1
            continue
        # ``q'<D>...<CLOSE><'>`` where <CLOSE> matches <D> (paired or
        # same).  Any apostrophe inside the body is kept as-is -- that
        # is the whole point of the q-string -- but doubled in the
        # standard-literal output.
        if i + prefix_len >= n:
            # Malformed (ends at ``q'``).  Pass through so the engine
            # reports its own syntax error.
            out.append(sql[i:])
            i = n
            continue
        open_delim = sql[i + prefix_len]
        close_delim = _PAIRED_Q_DELIM.get(open_delim, open_delim)
        body_start = i + prefix_len + 1
        j = body_start
        while j < n - 1:
            if sql[j] == close_delim and sql[j + 1] == "'":
                break
            j += 1
        else:
            # Unterminated q-string -- pass through.
            out.append(sql[i:])
            i = n
            continue
        body = sql[body_start:j]
        out.append("'" + body.replace("'", "''") + "'")
        i = j + 2
    return "".join(out)


# ``DATE 'YYYY-MM-DD'`` and ``TIMESTAMP 'YYYY-MM-DD HH24:MI:SS[.FFFFFF]'``
# are ANSI/Oracle typed-literal syntax.  Postgres and DuckDB understand
# both, so the keyword is left alone on those engines; SQLite has neither
# the DATE nor the TIMESTAMP type and takes the keyword as a column name
# ("no such column: DATE"), so the keyword is stripped and the ISO string
# left behind.  Our date UDFs on SQLite already read an ISO string as the
# date it names, which is what makes this safe.
_TYPED_DATETIME_LITERAL = re.compile(
    r"\b(DATE|TIMESTAMP)\s+('(?:[^']|'')*')", re.IGNORECASE)


def strip_date_literal_keyword(sql):
    """``DATE '2024-01-15'`` / ``TIMESTAMP '2024-01-15 10:30:00'`` with the
    keyword gone, leaving the string literal.  No-op for anything else.

    The pattern includes a string literal, so the generic
    "replace outside string literals" helper won't fit -- it would see
    the literal as a region to skip and the pattern then never matches.
    Walk the text ourselves: for every match of the regex, keep it only
    when its start is outside any preceding string literal.
    """
    if not _TYPED_DATETIME_LITERAL.search(sql):
        return sql
    out = []
    position = 0
    length = len(sql)
    while position < length:
        char = sql[position]
        if char == "'":
            # Copy the entire string literal verbatim and resume after it.
            literal = _STRING_LITERAL_RE.match(sql, position)
            if literal:
                out.append(literal.group(0))
                position = literal.end()
                continue
            out.append(char)
            position += 1
            continue
        match = _TYPED_DATETIME_LITERAL.match(sql, position)
        if match:
            # Next to + or -, the literal has to read as a date: DATE '2019-06-01' + 1
            # is the next day, where the bare string would be the number 2019 + 1.
            before = "".join(out).rstrip()[-1:]
            after = re.match(r"\s*([+-])(?!-)", sql[match.end():])
            if before in ("+", "-") or after:
                out.append("datetime(%s)" % match.group(2))
            else:
                out.append(match.group(2))
            position = match.end()
            continue
        out.append(char)
        position += 1
    return "".join(out)


_FOR_UPDATE_MARK = re.compile(r"\bFOR\s+UPDATE\b", re.IGNORECASE)
_SELECT_HEAD = re.compile(r"^\s*SELECT\b", re.IGNORECASE)
_FIRST_IDENT = re.compile(r"[A-Za-z_][\w$#]*(?:\s*\.\s*[A-Za-z_][\w$#]*)?")
_INLINE_COMMENT = re.compile(r"--[^\n]*", re.MULTILINE)
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)


def _strip_sql_noise(sql):
    """Return the SQL with string literals, line comments and block
    comments blanked out -- same length, so offsets into the result
    line up with offsets into the original."""
    def blank(match):
        return " " * (match.end() - match.start())
    stripped = _STRING_LITERAL_RE.sub(blank, sql)
    stripped = _INLINE_COMMENT.sub(blank, stripped)
    stripped = _BLOCK_COMMENT.sub(blank, stripped)
    return stripped


def _find_top_level(pattern, sql):
    """Yield (start, end) for each pattern match at parenthesis depth 0,
    outside string literals and comments.  Used to find the SELECT's own
    FROM / FOR UPDATE / WHERE, not a subquery's."""
    scrubbed = _strip_sql_noise(sql)
    depth = 0
    for position, char in enumerate(scrubbed):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
    # Second pass to actually walk and match -- the depth check happens
    # at each match start.
    depths = []
    depth = 0
    for char in scrubbed:
        depths.append(depth)
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
    for match in pattern.finditer(scrubbed):
        if depths[match.start()] == 0:
            yield match.start(), match.end()


_HAVING = re.compile(r"\bHAVING\b", re.IGNORECASE)
_SELECT_WORD = re.compile(r"\bSELECT\b(?:\s+(?:DISTINCT|ALL|UNIQUE)\b)?", re.IGNORECASE)
_HAVING_END = re.compile(r"\b(?:ORDER\s+BY|UNION|INTERSECT|EXCEPT|MINUS|FETCH|OFFSET|LIMIT|WINDOW|FOR\s+UPDATE)\b",
                         re.IGNORECASE)
_ITEM_ALIAS = re.compile(r'(?is)^(.*?\S)\s+(?:AS\s+)?("[^"]+"|[A-Za-z_][\w$#]*)\s*$')


def rewrite_having_aliases(sql):
    """23ai lets HAVING name a column alias of its SELECT -- ``GROUP BY m HAVING
    c > 2`` with ``COUNT(*) c`` -- which Postgres does not: each alias there
    becomes the expression it names. SQLite and MariaDB take it as written."""
    if not _HAVING.search(sql):
        return sql
    # the subqueries first, each with its own SELECT list
    scrubbed = _strip_sql_noise(sql)
    out, position, depth, opened = [], 0, 0, None
    for index, char in enumerate(scrubbed):
        if char == "(":
            if depth == 0:
                opened = index
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0 and opened is not None:
                inner = sql[opened + 1:index]
                if _HAVING.search(inner):
                    out.append(sql[position:opened + 1])
                    out.append(rewrite_having_aliases(inner))
                    position = index
    out.append(sql[position:])
    sql = "".join(out)
    havings = list(_find_top_level(_HAVING, sql))
    for start, end in reversed(havings):
        selects = [m for m in _find_top_level(_SELECT_WORD, sql[:start])]
        if not selects:
            continue
        list_start = selects[-1][1]
        froms = [m for m in _find_top_level(_SELECT_FROM, sql[list_start:start])]
        if not froms:
            continue
        aliases = {}
        for item in _split_top_level(sql[list_start:list_start + froms[0][0]]):
            found = _ITEM_ALIAS.match(item.strip())
            if not found:
                continue
            expression, alias = found.group(1), found.group(2)
            word = alias.strip('"').upper()
            if not re.search(r"\bAS\s*$", expression, re.I) and (
                    word in _SQL_WORDS or expression.rstrip()[-1:] in ".+-*/|,(" ):
                continue
            expression = re.sub(r"(?i)\s+AS\s*$", "", expression)
            if expression.strip().strip('"').upper().split(".")[-1] != word:
                aliases[word] = expression.strip()
        if not aliases:
            continue
        tail = [m for m in _find_top_level(_HAVING_END, sql[end:])]
        stop = end + tail[0][0] if tail else len(sql)
        clause = sql[end:stop]
        pattern = re.compile(r'(?<![\w$#."])(%s)(?![\w$#"(])' % "|".join(
            re.escape(a) for a in sorted(aliases, key=len, reverse=True)), re.IGNORECASE)
        clause = _sub_outside_quotes(pattern, lambda m: "(%s)" % aliases[m.group(1).upper()], clause)
        sql = sql[:end] + clause + sql[stop:]
    return sql


_SELECT_FROM = re.compile(r"\bFROM\b", re.IGNORECASE)
_SELECT_INTO = re.compile(r"\bINTO\b", re.IGNORECASE)
_SELECT_FOR_UPDATE_FROM_TABLE = re.compile(
    r"\bFROM\s+([A-Za-z_][\w$#]*(?:\s*\.\s*[A-Za-z_][\w$#]*)?)\s*"
    r"(?:(?:AS\s+)?([A-Za-z_][\w$#]*))?",
    re.IGNORECASE)


def cursor_for_update_metadata(sql, rowid_column, key_for=None):
    """For a SELECT ... FOR UPDATE whose FROM lists a single table, return
    ``(rewritten_sql, base_table)`` with ``rowid_column`` injected after
    the user's SELECT list.  Returns ``(sql, None)`` on anything else --
    no FOR UPDATE, no engine row identifier, a multi-table FROM, a
    subquery FROM.  WHERE CURRENT OF uses what this returns; a return
    of ``(sql, None)`` just means CURRENT OF cannot be rewritten for
    this cursor.

    The injection point is immediately before the first top-level
    ``FROM``.  Putting the identifier at the end of the SELECT list
    (``, rowid AS __sqlingpl_rowid``) keeps every user column at the
    index the user wrote it.
    """
    rewritten, base_table, _key = cursor_for_update_key(sql, rowid_column, key_for)
    return rewritten, base_table


def cursor_for_update_key(sql, rowid_column, key_for=None):
    """``cursor_for_update_metadata`` for engines with or without a rowid:
    ``(rewritten_sql, base_table, key_columns)``.  With no ``rowid_column``,
    ``key_for(base_table)`` names the table's primary-key columns, and those
    are injected instead -- ``__sqlingpl_rowid``, ``__sqlingpl_rowid_2``, ...
    -- so WHERE CURRENT OF can name the row by its key.  ``key_columns`` is
    ``[rowid_column]``, the key, or None when nothing was injected.
    """
    if rowid_column is None and key_for is None:
        return sql, None, None
    # SELECT INTO (PL/SQL) does not get a cursor opened -- it is a one-shot
    # fetch -- so there is nothing to update WHERE CURRENT OF of.
    for_update_hits = list(_find_top_level(_FOR_UPDATE_MARK, sql))
    if not for_update_hits:
        return sql, None, None
    from_hits = list(_find_top_level(_SELECT_FROM, sql))
    if not from_hits:
        return sql, None, None
    from_start, from_end = from_hits[0]

    def inject(columns):
        # Just before the first top-level FROM, after every user column.
        names = ["__sqlingpl_rowid"] + ["__sqlingpl_rowid_%d" % n
                                         for n in range(2, len(columns) + 1)]
        return sql[:from_start] + "".join(
            ", %s AS %s" % pair for pair in zip(columns, names)) + " " + sql[from_start:]
    rewritten = inject([rowid_column]) if rowid_column is not None else sql
    # The base table is the first identifier after FROM -- a plain
    # ``FROM scott.emp e`` or ``FROM emp``.  Multi-table joins get no
    # base table and CURRENT OF declines.
    after_from = sql[from_end:]
    name_match = _FIRST_IDENT.match(after_from.lstrip())
    if not name_match:
        return rewritten, None, None
    base_table = name_match.group(0).replace(" ", "")
    # If anything other than whitespace+identifier+optional alias follows
    # (``, another_table``, ``JOIN other``), decline the base table so
    # the WHERE CURRENT OF rewrite can refuse rather than silently
    # update the wrong table.
    tail_start = after_from.find(name_match.group(0)) + len(name_match.group(0))
    tail = after_from[tail_start:].lstrip()
    stop_words = ("WHERE", "ORDER", "GROUP", "HAVING", "FOR", "FETCH",
                  "LIMIT", "UNION", "OFFSET")
    # Skip over an optional alias.
    alias_match = re.match(r"(?:AS\s+)?[A-Za-z_][\w$#]*", tail, re.IGNORECASE)
    if alias_match:
        candidate = alias_match.group(0).upper()
        if candidate.startswith("AS ") or candidate not in stop_words:
            tail = tail[alias_match.end():].lstrip()
    if tail and not any(tail.upper().startswith(word) for word in stop_words):
        # Something else is in the FROM list -- a join, a comma-list,
        # a subquery.  Base-table unknown.
        return rewritten, None, None
    if rowid_column is not None:
        return rewritten, base_table, [rowid_column]
    key = key_for(base_table) or []
    if not key:
        return sql, None, None
    return inject(key), base_table, list(key)


def strip_for_update(sql):
    """``SELECT ... FOR UPDATE [OF cols] [NOWAIT|WAIT n|SKIP LOCKED]``
    with everything from ``FOR UPDATE`` to the end of the clause removed.
    The clause is Oracle-specific locking that neither engine underneath
    supports, and single-session sqlingpl has nothing racing against it."""
    return _sub_outside_string_literals(_FOR_UPDATE, "", sql)


# Oracle identifiers may contain ``#`` (and ``$``) in any position.  SQLite's
# tokenizer rejects a bare ``#`` outside a quoted identifier, so an
# Oracle export like ``SELECT ACCOUNT_# FROM t`` has to become
# ``SELECT "ACCOUNT_#" FROM t`` before SQLite will parse it.  Only
# applied for the SQLite backend; Postgres and DuckDB handle these
# names natively.
_HASH_IDENT = re.compile(
    r'(?<![\w$#"])'                 # not already inside an identifier/quote
    r'([A-Za-z_][\w$]*#[\w$#]*)'    # must contain a '#'
)


# CREATE TABLE t [(a, b)] AS SELECT ... -- not a temporary table, whose rows
# belong to a session, nor one with column definitions of its own.
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2}(?:\.\d+)?)?$")

# Left in a column's stored definition by rewrite_default_on_null.
ON_NULL_MARK = "/*sqlingpl:default on null*/"
# GENERATED ALWAYS AS IDENTITY, kept in a SQLite table's definition: an INSERT
# that gives the column a value is refused (ORA-32795), as Oracle refuses it.
ALWAYS_MARK = "/*sqlingpl:identity always*/"
# DEFAULT ON NULL FOR INSERT AND UPDATE (23ai): an UPDATE to NULL takes the default too.
ON_NULL_UPDATE_MARK = "/*sqlingpl:default on null for update*/"

_CTAS = re.compile(
    r"^\s*CREATE\s+TABLE\s+((?:\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?)"
    r"\s*(?:\(\s*((?:\"[^\"]+\"|[\w$#]+)(?:\s*,\s*(?:\"[^\"]+\"|[\w$#]+))*)\s*\))?"
    r"\s+AS\s+((?:WITH|SELECT|\()[\s\S]*?)\s*;?\s*$",
    re.IGNORECASE)

_CREATE_INDEX = re.compile(r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\b", re.IGNORECASE)
_CONCAT_CALL = re.compile(r"(?<![\w.])CONCAT\s*\(", re.IGNORECASE)
_ROWID = re.compile(r'(?<![\w$#"])((?:[A-Za-z_][\w$#]*\s*\.\s*)?)ROWID(?![\w$#"(])', re.IGNORECASE)


def rewrite_index_concat_for_postgres(sql):
    """In CREATE INDEX: ``CONCAT(a, b)`` -> ``(COALESCE(a::text,'') || COALESCE(b::text,''))``.

    ``a || b`` becomes CONCAT for Oracle's NULL rule (rewrite_string_concat),
    and Postgres will not index CONCAT -- "functions in index expression
    must be marked IMMUTABLE" -- so a function-based index on L2||L3||L4 was
    not created.  COALESCE and || give the same result and can be indexed."""
    if not _CREATE_INDEX.match(sql) or "CONCAT" not in sql.upper():
        return sql
    out, at = [], 0
    while True:
        m = _CONCAT_CALL.search(sql, at)
        if m is None:
            out.append(sql[at:])
            return "".join(out)
        inner, close = _balanced(sql, m.end() - 1)
        if inner is None:
            out.append(sql[at:])
            return "".join(out)
        parts = [rewrite_index_concat_for_postgres("CREATE INDEX " + a)[len("CREATE INDEX "):]
                 for a in _split_arguments(inner)]
        out.append(sql[at:m.start()])
        out.append("(%s)" % " || ".join("COALESCE((%s)::text, '')" % a.strip() for a in parts))
        at = close


def rewrite_rowid_for_postgres(sql):
    """``ROWID`` -> ``ctid::text``: Postgres has no ROWID; ctid is the row's
    physical address, which is what Oracle's is.  A view selecting ROWID
    (LEDGER.DISB_REFUND_LOG_DETAIL_V) was not created at all."""
    if "ROWID" not in sql.upper():
        return sql
    from . import ddl_columns
    types = ddl_columns.type_spans(sql)

    quoted = [(q.start(), q.end()) for q in _QUOTED_RE.finditer(sql)]

    def swap(m):
        if any(lo <= m.start() < hi for lo, hi in quoted):
            return m.group(0)
        # A column declared ROWID holds a rowid's text, 18 characters.
        if not m.group(1) and any(lo <= m.start() < hi for lo, hi in types):
            return "VARCHAR(18)"
        return "%sctid::text" % m.group(1)
    return _ROWID.sub(swap, sql)


def rewrite_hash_identifiers_for_postgres(sql):
    """``CALC_ORGID_CHAR#`` -> ``"calc_orgid_char#"``: Postgres refuses a bare
    ``#`` in a name too, and stores the column the export quoted as lowercase
    (see _ORACLE_QUOTED_NAME), so the quoted spelling is the lowercase one."""
    return _sub_outside_quotes(_HASH_IDENT, lambda m: '"' + m.group(1).lower() + '"', sql)


def rewrite_hash_identifiers_for_sqlite(sql):
    """Wrap bare identifiers that contain ``#`` in double quotes.

    Only SQLite needs this (its lexer refuses a bare ``#`` in a name).
    Done outside string literals and already-quoted identifiers so the
    data a value happens to carry isn't disturbed.
    """
    return _sub_outside_quotes(_HASH_IDENT, lambda m: '"' + m.group(1) + '"', sql)


# ``schema.package.function(args)`` -- an Oracle 3-part call that SQLite's
# parser refuses outright.  Flattened to a single underscore-joined name
# so the DDL at least PARSES; the function won't exist at usage time, but
# an unresolved reference inside a CREATE VIEW body is deferred until the
# first SELECT against it (SQLite's lazy-compile view semantics), which
# is the Oracle-side user's problem to stub.
_THREE_PART_CALL = re.compile(
    r'(?<![\w$#"])'
    r'([A-Za-z_][\w$]*|"[^"]+")\s*\.\s*'
    r'([A-Za-z_][\w$]*|"[^"]+")\s*\.\s*'
    r'([A-Za-z_][\w$]*|"[^"]+")'
    r'(?=\s*\()')


def rewrite_three_part_calls_for_sqlite(sql):
    """Flatten ``schema.pkg.func(`` to ``schema_pkg_func(`` for SQLite."""
    def flatten(match):
        parts = [match.group(i) for i in (1, 2, 3)]
        parts = [p[1:-1] if p.startswith('"') and p.endswith('"') else p
                 for p in parts]
        return "_".join(parts)
    return _sub_outside_quotes(_THREE_PART_CALL, flatten, sql)


_DEFAULT_CALL = re.compile(r"\bDEFAULT\s+(?:ON\s+NULL\s+)?(?=[A-Za-z_][\w$#.]*\s*\()", re.IGNORECASE)


def _parenthesize_call_defaults(sql):
    """``DEFAULT SYS_GUID()`` -> ``DEFAULT (SYS_GUID())``: SQLite takes a column
    default that calls a function only in parentheses, and refused the
    statement -- DEFAULT SYS_GUID(), DEFAULT TO_DATE(...).  Bare words
    (SYSDATE, USER) and literals were always fine."""
    code = _strip_sql_noise(sql)
    out, at = [], 0
    for found in _DEFAULT_CALL.finditer(code):
        start = found.end()
        paren = code.index("(", start)
        inner, close = _balanced(sql, paren)
        if inner is None or start < at:
            continue
        out.append(sql[at:start])
        out.append("(" + sql[start:close] + ")")
        at = close
    out.append(sql[at:])
    return "".join(out)


def rewrite_sequence_references(sql):
    """``seq.NEXTVAL`` into ``(nextval('seq'))``, outside quoted text.

    Parenthesised because the result has to be legal in every position Oracle
    allows the original: SQLite requires a column DEFAULT that calls a
    function to be wrapped, and the parentheses are harmless anywhere else.
    """
    def call(match):
        # The name may carry its schema -- hr.emp_seq.NEXTVAL -- which the
        # sequence store keeps whole, so pass it through without the spaces.
        # Quoted parts ("FA"."emp_seq") lose their quotes but keep case.
        raw = re.sub(r"\s*\.\s*", ".", match.group(1))
        name = ".".join(part[1:-1] if part.startswith('"') and part.endswith('"')
                        else part
                        for part in raw.split("."))
        op = (match.group(2) or match.group(3)).lower()
        return "(%s('%s'))" % (op, name)
    # Must guard only STRING literals, not quoted identifiers: the Oracle
    # SQL Developer DDL export writes "FA"."SEQ"."NEXTVAL" and we want to
    # rewrite that; _sub_outside_quotes would skip right past it.
    return _sub_outside_string_literals(_SEQUENCE_REFERENCE, call, sql)


# ORGANIZATION EXTERNAL -- Oracle's CSV / fixed-width external table.
# sqlingpl recognises the clause, strips it so the plain CREATE TABLE
# runs, and populates the table from the referenced file(s).  The head
# regex finds the opening paren; the body is walked balanced-paren
# aware for the actual fields.  Values inside the body are matched by
# the per-field regexes below, which are deliberately loose: a lot of
# Oracle sqlldr lore (BADFILE, LOGFILE, RECORDS DELIMITED BY NEWLINE,
# MISSING FIELD VALUES ARE NULL) is accepted and ignored.
_ORGANIZATION_EXTERNAL_HEAD = re.compile(
    r"\bORGANIZATION\s+EXTERNAL\s*\(", re.IGNORECASE)
_EXTERNAL_DIRECTORY = re.compile(
    r"\bDEFAULT\s+DIRECTORY\s+([A-Za-z_][\w$#]*)", re.IGNORECASE)
_EXTERNAL_LOCATION = re.compile(
    r"\bLOCATION\s*\(([^)]*)\)", re.IGNORECASE)
_EXTERNAL_FIELD_DELIMITER = re.compile(
    r"\bFIELDS(?:\s+CSV)?\s+TERMINATED\s+BY\s+((?:'(?:[^']|'')*')"
    r"|(?:\"(?:[^\"]|\"\")*\")|\S+)",
    re.IGNORECASE)
_EXTERNAL_ENCLOSED_BY = re.compile(
    r"\bENCLOSED\s+BY\s+((?:'(?:[^']|'')*')|(?:\"(?:[^\"]|\"\")*\")|\S+)",
    re.IGNORECASE)
_EXTERNAL_SKIP = re.compile(r"\bSKIP\s+(\d+)", re.IGNORECASE)


def _unquote_sql_string(token):
    """Strip a single pair of SQL quotes, unescaping doubled quotes."""
    if len(token) >= 2 and token[0] == "'" and token[-1] == "'":
        return token[1:-1].replace("''", "'")
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        return token[1:-1].replace('""', '"')
    return token


_OBJECT_CONSTRUCTOR_HEAD = re.compile(
    r"\b(?:MDSYS\s*\.\s*)?[A-Za-z_][\w$#]*_(?:LIST_)?TYP\s*\(|"
    r"\bMDSYS\s*\.\s*[A-Za-z_][\w$#]*\s*\(",
    re.IGNORECASE)


def _collapse_object_constructors(sql):
    """Each ``TYP_NAME(...)`` / ``MDSYS.X(...)`` call -> ``NULL``.

    Not a single-regex substitution because the arguments can carry
    string literals (``'IN'``) and nested constructors; walking the
    text and consuming balanced parens is the only way to swallow
    the whole call reliably.  See rewrite_object_constructors.
    """
    out = []
    i = 0
    n = len(sql)
    while i < n:
        match = _OBJECT_CONSTRUCTOR_HEAD.search(sql, i)
        if match is None:
            out.append(sql[i:])
            break
        out.append(sql[i:match.start()])
        # Walk the balanced parens the match's trailing ``(`` opens.
        depth = 1
        j = match.end()
        in_string = False
        while j < n and depth > 0:
            c = sql[j]
            if in_string:
                if c == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    in_string = False
            elif c == "'":
                in_string = True
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        out.append("NULL")
        i = j
    return "".join(out)


_WITH_HEAD = re.compile(r'(?is)\bWITH\s+(?!RECURSIVE\b)')
_CTE_NAME = re.compile(
    r'(?is)(?:^|,)\s*(?:"([^"]+)"|([A-Za-z_][\w$#]*))\s*(?:\([^)]*\))?\s*AS\s*\(')


def _ensure_recursive_with(sql):
    """Insert ``RECURSIVE`` after a top-level ``WITH`` when any CTE in
    the list references its own name.  Oracle infers recursion from
    the body shape; Postgres and DuckDB require the explicit keyword
    and refuse the query otherwise with "there is a WITH item named X,
    but it cannot be referenced from this part of the query".

    The scan is tolerant: a CTE name that cannot be read (unusual
    quoting, embedded Unicode) is treated as "not recursive, leave
    the WITH alone".  A WITH that already carries ``RECURSIVE`` is
    passed through untouched.
    """
    if sql is None:
        return sql
    # Fast reject -- no WITH anywhere, nothing to do.
    if "WITH" not in sql.upper():
        return sql
    out = []
    i = 0
    n = len(sql)
    while True:
        m = _WITH_HEAD.search(sql, i)
        if m is None:
            out.append(sql[i:])
            break
        # Verify this WITH is at a statement-level position: either
        # start-of-string, after ``;``, after ``(``, or after a top-
        # level keyword that opens a WITH clause (INSERT INTO t WITH,
        # etc).  Guard against matching an identifier that happens to
        # contain WITH (we scope on ``\b`` already; the lookbehind
        # keeps CTEs inside subqueries working naturally since we
        # walk the whole string).
        wstart = m.start()
        wend = m.end()
        # Walk the CTE list that follows: each CTE is NAME [(cols)] AS
        # ( body ) and the list is comma-separated at the top level.
        # Track self-reference per CTE.
        pos = wend
        cte_names = []
        has_recursive = False
        while True:
            # Skip whitespace and commas.
            while pos < n and sql[pos] in " \t\r\n,":
                pos += 1
            if pos >= n:
                break
            # Read the name (quoted or bare).
            if sql[pos] == '"':
                end_q = sql.find('"', pos + 1)
                if end_q < 0:
                    break
                name = sql[pos + 1:end_q]
                pos = end_q + 1
            elif sql[pos].isalpha() or sql[pos] == "_":
                k = pos
                while k < n and (sql[k].isalnum() or sql[k] in "_$#"):
                    k += 1
                name = sql[pos:k]
                pos = k
            else:
                break
            # Optional column list -- skip ``(`` to matching ``)``.
            while pos < n and sql[pos] in " \t\r\n":
                pos += 1
            if pos < n and sql[pos] == "(":
                close = _match_close_paren(sql, pos)
                if close < 0:
                    break
                pos = close + 1
            # Expect AS.
            while pos < n and sql[pos] in " \t\r\n":
                pos += 1
            if sql[pos:pos + 2].upper() != "AS":
                break
            pos += 2
            while pos < n and sql[pos] in " \t\r\n":
                pos += 1
            if pos >= n or sql[pos] != "(":
                break
            body_open = pos
            body_close = _match_close_paren(sql, body_open)
            if body_close < 0:
                break
            body = sql[body_open + 1:body_close]
            # Case-insensitive, word-bounded search for the CTE's own
            # name inside the body.  A match means this CTE is
            # recursive; one recursive CTE forces the whole WITH to
            # carry ``RECURSIVE``.
            if _references_name(body, name):
                has_recursive = True
            cte_names.append(name)
            pos = body_close + 1
            # Advance to the next CTE or the main SELECT.
            while pos < n and sql[pos] in " \t\r\n":
                pos += 1
            if pos < n and sql[pos] == ",":
                pos += 1
                continue
            break
        out.append(sql[i:wstart])
        if has_recursive:
            out.append(sql[wstart:wend] + "RECURSIVE ")
        else:
            out.append(sql[wstart:wend])
        i = wend
    return "".join(out)


def _references_name(body, name):
    """True if ``body`` has a word-bounded, case-insensitive reference
    to ``name`` outside quotes."""
    pattern = re.compile(r"(?i)(?<![\w$#.\"])" + re.escape(name)
                         + r"(?![\w$#])")
    for m in pattern.finditer(body):
        # Trim to position; make sure we're not inside a single-quoted
        # string.  Not inside a double-quoted identifier either.
        prefix = body[:m.start()]
        if (prefix.count("'") - prefix.count("''") * 2) % 2 == 1:
            continue
        return True
    return False


def _in_type_position(replacement):
    """A substitution that leaves its match alone unless it is where a type is
    written: after AS or RETURNING, or with PATH after it."""
    def swap(match):
        text = match.string
        before = text[:match.start()].rstrip()
        after = text[match.end():].lstrip()
        if re.search(r"\b(?:AS|RETURNING)$", before, re.IGNORECASE) \
                or re.match(r"PATH\b", after, re.IGNORECASE):
            return replacement(match) if callable(replacement) else match.expand(replacement)
        return match.group(0)
    return swap


def _sub_types(pattern, replacement, sql):
    """A column-type rewrite on a CREATE / ALTER TABLE: outside quotes, and not
    on a column's name -- a TIMESTAMP, TEXT or BINARY_DOUBLE column is a name,
    not a type (ddl_columns).  Elsewhere (a CAST in CREATE TABLE ... AS SELECT)
    the rewrite applies as before."""
    from . import ddl_columns
    names = ddl_columns.name_spans(sql)
    if not names:
        return _sub_outside_quotes(pattern, replacement, sql)
    kept = names + [(q.start(), q.end()) for q in _QUOTED_RE.finditer(sql)]

    def swap(match):
        if any(lo <= match.start() < hi for lo, hi in kept):
            return match.group(0)
        return replacement(match) if callable(replacement) else match.expand(replacement)
    return pattern.sub(swap, sql)


def _sub_outside_quotes(pattern, replacement, sql):
    """Apply a substitution to the code of a statement, not its text.

    A type rewrite that reached inside quotes would edit the data: a column
    DEFAULT of 'CHAR(5 BYTE)' is a string that happens to look like a type
    declaration, and rewriting it changes what the table stores.
    """
    out = []
    last = 0
    for quoted in _QUOTED_RE.finditer(sql):
        out.append(pattern.sub(replacement, sql[last:quoted.start()]))
        out.append(quoted.group(0))
        last = quoted.end()
    out.append(pattern.sub(replacement, sql[last:]))
    return "".join(out)


_STRING_LITERAL_RE = re.compile(r"'(?:[^']|'')*'", re.DOTALL)


# one short of 64 bits each way: MariaDB's sequences stop at 9223372036854775806
_SEQUENCE_LOW, _SEQUENCE_HIGH = -(2 ** 63 - 2), 2 ** 63 - 2


def _sequence_options(options):
    """An identity column's sequence options as CREATE SEQUENCE writes them.

    Each bound inside a 64-bit sequence's range: Oracle's "no limit" is MAXVALUE
    9999999999999999999999999999 (28 nines), which DuckDB ("Expected an integer
    argument for option maxvalue") refuses.  No identity comes near either end."""
    def bounded(value):
        return max(_SEQUENCE_LOW, min(_SEQUENCE_HIGH, int(value)))
    out = ""
    if options.get("start_with") is not None:
        out += " START WITH %d" % bounded(options["start_with"])
    if options.get("increment_by") is not None:
        out += " INCREMENT BY %d" % bounded(options["increment_by"])
    if options.get("min_value") is not None:
        out += " MINVALUE %d" % bounded(options["min_value"])
    if options.get("max_value") is not None:
        out += " MAXVALUE %d" % bounded(options["max_value"])
    if options.get("cycle"):
        out += " CYCLE"
    return out
_LITERAL_OR_COMMENT_RE = re.compile(r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", re.DOTALL)


def _sub_outside_string_literals(pattern, replacement, sql):
    """Like _sub_outside_quotes, but only string literals are protected.

    Used by rewrites that operate ON double-quoted identifiers -- the
    Oracle-export quote strip -- where treating a ``"NAME"`` as a
    protected region would prevent the rewrite from ever matching.
    """
    out = []
    last = 0
    for lit in _LITERAL_OR_COMMENT_RE.finditer(sql):
        out.append(pattern.sub(replacement, sql[last:lit.start()]))
        out.append(lit.group(0))
        last = lit.end()
    out.append(pattern.sub(replacement, sql[last:]))
    return "".join(out)


# Returned by a resolver for a PL/SQL variable that exists but cannot be bound
# into SQL -- a record, a collection, or a cursor.  Reported as a clear PL/SQL
# error instead of being left in the text for the database to choke on.
COMPOSITE = object()


# Oracle writes a column list in brackets; every engine underneath takes one
# column per statement. SQLite has no ALTER COLUMN at all, so MODIFY is left
# alone deliberately -- there is nothing to rewrite it to short of rebuilding
# the table, and doing that silently would drop the indexes with it.
_ALTER_ADD = re.compile(r"^(\s*ALTER\s+TABLE\s+[^\s(]+)\s+ADD\s*\((.*)\)\s*$",
                        re.IGNORECASE | re.DOTALL)
# A bracketed ADD may carry a constraint rather than a column. Those are not
# columns and must not be rewritten into ADD COLUMN.
_NOT_A_COLUMN = re.compile(r"^\s*(CONSTRAINT|PRIMARY|UNIQUE|FOREIGN|CHECK)\b",
                           re.IGNORECASE)


def expand_alter_add(sql):
    """``ALTER TABLE t ADD (a NUMBER, b DATE)`` as one statement per column.

    Returns the statements to run in order, or the original untouched when it
    is not that shape.
    """
    match = _ALTER_ADD.match(sql.rstrip().rstrip(";"))
    if not match:
        return [sql]
    head, body = match.group(1), match.group(2)
    columns = [c.strip() for c in _split_arguments(body) if c.strip()]
    if not columns:
        return [sql]
    if any(_NOT_A_COLUMN.match(c) for c in columns):
        # Oracle lets you wrap a constraint add in parens
        # (``ALTER TABLE t ADD (CONSTRAINT c PRIMARY KEY (a))``); engines
        # underneath want the body without the brackets.  Unwrap when
        # every piece is a constraint -- a mixed list falls through to
        # the original (such a form is Oracle-only syntax anyway).
        if all(_NOT_A_COLUMN.match(c) for c in columns):
            return ["%s ADD %s" % (head.strip(), c) for c in columns]
        return [sql]
    return ["%s ADD COLUMN %s" % (head.strip(), c) for c in columns]


class QueryResult:
    """Rows plus the column names that go with them."""

    __slots__ = ("columns", "rows")

    def __init__(self, columns, rows):
        self.columns = columns
        self.rows = rows

    def __len__(self):
        return len(self.rows)

    def __iter__(self):
        return iter(self.rows)


# SQL*Plus directives that end at the newline rather than ``;``.
# Matches real SQL*Plus behaviour: ``SET FEEDBACK OFF`` with no
# semicolon is a complete command.  Only used by the statement
# splitter; everything downstream treats them like ordinary single-
# statement pieces.  @, @@, / are included so a bare script-run
# directive on its own line is also a self-contained piece.
_SQLPLUS_LINE_TERMINATED = frozenset([
    "SET", "SHOW", "SHO", "SPOOL", "SPO", "WHENEVER", "VARIABLE",
    "VAR", "PRINT", "PRO", "PROMPT", "REMARK", "REM", "ACCEPT",
    "DEFINE", "DEF", "UNDEFINE", "UNDEF",
    "COLUMN", "COL", "BREAK", "BRE", "COMPUTE", "TTITLE", "TTI",
    "BTITLE", "BTI", "HOST", "START", "@", "@@", "FEEDBACK",
    "HEADING",
    # ``.`` on a line by itself is SQL*Plus's "end the buffer"
    # directive -- Oracle sample scripts occasionally emit one between
    # statements that was already terminated with ``;``.  Treated as a
    # no-op: the splitter emits an empty-text piece and the audit /
    # interpreter drops it.
    ".",
])


def _all_whitespace(chars):
    """True when every character in ``chars`` is whitespace."""
    for c in chars:
        if not c.isspace():
            return False
    return True


def _is_statement_start(buf):
    """True when ``buf`` holds only comments and whitespace.

    The splitter's SQL*Plus check (``SET`` / ``REM`` / … terminate at
    ``\\n``) runs at a fresh-statement boundary.  ``_all_whitespace``
    alone would miss the common shape where a ``--`` line comment or
    a ``/* ... */`` block sits above the directive -- the comment is
    kept in buf for echo-the-source and would otherwise shadow the
    boundary, bundling the next statement onto the SET row.
    """
    text = "".join(buf) if isinstance(buf, list) else buf
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
            continue
        if c == "-" and i + 1 < n and text[i + 1] == "-":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        return False
    return True


def _peek_first_word(source, position):
    """``(word, end)`` for the next non-whitespace token at ``position``.

    Used by the splitter to decide whether a line opens a SQL*Plus
    directive (ends at ``\\n``) or a SQL statement (ends at ``;``).
    """
    i = position
    n = len(source)
    while i < n and source[i].isspace():
        i += 1
    start = i
    # @, @@ are their own tokens -- SQL*Plus's script-run directive.
    if i < n and source[i] == "@":
        if i + 1 < n and source[i + 1] == "@":
            return ("@@", i + 2)
        return ("@", i + 1)
    # ``.`` alone is a buffer-end directive.
    if i < n and source[i] == ".":
        # Only treat as a directive when nothing but whitespace / EOL
        # follows -- a ``.`` inside an expression is not this.
        j = i + 1
        while j < n and source[j] in (" ", "\t"):
            j += 1
        if j == n or source[j] in ("\n", "\r"):
            return (".", i + 1)
    while i < n and (source[i].isalnum() or source[i] == "_"):
        i += 1
    return (source[start:i], i)


def split_sql_statements(source):
    """Split a mixed Oracle / PL/SQL script into its top-level statements.

    Honours string literals (``'...'``, ``"..."``), ``--`` line comments
    and ``/* ... */`` block comments, so a ``;`` inside any of those is
    not treated as a terminator.  A lone ``/`` on its own line also
    ends a statement -- the SQL*Plus convention for an anonymous
    PL/SQL block.

    SQL*Plus directives (SET / SHOW / WHENEVER / REM / …) terminate at
    the end of their line rather than at ``;``, matching SQL*Plus
    itself.  Otherwise a bare ``SET FEEDBACK OFF`` with no trailing
    ``;`` would absorb the next statement into one row.

    Returns the list of statement texts.  Empty entries are dropped.
    The terminator itself is consumed; the caller does not get back
    the ``;`` / newline.
    """
    out = []
    buf = []
    i = 0
    n = len(source)
    while i < n:
        # When buf holds only comments / whitespace, we're at the start
        # of a fresh statement.  Peek at the first token; if it's a
        # SQL*Plus directive, this one terminates at the next ``\n``.
        if _is_statement_start(buf):
            first_word, first_end = _peek_first_word(source, i)
            if first_word.upper() in _SQLPLUS_LINE_TERMINATED:
                buf.extend(source[i:first_end])
                i = first_end
                while i < n and source[i] != "\n":
                    buf.append(source[i])
                    i += 1
                text = "".join(buf).strip()
                if text:
                    out.append(text)
                buf = []
                if i < n:
                    i += 1       # swallow the newline
                continue
        c = source[i]
        # ``--`` line comment: eat to EOL, keep it in the buffer so the
        # emitted statement reads the same as the input.
        if c == "-" and i + 1 < n and source[i + 1] == "-":
            while i < n and source[i] != "\n":
                buf.append(source[i])
                i += 1
            continue
        # ``/* ... */`` block comment.
        if c == "/" and i + 1 < n and source[i + 1] == "*":
            buf.append(source[i]); i += 1
            buf.append(source[i]); i += 1
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                buf.append(source[i])
                i += 1
            if i + 1 < n:
                buf.append(source[i]); i += 1
                buf.append(source[i]); i += 1
            continue
        # String literal.  Oracle doubles the quote to escape it inside.
        if c in ("'", '"'):
            quote = c
            buf.append(source[i]); i += 1
            while i < n:
                if source[i] == quote:
                    buf.append(source[i]); i += 1
                    if i < n and source[i] == quote:
                        buf.append(source[i]); i += 1
                        continue
                    break
                buf.append(source[i])
                i += 1
            continue
        # Top-level ``;`` terminator.
        if c == ";":
            text = "".join(buf).strip()
            if text:
                out.append(text)
            buf = []
            i += 1
            continue
        # ``/`` on its own line (preceded by newline or BOF, followed by
        # whitespace up to the next newline).
        if c == "/" and (i == 0 or source[i - 1] in ("\n", "\r")):
            j = i + 1
            while j < n and source[j] in (" ", "\t"):
                j += 1
            if j == n or source[j] in ("\n", "\r"):
                text = "".join(buf).strip()
                if text:
                    out.append(text)
                buf = []
                i = j
                continue
        buf.append(source[i])
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def rewrite_to_backend(sql, backend):
    """Oracle SQL in, target-backend SQL out.  No real connection used.

    Opens a minimal in-memory engine, swaps its adapter if ``backend``
    isn't the one SQLite was opened with (``postgres`` can't open a
    standalone connection and ``duckdb`` costs an import of a native
    extension; this lets both land their rewrites against the SQLite
    scaffolding), then runs the statement through ``execute(dry_run=True)``.

    Returns the fully rewritten SQL string -- the same text
    ``execute()`` would have handed to ``adapter.execute_statement``.

    Statements that need the real catalog (DB-link resolution,
    object-table expansion) are skipped on the dry-run path; the
    output is "what would be sent to the backend" for the normal
    case, not a round-trip.
    """
    from . import adapters
    adapter_cls = {
        "sqlite": adapters.SqliteAdapter,
        "duckdb": adapters.DuckdbAdapter,
        "postgres": adapters.PostgresAdapter,
        "mariadb": adapters.MariaDbAdapter,
    }.get(backend)
    if adapter_cls is None:
        raise ValueError(
            "unknown backend %r (want sqlite, duckdb, postgres or mariadb)"
            % backend)
    engine = SqlEngine(database=":memory:", engine="sqlite")
    engine.adapter = adapter_cls()
    try:
        # prepare first, as every runner must: CONNECT BY, ROWNUM and the other
        # Oracle rewrites live there (Translate once said "already runs on
        # Postgres" for a CONNECT BY because this went straight to execute)
        rewritten, _ = engine.prepare(sql, lambda _n: (False, None))
        return engine.execute(rewritten, dry_run=True)
    finally:
        engine.close(commit=False)


# A select-list item that is nothing but this name, with no alias of its own: a function with
# no arguments, ``select xyz from dual``, which Oracle heads XYZ. Bound as a value, it would be
# headed "?" -- so it is given the alias. Anything else (an argument, an IN list, a WHERE
# condition, an expression) is left alone.
_LIST_STARTS = {"SELECT", "DISTINCT", "UNIQUE", "ALL"}
_CLAUSE_WORDS = {"FROM", "WHERE", "ON", "BY", "HAVING", "VALUES", "SET", "INTO", "THEN", "WHEN",
                 "ELSE", "AND", "OR", "NOT", "IN", "RETURN", "RETURNING", "USING", "CONNECT", "START",
                 "UNION", "INTERSECT", "MINUS", "EXCEPT", "JOIN", "WITH", "LIKE", "BETWEEN", "IS"}


def _sql_functions_known():
    """Names SQL already provides, which a PL/SQL function of the same name does not shadow
    (sql_calls leaves them alone)."""
    from .sql_functions import _FUNCTIONS
    return {str(entry[0] if isinstance(entry, tuple) else entry).lower() for entry in _FUNCTIONS}


def _lone_select_item(sql, matches, index):
    """``matches[index]`` is a name; True when it is a whole, un-aliased select-list item.
    (``_IDENT_RE`` makes every other character a token of its own.)"""
    def significant(k, step):
        k += step
        while 0 <= k < len(matches):
            t = matches[k].group(0)
            if not (t.isspace() or t.startswith(("--", "/*"))):
                return k, t
            k += step
        return None, None
    _, nxt = significant(index, 1)
    if not (nxt is None or nxt in (",", ";") or nxt.upper() == "FROM"):
        return False                                # an alias of its own, an operator, a bracket
    _, prev = significant(index, -1)
    if prev is None or not (prev == "," or prev.upper() in _LIST_STARTS):
        return False                                # part of a longer expression
    depth, k = 0, index
    while True:
        k, t = significant(k, -1)
        if k is None:
            return False
        if t == ")":
            depth += 1
        elif t == "(":
            if depth == 0:
                return False                        # inside brackets: an argument, an IN list
            depth -= 1
        elif depth == 0:
            upper = t.upper()
            if upper == "SELECT":
                return True
            if upper in _CLAUSE_WORDS:
                return False


class SqlEngine:
    """One database connection, plus the SQL-text rewriting PL/SQL needs."""

    def __init__(self, database=":memory:", engine="sqlite", connection=None,
                 system=None, schema_map=None):
        """``connection`` adopts a live driver connection instead of opening one.

        Embedding in a host application usually means the host already has a
        database open; sharing it keeps both sides in one transaction and one
        view of the data.  An adopted connection is never closed here -- it
        belongs to whoever opened it.
        """
        self.engine = (engine or "").lower() or detect_engine(connection)
        # An application instance's {LOGICAL: physical} schema names, for an
        # engine where a copy of the application's schemas lives under names
        # of its own (MariaDB; see sqlingpl.application).  None elsewhere.
        self.schema_map = dict(schema_map) if schema_map else None
        # Dialect-specific behaviour lives on the adapter. The engine string
        # picks which; everything that used to branch on ``self.engine ==
        # "duckdb"`` now dispatches through ``self.adapter``.
        self.adapter = _adapters.for_name(self.engine)
        self.database = database
        # Where the interpreter's own tables live.  Keeping them out of the
        # user's database leaves that holding nothing but user data, and
        # gives the schema-to-file register somewhere to live that does not
        # belong to any one schema.
        self.system_database = system or default_system_database(database)
        self._system_given = system is not None   # else it follows a CONNECT
        self.system = ""            # qualifier for the system tables
        self.connection = None
        self.cursor = None
        # The interpreter that owns this engine, set by it once it exists.
        # A SQL statement may call the session's own PL/SQL functions, and
        # this is how the engine reaches them.
        self.plsql = None
        # How deep inside such a call we are. A function called from a query
        # may run SQL of its own -- looking a name up is the commonest thing
        # a stored function does -- and that statement cannot share the
        # cursor the outer query is still stepping through.
        self.nested = 0
        # Views that read another schema, kept as TEMP views on SQLite:
        # (OWNER, VIEW) -> the temp view's name.  See cross_views.
        self.temp_views = {}
        # This connection's own copies of the global temporary tables:
        # (OWNER or None, NAME) -> what OWNER.NAME is routed to (None when the
        # qualified name finds the copy by itself, or there is no copy).
        # Tables made since the last statement wait in _pending_session_temp.
        self.session_temp = {}
        self._pending_session_temp = []
        self._restoring_views = False
        self.created_schemas = []
        self._owns_connection = connection is None
        self._adopted = connection
        self._column_cache = {}
        self._scale_cache = {}          # table -> {column: scale} (rewrite_numeric_scale)
        # {TABLE_NAME: {COLUMN_NAME, ...}} for DuckDB identity columns.
        # Populated by _rewrite_identity_duckdb at CREATE TABLE time;
        # read by _rewrite_insert_identity_nulls so INSERT (col) VALUES
        # (NULL) replaces that NULL with DEFAULT (fires nextval) -- a
        # workaround for DuckDB having no triggers to intercept the
        # explicit NULL that Oracle's ``BY DEFAULT ON NULL AS IDENTITY``
        # expects to turn into the sequence value.
        self._duckdb_identity_cols = {}
        # SQLite: what a CREATE TABLE needs once it has run -- its identity
        # columns' sequences, and the triggers behind GENERATED ALWAYS and
        # DEFAULT ON NULL -- by table name (see _after_ddl); and the ALWAYS
        # identity columns of each table, read back from its definition.
        self._create_pending = {}
        self._always_columns = {}
        # INVISIBLE columns (12c), {TABLE: [column, ...]}, read from the system
        # table sqlingpl_invisible on first need (MariaDB has them itself)
        self._invisible = None
        # Which database links have already been reported as read locally, so
        # the note is made once each rather than once per statement.
        self._links_noted = set()
        self.rowcount = 0
        self.last_sql = ""
        # Optional callback: ``fn(sql, params, rows, error)`` called after every
        # non-internal statement -- both success and failure. Left unset for
        # standalone uses (CLI, tests); the host application (formsrt's
        # runtime) sets it so PL/SQL-embedded SQL surfaces in its own log
        # panel alongside the block queries.
        self.trace_hook = None
        # The Oracle text behind the statement a trace_hook call reports,
        # as the PL/SQL wrote it (INTO dropped, variables by name, USER not
        # yet USER()).  Set only for the length of the hook call, and only
        # when the statement came through prepare(); None otherwise.
        self.trace_source = None
        # prepared text -> the Oracle text prepare() made it from.  Small:
        # cleared once it grows, since a statement is executed straight
        # after it is prepared.
        self._prepared_from = {}
        # Oracle does not autocommit DML: work is provisional until COMMIT.
        # Both drivers autocommit by default, so transactions are opened
        # explicitly here and closed by commit()/rollback().
        self._in_transaction = False
        # False when DuckDB could not install its Python UDFs (numpy missing),
        # which turns an unknown-function error into a useful explanation.
        self.udfs_available = True
        if connection is not None:
            self._adopt(connection)
        else:
            try:
                self._open()
            except errors.PlsqlError:
                raise
            except Exception as exc:
                # A bad path or a file belonging to the other engine should
                # explain itself, not surface as a driver traceback.
                raise self.translate_error(exc, "CONNECT") from exc

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def attach_system(self):
        """Put the interpreter's own tables somewhere other than the user's.

        Delegated to the adapter -- SQLite ATTACHes a separate file, DuckDB
        creates a schema in the same file, and each handles the "already
        attached" case its own way. Either way the tables are addressed
        unqualified everywhere else, and the user's database holds only
        user data.
        """
        self.adapter.attach_system(self)

    def register_schema(self, name, path):
        """Record where a schema's data lives, so a later session can find it.

        Guessing the filename works only while every schema sits beside the
        database; a register also lets one live anywhere, and says which
        schemas exist before any of them has been named.
        """
        table = self.system_table(SCHEMA_TABLE)
        try:
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS %s (name VARCHAR PRIMARY KEY, "
                "path VARCHAR)" % table)
            self.connection.execute("DELETE FROM %s WHERE name = ?" % table,
                                    [name.upper()])
            self.connection.execute(
                "INSERT INTO %s (name, path) VALUES (?, ?)" % table,
                [name.upper(), path])
        except Exception:
            pass

    def registered_schemas(self):
        """``[(name, path)]`` -- every schema this database knows of."""
        table = self.system_table(SCHEMA_TABLE)
        try:
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS %s (name VARCHAR PRIMARY KEY, "
                "path VARCHAR)" % table)
            return [(row[0], row[1]) for row in self.connection.execute(
                "SELECT name, path FROM %s ORDER BY name" % table).fetchall()]
        except Exception:
            return []

    def attach_registered_schemas(self):
        """Put back every schema the register knows about."""
        for name, path in self.registered_schemas():
            if not path or self._is_attached(name):
                continue
            try:
                self.connection.execute("ATTACH DATABASE ? AS %s" % name,
                                        [path])
            except Exception:
                continue
        self.invalidate_schema_cache()

    def _create_dual(self, where=None):
        """Oracle's one-row DUAL.

        Put in every database the session can see, not only the system one:
        a script may write hr.dual, and a customer's own database should
        answer SELECT ... FROM dual when something else opens it directly.
        An existing table of that name is left exactly as it is -- it belongs
        to whoever made it.
        """
        table = self.system_table("dual") if where is None else "%s.dual" % where
        # Bookkeeping, not the user's work: on SQLite the INSERT opens a write
        # transaction, and left open it held the database's write lock for as
        # long as the session lived -- every other connection's save failed
        # with "database is locked".  Commit it, unless a transaction was
        # already open (that one is the user's to finish).
        idle = getattr(self.connection, "in_transaction", None) is False
        try:
            self.connection.execute(self.rewrite_ddl_types(
                "CREATE TABLE IF NOT EXISTS %s (dummy VARCHAR2(1))" % table))
            row = self.connection.execute(
                "SELECT COUNT(*) FROM %s" % table).fetchone()
            if row and row[0] == 0:
                self.connection.execute(
                    "INSERT INTO %s (dummy) VALUES ('X')" % table)
                if idle:
                    self.connection.commit()
        except Exception:
            pass

    def ensure_dual_everywhere(self):
        """DUAL in the user's database and in every schema attached to it."""
        for name in self.attached_names():
            if name != SYSTEM_SCHEMA:
                self._create_dual(where=name)

    def _current_catalog(self):
        try:
            return self.connection.execute(
                "SELECT current_database()").fetchone()[0]
        except Exception:
            return "memory"

    def system_table(self, name):
        """A system table's name, wherever the system database turned out."""
        return self.system + name

    def _open(self):
        self.adapter.open(self)
        # A new connection has no temporary tables of its own yet.
        self.session_temp = {}
        self._column_cache.clear()
        self._scale_cache.clear()

    def _adopt(self, connection):
        """Install the Oracle function set into a connection we did not open."""
        self.adapter.adopt(self, connection)
        self.session_temp = {}
        self._column_cache.clear()
        self._scale_cache.clear()

    @property
    def in_transaction(self):
        """True when there is uncommitted work."""
        return self._in_transaction

    # ------------------------------------------------------------------
    # Identity
    # ------------------------------------------------------------------

    def engine_version(self):
        """The engine's own version string, or "" when it cannot be read."""
        try:
            return self.adapter.engine_version(self)
        except Exception:
            return ""

    def describe(self):
        """A one-line-per-item description of what this is connected to.

        Returns (engine, database, notes) where ``notes`` lists anything the
        user should know about this particular connection.
        """
        version = self.engine_version()
        label = self.adapter.label or self.engine
        engine = "%s %s" % (label, version) if version else label

        if not self._owns_connection:
            database = "%s (connection supplied by the host application)" % (
                self.database if self.database != ":memory:" else "in-memory")
        elif self.database == ":memory:":
            database = "in-memory (nothing is saved on exit)"
        else:
            # How to show it is the adapter's business: a file by its path, a
            # server by its connection string with the password masked.
            database = self.adapter.describe_database(self.database)

        return engine, database, list(self.adapter.health_notes(self))

    def close(self, commit=True):
        """Close the connection, first committing or rolling back pending work.

        The caller decides which: committing half of a failed script would be
        a data-integrity hazard, so ``commit=False`` discards instead.
        """
        if not self._owns_connection:
            # An adopted connection belongs to the host application; committing,
            # rolling back or closing it here would be a surprise.  Whatever is
            # pending stays pending, for the host to resolve.
            self.connection = None
            self.cursor = None
            return
        if self.connection is not None and self._in_transaction:
            try:
                self.commit() if commit else self.rollback()
            except Exception:
                pass
        if self.connection is not None:
            try:
                self.connection.close()
            finally:
                self.connection = None
                self.cursor = None

    def reconnect(self, database, engine=None):
        if not self._owns_connection:
            raise errors.PlsqlError(
                -1031, "cannot CONNECT to another database: this interpreter is "
                       "using a connection supplied by the host application")
        self.close()
        self._owns_connection = True
        previous = (self.database, self.engine, self.adapter, self.system_database)
        self.database = database
        if engine and engine.lower() != self.engine:
            # Another engine: its adapter, and none of the state that
            # belonged to the last one.  The adapter used to stay the one
            # the session started with, so CONNECT x duckdb opened SQLite.
            self.engine = engine.lower()
            self.adapter = _adapters.for_name(self.engine)
            self._duckdb_identity_cols = {}
            self._create_pending = {}
            self._always_columns = {}
            self._invisible = None
            self.temp_views = {}
        if not self._system_given:
            # the system tables travel with the database they describe
            self.system_database = default_system_database(database)
        try:
            self._open()
        except Exception as exc:
            # the error names the database that failed, so it is made first
            condition = exc if isinstance(exc, errors.PlsqlError) \
                else self.translate_error(exc, "CONNECT %s" % database)
            self.database, self.engine, self.adapter, self.system_database = previous
            try:
                self._open()            # back where it was, rather than nowhere
            except Exception:
                pass
            if condition is exc:
                raise
            raise condition from exc

    # ------------------------------------------------------------------
    # Schema introspection
    # ------------------------------------------------------------------

    def columns_for_outer_join(self, name):
        """The column names of a table, or of ``(subquery)`` -- what a bare
        column marked (+) is placed by (outer_join.rewrite)."""
        if name.startswith("("):
            return [str(c).upper() for c in (self._columns_of(name[1:-1]) or [])]
        return self.table_columns(name)

    def table_columns(self, table):
        """Column names for ``table``, uppercased.  Empty if it does not exist."""
        # Keyed on the name as given, schema included: LEDGER.LU_RECIPIENTS was
        # answered from the cache with STOCKS.LU_RECIPIENTS' columns, and its
        # ALTER ... MODIFY refused for a column it has.
        key = table.replace('"', "").upper()
        if key in self._column_cache:
            return self._column_cache[key]
        columns = self.adapter.table_columns(self, table)
        self._column_cache[key] = columns
        return columns

    def table_column_list(self, table):
        """Ordered (name, declared_type) pairs -- used to build %ROWTYPE.

        Takes a bare or a schema-qualified name, and a qualified one has to
        stay qualified. Asking SQLite for table_info("PURCH.MYTABLE") asks
        about a table whose *name* contains a dot, which no schema has, and
        DuckDB matched table_name alone -- so PURCH.MYTABLE and HR.MYTABLE
        were the same question and whichever came back first answered it.
        """
        return self.adapter.table_column_list(self, table)

    def column_defaults(self, table):
        """``{COLUMN: (default expression, on_null)}`` for the columns of
        ``table`` that have a default, the expression in this engine's own
        SQL (``SELECT <it>`` evaluates it). ``on_null`` is Oracle's DEFAULT ON
        NULL: an explicit NULL takes the default too. Empty where the engine
        cannot say.

        For the INSERT replayed one row at a time around row triggers: a
        column the INSERT left out reaches :NEW with its default, as Oracle
        gives it, rather than as NULL -- which a NOT NULL sequence default
        then refused.
        """
        name = self.adapter.name
        try:
            if name == "sqlite":
                owner, _, bare = table.rpartition(".")
                schema = '"%s".' % owner.strip('"') if owner else ""
                info = self.connection.execute(
                    'PRAGMA %stable_info("%s")' % (schema, bare.strip('"'))).fetchall()
                if not info:
                    return {}
                found = self.connection.execute(
                    'SELECT sql FROM %ssqlite_master WHERE type = \'table\' AND lower(name) = lower(?)'
                    % schema, (bare.strip('"'),)).fetchone()
                text = (found[0] if found else "") or ""
                out = {}
                for _cid, column, _type, _notnull, default, _pk in info:
                    if default is None:
                        continue
                    mark = re.search(r'(?:^|[(,])\s*"?%s"?\s[^,]*?%s'
                                     % (re.escape(column), re.escape(ON_NULL_MARK)), text, re.I)
                    out[column.upper()] = (default, mark is not None)
                return out
            if name in ("postgres", "pglite"):
                owner, _, bare = table.rpartition(".")
                rows = self.execute(
                    "SELECT column_name, column_default FROM information_schema.columns"
                    " WHERE lower(table_name) = lower('%s')%s AND column_default IS NOT NULL"
                    % (bare.strip('"').replace("'", "''"),
                       " AND lower(table_schema) = lower('%s')" % owner.strip('"').replace("'", "''")
                       if owner else " AND table_schema = current_schema()"),
                    fetch=True, internal=True).rows
                return {c.upper(): (d, False) for c, d in rows}
            if name == "mariadb":
                owner, _, bare = table.rpartition(".")
                rows = self.execute(
                    "SELECT column_name, column_default FROM information_schema.columns"
                    " WHERE lower(table_name) = lower('%s') AND table_schema = %s"
                    " AND column_default IS NOT NULL AND column_default <> 'NULL'"
                    % (bare.strip('"').replace("'", "''"),
                       "'%s'" % owner.strip('"').replace("'", "''") if owner else "DATABASE()"),
                    fetch=True, internal=True).rows
                return {c.upper(): (d, False) for c, d in rows}
        except Exception:
            return {}
        return {}

    def default_value(self, expression):
        """The value of a column default as ``column_defaults`` gave it."""
        return self.execute("SELECT %s" % expression, fetch=True, internal=True).rows[0][0]

    def sequence_exists(self, name):
        """True when this database has such a sequence."""
        return self.adapter.sequence_exists(self, name)

    sequences = None            # SQLite only; DuckDB has its own
    autoschema = True           # make a schema the moment one is named
    

    def _register_sequence_functions(self, connection):
        """NEXTVAL and CURRVAL, for the engine that has no sequences.

        Real functions rather than a value pasted into the text: that is what
        gives each row of a multi-row INSERT its own number, and what lets a
        sequence stand as a column DEFAULT.
        """
        self.sequences = SequenceStore(self)
        connection.create_function("nextval", 1, self.sequences.nextval)
        connection.create_function("currval", 1, self.sequences.currval)
        # Dictionary views (ALL_TABLES.owner, ALL_VIEWS.owner) baked
        # ``session_user()`` in as a literal at build time -- so a
        # later CONNECT / ALTER SESSION SET CURRENT_SCHEMA left the
        # visible owner on the OS-user value.  Register the function
        # so the views can call it and pick up the current name at
        # query time.
        from .sql_functions import session_user
        try:
            connection.create_function("sqlingpl_session_user", 0,
                                       session_user)
        except Exception:                                # pragma: no cover
            pass
        # USER_VIEWS / ALL_VIEWS take TEXT from sqlingpl's own record of each
        # CREATE VIEW, which a database made elsewhere does not have:
        # Northwind's "Alphabetical list of products" came back with no
        # text.  A dictionary view cannot read another schema's
        # sqlite_master, but a function can -- so this is the fallback.
        def _view_sql(schema, name):
            try:
                row = connection.execute(
                    'SELECT sql FROM "%s".sqlite_master WHERE type = \'view\' '
                    'AND name = ?' % str(schema).replace('"', '""'),
                    (name,)).fetchone()
                return row[0] if row else None
            except Exception:
                return None
        try:
            connection.create_function("sqlingpl_view_sql", 2, _view_sql)
        except Exception:                                # pragma: no cover
            pass
        # A cross-schema view lives in temp (see _cross_schema_view), so the
        # dictionary would list it as owned by TEMP under its temp name
        # (sometimes OWNER$VIEW).  These give back the schema and name it
        # was created as.  part: 0 = owner, 1 = view name.
        def _temp_view(name, part):
            for (owner, view), tname in getattr(self, "temp_views", {}).items():
                if tname.upper() == str(name).upper():
                    return owner if part == 0 else view
            return None
        try:
            connection.create_function("sqlingpl_temp_view", 2, _temp_view)
        except Exception:                                # pragma: no cover
            pass

    def object_kind(self, name):
        """'TABLE', 'VIEW', or None if the database has no such object.

        The name may carry a schema -- hr.employees -- in which case only
        that schema is looked in, since a table of the same name elsewhere is
        a different table.
        """
        schema, _, bare = str(name).rpartition(".")
        if schema and (schema.strip('"').upper(), bare.strip('"').upper()) \
                in getattr(self, "temp_views", {}):
            return "VIEW"           # a cross-schema view, kept in temp
        return self.adapter.object_kind(self, name)

    def _modern_functions(self, sql):
        """The 12c-23ai functions and aggregates (modern_sql.rewrite_functions), first:
        what they become is Oracle SQL -- TRUNC, ADD_MONTHS, TO_CHAR -- for the
        rewrites after them to carry on to the engine."""
        from . import modern_sql
        if modern_sql._FUNCTION_NAMES.search(sql):
            return modern_sql.rewrite_functions(sql, self.adapter.name)
        return sql

    def _columns_of(self, select_sql):
        """The column names ``select_sql`` -- already in this engine's dialect --
        produces, asked of the database without fetching a row; None when it
        will not say (the query does not run as it stands). Binds are NULL."""
        binds = len(re.findall(r"\?", _strip_sql_noise(select_sql)))
        probe = "SELECT * FROM (%s) sqlingpl_cols WHERE 1 = 0" % select_sql
        guard = self.adapter.aborts_transaction_on_constraint and self.adapter.supports_savepoints \
            and self._in_transaction
        try:
            if guard:
                self.connection.execute("SAVEPOINT sqlingpl_cols")
            columns, _rows, _count = self.adapter.execute_statement(self, probe, [None] * binds, True)
            if guard:
                self.connection.execute("RELEASE SAVEPOINT sqlingpl_cols")
            return list(columns or []) or None
        except Exception:
            try:
                if guard:
                    self.connection.execute("ROLLBACK TO SAVEPOINT sqlingpl_cols")
                elif self.adapter.aborts_transaction_on_constraint:
                    self.connection.rollback()
            except Exception:
                pass
            return None

    def table_description(self, table):
        """Per-column detail for DESCRIBE: name, type, nullability, key role.

        Returns a list of dicts with keys name, type, nullable, primary_key
        and default.
        """
        return self.adapter.table_description(self, table)

    def table_constraints(self, table):
        """(kind, detail) pairs describing the table's constraints."""
        return self.adapter.table_constraints(self, table)

    def table_indexes(self, table):
        """(name, unique, columns) for each index on the table."""
        return self.adapter.table_indexes(self, table)

    def invalidate_schema_cache(self):
        self._column_cache.clear()
        self._scale_cache.clear()

    def table_names(self):
        return [name for name in self.adapter.table_names(self)
                if not _is_internal_object(name)]

    # ------------------------------------------------------------------
    # Binding
    # ------------------------------------------------------------------

    def _table_collection(self, inner, resolver):
        """(columns, rows) of the collection inside TABLE(...), or None when it
        is not one PL/SQL holds: a nested-table column, say, left to the
        database.  The resolver's scope first, then the session's own, for a
        query outside any block -- SELECT ... FROM TABLE(gen(3))."""
        for finder in (getattr(resolver, "collection_rows", None),
                       getattr(self.plsql, "collection_rows", None) if self.plsql is not None else None):
            if finder is not None:
                found = finder(inner)
                if found is not None:
                    return found
        return None

    def prepare(self, sql, resolver):
        """Rewrite PL/SQL variable references into positional placeholders.

        ``resolver(name)`` returns ``(True, value)`` if ``name`` is a visible
        PL/SQL variable, else ``(False, None)``.  ``name`` may be dotted, for a
        record field.

        Three kinds of reference are handled:

        * ``:name`` -- always a bind; an unknown one is an error.
        * a bare identifier -- a bind only when it resolves to a variable *and*
          is not a column of any table named in the statement.  Oracle gives the
          column precedence when a name could be either, and so does this.
        * ``rec.field`` -- a bind when ``rec`` is a PL/SQL record and ``field``
          is one of its fields.  A table alias of the same name wins, again
          matching Oracle's SQL-first resolution.

        Returns ``(rewritten_sql, params)``.
        """
        _refuse_factorial_operator(sql)
        # An object column named the Oracle way (p.home.city) -- first, while the
        # alias is still there: the DML forms below take UPDATE p SET p.x's alias off.
        sql = self.rewrite_object_references(sql)
        # Oracle DML spellings no engine here takes -- before anything reads the statement
        # (the interpreter's INSERT and trigger paths parse it before _execute sees it).
        sql = oracle_dml_forms(sql)
        # Before the binds: the rewrite repeats the value, and each copy needs its own.
        sql = rewrite_conversion_errors(sql, self.adapter.name)
        sql = rewrite_select_unique(sql)
        columns = self._columns_in_scope(sql)
        qualifiers = self._qualifiers_in_scope(sql)
        # Where a table's own name is written. A name in table position is a
        # table, whatever a PL/SQL variable of that name holds.
        table_names = self._table_name_offsets(sql)
        # INSERT ... VALUES (...): the target's columns are not in scope inside
        # the VALUES list -- VALUES (UPPER(ename)) can only mean a PL/SQL
        # ename, as it does in Oracle -- so there they do not win.
        values_span = _insert_values_span(sql)
        # and the INSERT's column list holds columns only, even ones the table
        # lacks: never a variable of the same name
        target_span = _insert_columns_span(sql)
        bare_functions = self.adapter.bare_functions
        params = []
        out = []
        previous_word = None
        pending_dot = False
        # Whether the last thing written ends an expression (a name, a value, a ")"). A bare
        # name straight after one cannot be a variable -- two operands never stand side by
        # side -- it is a column alias: "SELECT u.full_name contract_mgr FROM ..." in a form
        # with an item CONTRACT_MGR bound the alias, "u.full_name ? FROM", near "?".
        ends_expr = False
        # Inside an "IF [NOT] EXISTS" that follows a table position.
        in_existence = False
        # Schema-defining DDL writes names, it does not read PL/SQL scope
        # against them: CREATE TABLE ... Status varchar2(10) is defining
        # a column named Status, not referencing whatever ``Status`` may
        # happen to name in the caller's PL/SQL scope.  A form runtime
        # that installs a Forms CONSTANT called STATUS would otherwise
        # bind ? in the column-list position, and CREATE TABLE ... ?
        # varchar2(10) is not valid SQL anywhere.  ``:name`` is still
        # honoured -- an explicit bind in DDL is rare but not illegal.
        bare_resolves = not _IS_SCHEMA_DDL.match(sql)
        # A view stores its text and takes no parameters, so a function named
        # without brackets there is left as written -- sql_calls makes it a
        # call -- rather than evaluated once into a bind the CREATE refuses.
        functions_resolve = not _IS_VIEW_DDL.match(sql)

        matches = list(_IDENT_RE.finditer(sql))
        index = 0
        while index < len(matches):
            match = matches[index]
            text = match.group(0)
            index += 1

            if text.startswith("'") or text.startswith('"'):
                out.append(text)
                previous_word, pending_dot = None, False
                ends_expr = True
                continue

            # Comments pass through verbatim; a ``:00`` inside a line
            # comment is prose and must not be mistaken for a bind.
            if text.startswith("--") or text.startswith("/*"):
                out.append(text)
                previous_word, pending_dot = None, False
                continue

            if text.startswith(":") and len(text) > 1:
                name = text[1:]
                # ":rec.field" is one bind, not a bind followed by a field
                # access. The resolver already walks record fields; only the
                # tokenizer stopped at the colon part, which left ".field"
                # to reach the database as literal text.
                end = match.end()
                while index + 1 < len(matches) \
                        and matches[index].group(0) == "." \
                        and matches[index].start() == end \
                        and matches[index + 1].start() == matches[index].end() \
                        and (matches[index + 1].group(0)[:1].isalpha()
                             or matches[index + 1].group(0)[:1] == "_"):
                    name += "." + matches[index + 1].group(0)
                    end = matches[index + 1].end()
                    index += 2
                item = self.plsql.colon_item(name) \
                    if self.plsql is not None and "." not in name else None
                found, value = (True, item.value) if item is not None else resolver(name)
                if not found and "." not in name:
                    fallback = getattr(self.plsql, "bind_fallback", None) if self.plsql else None
                    variable = fallback(name) if fallback is not None else None
                    if variable is not None:
                        found, value = True, variable.value
                if not found:
                    raise errors.PlsqlError(
                        -1008, "not all variables bound (':%s' is unknown)" % name)
                params.append(value)
                out.append("?")
                previous_word, pending_dot = None, False
                ends_expr = True
                continue

            if not (text[:1].isalpha() or text[:1] == "_"):
                out.append(text)
                if text == ".":
                    pending_dot = True
                elif not text.isspace():
                    previous_word, pending_dot = None, False
                    ends_expr = text == ")" or text[:1].isdigit()
                continue

            upper = text.upper()

            # The tail of a qualified name; its prefix already decided things.
            if pending_dot:
                out.append(text)
                previous_word, pending_dot = upper, False
                ends_expr = True
                continue

            after_offset = _skip_space(sql, match.end())
            after = sql[after_offset:after_offset + 1]

            # TABLE(coll): a PL/SQL collection -- a variable, a package's, what a
            # function returns, a pipelined function's rows -- as a row source.
            # Its elements go in as binds, a SELECT of them standing where it was.
            if upper == "TABLE" and after == "(" and bare_resolves \
                    and previous_word not in ("CREATE", "ALTER", "DROP", "TRUNCATE", "TEMPORARY", "LOCK"):
                inner, close = _balanced(sql, after_offset)
                rows = self._table_collection(inner, resolver) if inner else None
                if rows is not None:
                    subquery, values = _collection_subquery(rows[0], rows[1], self.adapter.name)
                    params.extend(values)
                    out.append(subquery)
                    if not _alias_follows(sql, close):
                        out.append(" COLUMN_TABLE%d" % sum(1 for o in out if o.startswith(" COLUMN_TABLE")))
                    while index < len(matches) and matches[index].start() < close:
                        index += 1
                    previous_word, pending_dot = None, False
                    ends_expr = True
                    continue

            # "coll(expr)": bind the element.  This is what makes FORALL work
            # at all -- its whole purpose is a subscript that changes per
            # iteration.  It is tried *before* the column and keyword checks
            # below, because a column cannot be subscripted in SQL: if the name
            # resolves to a PL/SQL collection and is followed by "(", that is
            # the only reading that means anything, even when a column of the
            # same name exists.
            if after == "(" and bare_resolves:
                inner, close = _balanced(sql, after_offset)
                if inner is not None:
                    found, value = resolver("%s(%s)" % (text, inner))
                    if found and value is not COMPOSITE:
                        params.append(value)
                        out.append("?")
                        while index < len(matches) \
                                and matches[index].start() < close:
                            index += 1
                        previous_word, pending_dot = None, False
                        ends_expr = True
                        continue

            # A pseudo-column such as SYSDATE becomes a real function call.
            # A genuine column of that name still wins, hence the columns test,
            # and so does a name being *defined* here: "AS current_date" names
            # a column, and rewriting it would put a function call where the
            # alias goes.  Likewise ``CREATE/DROP/ALTER/GRANT/REVOKE USER``:
            # USER there names an object kind, not an expression, and
            # rewriting it to ``USER()`` produced ``CREATE USER() "X" ...``
            # which SQLite rejected.  The DDL verbs take a bare identifier
            # for the object they operate on; never substitute inside that
            # position.
            _ddl_object = previous_word in ("CREATE", "DROP", "ALTER",
                                            "GRANT", "REVOKE")
            if upper in bare_functions and upper not in columns \
                    and previous_word != "AS" and not _ddl_object:
                if sql[match.end():match.end() + 1] != "(":
                    spelling = bare_functions[upper]
                    if previous_word == "DEFAULT":
                        # "DEFAULT SYSDATE" is ordinary Oracle DDL, and
                        # SQLite takes a function as a column default only in
                        # brackets.  Harmless to the other engine.
                        spelling = "(%s)" % spelling
                    out.append(spelling)
                    previous_word, pending_dot = upper, False
                    ends_expr = True
                    continue

            # Anything SQL itself introduces -- a keyword, a column of a table
            # in the statement, a table name or an alias -- resolves as SQL,
            # never as a PL/SQL variable.  That is Oracle's precedence, and it
            # also covers the alias-defining position in "FROM emp e".
            # The existence clause is transparent: it leaves `previous_word`
            # alone so the name after it is still read as a table name.  Only
            # ever entered straight after TABLE (or another table position),
            # so "WHERE NOT EXISTS (...)" is untouched.
            if upper in _EXISTENCE_CLAUSE \
                    and (previous_word in _TABLE_POSITION or in_existence):
                in_existence = True
                out.append(text)
                pending_dot = False
                continue
            in_existence = False

            is_column = (upper in columns and not (
                values_span and values_span[0] <= match.start() < values_span[1])) or bool(
                target_span and target_span[0] <= match.start() < target_span[1])
            # the alias position: a name straight after an expression is that
            # expression's alias, and so is one after AS -- even when a PL/SQL
            # variable has that name (``SELECT d AS v ... INTO v``)
            if (ends_expr or previous_word == "AS") and upper not in _SQL_WORDS \
                    and after not in ("(", "."):
                out.append(text)
                previous_word, pending_dot = upper, False
                ends_expr = False
                continue
            if upper in _SQL_WORDS or is_column or upper in qualifiers \
                    or (previous_word in _TABLE_POSITION) \
                    or match.start() in table_names:
                out.append(text)
                ends_expr = (upper not in _SQL_WORDS) or upper in ("NULL", "TRUE", "FALSE", "END")
                previous_word, pending_dot = upper, False
                continue

            # "rec.field": bind the field of a PL/SQL record.  Skipped when the
            # prefix is a table alias, which SQL resolves first.
            dotted = _dotted_reference(matches, index)
            if dotted is not None and upper not in qualifiers and bare_resolves:
                field_name, consumed = dotted
                # rec.inner.field (a record in a record): the longest chain that
                # names a scalar, before rec.inner alone
                chain = [(field_name, consumed)]
                while len(chain) < 4:
                    more = _dotted_reference(matches, index + chain[-1][1])
                    if more is None:
                        break
                    chain.append(("%s.%s" % (chain[-1][0], more[0]), chain[-1][1] + more[1]))
                found = False
                for deeper, deeper_consumed in reversed(chain[1:]):
                    if sql[_skip_space(sql, matches[index + deeper_consumed - 1].end()):][:1] == "(":
                        continue
                    found, value = resolver("%s.%s" % (text, deeper))
                    if found and value is not COMPOSITE:
                        field_name, consumed = deeper, deeper_consumed
                        break
                    found = False
                if not found:
                    found, value = resolver("%s.%s" % (text, field_name))
                # schema.function with no brackets (purch.get_user_id) -- but
                # not one followed by "(": that is a call, left for sql_calls.
                function_value = getattr(resolver, "function_value", None)
                tail_end = matches[index + consumed - 1].end()
                if not found and function_value is not None and functions_resolve \
                        and sql[_skip_space(sql, tail_end):][:1] != "(":
                    found, value = function_value("%s.%s" % (text, field_name))
                if found and value is not COMPOSITE:
                    params.append(value)
                    out.append("?")
                    index += consumed
                    previous_word, pending_dot = None, False
                    ends_expr = True
                    continue

            # A name followed by "(" or "." is a function call or a qualifier --
            # unless it is a PL/SQL variable, in which case the script is
            # reaching inside a composite.
            if after in ("(", "."):
                if bare_resolves:
                    found, _ = resolver(text)
                    if found and upper not in qualifiers:
                        raise errors.PlsqlError(
                            -6550,
                            "cannot reference the components of record variable "
                            "'%s' inside SQL; assign it to a scalar first" % text)
                out.append(text)
                previous_word, pending_dot = upper, False
                continue

            if not bare_resolves:
                out.append(text)
                previous_word, pending_dot = upper, False
                ends_expr = True
                continue
            found, value = resolver(text)
            if not found and functions_resolve and self.adapter.name == "sqlite":
                # A function that takes no arguments, named without brackets: called
                # as name(), so it runs once per row as Oracle runs it -- sql_calls
                # registers it when the statement executes. A name SQL itself has
                # keeps its meaning there, and is valued once below instead.
                zero = getattr(resolver, "zero_arg_function", None)
                if zero is not None and text.lower() not in _sql_functions_known() and zero(text):
                    lone = _lone_select_item(sql, matches, index - 1)
                    out.append(text + "()" + (' AS "%s"' % upper if lone else ""))
                    previous_word, pending_dot = upper, False
                    ends_expr = True
                    continue
            if not found:
                # Neither column nor variable: a function that takes no
                # arguments, named without brackets (VALUES (..., get_user_id)).
                function_value = getattr(resolver, "function_value", None)
                if function_value is not None and functions_resolve:
                    found, value = function_value(text)
            if found and value is COMPOSITE:
                raise errors.PlsqlError(
                    -6550, "PL/SQL variable '%s' is a record, collection or "
                    "cursor and cannot be used in SQL" % text)
            if found:
                params.append(value)
                # a name bound as a value heads its column as written (Oracle's XYZ, not "?")
                out.append('? AS "%s"' % upper if _lone_select_item(sql, matches, index - 1) else "?")
            else:
                out.append(text)
            previous_word, pending_dot = upper, False
            ends_expr = True

        if self.adapter.native_oracle:
            # The binds above are the whole job here. Everything below is
            # translation -- NVL, DECODE, ROWNUM, seq.NEXTVAL, FETCH FIRST,
            # q'[]' quoting, FOR UPDATE, SQL/XML, SQL/JSON, CONNECT BY, PIVOT,
            # date arithmetic -- carrying Oracle SQL onto a database that does
            # not speak it. Against Oracle every one of them is a chance to
            # damage a valid statement, and several did: seq.NEXTVAL became
            # nextval('seq') and the INSERT failed with ORA-00904.
            #
            # _execute skips the same chain; prepare did not, and prepare is
            # the path every statement inside PL/SQL takes, which is most of
            # what a form or a gateway runs.
            prepared = "".join(out)
            if len(self._prepared_from) > 256:
                self._prepared_from.clear()
            self._prepared_from[prepared] = sql
            return prepared, params

        rewritten = rewrite_decode(rewrite_nvl(rewrite_replace_two_arg(
            rewrite_rownum(rewrite_listagg(rewrite_ratio_to_report(
                rewrite_round_date(
                    rewrite_sequence_references(self._modern_functions("".join(out))),
                    backend=self.adapter.name)), sqlite=self.adapter.name == "sqlite")))),
            backend=self.adapter.name)
        if self.adapter.name == "duckdb":
            # here too, not only in execute(): a cursor FOR loop's query never reaches
            # execute(), and LPAD(' ', 6 - LEVEL) in one failed on lpad(VARCHAR, HUGEINT)
            rewritten = rewrite_pad_for_duckdb(rewritten)
        if self.adapter.name in ("duckdb", "postgres", "pglite", "mariadb"):
            rewritten = rewrite_regexp_replace(rewritten, self.adapter.name)
        if self.adapter.name in ("sqlite", "postgres", "pglite") and "KEEP" in rewritten.upper():
            rewritten = rewrite_keep(rewritten, self.adapter.name)
        rewritten = rewrite_fetch_first(
            rewritten, self.adapter.bare_offset_needs_limit)
        rewritten = strip_for_update(rewritten)
        rewritten = rewrite_q_strings(rewritten)
        if not self.adapter.supports_typed_datetime_literal:
            rewritten = strip_date_literal_keyword(rewritten)
        rewritten = rewrite_string_concat(rewritten)
        if self.adapter.needs_date_to_timestamp:
            rewritten = rewrite_to_date_to_timestamp(rewritten)
            rewritten = rewrite_to_char_masks(rewritten)
        if self.adapter.needs_jsonpath_rewrite:
            rewritten = rewrite_oracle_jsonpath(rewritten)
        # Oracle SQL/JSON surface -- JSON_VALUE / JSON_QUERY / JSON_EXISTS /
        # JSON_OBJECT / JSON_ARRAY / aggregates / IS JSON -- translated to
        # whatever JSON surface the engine exposes.
        rewritten = rewrite_oracle_json_functions(
            rewritten, self.adapter.name)
        rewritten = _oracle_text.rewrite_contains(rewritten)
        rewritten = rewrite_json_table(rewritten, self.adapter.name)
        rewritten = rewrite_is_json(rewritten, self.adapter.name)
        if self.adapter.name not in ("postgres", "pglite"):
            # Postgres and pgLite have native XMLATTRIBUTES / XMLFOREST
            # / XMLELEMENT whose AS-alias syntax matches Oracle; the
            # positional rewrite is only for the Python UDFs on SQLite
            # / DuckDB.  pgLite went through here before as "not
            # postgres" and had its ``XMLELEMENT("tag", ...)`` names
            # turned into ``'tag'`` strings; the Postgres rewrite
            # below then produced ``NAME 'tag'``, which pgLite rejects.
            rewritten = rewrite_xml_alias_args(rewritten)
            rewritten = rewrite_xmlelement_name(rewritten)
        # Postgres and pgLite have native XMLTABLE / JSON_TABLE whose
        # syntax matches Oracle's -- skip the SQLite / DuckDB shim and
        # let the backend parse it directly.
        if self.adapter.name not in ("postgres", "pglite"):
            rewritten = rewrite_xmltable(rewritten)
        # XMLAGG ORDER BY: on Postgres it is native, on DuckDB it
        # survives through the string_agg rewrite below, on SQLite
        # the user aggregate can't honour it so we strip.
        if self.adapter.name == "sqlite":
            rewritten = rewrite_xmlagg_order_by(rewritten)
            # SQLite's lexer rejects a bare ``#`` in an identifier; wrap
            # any name that holds one in double quotes before it reaches
            # the adapter.
            rewritten = rewrite_hash_identifiers_for_sqlite(rewritten)
        if self.adapter.name in ("postgres", "pglite"):
            if "#" in rewritten:
                rewritten = rewrite_hash_identifiers_for_postgres(rewritten)
            rewritten = rewrite_rowid_for_postgres(rewritten)
        rewritten = rewrite_oracle_extract_xml(rewritten)
        rewritten = rewrite_xmlserialize_body(rewritten, self.adapter.name)
        rewritten = rewrite_xmlroot_body(rewritten, self.adapter.name)
        if self.adapter.name == "duckdb":
            # DuckDB has no UDAF hook, so XMLAGG is a SQL rewrite --
            # must run before any ORDER BY strip would eat the clause.
            rewritten = rewrite_xmlagg_to_string_agg(rewritten)
            rewritten = rewrite_xml_names_for_duckdb(rewritten)
        if self.adapter.name in ("postgres", "pglite"):
            # pglite inherits from PostgresAdapter but reports a
            # distinct name; both engines need the same Oracle-SQL/XML
            # -> native translation.  Without this the Playground on
            # the Postgres (pgLite) choice sent raw
            # ``XMLELEMENT("tag", ...)`` straight through and pgLite
            # rejected it with ``syntax error at or near "'tag'"``.
            rewritten = rewrite_oracle_xml_for_postgres(
                rewritten, backend=self.adapter.name)
        rewritten = self.rewrite_type_names_in_expressions(rewritten)
        from . import connect_by as _connect_by
        if _connect_by.has_connect_by(rewritten):
            rewritten = _connect_by.rewrite(rewritten)
        # PIVOT / UNPIVOT, FETCH ... WITH TIES / PERCENT, the ALL set operators,
        # FROM (VALUES ...): the query shapes Oracle has and the engine lacks
        from . import modern_sql as _modern_sql
        rewritten = _modern_sql.rewrite(rewritten, self.adapter.name, self._columns_of)
        if self.adapter.needs_explicit_recursive_with:
            rewritten = _ensure_recursive_with(rewritten)
        prepared = self.rewrite_date_arithmetic(rewritten)
        if self.adapter.name in ("postgres", "pglite", "duckdb", "mariadb"):
            prepared = self.rewrite_wide_arithmetic(prepared)
        if self.adapter.name == "sqlite":
            prepared = rewrite_oracle_null_ordering(prepared)
        elif self.adapter.name == "mariadb":
            prepared = rewrite_oracle_null_ordering(prepared, spell=False)
        if len(self._prepared_from) > 256:
            self._prepared_from.clear()
        self._prepared_from[prepared] = sql
        return prepared, params

    # ------------------------------------------------------------------
    # Whole-number arithmetic as wide as Oracle's NUMBER
    # ------------------------------------------------------------------

    # Oracle computes in NUMBER, 38 digits: 1024*1024*1024*4, 20!, a product of
    # two INTEGER columns are all exact.  Postgres and DuckDB type a whole-number
    # literal as a 32-bit integer and an INTEGER / NUMBER(p) column as a native
    # integer, and raise "integer out of range" when a product outgrows it.
    _INTEGER_DECLARED = re.compile(
        r"^(?:INT|INTEGER|SMALLINT|PLS_INTEGER|BINARY_INTEGER|SIMPLE_INTEGER|BIGINT"
        r"|NUMBER\s*\(\s*(?:[1-9]|1[0-8])\s*(?:,\s*0\s*)?\))$", re.IGNORECASE)
    _WIDE_LITERAL = re.compile(r"(?<![\w.$#:?])\d+(?![\w.])")
    # Inside a call's arguments only where the function takes any number:
    # SUBSTR(s, n + 1) on Postgres has no NUMERIC form, nor ADD_MONTHS(d, n * 12).
    _WIDE_SAFE_CALLS = {"SUM", "AVG", "MIN", "MAX", "ROUND", "TRUNC", "ABS", "CEIL", "FLOOR", "MOD",
                        "REMAINDER", "POWER", "SIGN", "SQRT", "EXP", "LN", "LOG", "NVL", "NVL2",
                        "COALESCE", "DECODE", "GREATEST", "LEAST", "NULLIF", "TO_CHAR", "CAST",
                        "MEDIAN", "STDDEV", "VARIANCE"}
    _WIDE_GROUPING_WORDS = {"IN", "VALUES", "AS", "OVER", "AND", "OR", "NOT", "THEN", "ELSE", "WHEN",
                            "WHERE", "SELECT", "ON", "EXISTS", "ANY", "ALL", "SOME", "FROM", "JOIN",
                            "CASE", "BY", "HAVING", "IS", "LIKE", "BETWEEN", "RETURNING", "USING",
                            "SET", "INTO", "UNION", "RETURN"}
    _WIDE_IDENT = re.compile(r'(?<![\w.$#])((?:[A-Za-z_][\w$#]*\s*\.\s*)?[A-Za-z_][\w$#]*)(?![\w$#(])')

    # where a select list ends without a FROM: SELECT 1 UNION ALL ... (CONNECT BY's recursive WITH)
    _SELECT_ITEM_END = re.compile(r"(?:FROM|UNION|INTERSECT|MINUS|EXCEPT|INTO|WHERE|GROUP|ORDER|HAVING"
                                  r"|FETCH|LIMIT|OFFSET|WINDOW)\b", re.IGNORECASE)

    def rewrite_wide_arithmetic(self, sql):
        """A whole-number literal, or an INTEGER / NUMBER(p) column, that is an
        operand of + - * -- and a select item that is a lone whole number, so a
        recursive WITH's anchor row is as wide as the rows built on it -- cast
        to NUMERIC (Postgres) or HUGEINT (DuckDB, 38 digits).  Storage is left
        alone: an identity column has to stay an integer, and a database made
        before this keeps its types."""
        if not re.search(r"\d|\*", sql):
            return sql
        if re.match(r"(?is)\s*(?:CREATE|ALTER|DROP|COMMENT|GRANT|REVOKE|TRUNCATE)\b", sql) \
                and not re.search(r"(?is)\bAS\s*\(?\s*(?:SELECT|WITH)\b", sql):
            # DDL is not arithmetic: MINVALUE -1 in a CREATE SEQUENCE became
            # -CAST(1 AS HUGEINT).  A view's or CTAS's query is, and is widened.
            return sql
        # MariaDB: its widest exact number; a recursive WITH takes its columns'
        # types from the anchor row, so 20! was ORA-01438 there as well
        wide = {"duckdb": "HUGEINT", "mariadb": "DECIMAL(65,0)"}.get(self.adapter.name, "NUMERIC")
        code = re.sub(r'"[^"]*"', lambda m: " " * len(m.group(0)), _strip_sql_noise(sql))
        edits = []

        def neighbours(start, end):
            before = code[:start].rstrip()
            after = code[end:].lstrip()
            return before[-1:] if before else "", after[:1], before

        for m in self._WIDE_LITERAL.finditer(code):
            prev, nxt, before = neighbours(m.start(), m.end())
            if prev in "+-" and re.search(r"\d[eE]\s*[+-]$", before):
                continue                                      # 1e-5
            if prev in ("*", "+", "-") and prev or nxt in ("*", "+", "-") and nxt:
                if re.search(r"\b(?:INTERVAL|LIMIT|OFFSET|FETCH|FIRST|NEXT)\s*$", before, re.IGNORECASE):
                    continue
                edits.append((m.start(), m.end()))
        # select items that are a lone whole number: SELECT 1, 1 FROM dual
        # Only in a recursive WITH, whose anchor sets the columns' types: a
        # cast in a plain UNION ALL made DuckDB run its branches in parallel,
        # and JSON_OBJECTAGG over them came out in either order.
        selects = re.finditer(r"\bSELECT\s+(?:ALL\s+|DISTINCT\s+)?", code, re.IGNORECASE) \
            if re.search(r"\bWITH\s+RECURSIVE\b", code, re.IGNORECASE) else ()
        for m in selects:
            # only a select list a clause word ends (FROM, UNION ...): a bare
            # SELECT 3 -- how an expression is translated alone -- cannot overflow
            depth, i, item_start, lone_items = 0, m.end(), m.end(), []
            while i <= len(code):
                ch = code[i] if i < len(code) else ","
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    if depth == 0:
                        break
                    depth -= 1
                if depth == 0 and (ch == "," or i == len(code)
                                   or code[i - 1:i].isspace() and self._SELECT_ITEM_END.match(code, i)):
                    item = code[item_start:i]
                    lone = re.fullmatch(r"\s*(\d+)(\s+(?:AS\s+)?[A-Za-z_][\w$#]*)?\s*", item, re.IGNORECASE)
                    if lone:
                        s = item_start + item.index(lone.group(1))
                        lone_items.append((s, s + len(lone.group(1))))
                    if ch != ",":
                        if i < len(code) and self._SELECT_ITEM_END.match(code, i):
                            edits.extend(lone_items)
                        break
                    item_start = i + 1
                i += 1
        # INTEGER / NUMBER(p) columns as operands
        types = None
        for m in self._WIDE_IDENT.finditer(code):
            prev, nxt, before = neighbours(m.start(), m.end())
            if not (prev == "*" or nxt == "*" or prev in ("+", "-") and prev or nxt in ("+", "-") and nxt):
                continue
            if types is None:
                types = self._column_types_in_scope(sql)
            name = re.sub(r"\s+", "", m.group(1)).split(".")[-1].upper()
            declared = (types.get(name) or "").strip()
            if declared and self._INTEGER_DECLARED.match(declared):
                edits.append((m.start(), m.end()))
        def in_number_context(position):
            depth = 0
            for k in range(position - 1, -1, -1):
                ch = code[k]
                if ch == ")":
                    depth += 1
                elif ch == "(":
                    if depth:
                        depth -= 1
                        continue
                    word = re.search(r"([A-Za-z_][\w$#.]*)\s*$", code[:k])
                    if word is None:
                        continue                           # a bracket of its own: what holds it decides
                    name = word.group(1).split(".")[-1].upper()
                    return name in self._WIDE_SAFE_CALLS or name in self._WIDE_GROUPING_WORDS
            return True
        edits = [e for e in edits if in_number_context(e[0])]
        if not edits:
            return sql
        out, at = [], 0
        for start, end in sorted(set(edits)):
            if start < at:
                continue
            out.append(sql[at:start])
            out.append("CAST(%s AS %s)" % (sql[start:end], wide))
            at = end
        out.append(sql[at:])
        return "".join(out)

    # ------------------------------------------------------------------
    # Oracle date arithmetic
    # ------------------------------------------------------------------

    # Oracle's date arithmetic, read operand by operand: DATE +/- number is that
    # many days later or earlier, number + DATE the same, DATE - DATE the days
    # between them. An operand is a date or a number only when that is certain --
    # a date function, a date pseudo-column, a date literal, a column declared
    # DATE / TIMESTAMP or numeric in a table the statement names, a number, a
    # bind. Anything else is left as written: a wrong rewrite changes an answer
    # silently, which is the very failure being fixed here.
    # SQLINGPL_TO_TIMESTAMP: what TO_DATE(s, mask) has become on Postgres by the
    # time the arithmetic is read (rewrite_to_date_to_timestamp) -- TO_DATE(...) + 10
    # reached Postgres as timestamp + integer
    _DATE_FUNCTIONS = ("ADD_MONTHS", "LAST_DAY", "NEXT_DAY", "TO_DATE", "TO_TIMESTAMP",
                       "TRUNC_DATE", "DATETIME", "NEW_TIME", "SYSDATE", "SYSTIMESTAMP",
                       "LOCALTIMESTAMP", "CURRENT_TIMESTAMP", "NOW", "SQLINGPL_TO_TIMESTAMP")
    _NUMBER_FUNCTIONS = ("TO_NUMBER", "LENGTH", "MONTHS_BETWEEN", "ABS", "MOD", "FLOOR",
                         "CEIL", "COUNT", "SUM", "AVG")
    _NUMERIC_TYPES = ("NUMBER", "INT", "INTEGER", "SMALLINT", "BIGINT", "DECIMAL", "NUMERIC",
                      "FLOAT", "REAL", "DOUBLE", "BINARY_FLOAT", "BINARY_DOUBLE", "NUM",
                      "PLS_INTEGER", "BINARY_INTEGER")
    _NOT_OPERANDS = {"INTERVAL", "CASE", "NULL", "CAST", "AND", "OR", "NOT", "THEN", "ELSE",
                     "WHEN", "END", "FROM", "WHERE", "AS", "IS", "IN", "LIKE", "BETWEEN",
                     "SELECT", "BY", "ON", "DISTINCT", "ALL", "ANY", "SOME", "EXISTS",
                     "PRIOR", "LEVEL", "ROWNUM", "SET", "VALUES", "RETURN", "ESCAPE"}
    _DATE_HINT = re.compile(r"\b(?:ADD_MONTHS|LAST_DAY|NEXT_DAY|TO_DATE|TO_TIMESTAMP|TRUNC_DATE|SQLINGPL_TO_TIMESTAMP"
                            r"|DATETIME|SYSDATE|SYSTIMESTAMP|LOCALTIMESTAMP|CURRENT_TIMESTAMP"
                            r"|CURRENT_DATE)\b"
                            # a typed literal: TIMESTAMP '2019-06-01 10:00:00' + 1
                            r"|\b(?:DATE|TIMESTAMP)\s*'", re.IGNORECASE)
    _IDENT_CHARS = re.compile(r'[\w$#".]')

    def rewrite_date_arithmetic(self, sql):
        """``d + 10`` means ten *days* in Oracle, and ``d1 - d2`` the days between.

        Neither engine does this unaided. SQLite has no date type at all -- its
        dates are text, and "+" coerces that text to a number, so ``hired + 10``
        quietly yields a year rather than a date. DuckDB is typed and refuses
        outright: it adds an INTEGER to a DATE but not to the TIMESTAMP that
        SYSDATE returns.
        """
        if "+" not in sql and "-" not in sql:
            return sql
        spellings = {sp.lower() for name, sp in self.adapter.bare_functions.items()
                     if name in ("SYSDATE", "SYSTIMESTAMP", "CURRENT_DATE") and sp}
        types = self._column_types_in_scope(sql)
        dates = [n for n, t in types.items() if t and t.upper().startswith(("DATE", "TIMESTAMP"))]
        lowered = sql.lower()
        if not dates and not any(sp in lowered for sp in spellings) and not self._DATE_HINT.search(sql):
            return sql
        state = {"spellings": spellings, "types": types, "produced": set(),
                 "terms": [re.escape(n) + r"\b" for n in dates] + [re.escape(sp) for sp in spellings]}
        position = 0
        while True:
            noise = _strip_sql_noise(sql)
            operator = re.compile(r"[+-]").search(noise, position)
            if operator is None:
                return sql
            if self._inside_produced(sql, operator.start(), state):
                position = operator.start() + 1
                continue
            done = self._rewrite_operation(sql, noise, operator.start(), state)
            if done is None:
                position = operator.start() + 1
            else:
                # from the top: an operation passed over before may now have a date
                # for an operand -- d - (d - 2). Operators inside what a rewrite
                # wrote are never looked at again (Postgres's day difference is
                # itself CAST(a) - CAST(b)), so this ends.
                sql, position = done[0], 0

    @staticmethod
    def _inside_produced(sql, op, state):
        for text in state["produced"]:
            at = sql.find(text)
            while at >= 0:
                if at <= op < at + len(text):
                    return True
                at = sql.find(text, at + 1)
        return False

    def _rewrite_operation(self, sql, noise, op, state):
        left = self._operand_before(sql, noise, op, state)
        right = self._operand_after(sql, noise, op + 1, state)
        if left is None or right is None:
            return None
        (lstart, ltext, lkind), (rend, rtext, rkind) = left, right
        # * and / bind tighter: in d + 1 * 2 the right operand is 1 * 2, not 1
        if noise[:lstart].rstrip().endswith(("*", "/")) or noise[rend:].lstrip().startswith(("*", "/")):
            return None
        sign = sql[op]
        if lkind == "date" and rkind == "number":
            replacement = self.adapter.day_offset_sql(ltext, sign, rtext)
        elif lkind == "number" and rkind == "date" and sign == "+":
            replacement = self.adapter.day_offset_sql(rtext, "+", ltext)
        elif lkind == "date" and rkind == "date" and sign == "-":
            replacement = self.adapter.day_diff_sql(ltext, rtext)
        else:
            return None
        state["produced"].add(replacement)
        return sql[:lstart] + replacement + sql[rend:], lstart + len(replacement)

    def _operand_before(self, sql, noise, op, state):
        """``(start, text, kind)`` of the operand that ends just before ``op``."""
        i = op - 1
        while i >= 0 and sql[i].isspace():
            i -= 1
        if i >= 0 and sql[i] == "'" and noise[i] != sql[i]:
            # DATE 'YYYY-MM-DD' kept as a typed literal (Postgres, DuckDB)
            for literal in _STRING_LITERAL_RE.finditer(sql):
                if literal.end() == i + 1:
                    head = re.search(r"\b(DATE|TIMESTAMP)\s*$", sql[:literal.start()], re.IGNORECASE)
                    if head:
                        return head.start(), sql[head.start():i + 1], "date"
                    break
            return None
        if i < 0 or noise[i] != sql[i]:
            return None                                  # a string literal, a comment
        if sql[i] == "?":
            return self._product_before(sql, noise, i, "?", "number", state)
        if sql[i] == ")":
            depth, j = 0, i
            while j >= 0:
                if noise[j] == ")":
                    depth += 1
                elif noise[j] == "(":
                    depth -= 1
                    if depth == 0:
                        break
                j -= 1
            if j < 0:
                return None
            k = j
            while k > 0 and self._IDENT_CHARS.match(sql[k - 1]):
                k -= 1
            text = sql[k:i + 1]
            if k == j:
                return self._product_before(sql, noise, j, text, self._group_kind(sql[j + 1:i], state), state)
            return self._product_before(sql, noise, k, text, self._call_kind(sql[k:j], sql[j + 1:i], text, state), state)
        if not self._IDENT_CHARS.match(sql[i]):
            return None
        k = i
        while k > 0 and self._IDENT_CHARS.match(sql[k - 1]):
            k -= 1
        token = sql[k:i + 1]
        return self._product_before(sql, noise, k, token, self._token_kind(token, state), state)

    def _operand_after(self, sql, noise, start, state):
        """``(end, text, kind)`` of the operand that starts after the operator."""
        i, n = start, len(sql)
        while i < n and sql[i].isspace():
            i += 1
        if i >= n or noise[i] != sql[i]:
            return None
        if sql[i] == "?":
            return self._product(sql, noise, i + 1, "?", "number", state)
        if sql[i] == "(":
            inner, close = _balanced(sql, i)
            if inner is None:
                return None
            text = sql[i:close]
            return self._product(sql, noise, close, text, self._group_kind(inner, state), state)
        if not self._IDENT_CHARS.match(sql[i]):
            return None
        typed = re.match(r"(DATE|TIMESTAMP)\s*('(?:[^']|'')*')", sql[i:], re.IGNORECASE)
        if typed:
            return i + typed.end(), typed.group(0), "date"
        k = i
        while k < n and self._IDENT_CHARS.match(sql[k]):
            k += 1
        token = sql[i:k]
        j = k
        while j < n and sql[j].isspace():
            j += 1
        if j < n and sql[j] == "(" and not re.fullmatch(r"[\d.]+", token):
            inner, close = _balanced(sql, j)
            if inner is None:
                return None
            text = sql[i:close]
            return self._product(sql, noise, close, text, self._call_kind(token, inner, text, state), state)
        return self._product(sql, noise, k, token, self._token_kind(token, state), state)

    # a bracketed amount made of numbers, binds and arithmetic only: (1), (2 * ?)
    _PURE_NUMBER = re.compile(r"^[\s\d.?+\-*/()]+$")

    def _product(self, sql, noise, end, text, kind, state):
        """A number operand carried on through ``* n`` and ``/ n``: in d - 1/24 the
        amount is 1/24 (an hour), which binds tighter than the minus."""
        if kind != "number":
            return end, text, kind
        start = end - len(text)
        while True:
            more = re.match(r"\s*([*/])", sql[end:])
            if more is None or noise[end:end + more.end()] != sql[end:end + more.end()]:
                return end, sql[start:end], kind
            nxt = self._operand_after(sql, noise, end + more.end(), state)
            if nxt is None or nxt[2] != "number":
                return end, sql[start:end], None          # n * something unknown: leave it
            end = nxt[0]

    def _product_before(self, sql, noise, start, text, kind, state):
        """The left-hand twin of _product: in 2 * n + d the amount is 2 * n."""
        if kind != "number":
            return start, text, kind
        end = start + len(text)
        while True:
            before = re.search(r"([*/])\s*$", noise[:start])
            if before is None:
                return start, sql[start:end], kind
            prev = self._operand_before(sql, noise, before.start(1), state)
            if prev is None or prev[2] != "number":
                return start, sql[start:end], None
            start = prev[0]

    def _group_kind(self, inner, state):
        """A bracketed operand: a date when it holds one rewritten date expression,
        a number when it is numbers, number columns, binds and arithmetic only."""
        stripped = inner.strip()
        if stripped in state["produced"]:
            return "date"
        if self._PURE_NUMBER.match(inner):
            return "number"
        tokens = re.findall(r'[A-Za-z_"][\w$#".]*', inner)
        if tokens and re.fullmatch(r'[\s\d.?+\-*/()A-Za-z_"$#]+', inner) \
                and all(self._token_kind(t, state) == "number" for t in tokens):
            return "number"
        return None

    def _token_kind(self, token, state):
        if re.fullmatch(r"\d+(?:\.\d*)?|\.\d+", token):
            return "number"
        if token.lower() in state["spellings"]:
            return "date"
        name = token.split(".")[-1].strip('"').upper()
        if name in self._NOT_OPERANDS or not name:
            return None
        if name in ("SYSDATE", "SYSTIMESTAMP", "CURRENT_DATE", "CURRENT_TIMESTAMP", "LOCALTIMESTAMP"):
            return "date"
        declared = (state["types"].get(name) or "").upper()
        if declared.startswith(("DATE", "TIMESTAMP")):
            return "date"
        if declared and re.match(r"(%s)\b" % "|".join(self._NUMERIC_TYPES), declared):
            return "number"
        return None

    def _call_kind(self, name, inner, text, state):
        if text.lower() in state["spellings"]:
            return "date"
        if text.strip() in state["produced"]:
            return "date"                # d + 1 as this rewrite wrote it: SQLite's REPLACE(datetime(...))
        base = name.split(".")[-1].strip('"').upper()
        if base in self._DATE_FUNCTIONS:
            return "date"
        if base in ("TRUNC", "ROUND"):
            if self._date_valued_call(base, inner, state["terms"]):
                return "date"
            return "number" if base == "ROUND" or not inner.strip().startswith("'") else None
        if base == "CAST":
            return "date" if re.search(r"\bAS\s+(DATE|TIMESTAMP)\b[^()]*$", inner, re.IGNORECASE) else None
        if base in self._NUMBER_FUNCTIONS:
            return "number"
        return None

    def _column_types_in_scope(self, sql):
        """``{COLUMN: declared type}`` for the tables the statement names; a name
        two tables declare differently is left out -- it cannot be known here."""
        found, clash = {}, set()
        for match in re.finditer(
                r'\b(?:FROM|JOIN|UPDATE|INTO|TABLE)\s+("?[A-Za-z_][\w$#]*"?(?:\s*\.\s*"?[A-Za-z_][\w$#]*"?)?)',
                sql, re.IGNORECASE):
            table = re.sub(r"\s+", "", match.group(1)).replace('"', "")
            try:
                columns = self.table_column_list(table)
            except Exception:
                columns = []
            for name, declared in columns:
                key = name.upper()
                if key in found and (found[key] or "").upper() != (declared or "").upper():
                    clash.add(key)
                found[key] = declared
        for key in clash:
            found.pop(key, None)
        return found

    def _date_valued_call(self, name, inner, terms):
        if name.upper() not in ("TRUNC", "ROUND"):
            return True
        arguments = _split_arguments(inner)
        if len(arguments) == 2 and arguments[1].strip().startswith("'"):
            return True                                   # TRUNC(x, 'MM'): a date format
        first = arguments[0].strip() if arguments else ""
        if terms and re.fullmatch(r'(?:"?[\w$#]+"?\.)?(?:%s)' % "|".join(terms),
                                  first, re.IGNORECASE):
            return True
        call = re.match(r"([A-Za-z_][\w$#]*)\s*\(", first)
        if call and call.group(1).upper() in self._DATE_FUNCTIONS + ("TRUNC", "ROUND"):
            nested, close = _balanced(first, call.end() - 1)
            return nested is not None and close == len(first) \
                and self._date_valued_call(call.group(1), nested, terms)
        return False

    def _rewrite_bare_functions(self, sql):
        """Substitute each bare-function spelling the live path uses.

        ``prepare()`` applies these per-identifier when PL/SQL feeds
        SQL to the engine; dry-run doesn't go through prepare so the
        same substitution has to happen here for audit output to
        reflect what the backend actually sees.  Matches ``NAME`` and
        ``NAME()`` -- Oracle allows both for pseudo-columns -- so a
        mapping to ``gen_random_uuid()`` folds a ``SYS_GUID()`` call
        without doubling the parens.  Literals / comments preserved.
        A preceding DDL verb (CREATE/DROP/ALTER/GRANT/REVOKE) suppresses
        the rewrite: ``CREATE USER "X"`` means "declare a user named X",
        not "call the USER() function" -- without this guard the audit
        showed ``CREATE USER() "X" ...`` which is nonsense syntax.
        """
        mapping = self.adapter.bare_functions
        if not mapping:
            return sql
        pattern = re.compile(
            r"(?P<ddl>\b(?:CREATE|DROP|ALTER|GRANT|REVOKE)\s+)?"
            r"\b(?P<name>" + "|".join(re.escape(k) for k in mapping) + r")\b"
            r"(?P<call>\s*\(\s*\))?",
            re.IGNORECASE)

        def swap(match):
            if match.group("ddl"):
                return match.group(0)      # DDL object kind, not an expression
            return mapping[match.group("name").upper()]
        return _sub_outside_quotes(pattern, swap, sql)

    # One table reference: an optionally schema-qualified name, and the
    # alias that renames it. Anything that is not an identifier -- an inline
    # view's "(", a bind -- does not match, and ends the list.
    _TABLE_REFERENCE = re.compile(
        r'\s*(?P<name>"[^"]+"|[A-Za-z_][\w$#]*'
        r'(?:\s*\.\s*(?:"[^"]+"|[A-Za-z_][\w$#]*))?)'
        r'(?:\s+(?:AS\s+)?(?P<alias>"[^"]+"|[A-Za-z_][\w$#]*))?')

    def _qualifiers_in_scope(self, sql):
        """Table names and aliases the statement introduces.

        ``FROM orders o`` makes ``o`` a SQL qualifier, so ``o.qty`` is a column
        reference even if a PL/SQL record named ``o`` is also in scope.
        """
        names = set()
        for name, alias in self._table_references(sql):
            if alias is not None and alias.text.strip().upper() not in _SQL_WORDS:
                # Aliased, a table is known by its alias alone -- in Oracle
                # FROM dept d makes dept.deptno no column at all. So inside
                # PROCEDURE dept(deptno ...), dept.deptno is the parameter.
                names.add(alias.text.strip().strip('"').upper())
            else:
                # The table's own name, without the schema it may carry.
                names.add(name.text.split(".")[-1].strip().strip('"').upper())
        return names

    def _table_name_offsets(self, sql):
        """Where in the statement a table's own name is written.

        A name in table position is a table, whatever else is in scope. A
        form declares a PL/SQL record per block, so APPOINTMENTS is a record
        in every trigger of a form with a block of that name, and
        ``FROM doctors d, appointments a`` had the second table taken for
        that record and the statement refused. The first table was already
        safe -- the word before it is FROM -- and this is every one after a
        comma, found by position rather than by name.
        """
        return {name.start for name, _alias in self._table_references(sql)}

    def _table_references(self, sql):
        """(name, alias) spans for every table a FROM / JOIN / UPDATE / INTO
        list names -- the whole comma list, not just its first entry, because
        Oracle's own join style is ``FROM doctors d, appointments a``.
        """
        for keyword in re.finditer(r"\b(?:FROM|JOIN|UPDATE|INTO)\b", sql,
                                   re.IGNORECASE):
            at = keyword.end()
            while True:
                reference = self._TABLE_REFERENCE.match(sql, at)
                if reference is None:
                    break
                yield (_Span(reference, "name"),
                       _Span(reference, "alias") if reference.group("alias") else None)
                at = reference.end()
                comma = re.match(r"\s*,", sql[at:])
                if comma is None:
                    break
                at += comma.end()

    # Oracle column types written with a size, which a DuckDB type alias cannot
    # express.  Rewritten in DDL text only.
    _BARE_NUMBER = re.compile(r"\bNUMBER\b(?!\s*\()", re.IGNORECASE)
    _FLOAT_PRECISION = re.compile(r"\bFLOAT\s*\(\s*\d+\s*\)", re.IGNORECASE)
    _ORACLE_SIZED_TYPES = [
        # VARCHAR2(n[ CHAR|BYTE]) -> VARCHAR(n).  Keeping the length is
        # information the audit, the dictionary (USER_TAB_COLUMNS.
        # data_length) and Postgres's own enforcement all want: an
        # unsized VARCHAR has no cap, which hides overflow bugs the
        # Oracle schema caught.  CHAR / BYTE semantic qualifier is
        # already dropped upstream by _CHAR_SEMANTICS.
        (re.compile(r"\bVARCHAR2\s*\(\s*(\d+)\s*(?:CHAR|BYTE)?\s*\)",
                    re.IGNORECASE), r"VARCHAR(\1)"),
        (re.compile(r"\bNVARCHAR2\s*\(\s*(\d+)\s*(?:CHAR|BYTE)?\s*\)",
                    re.IGNORECASE), r"VARCHAR(\1)"),
        # NUMBER(p[,s]) -- scale optional so one pattern covers both the
        # ``NUMBER(10)`` and the ``NUMBER(10,2)`` spellings.  The handler
        # promotes to INTEGER / BIGINT when the scale is zero and the
        # precision fits, falling back to DECIMAL(p,s) otherwise.
        (re.compile(r"\bNUMBER\s*\(\s*(\d+)\s*(?:,\s*(-?\d+)\s*)?\)",
                    re.IGNORECASE),
         None),                      # handled by _decimal_replacement
        # Bare ``NUMBER`` -- Oracle's "any precision, any scale" number.
        # Postgres has an alias DOMAIN that would resolve this at
        # execute time, but the audit shows raw rewritten SQL and the
        # user wants to see the target type in it.  DECIMAL with no
        # precision carries the "unlimited" shape over to Postgres
        # and spells it the way the sized form does.  The negative
        # lookahead keeps us off ``NUMBER(``, which the row above
        # already covers.
        (re.compile(r"\bNUMBER\b(?!\s*\()", re.IGNORECASE), "DECIMAL"),
        # FLOAT(p): Oracle's FLOAT is a NUMBER whose precision is counted in
        # bits, up to 126 -- a decimal, where the engines' FLOAT(p) is a
        # binary float that stops at 53.
        (re.compile(r"\bFLOAT\s*\(\s*\d+\s*\)", re.IGNORECASE), "DECIMAL"),
        # UROWID[(n)]: a rowid's text, physical or logical (up to 4000 bytes).
        (re.compile(r"\bUROWID\b(?:\s*\(\s*\d+\s*\))?", re.IGNORECASE), "VARCHAR(4000)"),
        # Oracle's legacy binary types.  LONG RAW is size-less; RAW(n) has a
        # size the DOMAIN cannot carry.  Both map to BYTEA on Postgres --
        # SQLite and DuckDB take the spellings as written via their aliases.
        # LONG RAW must match before the standalone LONG / RAW domains would.
        (re.compile(r"\bLONG\s+RAW\b", re.IGNORECASE), "BYTEA"),
        (re.compile(r"\bRAW\s*\(\s*\d+\s*\)", re.IGNORECASE), "BYTEA"),
        # Bare Oracle alias types -- same shape as the bare-NUMBER row
        # above.  The adapter installs DOMAIN aliases for these at
        # connect time (adapters.PostgresAdapter._POSTGRES_DOMAINS), so
        # Postgres accepts them at execute; the audit, however, sees
        # raw rewritten text and would otherwise show the Oracle
        # spelling verbatim.  DuckDB has an overlap for ``LONG`` where
        # it means BIGINT -- the LONG -> TEXT rewrite below steers
        # clear of that trap too.  Negative lookaheads keep each off
        # the sized / compound forms already handled above.
        (re.compile(r"\bVARCHAR2\b(?!\s*\()", re.IGNORECASE), "VARCHAR"),
        (re.compile(r"\bNVARCHAR2\b(?!\s*\()", re.IGNORECASE), "VARCHAR"),
        (re.compile(r"\bCLOB\b", re.IGNORECASE), "TEXT"),
        (re.compile(r"\bNCLOB\b", re.IGNORECASE), "TEXT"),
        (re.compile(r"\bLONG\b(?!\s+RAW)", re.IGNORECASE), "TEXT"),
        (re.compile(r"\bRAW\b(?!\s*\()", re.IGNORECASE), "BYTEA"),
        # BLOB maps to BYTEA on Postgres (and the DOMAIN
        # alias on connect provides the same for runtime).  Oracle's
        # auto-generated PS_TXN table lands here with a BLOB column
        # and nothing else carries it.
        (re.compile(r"\bBLOB\b", re.IGNORECASE), "BYTEA"),
        (re.compile(r"\bBFILE\b", re.IGNORECASE), "TEXT"),       # DIRECTORY/file (BFILENAME)
        (re.compile(r"\bXMLTYPE\b(?!\s*\()(?!\s+(?:COLUMN\s+)?\S+\s+STORE\b)", re.IGNORECASE), "XML"),
        (re.compile(r"\bPLS_INTEGER\b", re.IGNORECASE), "INTEGER"),
        (re.compile(r"\bBINARY_INTEGER\b", re.IGNORECASE), "INTEGER"),
        (re.compile(r"\bBINARY_DOUBLE\b", re.IGNORECASE), "DOUBLE PRECISION"),
        (re.compile(r"\bBINARY_FLOAT\b", re.IGNORECASE), "REAL"),
    ]

    # Oracle DATE keeps a time component; Postgres DATE is day-only.  A
    # DOMAIN in sqlingpl_sys cannot shadow the built-in, so the bare word
    # is rewritten in DDL text where the adapter asks for it.  The
    # (?![\w]) lookahead keeps the pattern off ``TO_DATE`` /
    # ``CURRENT_DATE`` -- both are compound words where ``\b`` before the
    # ``D`` wouldn't fire anyway, but the extra guard is cheap and reads
    # clearer than an implicit rule.
    _ORACLE_DATE_TYPE = re.compile(r"\bDATE\b(?![\w(])", re.IGNORECASE)

    # Oracle exports quote every identifier -- ``CREATE TABLE "EMP" ...`` --
    # to preserve Oracle's uppercase folding through re-import.  Postgres
    # takes the same quotes literally and stores the name uppercase, while
    # every introspection sqlingpl does later lowercases it, so the two
    # sides never agree.  Stripping the quotes around plain uppercase
    # identifiers lets Postgres fold naturally and the round-trip works.
    _ORACLE_QUOTED_NAME = re.compile(r'"([A-Z][A-Z0-9_$#]*)"')

    # Oracle's length qualifier: VARCHAR2(30 CHAR), CHAR(5 BYTE).  Neither
    # engine has a use for it, and neither will parse it.
    _CHAR_SEMANTICS = re.compile(
        r"\b(N?VARCHAR2?|N?CHAR)\s*\(\s*(\d+)\s*(?:CHAR|BYTE)\s*\)",
        re.IGNORECASE)

    # NUMBER(*,2), which is Oracle for NUMBER(38,2). Rewritten for both
    # engines, unlike the sized types below: SQLite will take any type *name*,
    # but its grammar wants signed numbers between the parentheses, so the
    # asterisk is a syntax error there too.
    _STAR_PRECISION = re.compile(
        r"\bNUMBER\s*\(\s*\*\s*(,\s*-?\d+\s*)?\)", re.IGNORECASE)

    # Oracle's physical storage directives.  None affects what a query
    # returns -- they describe where and how the data sits on disk -- so a
    # table definition carried over from Oracle can be used as written.
    _STORAGE_WORDS = (
        "LOGGING", "NOLOGGING", "NOPARALLEL", "NOCOMPRESS", "COMPRESS",
        "CACHE", "NOCACHE", "MONITORING", "NOMONITORING", "ROWDEPENDENCIES",
        "NOROWDEPENDENCIES", "NOSORT", "REVERSE", "NOCOMPRESS", "PARALLEL",
    )
    _STORAGE_COUNTED = (
        "PCTFREE", "PCTUSED", "INITRANS", "MAXTRANS", "FREELISTS",
        "MAXEXTENTS", "MINEXTENTS", "PCTINCREASE", "PCTTHRESHOLD", "PARALLEL",
        "COMPRESS",
    )
    _STORAGE_PATTERNS = [
        re.compile(r"\bSTORAGE\s*\(", re.IGNORECASE),          # balanced
        re.compile(r"\bTABLESPACE\s+\"?\w+\"?", re.IGNORECASE),
        # Oracle CBO hint on CREATE INDEX: collect stats as part of the
        # create. No engine here does that automatically or on request,
        # and none accepts the words, so they are stripped along with
        # the other storage-shaped clauses.
        re.compile(r"\bCOMPUTE\s+STATISTICS\b", re.IGNORECASE),
        re.compile(r"\bBUFFER_POOL\s+\w+", re.IGNORECASE),
        re.compile(r"\bFREELIST\s+GROUPS\s+\d+", re.IGNORECASE),
        re.compile(r"\bSEGMENT\s+CREATION\s+\w+", re.IGNORECASE),
        re.compile(r"\bENABLE\s+ROW\s+MOVEMENT", re.IGNORECASE),
        re.compile(r"\bORGANIZATION\s+(?:HEAP|INDEX)", re.IGNORECASE),
        re.compile(r"\b(?:%s)\s+\d+[KMG]?" % "|".join(_STORAGE_COUNTED),
                   re.IGNORECASE),
        re.compile(r"\b(?:%s)\b" % "|".join(_STORAGE_WORDS), re.IGNORECASE),
        # ``ADD CONSTRAINT ... USING INDEX <storage>`` -- Oracle asks for
        # the constraint to be backed by an index with a set of storage
        # options; Postgres creates the backing index itself, so the
        # clause is stripped when followed by a storage keyword.  The
        # promote-an-existing-index form ``USING INDEX <name>`` (Postgres
        # accepts this to consume a pre-created unique index into a PK)
        # is preserved: the negative lookahead peeks at what comes next
        # and only strips if the next word is a storage token.
        re.compile(
            r"\bUSING\s+INDEX\b"
            r"(?=\s*$|\s+(?:PCTFREE|PCTUSED|INITRANS|MAXTRANS|STORAGE|"
            r"TABLESPACE|FREELIST|FREELISTS|NOLOGGING|LOGGING|COMPUTE|"
            r"COMPRESS|NOCOMPRESS|PARALLEL|NOPARALLEL|SORT|NOSORT|"
            r"MONITORING|NOMONITORING|ENABLE|DISABLE|VALIDATE|NOVALIDATE))",
            re.IGNORECASE),
        # Trailing ENABLE / DISABLE / VALIDATE / NOVALIDATE on ADD CONSTRAINT
        # or an inline column constraint.  _CONSTRAINT_STATE covers the
        # in-list ",ENABLE,)"; this catches the one at the end of ALTER
        # TABLE ... ADD CONSTRAINT that lives in the tail.
        re.compile(r"\b(?:ENABLE|DISABLE|VALIDATE|NOVALIDATE)\b",
                   re.IGNORECASE),
    ]
    # Oracle writes "NOT NULL ENABLE" / "CHECK (sal > 0) ENABLE" /
    # "FOREIGN KEY (...) REFERENCES ... ENABLE" inside the column
    # list; the keyword says the constraint is active, which it is
    # anyway on every engine here.  Match a bare ENABLE / DISABLE /
    # VALIDATE / NOVALIDATE / RELY / NORELY word -- the next
    # character sits either at a column-list separator (``,``,
    # ``)``) OR before the next in-column modifier (``PRIMARY``,
    # ``REFERENCES``, ``USING``, ``CHECK``, ...).  The simplest
    # safe form is "a word boundary, not followed by an alnum" --
    # we match the keyword as a bare word and let the surrounding
    # whitespace absorb what we drop.
    # Only strip the state word when it's at a constraint boundary --
    # before ``,`` / ``)`` / end-of-string.  A bare ``DISABLE`` in
    # ``ALTER TABLE t DISABLE ALL TRIGGERS`` is not a constraint
    # state and must not be swallowed.
    _CONSTRAINT_STATE = re.compile(
        r"\s+(?:ENABLE|DISABLE|VALIDATE|NOVALIDATE|RELY|NORELY)"
        r"(?=\s*[,)]|\s*$)", re.IGNORECASE)
    # ``PRIMARY KEY (col) USING INDEX`` -- the ``USING INDEX`` adds no
    # information once the backing index is implicit on each engine
    # here.  Match the keyword pair alone (we accept it with or
    # without a trailing name / storage clause); any ENABLE / STORAGE
    # tail is handled by other strippers.
    _USING_INDEX_STORAGE = re.compile(
        r"\s*(?:TABLESPACE\s+\"?[\w$#]+\"?|(?:PCTFREE|PCTUSED|INITRANS|MAXTRANS)\s+\d+"
        r"|COMPUTE\s+STATISTICS|NOLOGGING|LOGGING|NOCOMPRESS|COMPRESS(?:\s+\d+)?|LOCAL|REVERSE"
        r"|NOSORT|SORT|NOPARALLEL|PARALLEL(?:\s+\d+)?|STORAGE\s*\()", re.IGNORECASE)

    def _strip_inline_using_index(self, head):
        """``PRIMARY KEY (id) USING INDEX TABLESPACE t PCTFREE 10 STORAGE (...)``
        inside a column list: the index's storage goes with the words."""
        out, at = [], 0
        for m in re.finditer(r"\s+USING\s+INDEX\b", head, re.IGNORECASE):
            if m.start() < at or _inside_quote(head, m.start()):
                continue
            end = m.end()
            while True:
                more = self._USING_INDEX_STORAGE.match(head, end)
                if not more:
                    break
                end = more.end()
                if more.group(0).rstrip().endswith("("):
                    _inner, close = _balanced(head, end - 1)
                    if close is None:
                        return head
                    end = close
            out.append(head[at:m.start()])
            at = end
        out.append(head[at:])
        return "".join(out)

    _USING_INDEX_INLINE = re.compile(
        r"\s+USING\s+INDEX\b", re.IGNORECASE)
    _REFERENCES_SCHEMA = re.compile(
        r'(\bREFERENCES\s+)(?:"([^"]+)"|([A-Za-z_][\w$#]*))\s*\.\s*'
        r'(?=(?:"[^"]+"|[A-Za-z_][\w$#]*))',
        re.IGNORECASE)

    _CREATE_TABLE_OWNER = re.compile(
        r'^\s*CREATE\s+(?:GLOBAL\s+TEMPORARY\s+)?TABLE\s+'
        r'(?:"([^"]+)"|([A-Za-z_][\w$#]*))\s*\.', re.IGNORECASE)

    def _strip_self_schema_from_references(self, sql):
        """Drop ``"CURRENT_SCHEMA".`` from inline FK targets on
        SQLite, so a Oracle-shaped ``REFERENCES "SCOTT"."EMP"``
        resolves against the attached-db location the routing pass
        has already set up for same-schema tables.  The table's own
        owner counts too: ``CREATE TABLE LEDGER.C (... REFERENCES LEDGER.P)``
        lands in LEDGER whoever runs it, and SQLite looks for P there.
        Postgres and DuckDB both resolve ``schema.table`` natively, so
        no strip there.
        """
        if self.adapter.name != "sqlite":
            return sql
        same = set()
        try:
            from .sql_functions import session_user
            same.add(str(session_user() or "").upper())
        except Exception:
            pass
        owner = self._CREATE_TABLE_OWNER.match(sql)
        if owner:
            same.add((owner.group(1) or owner.group(2)).upper())
        same.discard("")
        if not same:
            return sql
        def _sub(m):
            schema = (m.group(2) or m.group(3) or "").upper()
            if schema in same:
                return m.group(1)
            return m.group(0)
        return self._REFERENCES_SCHEMA.sub(_sub, sql)

    # A view's Oracle-only trailing clauses.  Neither engine has a notion of
    # a read-only view, and both refuse the words.
    _VIEW_CLAUSES = re.compile(
        r"\s+WITH\s+(?:READ\s+ONLY|CHECK\s+OPTION)"
        r"(?:\s+CONSTRAINT\s+\w+)?\s*$", re.IGNORECASE)
    # The whole name, schema included: ``"?[\w$#.]+"?`` stopped at the
    # first closing quote, so "STOCKS"."CONTRACTS_V" was read as "STOCKS" and
    # the stand-in DROP removed nothing -- re-running the CREATE then
    # failed with "view already exists".
    _OR_REPLACE_VIEW = re.compile(
        r'^\s*CREATE\s+OR\s+REPLACE\s+(?:FORCE\s+)?VIEW\s+'
        r'((?:"[^"]+"|[\w$#]+)(?:\s*\.\s*(?:"[^"]+"|[\w$#]+))?)',
        re.IGNORECASE)
    _VIEW_IF_NOT_EXISTS = re.compile(
        r"^(\s*CREATE\s+(?:TEMP(?:ORARY)?\s+)?VIEW\s+)"
        r"IF\s+NOT\s+EXISTS\s+", re.IGNORECASE)
    # Oracle-only modifiers between ``CREATE [OR REPLACE]`` and the
    # ``VIEW`` noun:
    #   FORCE / NOFORCE           -- 12.1  create-before-base-tables
    #   EDITIONABLE / NONEDITIONABLE -- 12.1  edition-based redefinition
    # Either can appear alone or both together in either order.  None
    # of the engines here honour them (SQLite, Postgres and DuckDB all
    # reject the words outright), and the runtime does not enforce
    # base-table presence or editions either way, so on engines that
    # don't know them we strip them before the other view rewrites see
    # the SQL.  Kept behind ``supports_force_view`` -- a future
    # engine that understands FORCE will almost certainly also
    # understand EDITIONABLE (they were introduced together in 12c),
    # and if it does not, a second flag can split them.
    _ORACLE_VIEW_MODIFIERS = re.compile(
        r"^(\s*CREATE\s+(?:OR\s+REPLACE\s+)?)"
        r"(?:(?:(?:NO\s*)?FORCE|(?:NON)?EDITIONABLE)\s+)+"
        r"(VIEW\b)", re.IGNORECASE)

    XVIEW_TABLE = "sqlingpl_xview"

    def probe(self, sql, params=()):
        """Rows of a catalog lookup that may fail (a table this database never
        made), or None when it does.  On engines where any failed statement
        aborts the open transaction (Postgres, pgLite), the lookup runs under
        a savepoint and a failure is rolled back to it -- a swallowed error
        must not take the user's uncommitted work with it."""
        guarded = (self._in_transaction and self.adapter.aborts_transaction_on_constraint
                   and self.adapter.supports_savepoints)
        if guarded:
            try:
                self.connection.execute("SAVEPOINT sqlingpl_probe")
            except Exception:
                return None
        if params and self.adapter.name == "postgres":
            # The driver's own connection: psycopg takes %s, not ?, so every
            # lookup with a parameter failed -- and failed silently, being a probe.
            sql = sql.replace("?", "%s")
        try:
            rows = self.connection.execute(sql, params).fetchall()
        except Exception:
            if guarded:
                try:
                    self.connection.execute("ROLLBACK TO SAVEPOINT sqlingpl_probe")
                except Exception:
                    pass
            rows = None
        if guarded:
            try:
                self.connection.execute("RELEASE SAVEPOINT sqlingpl_probe")
            except Exception:
                pass
        return rows

    def _xview_table(self):
        """Every schema-qualified view's Oracle text, and whether it is kept
        as a temp view (is_temp) -- the temp ones are rebuilt on open, and
        the others are re-made when a view they read becomes a temp one."""
        table = self.system_table(self.XVIEW_TABLE)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS %s (owner VARCHAR NOT NULL, "
            "view_name VARCHAR NOT NULL, text VARCHAR NOT NULL, "
            "is_temp INTEGER NOT NULL DEFAULT 1, "
            "PRIMARY KEY (owner, view_name))" % table)
        return table

    def _record_view_source(self, owner, name, sql, is_temp):
        if self._restoring_views or owner in ("SQLINGPL_SYS", "INFORMATION_SCHEMA") \
                or _is_internal_object(name):
            return
        try:
            self.connection.execute(
                "INSERT OR REPLACE INTO %s (owner, view_name, text, is_temp) "
                "VALUES (?, ?, ?, ?)" % self._xview_table(),
                (owner, name, sql, 1 if is_temp else 0))
        except Exception:
            pass

    def _remake_dependents(self, owner, name):
        """Re-make the stored views that read OWNER.NAME, now a temp view.

        An export creates views in name order, so PURCH.A_V reading
        PURCH.CONTRACT_DETAILS_V is stored before CONTRACT_DETAILS_V turns
        out to read STOCKS -- and is left reading a view its schema no longer
        has.  Re-running its Oracle text routes the reference to the temp
        view, which makes it a temp view too (and so on up the chain).
        """
        try:
            # Temp ones too: PURCH.CONTRACT_DETAILS_V reads ORIG_USERS_V, which
            # comes later in name order and only then turns temp; its
            # reference has to be routed again.
            rows = self.connection.execute(
                "SELECT owner, view_name, text FROM %s"
                % self._xview_table()).fetchall()
        except Exception:
            return
        qualified = re.compile(r'(?<![\w$#])"?%s"?\s*\.\s*"?%s"?(?![\w$#])'
                               % (re.escape(owner), re.escape(name)), re.IGNORECASE)
        bare = re.compile(r'(?<![\w$#."])"?%s"?(?![\w$#"])' % re.escape(name), re.IGNORECASE)
        for o, v, text in rows:
            if (o, v) == (owner, name):
                continue
            if qualified.search(text) or (o == owner and bare.search(text.split(" AS", 1)[-1])):
                try:
                    self.execute(db_links.strip(text)[0], internal=True)
                except Exception:
                    pass

    def _cross_schema_view(self, sql):
        """CREATE VIEW OWNER.V reading another schema -> CREATE TEMP VIEW.

        SQLite refuses a stored view that reads another attached database,
        and the old way round -- stripping the prefixes -- stored a view of
        tables its own schema does not have.  A TEMP view may read any of
        them; it is named for the view (or OWNER$VIEW when two schemas
        both have one of that name), OWNER.V is routed to it from then on
        (route_temp_views), any stored copy is dropped, and the Oracle
        text is kept so the view is rebuilt when the database is opened
        again (restore_temp_views).  None when the view reads only its own
        schema, or the engine is not SQLite.
        """
        from . import cross_views
        if self.adapter.name != "sqlite":
            return None
        head = cross_views.parse_head(sql)
        if head is None or head[0] is None:
            return None
        owner, name, end = head
        # A stored view can read neither another schema nor a temp view --
        # and a reference to another cross-schema view has already been
        # routed to temp (route_temp_views) by the time this runs.
        others = cross_views.table_schemas(cross_views.body(sql, end)) - {
            owner, "MAIN", "SQLINGPL_SYS"}
        if not others:
            self._record_view_source(owner, name, sql, False)
            return None
        others.discard("TEMP")
        try:
            attached = {n.upper() for n in self.attached_names()}
        except Exception:
            attached = set()
        # A schema not loaded yet (ACCTS, after PURCH) is made now, empty, so
        # the view resolves once its tables arrive.  Not while reopening a
        # database: its schemas are all there already, and an empty one made
        # for a name that never existed takes one of SQLite's ten attach slots.
        for schema in sorted(others - attached):
            if self.autoschema and not self._restoring_views:
                try:
                    self.create_schema(schema)
                except Exception:
                    pass
        taken = {t for (o, v), t in self.temp_views.items() if (o, v) != (owner, name)}
        tname = name if name not in taken else "%s$%s" % (owner, name)
        self.temp_views[(owner, name)] = tname
        for drop in ('DROP VIEW IF EXISTS "%s"."%s"' % (owner.lower(), name),
                     'DROP VIEW IF EXISTS temp."%s"' % tname):
            try:
                self.connection.execute(drop)
            except Exception:
                pass
        was_temp = (owner, name) in getattr(self, "_temp_known", set())
        self._record_view_source(owner, name, sql, True)
        rest = sql[end:]
        created = 'CREATE TEMP VIEW "%s"%s' % (tname, rest)
        if not self._restoring_views and not was_temp:
            # Dependents re-made after this CREATE runs: they must find it.
            self._pending_dependents = (owner, name)
        self._temp_known = getattr(self, "_temp_known", set()) | {(owner, name)}
        return created

    _TEMP_VIEW_DROP = re.compile(
        r"^\s*DROP\s+VIEW\s+(?:IF\s+EXISTS\s+)?"
        r"(?P<owner>\"[^\"]+\"|[A-Za-z_][\w$#]*)\s*\.\s*(?P<name>\"[^\"]+\"|[A-Za-z_][\w$#]*)",
        re.IGNORECASE)

    def make_session_temp(self, name):
        """This connection's own copy of the global temporary table ``name``.

        Oracle keeps such a table's rows private to the session that wrote
        them: another session sees none of them, and its end takes only its
        own.  The shared table here holds the definition; each connection
        gets a temporary table of the same name, which the database finds
        first, so the rows go there and leave with the connection.
        """
        owner, _dot, bare = str(name).rpartition(".")
        owner, bare = owner.strip('"').upper() or None, bare.strip('"').upper()
        key = (owner, bare)
        if key in self.session_temp:
            return
        # Marked first: the CREATE below comes back through route_session_temp.
        self.session_temp[key] = None
        try:
            made = self.adapter.session_temp_table(self, owner, bare)
            if made is not None:
                self.execute(made[0], internal=True)
                self.invalidate_schema_cache()
        except Exception:
            made = None                          # the table is gone, or read-only
        self.session_temp[key] = made[1] if made else None

    _DROP_TABLE_HEAD = re.compile(
        r'^\s*DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?P<name>(?:"[^"]+"|[\w$#]+)'
        r'(?:\s*\.\s*(?:"[^"]+"|[\w$#]+))?)', re.IGNORECASE)

    def route_session_temp(self, sql):
        """``OWNER.NAME`` to this connection's copy of that global temporary
        table, where the qualified name would reach past it; a DROP TABLE of
        one drops the copy first, so the shared definition goes too."""
        pending, self._pending_session_temp = self._pending_session_temp, []
        for name in pending:
            self.make_session_temp(name)
        if not self.session_temp:
            return sql
        dropped = self._DROP_TABLE_HEAD.match(sql)
        if dropped is not None:
            owner, _dot, bare = dropped.group("name").replace(" ", "").rpartition(".")
            owner, bare = owner.strip('"').upper() or None, bare.strip('"').upper()
            for key in dict.fromkeys([(owner, bare), (None, bare)]):
                if key in self.session_temp:
                    # Forgotten first: dropping the copy is a DROP TABLE too.
                    del self.session_temp[key]
                    drop = self.adapter.session_temp_drop(*key)
                    if drop:
                        try:
                            self.execute(drop, internal=True)
                        except Exception:
                            pass
                    if self.plsql is not None:
                        try:
                            self.plsql.catalog.forget_temp_table(
                                "%s.%s" % key if key[0] else bare)
                        except Exception:
                            pass
                    self.invalidate_schema_cache()
            return sql
        names = {key: ref for key, ref in self.session_temp.items() if key[0] and ref}
        if not names:
            return sql
        ident = r'(?:"(?P<{0}q>[^"]+)"|(?P<{0}b>[A-Za-z_][\w$#]*))'
        pattern = re.compile(
            r'(?<![\w$#."])' + ident.format("o") + r'\s*\.\s*' + ident.format("v")
            + r'(?![\w$#"(])')

        def sub(m):
            owner = (m.group("oq") or m.group("ob")).upper()
            table = (m.group("vq") or m.group("vb")).upper()
            return names.get((owner, table)) or m.group(0)

        return _sub_outside_string_literals(pattern, sub, sql)

    def route_temp_views(self, sql):
        """``OWNER.VIEW`` -> ``temp."VIEW"`` for each view kept as a temp view.

        A CREATE VIEW's own name is left alone (the CREATE decides where the
        view goes); a DROP VIEW of one forgets it as well as dropping it.
        """
        from . import cross_views
        dropped = self._TEMP_VIEW_DROP.match(sql) if self.adapter.name == "sqlite" else None
        if dropped is not None:
            key = (dropped.group("owner").strip('"').upper(),
                   dropped.group("name").strip('"').upper())
            try:
                self.connection.execute(
                    "DELETE FROM %s WHERE owner = ? AND view_name = ?"
                    % self.system_table(self.XVIEW_TABLE), key)
            except Exception:
                pass
            if key in self.temp_views:
                tname = self.temp_views.pop(key)
                self._temp_known = getattr(self, "_temp_known", set()) - {key}
                return 'DROP VIEW IF EXISTS temp."%s"' % tname
        if not self.temp_views:
            return sql
        prefix = ""
        head = cross_views.parse_head(sql)
        if head is not None:
            prefix, sql = sql[:head[2]], sql[head[2]:]
            # Inside a view of OWNER, a bare name in a FROM list means
            # OWNER's object: PURCH's views read ``FROM ORIG_USERS_V``.  If
            # that is one of OWNER's temp views, route it too -- a stored
            # view cannot see a temp one, so the view becomes temp as well.
            if head[0] is not None:
                for (owner, view), tname in self.temp_views.items():
                    if owner != head[0]:
                        continue
                    bare = re.compile(
                        r'(?P<pre>\b(?:FROM|JOIN)\s+|,\s*)"?%s"?(?=[\s,)]|$)'
                        % re.escape(view), re.IGNORECASE)
                    sql = bare.sub(lambda m, t=tname: m.group("pre") + 'temp."%s"' % t, sql)
        names = {}
        for (owner, view), tname in self.temp_views.items():
            names[(owner, view)] = tname
        ident = r'(?:"(?P<{0}q>[^"]+)"|(?P<{0}b>[A-Za-z_][\w$#]*))'
        pattern = re.compile(
            r'(?<![\w$#."])' + ident.format("o") + r'\s*\.\s*' + ident.format("v")
            + r'(?![\w$#"])')

        def sub(m):
            owner = (m.group("oq") or m.group("ob")).upper()
            view = (m.group("vq") or m.group("vb")).upper()
            tname = names.get((owner, view))
            return 'temp."%s"' % tname if tname else m.group(0)

        return prefix + pattern.sub(sub, sql)

    _ALTER_COLUMN_DDL = re.compile(
        r"^\s*ALTER\s+TABLE\s+\S+\s+(?:DROP|RENAME)\s+COLUMN\b", re.IGNORECASE)

    def _park_broken_views(self, sql, exc):
        """[(database, name, sql)] of the views dropped so that ``sql`` -- a
        DROP or RENAME COLUMN SQLite refused with its bare "SQL logic error"
        -- can run: the views that do not work as they stand.  [] otherwise."""
        if self.adapter.name != "sqlite" or str(exc) != "SQL logic error" \
                or not self._ALTER_COLUMN_DDL.match(sql):
            return []
        parked = []
        connection = self.connection
        for _seq, database, _file in connection.execute("PRAGMA database_list").fetchall():
            master = "sqlite_temp_master" if database == "temp" else '"%s".sqlite_master' % database
            for name, text in connection.execute(
                    "SELECT name, sql FROM %s WHERE type = 'view'" % master).fetchall():
                try:
                    connection.execute('SELECT * FROM "%s"."%s" WHERE 0' % (database, name)).fetchall()
                except sqlite3.Error:
                    # "no such function" too: it is reported first and can
                    # hide the missing table behind it
                    parked.append((database, name, text))
        for database, name, _text in parked:
            connection.execute('DROP VIEW "%s"."%s"' % (database, name))
        return parked

    def _restore_views(self, parked):
        for database, name, text in parked:
            # the stored text names the view bare; it goes back where it was
            text = re.sub(r'^(\s*CREATE\s+(?:TEMP(?:ORARY)?\s+)?VIEW\s+)(?:"[^"]+"|[\w$#]+)',
                          lambda m: '%s"%s"."%s"' % (m.group(1), database, name), text,
                          count=1, flags=re.IGNORECASE)
            if database == "temp":
                text = re.sub(r'^(\s*CREATE\s+)(?!TEMP)', r"\1TEMP ", text, count=1, flags=re.IGNORECASE)
            try:
                self.connection.execute(text)
            except sqlite3.Error:
                pass

    def _provide_function(self, name):
        """Register the flattened package call ``name`` that a stored view
        uses, so a query through the view can run.

        CREATE VIEW stores ``purch.pkg.f(x)`` as ``purch_pkg_f(x)`` (SQLite
        cannot parse the dotted call), and functions live only as long as
        the connection, so after a reopen the name means nothing.  It is
        split back into schema, package and function and handed to the
        session's PL/SQL; a call that names an attached schema but has no
        loaded body gets a NULL stub, as at CREATE time.  False -- and the
        error stands -- for anything else, so a misspelt built-in is still
        reported.  Each name is tried once per connection.
        """
        if self.adapter.name != "sqlite":
            return False
        tried = getattr(self, "_provided_functions", None)
        if tried is None or tried[0] is not self.connection:
            tried = self._provided_functions = (self.connection, set())
        key = name.upper()
        if key in tried[1]:
            return False
        tried[1].add(key)
        if self.plsql is not None and "_" not in key[:1]:
            # a stored function by its own name, which a view calls: put on
            # the connection when the view was made, gone after a reopen
            try:
                bare = sql_calls._resolve([name], self.plsql)
            except Exception:
                bare = None
            if bare:
                sql_calls._register(self, self.plsql, bare, name)
                return True
        if key.startswith(sql_calls._PREFIX.upper()):
            splits = [key[len(sql_calls._PREFIX):].split("__")]
        else:
            words = key.split("_")
            splits = [("_".join(words[:i]), "_".join(words[i:j]), "_".join(words[j:]))
                      for i in range(1, len(words) - 1)
                      for j in range(i + 1, len(words))]
            splits = [p for p in splits if all(p) and self._is_attached(p[0].lower())]
        if not splits:
            return False
        try:
            for parts in splits:
                qualified = sql_calls._resolve(list(parts), self.plsql) \
                    if self.plsql is not None else None
                if qualified:
                    sql_calls._register(self, self.plsql, qualified, name)
                    return True
            sql_calls._register_stub(self, ".".join(splits[0]), name)
            return True
        except Exception:
            return False

    def restore_temp_views(self):
        """Rebuild the views kept as temp views, from their Oracle text.

        Temp views end with the connection; their text is in the catalog,
        so opening a database (a bundle, a .db) brings them back.  Run once
        per connection.  Each CREATE goes through execute, so it is
        rewritten exactly as it was the first time.
        """
        if self.adapter.name != "sqlite" or getattr(self, "_temp_views_restored", None) \
                is self.connection:
            return 0
        self._temp_views_restored = self.connection
        try:
            rows = self.connection.execute(
                "SELECT owner, view_name, text FROM %s WHERE is_temp = 1"
                % self._xview_table()).fetchall()
        except Exception:
            return 0
        self._restoring_views = True
        done = 0
        # Every name first, so a view replayed before one it reads still has
        # its reference routed to the temp view.
        taken = set(self.temp_views.values())
        for owner, name, _ in rows:
            tname = name if name not in taken else "%s$%s" % (owner, name)
            self.temp_views[(owner, name)] = tname
            taken.add(tname)
        self._temp_known = getattr(self, "_temp_known", set()) | {(o, n) for o, n, _ in rows}
        try:
            for owner, name, text in rows:
                try:
                    self.execute(db_links.strip(text)[0], internal=True)
                    done += 1
                except Exception:
                    pass
        finally:
            self._restoring_views = False
        return done

    def rewrite_view_ddl(self, sql):
        """Make Oracle's CREATE VIEW acceptable to the engine.

        Four things: the trailing WITH READ ONLY, which neither engine has;
        the Oracle FORCE / NOFORCE modifier that no engine here honours;
        CREATE OR REPLACE VIEW, which SQLite lacks (there the old view is
        dropped first, which is what OR REPLACE asks for anyway); and
        CREATE VIEW IF NOT EXISTS, which Postgres lacks -- there the
        clause is dropped and CREATE OR REPLACE is used instead so a
        re-run of an idempotent script does not error on the second call.
        """
        sql = _sub_outside_quotes(self._VIEW_CLAUSES, "", sql.rstrip())
        # Drop the Oracle-only view modifiers (FORCE / NOFORCE /
        # EDITIONABLE / NONEDITIONABLE) ahead of the other view rewrites
        # so the downstream regexes see canonical
        # ``CREATE [OR REPLACE] VIEW``.
        if not self.adapter.supports_force_view:
            sql = self._ORACLE_VIEW_MODIFIERS.sub(r"\1\2", sql, count=1)
        # Oracle lets the view body be wrapped in parens ("AS ( SELECT ... )"),
        # which SQLite and Postgres both reject.  When the body opens with
        # "AS (" and the whole statement ends with the matching ")", strip
        # that one pair.  Walk parens so an inline subquery isn't mistaken
        # for the outer wrap.
        sql = self._strip_view_body_parens(sql)
        temp = self._cross_schema_view(sql)
        if temp is not None:
            # A temp view keeps its schema prefixes: it may read any
            # attached database, which is the point.
            return temp
        # Strip schema qualifiers on names in the view body that point
        # at schemas not attached to this session.  Oracle exports
        # emit ``SELECT ... FROM stocks.foo`` where the export was taken
        # from a STOCKS-connected session; on SQLite that is a
        # cross-database view reference, which is refused even when
        # the schema is unknown ("view V cannot reference objects in
        # database stocks").  If stocks is not attached, the qualifier
        # cannot resolve anyway -- so drop it and let SQLite's normal
        # fall-through find the table in main.  Attached schemas are
        # left alone: a legitimate cross-schema reference (say, into
        # sqlingpl_sys) still needs the prefix.
        sql = self._strip_unattached_qualifiers(sql)
        # The in-body counterpart: ``CREATE VIEW "STOCKS"."AMENDMENTS_V"
        # AS SELECT ... FROM STOCKS.AMENDMENTS`` is refused by SQLite
        # at usage time (the CREATE succeeds, but every later query
        # hits "view AMENDMENTS_V cannot reference objects in database
        # stocks"), because a view inside the attached ``stocks`` db
        # cannot name its own db from within.  Strip the view's own
        # schema qualifier from the body before the CREATE lands.
        sql = self._strip_self_schema_from_view_body(sql)
        # CREATE VIEW IF NOT EXISTS -> CREATE OR REPLACE VIEW on engines that
        # do not accept the clause.  SQLite and DuckDB understand it natively
        # and are left alone.
        if not self.adapter.supports_view_if_not_exists:
            found_ine = self._VIEW_IF_NOT_EXISTS.match(sql)
            if found_ine is not None:
                head = found_ine.group(1).rstrip()
                # "CREATE VIEW" (or "CREATE TEMP VIEW") becomes
                # "CREATE OR REPLACE VIEW" ("...TEMP VIEW" is untouched
                # because OR REPLACE precedes any TEMP modifier in Postgres,
                # and a TEMP view is a niche of a niche here).
                head = re.sub(r"CREATE\s+VIEW", "CREATE OR REPLACE VIEW",
                              head, flags=re.IGNORECASE)
                sql = head + " " + sql[found_ine.end():]
        found = self._OR_REPLACE_VIEW.match(sql)
        if found is None or not self.adapter.needs_or_replace_view_workaround:
            return sql
        target = found.group(1)
        # An unqualified CREATE VIEW lands in main, so the view it replaces
        # is main's.  Left unqualified, SQLite's DROP takes the first match
        # in ANY attached database: ledger.ddl's bare "CONTRACTS_V" dropped
        # STOCKS.CONTRACTS_V and re-created it in main, so the form reading
        # STOCKS.CONTRACTS_V found nothing.
        if "." not in re.sub(r'"[^"]*"', "", target):
            target = "main." + target
        try:
            self.connection.execute("DROP VIEW IF EXISTS %s" % target)
        except Exception:
            pass
        return sql[:found.start(0)] + "CREATE VIEW " + sql[found.end(1) - len(found.group(1)):]

    def _strip_view_body_parens(self, sql):
        """Strip the outer ``(`` and matching ``)`` around a CREATE VIEW
        body (``AS ( SELECT ... )``) that neither SQLite nor Postgres
        accepts.  Walks parens so a legitimate inline subquery doesn't
        get mistaken for the outer wrap.
        """
        head = re.match(
            r"(\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?VIEW\b"
            r".*?\bAS\s*)\(",
            sql, re.IGNORECASE | re.DOTALL)
        if head is None:
            return sql
        open_at = head.end() - 1
        depth = 1
        j = open_at + 1
        n = len(sql)
        in_string = False
        while j < n and depth > 0:
            c = sql[j]
            if in_string:
                if c == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    in_string = False
            elif c == "'":
                in_string = True
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if depth != 0:
            return sql
        # The matching ``)`` must be the last meaningful character before
        # EOF or ``;`` for us to consider it the outer wrap.  Anything
        # after it means these parens were an inner subquery that
        # happens to open the SELECT, not the view-body wrap.
        tail = sql[j + 1:].lstrip()
        if tail and not tail.startswith(";"):
            return sql
        return sql[:open_at].rstrip() + " " + sql[open_at + 1:j] + sql[j + 1:]

    # ``<schema>.<name>`` in the ordinary column / table position.  The
    # lookbehind refuses to match against a name that is already inside
    # a dotted chain (``PURCH.TBLLEASES_V.EID``), so a three-part
    # qualifier is left alone.
    _SCHEMA_QUALIFIER = re.compile(
        r'(?<![\w$#."])'
        r'([A-Za-z_][\w$#]*|"[^"]+")\s*\.\s*'
        r'(?=[A-Za-z_"])')

    def _strip_unattached_qualifiers(self, sql):
        """Left in place as an anchor for future rewriting.  The
        actual strip now happens error-driven from _retry_view_
        without_schema below, which only touches a specific schema
        SQLite has already refused."""
        return sql

    _VIEW_OWNER_HEAD = re.compile(
        r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?"
        r"(?:TEMP(?:ORARY)?\s+)?"
        r"VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?"
        r"(?:\"([^\"]+)\"|([A-Za-z_][\w$#]*))"
        r"\s*\.\s*(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)",
        re.IGNORECASE)

    def _strip_self_schema_from_view_body(self, sql):
        """``CREATE VIEW "STOCKS"."AMENDMENTS_V" AS SELECT ... FROM STOCKS.X``
        -> ``... FROM X`` on SQLite.  A view that lives inside the
        attached database ``stocks`` cannot name ``stocks.X`` in its own
        body: SQLite accepts the CREATE but then rejects every later
        query with ``view V cannot reference objects in database stocks``.
        Strip occurrences of the owner schema's prefix (upper- or
        lower-case; quoted or bare) from identifier positions in the
        view body so the bare table name resolves inside the attached
        db.  Only runs on SQLite -- Postgres and DuckDB allow a
        schema-qualified self-reference in a view body because their
        schemas are not separate databases.
        """
        if self.adapter.name != "sqlite":
            return sql
        head = self._VIEW_OWNER_HEAD.match(sql)
        if head is None:
            return sql
        owner = head.group(1) or head.group(2)
        if not owner:
            return sql
        # Find the body after ``AS`` -- outside quotes, at the top
        # level, so an ``AS`` inside a comment or string doesn't
        # trip the split.
        body_start = self._find_view_body_start(sql, head.end())
        if body_start is None:
            return sql
        head_text = sql[:body_start]
        body_text = sql[body_start:]
        # Match ``OWNER.`` where OWNER is the view's own schema,
        # either bare or double-quoted, case-insensitive on the
        # bare form (Oracle folds unquoted identifiers to upper).
        # The lookbehind refuses to match inside a dotted chain
        # already (e.g. ``purch.stocks.amendments`` leaves ``purch.``
        # alone).
        bare = re.escape(owner)
        pattern = re.compile(
            r'(?<![\w$#."])'
            r'(?:' + bare + r'|"' + bare + r'")'
            r'\s*\.\s*'
            r'(?=[A-Za-z_"])',
            re.IGNORECASE)
        # Plain re.sub here, not _sub_outside_quotes: an Oracle view
        # body routinely stacks concatenated string literals with
        # escaped single quotes (``'Smith''s Dept'``), and the
        # outside-quotes scanner misaligns on a run like
        # ``'A' || ''' VAL ''' || 'B'`` -- which leaves stocks.X
        # occurrences past that point untouched.  Risk of hitting a
        # literal ``stocks.X`` inside a string is negligible for a view
        # DDL export, and the alternative is a view that cannot be
        # queried at all.
        body_text = pattern.sub("", body_text)
        return head_text + body_text

    @staticmethod
    def _find_view_body_start(sql, start):
        """Index of the first character after the ``AS`` keyword that
        opens the view body.  The column-list between the view name
        and ``AS`` can contain parens and commas but no top-level
        keywords, so a scan for a bare ``AS`` word at paren-depth
        zero suffices.
        """
        depth = 0
        i = start
        n = len(sql)
        while i < n:
            ch = sql[i]
            if ch == "'":
                k = _match_single_quote(sql, i)
                i = (k + 1) if k >= 0 else n
                continue
            if ch == '"':
                j = i + 1
                while j < n and sql[j] != '"':
                    j += 1
                i = j + 1
                continue
            if ch == "(":
                depth += 1
                i += 1
                continue
            if ch == ")":
                depth -= 1
                i += 1
                continue
            if depth == 0 and ch in " \t\n\r":
                # Try to match a top-level AS keyword.
                k = i + 1
                while k < n and sql[k] in " \t\n\r":
                    k += 1
                if (k + 2 <= n and sql[k:k + 2].upper() == "AS"
                        and (k + 2 == n or not (sql[k + 2].isalnum()
                                                 or sql[k + 2] == "_"))):
                    return k + 2
            i += 1
        return None

    _CREATE_VIEW_NAME = re.compile(
        r"^\s*CREATE\s+(?:TEMP(?:ORARY)?\s+)?VIEW(?:\s+IF\s+NOT\s+EXISTS)?"
        r"\s+([A-Za-z_][\w$]*(?:\s*\.\s*[A-Za-z_][\w$]*)?)",
        re.IGNORECASE)
    _DROP_VIEW_NAME = re.compile(
        r"^\s*DROP\s+VIEW(?:\s+IF\s+EXISTS)?"
        r"\s+([A-Za-z_][\w$]*(?:\s*\.\s*[A-Za-z_][\w$]*)?)",
        re.IGNORECASE)

    def _record_view_text_if_ddl(self, sql):
        """Save the CREATE VIEW text (or forget the row on DROP) in the
        catalog so USER_VIEWS can serve ``text`` back. SQLite refuses a
        cross-schema reference from a dictionary view to main.sqlite_master,
        so sqlingpl keeps its own copy alongside its other dictionary rows.

        A view lands in the catalog if it isn't a dictionary or internal
        object -- those are filtered by name -- so a sqlingpl install of its
        own dictionary views doesn't pollute what USER_VIEWS returns to a
        user.

        At the same time, parses the view body: if the SELECT is a flat
        projection off a single table, records a mapping that lets a
        later INSERT / UPDATE / DELETE against the view be routed to its
        base.  See view_dml.parse_simple_view.
        """
        from . import view_dml
        found = self._CREATE_VIEW_NAME.match(sql)
        if found is not None:
            name = found.group(1).rsplit(".", 1)[-1].strip()
            if not _is_internal_object(name) and self.plsql is not None:
                try:
                    self.plsql.catalog.record_view(name, sql.rstrip("; \t\r\n"))
                except Exception:
                    pass
        # Updatable-view check runs independently of the catalog record
        # above because that one requires a bare ``CREATE VIEW`` prefix:
        # ``CREATE OR REPLACE VIEW`` and ``"schema"."view"`` won't match
        # it, yet those are the usual shapes in an Oracle export.
        # parse_simple_view accepts the superset.
        if self.plsql is not None and re.match(
                r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?"
                r"(?:FORCE\s+|NOFORCE\s+)?"
                r"(?:EDITIONABLE\s+|NONEDITIONABLE\s+)?"
                r"(?:TEMP(?:ORARY)?\s+)?VIEW\b",
                sql, re.IGNORECASE):
            try:
                parsed = view_dml.parse_simple_view(sql)
            except Exception:
                parsed = None
            if parsed is not None:
                self.plsql.updatable_views[parsed[0]] = parsed[1]
            else:
                # A re-create that is no longer simple drops the stale
                # mapping, so DML never routes against an outdated shape.
                dropname = view_dml.view_name_of(sql)
                if dropname is not None:
                    self.plsql.updatable_views.pop(dropname, None)
            return
        found = self._DROP_VIEW_NAME.match(sql)
        if found is not None:
            name = found.group(1).rsplit(".", 1)[-1].strip()
            if not _is_internal_object(name) and self.plsql is not None:
                try:
                    self.plsql.catalog.drop_view_text(name)
                except Exception:
                    pass
                self.plsql.updatable_views.pop(name.upper().strip('"'), None)

    # Oracle's trailing clauses on DROP. CASCADE CONSTRAINTS drops the foreign
    # keys that point at the table; PURGE skips the recycle bin. Neither engine
    # here has either notion -- SQLite drops the table and the constraints go
    # with it, and there is no recycle bin to skip -- so the words are removed
    # rather than refused. Dropping the table is what was asked for, and it is
    # what happens.
    _DROP_CLAUSES = re.compile(
        r"\s+(?:CASCADE\s+CONSTRAINTS|PURGE)\b", re.IGNORECASE)

    # TRUNCATE TABLE, with Oracle's trailing storage clauses. DROP STORAGE and
    # REUSE STORAGE choose what becomes of the space afterwards, and CASCADE
    # follows the foreign keys -- none of which either engine here has a word
    # for.
    _TRUNCATE = re.compile(
        r"^\s*TRUNCATE\s+(?:TABLE\s+)?(\"?[\w$#.]+\"?)"
        r"(?:\s+(?:DROP|REUSE)\s+STORAGE|\s+CASCADE)*\s*$", re.IGNORECASE)

    # Oracle 12c identity columns. The parenthesised part is the sequence's
    # options -- START WITH, INCREMENT BY, CACHE -- which have no equivalent
    # here; ON NULL is the BY DEFAULT variant's extra word.
    _IDENTITY = re.compile(
        r"\s*GENERATED\s+(?:ALWAYS|BY\s+DEFAULT(?:\s+ON\s+NULL)?)"
        r"\s+AS\s+IDENTITY"
        # The sequence options can appear in parens ``(START WITH 1
        # INCREMENT BY 1)`` OR as bare word list ``MINVALUE 1
        # MAXVALUE ... INCREMENT BY 1 START WITH 1 CACHE 20 NOORDER
        # NOCYCLE NOKEEP NOSCALE`` (19c export shape).  Both forms
        # have to be swallowed; the runtime has no sequence to
        # configure either way.
        r"(?:"
        r"\s*\([^)]*\)"
        r"|(?:\s+(?:(?:NO)?MINVALUE(?:\s+-?\d+)?"
        r"|(?:NO)?MAXVALUE(?:\s+-?\d+)?"
        r"|(?:NO)?CACHE(?:\s+\d+)?"
        r"|(?:NO)?ORDER"
        r"|(?:NO)?CYCLE"
        r"|(?:NO)?KEEP"
        r"|(?:NO)?SCALE"
        r"|(?:NO)?EXTEND"
        r"|SESSION|GLOBAL"
        r"|INCREMENT\s+BY\s+-?\d+"
        r"|START\s+WITH\s+-?\d+))+"
        r")?",
        re.IGNORECASE)
    _CREATE_TABLE = re.compile(
        r"^\s*CREATE\s+(?:GLOBAL\s+TEMPORARY\s+|TEMPORARY\s+)?TABLE\s+"
        r"(?:IF\s+NOT\s+EXISTS\s+)?([\"\w$#.]+)\s*\(", re.IGNORECASE)
    _TABLE_PK = re.compile(
        r"^\s*(?:CONSTRAINT\s+[\"\w$#]+\s+)?PRIMARY\s+KEY\s*\(([^)]*)\)",
        re.IGNORECASE)
    _INLINE_PK = re.compile(r"\bPRIMARY\s+KEY\b", re.IGNORECASE)

    # ``DEFAULT ON NULL`` as a column clause is Oracle 12c's extended
    # default; ``GENERATED BY DEFAULT ON NULL AS IDENTITY`` is the
    # identity-column modifier that happens to share the three words.
    # The negative lookahead keeps the identity form off this regex --
    # that path belongs to _IDENTITY / rewrite_identity -- otherwise the
    # identity column ends up with a stray ``NOT NULL`` tacked on and
    # the auto-populate path never fires.
    _DEFAULT_ON_NULL = re.compile(
        r"\bDEFAULT\s+ON\s+NULL\b(?!\s+AS\s+IDENTITY)"
        r"(?:\s+FOR\s+INSERT\s+(ONLY|AND\s+UPDATE)\b)?",
        re.IGNORECASE)
    _NOT_NULL = re.compile(r"\bNOT\s+NULL\b", re.IGNORECASE)

    def rewrite_default_on_null(self, sql):
        """Oracle 12c's ``DEFAULT ON NULL`` on a column.

        A plain DEFAULT applies when the column is left out of the INSERT.
        ON NULL widens that: an explicit NULL takes the default too, and the
        column is implicitly NOT NULL.

        Neither engine here substitutes on an explicit NULL, so the ON NULL
        comes off and the implied NOT NULL is written down. The invariant the
        clause exists for -- this column is never null -- still holds. What
        differs is an INSERT that passes NULL outright: Oracle quietly stores
        the default, and here it fails. Loudly wrong beats quietly wrong; the
        row would otherwise be written with a value the module never chose.
        """
        if not self._DEFAULT_ON_NULL.search(sql):
            return sql
        opened = self._CREATE_TABLE.match(sql)
        if opened is None:
            # ALTER TABLE ... MODIFY/ADD carries it too; there the clause is
            # all there is, so a straight substitution is enough.
            return self._DEFAULT_ON_NULL.sub("DEFAULT", sql)
        start = opened.end() - 1
        inner, close = _balanced(sql, start)
        if inner is None:
            return sql

        table = opened.group(1).rsplit(".", 1)[-1].strip('"').upper()
        rebuilt = []
        on_insert, on_update = [], []
        for item in _split_arguments(inner):
            found = self._DEFAULT_ON_NULL.search(item)
            if not found:
                rebuilt.append(item)
                continue
            for_update = bool(found.group(1) and "UPDATE" in found.group(1).upper())
            item = self._DEFAULT_ON_NULL.sub("DEFAULT", item)
            column = item.split(None, 1)[0].strip('"').upper()
            (on_update if for_update else on_insert).append(column)
            if self.adapter.name == "sqlite":
                # SQLite's own DEFAULT ON NULL: a NULL that meets NOT NULL ...
                # ON CONFLICT REPLACE is replaced by the column's default --
                # from a literal or a bind alike, on INSERT and on UPDATE (an
                # UPDATE to NULL is refused for the insert-only form, by the
                # trigger _after_ddl adds)
                item = self._NOT_NULL.sub("", item).rstrip() + " NOT NULL ON CONFLICT REPLACE"
            elif not self._NOT_NULL.search(item):
                item = item.rstrip() + " NOT NULL"
            # Kept in the stored definition (SQLite keeps the CREATE text as
            # written), so an INSERT replayed for row triggers can still give
            # an explicit NULL the default -- column_defaults reads it back.
            rebuilt.append(item.rstrip() + " " + ON_NULL_MARK
                           + (" " + ON_NULL_UPDATE_MARK if for_update else ""))
        pending = self._create_pending.setdefault(table, {})
        if on_insert:
            pending.setdefault("on_null", []).extend((c, False) for c in on_insert)
        if on_update:
            pending.setdefault("on_null", []).extend((c, True) for c in on_update)
        return sql[:start + 1] + ",".join(rebuilt) + sql[close - 1:]

    _IDENTITY_HEAD = re.compile(
        r"\bGENERATED\s+(?:ALWAYS|BY\s+DEFAULT(?:\s+ON\s+NULL)?)\s+AS\s+IDENTITY",
        re.IGNORECASE)
    _IDENTITY_OPTION = re.compile(
        r"\s+(?:(?:NO)?MINVALUE(?:\s+-?\d+)?"
        r"|(?:NO)?MAXVALUE(?:\s+-?\d+)?"
        r"|(?:NO)?CACHE(?:\s+\d+)?"
        r"|(?:NO)?ORDER"
        r"|(?:NO)?CYCLE"
        r"|(?:NO)?KEEP"
        r"|(?:NO)?SCALE"
        r"|(?:NO)?EXTEND"
        r"|SESSION|GLOBAL"
        r"|INCREMENT\s+BY\s+-?\d+"
        r"|START\s+WITH\s+-?\d+)",
        re.IGNORECASE)

    _NUMBER_BEFORE_IDENTITY = re.compile(
        r"\b(?:NUMBER|DECIMAL|NUMERIC)\b"
        r"(?:\s*\(\s*\d+(?:\s*,\s*-?\d+)?\s*\))?"
        r"(?=\s+GENERATED\s+(?:ALWAYS|BY\s+DEFAULT))",
        re.IGNORECASE)

    def _parenthesise_identity_options(self, sql):
        """``GENERATED ALWAYS AS IDENTITY MINVALUE 1 ... NOSCALE`` on
        Postgres becomes ``GENERATED ALWAYS AS IDENTITY (MINVALUE 1
        ... NOSCALE)`` -- the native syntax wants the sequence options
        in parens.  Options already in parens pass through.  Trailing
        Oracle-only ``NOT NULL ENABLE`` after the option run is left
        alone here; the constraint-state stripper in
        ``strip_storage_clauses`` picks the ``ENABLE`` off at the
        column-list boundary.  Also promotes ``NUMBER`` /
        ``NUMBER(p[,s])`` in the IDENTITY column's type position to
        ``BIGINT`` -- Postgres refuses an IDENTITY on a NUMERIC /
        DECIMAL column.
        """
        if not self._IDENTITY_HEAD.search(sql):
            return sql
        # Promote NUMBER -> BIGINT when it sits right before IDENTITY.
        sql = self._NUMBER_BEFORE_IDENTITY.sub("BIGINT", sql)
        out = []
        pos = 0
        for m in self._IDENTITY_HEAD.finditer(sql):
            # Postgres has no ``BY DEFAULT ON NULL``: the ON NULL comes off,
            # as rewrite_default_on_null does for a plain column -- an
            # explicit NULL then fails on the identity's NOT NULL instead of
            # taking the next value.
            out.append(sql[pos:m.start()])
            if re.search(r"(?i)\bON\s+NULL\b", m.group(0)):
                # the trigger _after_ddl adds gives an explicit NULL the next value
                opened = self._CREATE_TABLE.match(sql)
                column = re.split(r"[,(]", sql[:m.start()])[-1].split()
                if opened is not None and column:
                    table = opened.group(1).rsplit(".", 1)[-1].strip('"').upper()
                    self._create_pending.setdefault(table, {}).setdefault("identity_on_null", []).append(
                        column[0].strip('"').upper())
            out.append(re.sub(r"(?i)\s+ON\s+NULL\b", "", m.group(0)))
            i = m.end()
            # Already parenthesised?  Nothing to do.
            k = i
            while k < len(sql) and sql[k] in " \t":
                k += 1
            if k < len(sql) and sql[k] == "(":
                pos = i
                continue
            # Consume the bare option run.
            end = i
            while True:
                om = self._IDENTITY_OPTION.match(sql, end)
                if om is None:
                    break
                end = om.end()
            if end > i:
                # Drop the Oracle-only options Postgres doesn't accept:
                # NOORDER/ORDER, NOKEEP/KEEP, NOSCALE/SCALE,
                # NOEXTEND/EXTEND, SESSION/GLOBAL.  What remains --
                # MINVALUE, MAXVALUE, INCREMENT BY, START WITH, CACHE,
                # NOCYCLE / CYCLE -- is Postgres-native.
                options = sql[i:end]
                options = re.sub(
                    r"\s+(?:(?:NO)?ORDER|(?:NO)?KEEP|(?:NO)?SCALE"
                    r"|(?:NO)?EXTEND|SESSION|GLOBAL)\b",
                    "", options, flags=re.IGNORECASE)
                # Postgres wants ``NO CYCLE`` / ``NO MINVALUE`` /
                # ``NO MAXVALUE`` / ``NO CACHE`` with a space between
                # NO and the keyword.
                options = re.sub(
                    r"\bNO(CYCLE|MINVALUE|MAXVALUE|CACHE)\b",
                    r"NO \1", options, flags=re.IGNORECASE)
                # Oracle's default bound, MAXVALUE 9999999999999999999999999999,
                # is far past what an identity column holds here (BIGINT): the
                # CREATE TABLE failed outright, and every view, trigger and row
                # that needed the table with it.  A bound BIGINT cannot hold is
                # dropped -- BIGINT's own limit is then the one that applies,
                # and no table reaches either.
                options = re.sub(
                    r"\b(MAXVALUE|MINVALUE)\s+(-?\d+)",
                    lambda m: "" if not (-9223372036854775808 <= int(m.group(2))
                                         <= 9223372036854775807) else m.group(0),
                    options, flags=re.IGNORECASE)
                options = re.sub(r"\s{2,}", " ", options).strip()
                if options:
                    out.append(" (" + options + ")")
                pos = end
            else:
                pos = i
        out.append(sql[pos:])
        return "".join(out)

    def rewrite_identity(self, sql):
        """Oracle's GENERATED ... AS IDENTITY, as SQLite spells it.

        SQLite gives a column its own values when it is the table's rowid, and
        a column is the rowid only when it is declared INTEGER and is the sole
        primary key. So the clause comes off and the type becomes INTEGER --
        exactly INTEGER, because NUMBER, NUMERIC and even INT all leave the
        column NULL. The primary key may be declared on the column or at the
        end of the table; both make a rowid.

        An identity column that is not the sole key is refused rather than
        quietly accepted. There is no mechanism underneath to number it, so
        the table would be created and every id would come out NULL -- a
        failure that shows up later, as data, far from the statement that
        caused it.

        DuckDB has no IDENTITY syntax -- its auto-numbering is a sequence
        + ``DEFAULT nextval('seq')``.  On that engine, each IDENTITY
        column grows its own sequence (named ``<table>_<col>_seq``),
        prepended as ``CREATE SEQUENCE IF NOT EXISTS`` so a re-run or
        a parallel create doesn't fail; the column keeps whatever
        constraints it had.
        """
        if self.adapter.name in ("duckdb", "mariadb"):
            # MariaDB has no IDENTITY either, and takes a sequence default
            # the same way.
            return self._rewrite_identity_duckdb(sql)
        if self.adapter.name in ("postgres", "pglite"):
            # Postgres accepts ``GENERATED ... AS IDENTITY`` natively but
            # it demands the sequence-option list in parens:
            # ``AS IDENTITY (MINVALUE 1 MAXVALUE ... START WITH 1)``.
            # Oracle writes the options bare.  Wrap any trailing bare
            # option run so the engine takes it as written, and strip
            # the Oracle-only constraint-state ``NOT NULL ENABLE``
            # suffix that would otherwise land between IDENTITY and
            # the next column.
            return self._parenthesise_identity_options(sql)
        if not self.adapter.rewrites_identity or not self._IDENTITY.search(sql):
            return sql
        return self._rewrite_identity_sqlite(sql)

    @classmethod
    def _identity_clause(cls, item):
        """(kind, options, the item without the clause) for a column with
        GENERATED ... AS IDENTITY: kind ALWAYS, BY DEFAULT or ON NULL; options
        the sequence's START WITH, INCREMENT BY, MINVALUE, MAXVALUE, CYCLE."""
        found = cls._IDENTITY.search(item)
        clause = found.group(0)
        kind = ("ALWAYS" if re.search(r"\bALWAYS\b", clause, re.I)
                else "ON NULL" if re.search(r"\bON\s+NULL\b", clause, re.I) else "BY DEFAULT")

        def number(pattern):
            got = re.search(pattern, clause, re.I)
            return int(got.group(1)) if got else None
        options = {"start_with": number(r"START\s+WITH\s+(-?\d+)"),
                   "increment_by": number(r"INCREMENT\s+BY\s+(-?\d+)"),
                   "min_value": number(r"(?<!NO)MINVALUE\s+(-?\d+)"),
                   "max_value": number(r"(?<!NO)MAXVALUE\s+(-?\d+)"),
                   "cycle": bool(re.search(r"(?<!NO)\bCYCLE\b", clause, re.I))}
        return kind, options, item[:found.start()] + item[found.end():]

    @staticmethod
    def identity_sequence(written, column):
        """The sequence behind an identity column on SQLite: ISEQ$$_[SCHEMA_]TABLE_COLUMN."""
        parts = [p.strip('"').upper() for p in written.split(".")]
        return "ISEQ$$_%s_%s" % ("_".join(parts), column.strip('"').upper())

    _VIEW_IF_ABSENT = re.compile(
        r"^\s*CREATE\s+(?:(?:NO)?FORCE\s+|(?:NON)?EDITIONABLE\s+)*VIEW\s+(IF\s+NOT\s+EXISTS\s+)([\"\w$#.]+)",
        re.IGNORECASE)

    _IDENTITY_MODIFY = re.compile(
        r"^\s*ALTER\s+TABLE\s+([\"\w$#.]+)\s+MODIFY\s*\(?\s*\"?([\w$#]+)\"?\s+"
        r"(GENERATED\s+(?:ALWAYS|BY\s+DEFAULT(?:\s+ON\s+NULL)?)\s+AS\s+IDENTITY\b.*?)\)?\s*$",
        re.IGNORECASE | re.DOTALL)

    def _modify_identity(self, sql):
        """ALTER TABLE t MODIFY c GENERATED ... AS IDENTITY (START WITH n | LIMIT
        VALUE, INCREMENT BY m) on SQLite: the column's own sequence (made by
        _rewrite_identity_sqlite) starts again -- LIMIT VALUE after the
        highest value the column holds, as Oracle's does after a load. Oracle
        refuses it for a column that is not an identity (ORA-30673)."""
        found = self._IDENTITY_MODIFY.match(sql)
        written, column = found.group(1), found.group(2).upper()
        table = written.rsplit(".", 1)[-1].strip('"').upper()
        name = self.identity_sequence(written, column)
        store = self.sequences
        if store is None or not store.exists(name):
            raise errors.PlsqlError(-30673, "column to be modified is not an identity column")
        clause = found.group(3)
        current = store.sequences[name]
        increment = current.increment_by
        got = re.search(r"INCREMENT\s+BY\s+(-?\d+)", clause, re.I)
        if got:
            increment = int(got.group(1))
        start = None
        got = re.search(r"START\s+WITH\s+(-?\d+)", clause, re.I)
        if got:
            start = int(got.group(1))
        elif re.search(r"START\s+WITH\s+LIMIT\s+VALUE", clause, re.I):
            row = self.execute('SELECT %s("%s") FROM %s' % ("MAX" if increment > 0 else "MIN", column, written),
                               fetch=True, internal=True).rows
            limit = row[0][0] if row else None
            start = int(limit) + increment if limit is not None else current.start_with
        from types import SimpleNamespace
        store.create(SimpleNamespace(
            name=name, increment_by=increment, min_value=current.min_value,
            max_value=current.max_value, cycle=current.cycle, cache=current.cache,
            start_with=start if start is not None else current.start_with), replace=True)
        if start is None and current.last_number is not None:
            # INCREMENT BY alone: carry on from where it had got to
            store.sequences[name].last_number = current.last_number
            store.dirty.add(name)
            store.flush()

    _DROP_TABLE = re.compile(r"^\s*DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?([\"\w$#.]+)", re.IGNORECASE)

    def _after_ddl(self, sql):
        """What a CREATE TABLE that has just run needs beside it: its identity
        columns' sequences (SQLite), and the triggers that keep Oracle's rules
        the engine has no clause for -- GENERATED ALWAYS (SQLite) and DEFAULT ON
        NULL (an UPDATE to NULL on SQLite; the NULL itself on Postgres). A DROP
        TABLE takes its identity sequences with it."""
        self._always_columns.clear()
        created = self._CREATE_TABLE.match(sql)
        dropped = None if created else self._DROP_TABLE.match(sql)
        if dropped is not None and self._invisible:
            self._set_invisible(dropped.group(1), None)
        if dropped is not None and self.adapter.name == "sqlite" and self.sequences is not None:
            prefix = self.identity_sequence(dropped.group(1), "")
            self.sequences.ensure()
            for name in [n for n in self.sequences.sequences
                         if n.startswith(prefix) and "_" not in n[len(prefix):]]:
                self.sequences.drop(name)
            return
        if created is None:
            return
        written = created.group(1)
        table = written.rsplit(".", 1)[-1].strip('"').upper()
        pending = self._create_pending.pop(table, None)
        if not pending:
            return
        if_not_exists = re.search(r"\bIF\s+NOT\s+EXISTS\b", sql[:created.end()], re.I)
        if pending.get("invisible") is not None:
            self._set_invisible(written, pending["invisible"])
        if self.adapter.name == "sqlite":
            from types import SimpleNamespace
            store = self.sequences
            for name, options in pending.get("sequences", []):
                if if_not_exists and store.exists(name):
                    continue
                store.create(SimpleNamespace(
                    name=name, increment_by=options.get("increment_by") or 1,
                    min_value=options.get("min_value"), max_value=options.get("max_value"),
                    cycle=options.get("cycle"), cache=None, start_with=options.get("start_with")),
                    replace=True)
            schema, _, bare = written.rpartition(".")
            prefix = (schema + ".") if schema else ""
            for column in pending.get("always", []):
                self.execute('CREATE TRIGGER IF NOT EXISTS %s"sqlingpl_always_%s_%s" BEFORE UPDATE OF "%s" ON %s'
                             " BEGIN SELECT RAISE(ABORT, 'ORA-32796: cannot update a generated always"
                             " identity column'); END" % (prefix, table.lower(), column.lower(), column, bare),
                             internal=True)
            for column, for_update in pending.get("on_null", []):
                if for_update:
                    continue
                self.execute('CREATE TRIGGER IF NOT EXISTS %s"sqlingpl_on_null_%s_%s" BEFORE UPDATE OF "%s" ON %s'
                             ' WHEN NEW."%s" IS NULL BEGIN SELECT RAISE(ABORT, \'ORA-01407: cannot update'
                             ' ("%s"."%s") to NULL\'); END' % (prefix, table.lower(), column.lower(), column,
                                                              bare, column, table, column), internal=True)
        elif self.adapter.name in ("postgres", "pglite"):
            self._postgres_on_null_trigger(written, table, pending)

    #: The attribute follows a column's name and type, so something always
    #: precedes it -- which is what (?<=\S) says. Without that, the leading
    #: whitespace of an item made a column *named* visible match, and it was
    #: deleted from the CREATE TABLE. Forms puts a Visible property on almost
    #: every object, so a schema built from those property names met it at
    #: once. The lookbehind rather than stripping the item, because the
    #: removal below slices with these offsets.
    _INVISIBLE_WORD = re.compile(r"(?<=\S)\s+(INVISIBLE|VISIBLE)\b(?=[^,]*$)",
                                 re.IGNORECASE)

    def _strip_invisible(self, sql):
        """CREATE TABLE ... col type INVISIBLE (12c): the column is made as any
        other, and named in sqlingpl_invisible (_after_ddl) for SELECT * and a
        column-less INSERT to leave out (modern_sql.rewrite_invisible). MariaDB
        has INVISIBLE itself."""
        if self.adapter.name == "mariadb" or "VISIBLE" not in sql.upper():
            return sql
        opened = self._CREATE_TABLE.match(sql)
        if opened is None:
            return sql
        start = opened.end() - 1
        inner, close = _balanced(sql, start)
        if inner is None:
            return sql
        rebuilt, hidden = [], []
        for item in _split_arguments(inner):
            word = self._INVISIBLE_WORD.search(_strip_sql_noise(item))
            if word and not self._TABLE_PK.match(item) and not re.match(r"(?i)\s*(CONSTRAINT|PRIMARY|UNIQUE|CHECK|FOREIGN)\b", item):
                if word.group(1).upper() == "INVISIBLE":
                    hidden.append(item.split(None, 1)[0].strip('"').upper())
                item = item[:word.start()] + item[word.end():]
            rebuilt.append(item)
        if hidden:
            table = opened.group(1).rsplit(".", 1)[-1].strip('"').upper()
            self._create_pending.setdefault(table, {})["invisible"] = hidden
        return sql[:start + 1] + ",".join(rebuilt) + sql[close - 1:]

    def _load_invisible(self):
        if self._invisible is None:
            self._invisible = {}
            registry = self.system_table("sqlingpl_invisible")
            try:
                # asked first, so that a missing table is no failed statement
                # (which on Postgres would take the caller's transaction with it)
                present = bool(self.table_column_list(registry))
            except Exception:
                present = False
            if present:
                for table, column in self.execute(
                        "SELECT table_name, column_name FROM %s ORDER BY table_name" % registry,
                        fetch=True, internal=True).rows:
                    self._invisible.setdefault(table, []).append(column)
        return self._invisible

    def _set_invisible(self, written, columns):
        """Record a table's INVISIBLE columns (None or [] forgets them)."""
        name = ".".join(p.strip('"').upper() for p in written.split("."))
        registry = self.system_table("sqlingpl_invisible")
        self.execute("CREATE TABLE IF NOT EXISTS %s (table_name VARCHAR(261), column_name VARCHAR(128))" % registry,
                     internal=True)
        self.execute("DELETE FROM %s WHERE table_name = ?" % registry, [name], internal=True)
        for column in columns or []:
            self.execute("INSERT INTO %s (table_name, column_name) VALUES (?, ?)" % registry, [name, column],
                         internal=True)
        self._load_invisible()
        self._invisible.pop(name, None)
        if columns:
            self._invisible[name] = list(columns)

    def visible_columns(self, written):
        """A table's columns without its INVISIBLE ones, in order -- None when it has none."""
        if self.adapter.name == "mariadb":
            # MariaDB keeps INVISIBLE itself, in its own dictionary
            schema, _, bare = written.rpartition(".")
            try:
                rows = self.execute(
                    "SELECT column_name, extra FROM information_schema.columns WHERE lower(table_name) = lower(?)"
                    " AND table_schema = %s ORDER BY ordinal_position"
                    % ("'%s'" % schema.strip('"').lower() if schema else "DATABASE()"),
                    [bare.strip('"')], fetch=True, internal=True).rows
            except Exception:
                return None
            if not any("INVISIBLE" in str(extra or "").upper() for _c, extra in rows):
                return None
            return [c for c, extra in rows if "INVISIBLE" not in str(extra or "").upper()] or None
        registry = self._load_invisible()
        if not registry:
            return None
        name = ".".join(p.strip('"').upper() for p in written.split("."))
        hidden = registry.get(name) or registry.get(name.split(".")[-1])
        if not hidden:
            return None
        try:
            columns = [c for c, _type in self.table_column_list(written)]
        except Exception:
            return None
        return [c for c in columns if c.upper() not in {h.upper() for h in hidden}] or None

    _MODIFY_VISIBILITY = re.compile(
        r'(?is)^\s*ALTER\s+TABLE\s+([\w$#".]+)\s+MODIFY\s*\(?\s*"?([\w$#]+)"?\s+(INVISIBLE|VISIBLE)\s*\)?\s*$')

    def _postgres_on_null_trigger(self, written, table, pending):
        """DEFAULT ON NULL and BY DEFAULT ON NULL AS IDENTITY on Postgres, which
        has neither: a BEFORE row trigger gives a NULL the column's default
        (FOR INSERT AND UPDATE: on UPDATE too; otherwise an UPDATE to NULL is
        ORA-01407, as Oracle's)."""
        columns = list(pending.get("on_null", [])) + [(c, False) for c in pending.get("identity_on_null", [])]
        if not columns:
            return
        identity = set(pending.get("identity_on_null", []))
        defaults = dict(self.execute(
            "SELECT upper(a.attname), pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a"
            " JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum"
            " WHERE a.attrelid = to_regclass('%s')" % written.replace("'", "''"),
            fetch=True, internal=True).rows)
        body = []
        for column, for_update in columns:
            name = column.lower()
            value = ("nextval(pg_get_serial_sequence('%s', '%s'))" % (written.replace("'", "''"), name)
                     if column in identity else defaults.get(column))
            if value is None:
                continue
            body.append("IF NEW.%s IS NULL THEN" % name)
            if for_update:
                body.append("  NEW.%s := %s;" % (name, value))
            else:
                body.append("  IF TG_OP = 'INSERT' THEN NEW.%s := %s;" % (name, value))
                body.append("  ELSE RAISE EXCEPTION 'ORA-01407: cannot update (\"%s\".\"%s\") to NULL'; END IF;"
                            % (table, column))
            body.append("END IF;")
        if not body:
            return
        function = "sqlingpl_sys.on_null_%s" % re.sub(r"\W", "_", written.lower().replace('"', ""))
        self.execute("CREATE OR REPLACE FUNCTION %s() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN %s"
                     " RETURN NEW; END $f$" % (function, " ".join(body)), internal=True)
        self.execute("CREATE TRIGGER sqlingpl_on_null BEFORE INSERT OR UPDATE ON %s FOR EACH ROW"
                     " EXECUTE FUNCTION %s()" % (written, function), internal=True)

    _INSERT_COLUMNS = re.compile(r"^\s*INSERT\s+INTO\s+([\"\w$#.]+)\s*(\(([^)]*)\))?", re.IGNORECASE)

    _UPDATE_SET = re.compile(r"^\s*UPDATE\s+([\"\w$#.]+)(?:\s+(?!SET\b)[\w$#]+)?\s+SET\s+", re.IGNORECASE)

    def _refuse_always_identity(self, sql):
        """ORA-32795 for an INSERT that gives a GENERATED ALWAYS identity column
        a value -- naming it, or naming no columns at all -- and ORA-32796 for
        an UPDATE that sets one, whether or not a row matches (SQLite; Postgres
        refuses natively)."""
        found = self._INSERT_COLUMNS.match(sql) or self._UPDATE_SET.match(sql)
        if found is None:
            return
        written = found.group(1)
        key = written.upper()
        if key not in self._always_columns:
            schema, _, bare = written.rpartition(".")
            try:
                row = self.connection.execute(
                    "SELECT sql FROM %ssqlite_master WHERE type = 'table' AND lower(name) = lower(?)"
                    % ('"%s".' % schema.strip('"') if schema else ""), (bare.strip('"'),)).fetchone()
            except Exception:
                row = None
            text = (row[0] if row else "") or ""
            # column by column, at the top level only: a type's own comma, as in
            # NUMBER(10,0), split the column and its identity went unseen
            always = set()
            if ALWAYS_MARK in text and "(" in text:
                body, _close = _balanced(text, text.index("("))
                for column in _split_top_level(body or ""):
                    if ALWAYS_MARK in column:
                        name = re.match(r'\s*"?([\w$#]+)"?', column)
                        if name:
                            always.add(name.group(1).upper())
            self._always_columns[key] = always
        always = self._always_columns[key]
        if not always:
            return
        if found.re is self._UPDATE_SET:
            assigned = set()
            for part in _split_top_level(re.split(r"(?i)\bWHERE\b", sql[found.end():])[0]):
                target = part.split("=", 1)[0].strip().strip("()")
                assigned.update(c.strip().strip('"').split(".")[-1].upper() for c in target.split(","))
            if assigned & always:
                raise errors.PlsqlError(-32796, "cannot update a generated always identity column")
            return
        named = None if found.group(2) is None else {
            c.strip().strip('"').upper() for c in found.group(3).split(",")}
        if named is None and not re.match(r"\s*(?:\(|DEFAULT\s+VALUES)", sql[found.end():], re.I) \
                or named is not None and named & always:
            raise errors.PlsqlError(-32795, "cannot insert into a generated always identity column")

    def _rewrite_identity_sqlite(self, sql):
        """An identity column as Oracle has it: a sequence of its own behind
        the column (ISEQ$$_<TABLE>_<COLUMN>, made when the CREATE TABLE has
        run -- _after_ddl), so START WITH and INCREMENT BY hold, and a value
        given explicitly does not move the numbering on. The column is NOT
        NULL; BY DEFAULT ON NULL gives an explicit NULL the next number
        (SQLite's ON CONFLICT REPLACE puts the default in its place), and
        GENERATED ALWAYS refuses a value (ORA-32795 on INSERT, ORA-32796 on
        UPDATE). The column keeps its declared type -- except INTEGER PRIMARY
        KEY, which SQLite would number itself, so it becomes INT."""
        opened = self._CREATE_TABLE.match(sql)
        if opened is None:
            return sql
        start = opened.end() - 1
        inner, close = _balanced(sql, start)
        if inner is None:
            return sql
        table = opened.group(1).rsplit(".", 1)[-1].strip('"').upper()
        items = _split_arguments(inner)
        keyed = set()
        for item in items:
            found = self._TABLE_PK.match(item)
            if found:
                columns = [c.strip().strip('"').upper() for c in found.group(1).split(",")]
                if len(columns) == 1:
                    keyed.update(columns)
        pending = {"sequences": [], "always": [], "update_null": []}
        rebuilt = []
        for item in items:
            if not self._IDENTITY.search(item) or self._TABLE_PK.match(item):
                rebuilt.append(item)
                continue
            kind, options, without = self._identity_clause(item)
            parts = without.split(None, 2)
            if len(parts) < 2:
                rebuilt.append(item)
                continue
            name, kind_of_type = parts[0], parts[1]
            rest = parts[2] if len(parts) > 2 else ""
            rest = re.sub(r"\s*\bNOT\s+NULL\b", "",
                          re.sub(r"\s+(?:ENABLE|DISABLE|VALIDATE|NOVALIDATE|RELY|NORELY)\b", "",
                                 " " + rest, flags=re.I), flags=re.I).strip()
            column = name.strip('"').upper()
            if kind_of_type.upper() == "INTEGER" and (column in keyed or self._INLINE_PK.search(rest)):
                kind_of_type = "INT"
            sequence = self.identity_sequence(opened.group(1), column)
            pending["sequences"].append((sequence, options))
            if kind == "ALWAYS":
                pending["always"].append(column)
            rebuilt.append(" %s %s DEFAULT (nextval('%s')) NOT NULL%s%s%s" % (
                name, kind_of_type, sequence,
                " ON CONFLICT REPLACE" if kind == "ON NULL" else "",
                (" " + rest) if rest else "",
                (" " + ALWAYS_MARK) if kind == "ALWAYS" else ""))
        self._create_pending.setdefault(table, {}).update(
            {k: v for k, v in pending.items() if v})
        return sql[:start + 1] + ",".join(rebuilt) + sql[close - 1:]

    def _rewrite_identity_duckdb(self, sql):
        if not self._IDENTITY.search(sql):
            return sql
        opened = self._CREATE_TABLE.match(sql)
        if opened is None:
            return sql
        start = opened.end() - 1
        inner, close = _balanced(sql, start)
        if inner is None:
            return sql
        raw_name = opened.group(1)
        bare = raw_name.rsplit(".", 1)[-1].strip('"').upper()
        sequences = []
        identity_cols = set()
        rebuilt = []
        for item in _split_arguments(inner):
            if not self._IDENTITY.search(item) or self._TABLE_PK.match(item):
                rebuilt.append(item)
                continue
            without = self._IDENTITY.sub("", item, count=1)
            parts = without.split(None, 2)
            if not parts:
                rebuilt.append(item)
                continue
            col_name = parts[0].strip('"').upper()
            seq_name = "%s_%s_SEQ" % (bare, col_name)
            sequences.append((seq_name, self._identity_clause(item)[1]))
            identity_cols.add(col_name)
            rest = parts[2] if len(parts) > 2 else ""
            # Keep BIGINT so the sequence's 64-bit range fits; preserve
            # any trailing column constraints the Oracle form carried
            # (PRIMARY KEY / NOT NULL / UNIQUE).
            rebuilt.append(" %s BIGINT DEFAULT nextval('%s')%s"
                           % (parts[0].strip(), seq_name,
                              (" " + rest.strip()) if rest.strip() else ""))
        if not sequences:
            return sql
        # Remember these columns so INSERT (col) VALUES (NULL) can
        # swap the NULL for DEFAULT -- Oracle's ``BY DEFAULT ON NULL
        # AS IDENTITY`` turns a NULL into the sequence value, and
        # we're lenient about ``GENERATED ALWAYS`` doing the same.
        existing = self._duckdb_identity_cols.setdefault(bare, set())
        existing.update(identity_cols)
        prelude = "".join(
            "CREATE SEQUENCE IF NOT EXISTS %s%s; " % (s, _sequence_options(opts))
            for s, opts in sequences)
        return (prelude + sql[:start + 1] + ",".join(rebuilt)
                + sql[close - 1:])

    _INSERT_HEAD = re.compile(
        r"^\s*INSERT\s+INTO\s+([\"\w$#.]+)\s*(\(([^)]+)\))?\s*VALUES\s*\(",
        re.IGNORECASE)

    def _rewrite_insert_identity_nulls(self, sql):
        """DuckDB: INSERT INTO t (id, ...) VALUES (NULL, ...) -> replace
        NULL with DEFAULT for every column we recorded as an identity
        at CREATE TABLE time.  Mirrors Oracle's lenient
        ``BY DEFAULT ON NULL AS IDENTITY`` -- an explicit NULL takes
        the sequence value, not a NOT NULL rejection."""
        if not self._duckdb_identity_cols:
            return sql
        m = self._INSERT_HEAD.match(sql)
        if m is None:
            return sql
        table = m.group(1).rsplit(".", 1)[-1].strip('"').upper()
        ident_cols = self._duckdb_identity_cols.get(table)
        if not ident_cols:
            return sql
        col_list = m.group(3)
        if col_list is None:
            # INSERT INTO t VALUES (...) -- would need column order;
            # table_description gives it but adds a round trip.  Rely
            # on the column-list form, which is what forms generate.
            return sql
        cols = [c.strip().strip('"').upper() for c in col_list.split(",")]
        positions = [i for i, c in enumerate(cols) if c in ident_cols]
        if not positions:
            return sql
        values_open = m.end() - 1
        close = _match_close_paren(sql, values_open)
        if close < 0:
            return sql
        values_body = sql[m.end():close]
        parts = _split_top_level(values_body)
        if len(parts) != len(cols):
            return sql
        changed = False
        for pos in positions:
            if parts[pos].strip().upper() == "NULL":
                parts[pos] = "DEFAULT"
                changed = True
        if not changed:
            return sql
        return sql[:m.end()] + ", ".join(parts) + sql[close:]

    def rewrite_truncate(self, sql):
        """Oracle's TRUNCATE TABLE, for an engine that may not have one.

        DuckDB does, so it keeps the statement and loses only the clauses.
        SQLite does not, and DELETE FROM empties the table the same way.

        Not the same statement, though, and the difference is worth knowing:
        Oracle's TRUNCATE is DDL. It commits, it cannot be rolled back, and it
        resets the high-water mark. A DELETE is ordinary DML inside the caller's
        transaction. A script that truncates and then rolls back gets its rows
        back here and would not in Oracle.
        """
        found = self._TRUNCATE.match(sql.rstrip().rstrip(";"))
        if found is None:
            return sql
        # CASCADE (12c): the rows of the tables whose foreign keys say ON DELETE
        # CASCADE go too
        cascade = bool(re.search(r"\bCASCADE\b", sql[found.end(1):], re.I))
        return self.adapter.truncate_table_sql(found.group(1), cascade=cascade)

    def strip_drop_clauses(self, sql):
        """Remove Oracle-only trailing words from a DROP TABLE; collapse
        ``DROP MATERIALIZED VIEW`` to ``DROP VIEW`` since CREATE
        MATERIALIZED VIEW is stored as a plain view."""
        if sql.lstrip()[:4].upper() != "DROP":
            return sql
        sql = _sub_outside_quotes(self._DROP_CLAUSES, "", sql.rstrip())
        sql = re.sub(r"^(\s*DROP\s+)MATERIALIZED\s+VIEW\b",
                     r"\1VIEW", sql, count=1, flags=re.IGNORECASE)
        return sql

    _CREATE_TABLE_NAME = re.compile(
        r"\s*CREATE\s+(?:GLOBAL\s+TEMPORARY\s+|PRIVATE\s+TEMPORARY\s+)?TABLE\s+"
        r"(?:IF\s+NOT\s+EXISTS\s+)?(?:\"[^\"]+\"|[\w$#]+)(?:\.(?:\"[^\"]+\"|[\w$#]+))?", re.IGNORECASE)
    _AS_QUERY = re.compile(r"\bAS\s*(?=(?:\(\s*)*(?:SELECT|WITH)\b)", re.IGNORECASE)

    def strip_storage_clauses(self, sql):
        """Remove Oracle's storage directives from a CREATE or ALTER.

        They are stripped rather than rejected because they say nothing about
        the data: TABLESPACE, PCTFREE and STORAGE(...) choose where and how
        the rows are laid out, which is the one thing a different engine is
        entitled to decide for itself.
        """
        word = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
        if word not in ("CREATE", "ALTER"):
            return sql
        # The query of a CREATE VIEW / CREATE TABLE ... AS is not a storage
        # clause: a column called REVERSE or CACHE in it stays.
        for found in self._AS_QUERY.finditer(sql):
            if _depth_at(sql, found.start()) == 0 and not _inside_quote(sql, found.start()):
                head = sql[:found.start()]
                named = self._CREATE_TABLE_NAME.match(head)
                if named and self._first_group(head) is None:
                    # CREATE TABLE t NOLOGGING AS SELECT: the clauses follow the name
                    rest = head[named.end():]
                    for pattern in self._STORAGE_PATTERNS:
                        rest = self._strip_pattern(pattern, rest)
                    head = head[:named.end()] + rest
                else:
                    head = self.strip_storage_clauses(head)
                return head.rstrip() + " " + sql[found.start():]

        head, tail = sql, ""
        opened = self._first_group(sql)
        if opened is not None:
            inner, close = _balanced(sql, opened)
            if inner is not None:
                head, tail = sql[:close], sql[close:]

        head = _sub_outside_quotes(self._CONSTRAINT_STATE, "", head)
        # ``USING INDEX`` can also appear inline on a column-list
        # constraint (``CONSTRAINT PK_DEPT PRIMARY KEY (DEPTNO) USING
        # INDEX ENABLE``); strip the keyword + any trailing storage
        # suffix out of the column list too.
        head = self._strip_inline_using_index(head)
        head = _sub_outside_quotes(self._USING_INDEX_INLINE, "", head)
        # ``REFERENCES "SCHEMA"."TABLE" (col)`` -- strip the schema
        # qualifier when it matches the session's current schema, so
        # a SQLite / DuckDB inline FK doesn't reject the dotted name.
        # The ADD CONSTRAINT path (ALTER TABLE) already handles this
        # via the auto-schema retry; the inline-in-CREATE-TABLE case
        # needs the same strip up front.
        head = self._strip_self_schema_from_references(head)
        tail = self._strip_partitioning(tail)
        tail = self._strip_lob_clauses(tail)
        tail = self._strip_nested_tables(tail)
        tail = self._strip_xmltype_storage(tail)
        for pattern in self._STORAGE_PATTERNS:
            tail = self._strip_pattern(pattern, tail)
        return head + tail.rstrip().rstrip(",") if tail.strip() else head

    _NESTED_TABLE = re.compile(
        r"""\bNESTED\s+TABLE\s+(?:"[^"]+"|[\w$#]+)\s+STORE\s+AS\s+(?:"[^"]+"|[\w$#]+)\s*""", re.IGNORECASE)
    # XMLTYPE [COLUMN] x STORE AS [SECUREFILE|BASICFILE] CLOB | BINARY XML
    # [segment] [(storage)]: how an XMLTYPE is kept; here it is text
    _XMLTYPE_STORE = re.compile(
        r"""\bXMLTYPE\s+(?:COLUMN\s+)?(?:"[^"]+"|[\w$#]+)\s+STORE\s+AS\s+(?:SECUREFILE\s+|BASICFILE\s+)?"""
        r"""(?:CLOB|TEXT|LONGTEXT|BINARY\s+XML|OBJECT\s+RELATIONAL)(?:\s+(?!\()(?:"[^"]+"|(?!TABLESPACE\b)[\w$#]+))?"""
        r"""\s*(?:\((?:[^()]|\([^()]*(?:\([^()]*\))?[^()]*\))*\))?""", re.IGNORECASE)
    def _strip_xmltype_storage(self, tail):
        """Remove ``XMLTYPE [COLUMN] x STORE AS ... CLOB | BINARY XML [(...)]``
        (its column name is quoted, so not a per-quote-segment substitution)."""
        while True:
            found = self._XMLTYPE_STORE.search(tail)
            if found is None or _depth_at(tail, found.start()) != 0 or _inside_quote(tail, found.start()):
                return tail
            tail = tail[:found.start()] + tail[found.end():]

    _NESTED_RETURN = re.compile(r"\s*RETURN\s+AS\s+(?:VALUE|LOCATOR)\b", re.IGNORECASE)

    def _strip_nested_tables(self, tail):
        """Remove ``NESTED TABLE col STORE AS name [(storage)] [RETURN AS
        VALUE|LOCATOR]``: where a nested table's rows are kept.  Here the
        column holds the collection itself (JSON), so there is no table to
        name."""
        while True:
            found = self._NESTED_TABLE.search(tail)
            if found is None or _depth_at(tail, found.start()) != 0:
                return tail
            end = found.end()
            if end < len(tail) and tail[end] == "(":
                inner, after = _balanced(tail, end)
                if inner is not None:
                    end = after
            ret = self._NESTED_RETURN.match(tail, end)
            if ret:
                end = ret.end()
            tail = tail[:found.start()] + tail[end:]

    _LOB_CLAUSE = re.compile(r"\bLOB\s*\(", re.IGNORECASE)
    # STORE AS [BASICFILE|SECUREFILE] [segment] [(...)] -- the segment name quoted
    # ("LOB2_DOC_SEG", what DBMS_METADATA writes) or bare, with or without the
    # file kind before it; never the next clause's word (STORE AS BASICFILE LOB ...)
    _LOB_STORE_AS = re.compile(
        r"\s*STORE\s+AS(?:\s+(?:BASICFILE|SECUREFILE)\b)?"
        r"(?:\s*(?:\"[^\"]+\"|(?!(?:LOB|TABLESPACE|PARTITION|SUBPARTITION|STORAGE|COMPRESS|NOCOMPRESS"
        r"|CACHE|NOCACHE|LOGGING|NOLOGGING|ENABLE|DISABLE|PCTFREE|PCTUSED|INITRANS|SEGMENT|ORGANIZATION"
        r"|PARALLEL|NOPARALLEL|MONITORING|NOMONITORING|ROW|VARRAY|NESTED|XMLTYPE|COLUMN)\b)"
        r"(?<![\w$#])[A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?))?\s*\(?",
        re.IGNORECASE)

    def _strip_lob_clauses(self, tail):
        """Remove ``LOB (cols) STORE AS [BASICFILE|SECUREFILE] [seg] (opts)``.

        Oracle export dumps attach a LOB-storage block to every CREATE TABLE
        that has a BLOB / CLOB column.  The whole thing is physical layout --
        where the LOB bytes live, how they chunk, whether they inline for
        short values -- which no engine here does the same way and none
        accepts the words.  Stripped as a unit so STORAGE(...) and
        TABLESPACE inside the LOB block go with it.
        """
        while True:
            found = self._LOB_CLAUSE.search(tail)
            if found is None or _depth_at(tail, found.start()) != 0:
                return tail
            inner, after_cols = _balanced(tail, found.end() - 1)
            if inner is None:
                return tail
            end = after_cols
            # Optional "STORE AS [BASICFILE|SECUREFILE] [segname] (...)".
            store = self._LOB_STORE_AS.match(tail, end)
            if store is not None:
                end = store.end()
                if tail[end - 1:end] == "(":
                    _opts, after_opts = _balanced(tail, end - 1)
                    if after_opts is None:
                        return tail
                    end = after_opts
            tail = tail[:found.start()] + " " + tail[end:]

    _PARTITION_BY = re.compile(r"\bPARTITION\s+BY\b", re.IGNORECASE)

    def _strip_partitioning(self, tail):
        """Remove PARTITION BY and everything it brings with it.

        Partitioning is where the rows are kept, not what they are, and its
        clause runs to the end of the statement -- the method, the key, the
        per-partition list and each partition's own storage.  Taking it whole
        is more reliable than trying to match that nesting.
        """
        found = self._PARTITION_BY.search(tail)
        if found is None or _depth_at(tail, found.start()) != 0:
            return tail
        return tail[:found.start()]

    def _strip_pattern(self, pattern, text):
        """Remove every match, taking a balanced group when one follows."""
        while True:
            found = pattern.search(text)
            if found is None or _depth_at(text, found.start()) != 0:
                return text
            end = found.end()
            if text[found.end() - 1:found.end()] == "(":
                inner, close = _balanced(text, found.end() - 1)
                if inner is None:
                    return text
                end = close
            text = text[:found.start()] + " " + text[end:]

    @staticmethod
    def _first_group(sql):
        """Offset of the statement's first top-level "(", or None."""
        quote = None
        for index, char in enumerate(sql):
            if quote:
                if char == quote:
                    quote = None
            elif char in "'\"":
                quote = char
            elif char == "(":
                return index
        return None

    def _extract_organization_external(self, sql):
        """Pull ``ORGANIZATION EXTERNAL (...)`` out of a CREATE TABLE.

        Returns ``(stripped_sql, config)`` where ``config`` is a dict
        of the fields the loader needs:
            {directory, locations, delimiter, enclosure, skip}
        or ``(sql, None)`` when the statement doesn't carry one.

        Only Oracle recognises ORGANIZATION EXTERNAL; stripping it is
        what lets the plain CREATE TABLE run underneath, and the config
        is what tells the engine which file to populate it from.
        """
        match = _ORGANIZATION_EXTERNAL_HEAD.search(sql)
        if match is None:
            return sql, None
        # Walk the parens the match's trailing ``(`` opens.
        open_at = match.end() - 1
        depth = 1
        j = open_at + 1
        n = len(sql)
        in_string = False
        while j < n and depth > 0:
            c = sql[j]
            if in_string:
                if c == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    in_string = False
            elif c == "'":
                in_string = True
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if depth != 0:
            return sql, None
        body = sql[open_at + 1:j]
        # Oracle also accepts ``REJECT LIMIT <n|UNLIMITED>`` immediately
        # after the external block's closing paren -- it caps the row-
        # error count during loads.  SQLite neither understands nor
        # needs it, so strip it along with the block.
        tail = sql[j + 1:]
        reject_tail = re.match(r"\s*REJECT\s+LIMIT\s+(?:\d+|UNLIMITED)\b",
                                tail, re.IGNORECASE)
        if reject_tail:
            tail = tail[reject_tail.end():]
        stripped = sql[:match.start()].rstrip() + tail

        config = {"directory": None, "locations": [], "delimiter": ",",
                  "enclosure": None, "skip": 0}

        dir_match = _EXTERNAL_DIRECTORY.search(body)
        if dir_match:
            config["directory"] = dir_match.group(1)

        loc_match = _EXTERNAL_LOCATION.search(body)
        if loc_match:
            # A location is 'file', or DIRECTORY:'file' -- the file in a
            # directory other than the default one.
            config["locations"] = []
            for piece in _split_arguments(loc_match.group(1)):
                piece = piece.strip()
                if not piece:
                    continue
                qualified = re.match(r"^(\"?)([\w$#]+)\1\s*:\s*('.*')$", piece, re.DOTALL)
                if qualified:
                    config["locations"].append(
                        (qualified.group(2), _unquote_sql_string(qualified.group(3))))
                else:
                    config["locations"].append((None, _unquote_sql_string(piece)))
        config["preprocessor"] = bool(re.search(r"\bPREPROCESSOR\b", body, re.IGNORECASE))

        delim_match = _EXTERNAL_FIELD_DELIMITER.search(body)
        if delim_match:
            config["delimiter"] = _unquote_sql_string(delim_match.group(1))

        encl_match = _EXTERNAL_ENCLOSED_BY.search(body)
        if encl_match:
            config["enclosure"] = _unquote_sql_string(encl_match.group(1))

        skip_match = _EXTERNAL_SKIP.search(body)
        if skip_match:
            try:
                config["skip"] = int(skip_match.group(1))
            except ValueError:
                pass

        return stripped, config

    def _external_note(self, table, why):
        if self.plsql is not None:
            self.plsql.report("-- NOTE: external table %s created empty: %s."
                              % (table.replace('"', ""), why))

    def _populate_external_table(self, table, config):
        """Load the CSV named by LOCATION into the just-created table.

        Loads by column position, not by header match, because the
        column names come from the CREATE TABLE DDL -- the CSV may
        have a header row (dropped with SKIP) or none at all, and
        Oracle's external-table rules treat the file as positional
        either way.  Reading happens once at CREATE TABLE time, not
        on every SELECT the way Oracle does it: sqlingpl's demo
        scope doesn't need the reread hook and the eager shape
        keeps the load traceable.
        """
        import csv as _csv

        if not config.get("locations"):
            return

        directory = config.get("directory")
        base_dir = "."
        if self.plsql is not None and directory:
            resolved = self.plsql.directories.get(directory.upper())
            if resolved:
                base_dir = resolved
            elif self.plsql.script_dir:
                base_dir = self.plsql.script_dir
        elif self.plsql is not None:
            base_dir = self.plsql.script_dir or "."

        described = self.table_description(table)
        if not described:
            return
        names = [column["name"] for column in described]
        quoted = ", ".join('"' + name + '"' for name in names)
        placeholders = ",".join(["?"] * len(names))
        statement = 'INSERT INTO "%s" (%s) VALUES (%s)' % (
            table, quoted, placeholders)

        if config.get("preprocessor"):
            # PREPROCESSOR names a program whose output is the data (one export's
            # LIST_DIRECTORY_EXT runs a shell script).  Nothing is run here:
            # the table is created empty.
            self._external_note(table, "its PREPROCESSOR program is not run here")
            return
        for location in config["locations"]:
            where, name = location if isinstance(location, tuple) else (None, location)
            folder = base_dir
            if where and self.plsql is not None:
                folder = (self.plsql.directories.get(where.upper())
                          or self.plsql.script_dir or base_dir)
            path = name if os.path.isabs(name) else os.path.join(folder, name)
            if not os.path.isfile(path):
                # Oracle creates the table either way and reports a missing
                # file only when the table is read.  Raising here stopped
                # the whole script: one export's export lost every table after one.
                self._external_note(table, "no file %s" % path)
                continue
            with open(path, "r", newline="", encoding="utf-8") as handle:
                reader = _csv.reader(
                    handle,
                    delimiter=config.get("delimiter") or ",",
                    quotechar=config.get("enclosure") or '"')
                for _ in range(config.get("skip") or 0):
                    next(reader, None)
                for row in reader:
                    if not row or (len(row) == 1 and not row[0].strip()):
                        continue
                    values = list(row[:len(names)])
                    while len(values) < len(names):
                        values.append(None)
                    # ``''`` is NULL -- same rule the loader applies, and
                    # the common shape of an external CSV with blank fields.
                    values = [None if v == "" else v for v in values]
                    self.execute(statement, values)

    def rewrite_unknown_column_types(self, sql):
        """CREATE TABLE columns of object / varray / unknown types collapse
        to a CLOB.

        Oracle's OE schema uses ``col TYP_NAME`` where TYP_NAME was created
        by ``CREATE TYPE ... AS OBJECT (...)`` -- sqlingpl stores the type
        source but can't yet instantiate values from it, so the raw column
        name reaches a backend that doesn't know TYP_NAME and the CREATE
        TABLE fails outright.  Rewriting the type to CLOB keeps the table
        shape intact: object-column data lands as NULL (see
        _rewrite_object_constructors), the row still loads, and queries
        that don't touch the object column work unchanged.

        Only touches names that look like a user type: ends with ``_TYP``
        or ``_LIST_TYP``, or sits inside a known-stub namespace
        (``MDSYS.*`` for spatial).  Everything else is left as written so a
        plain CREATE TABLE isn't guessed at.
        """
        if not self._CREATE_TABLE.match(sql):
            return sql
        return _OBJECT_COLUMN_TYPE.sub(" CLOB", sql)

    def _expand_object_insert(self, sql):
        """Unpack ``TYPE(args)`` on INSERTs into tables with flattened
        object columns.

        A ``CREATE TABLE t (addr addr_t)`` lands here as a table with
        ``addr_street`` / ``addr_city`` / ``addr_zip`` columns, with a
        matching entry in ``plsql.object_columns``.  An
        ``INSERT INTO t VALUES (addr_t('a', 'b', 1))`` then needs to
        become ``INSERT INTO t (addr_street, addr_city, addr_zip)
        VALUES ('a', 'b', 1)`` so the row carries the attributes.
        ``object_types.expand_insert`` does the SQL rewriting; this
        method only resolves the table name and looks the mapping up.
        """
        if self.plsql is None or not self.plsql.object_columns:
            return sql
        head = object_types._INSERT_HEAD.match(sql)
        if head is None:
            return sql
        table_name = ".".join(part.strip().strip('"').upper()
                              for part in head.group("table").split("."))
        info = self.plsql.object_columns.get(table_name)
        if info is None and "." in table_name:
            info = self.plsql.object_columns.get(
                table_name.rpartition(".")[2])
        if not info:
            return sql
        return object_types.expand_insert(
            sql, info, object_types.Json(self.adapter.name, self.plsql.schema_type_source))

    _REF_CALL = re.compile(r'\bREF\s*\(\s*("?)([A-Za-z_][\w$#]*)\1\s*\)', re.IGNORECASE)
    _JSON_CALL = re.compile(r"\bJSON\s*\(", re.IGNORECASE)

    def rewrite_ref_and_json_extended(self, sql):
        """``REF(t)``: a row's identity, as text (SQLite's rowid, Postgres's
        ctid) -- there are no object ids here.  ``JSON(x EXTENDED)``: Oracle's
        extended JSON ({"$oracleDate": ...}) read as the plain JSON Oracle
        serializes it as, on SQLite; the keyword dropped elsewhere.  MariaDB
        has no JSON() at all: ``JSON(x)`` is x there."""
        name = self.adapter.name
        if "REF" in sql.upper():
            def ref(m):
                alias = m.group(2)
                if name == "postgres":
                    return "%s.ctid::text" % alias
                if name in ("sqlite", "duckdb"):
                    return "CAST(%s.rowid AS VARCHAR)" % alias
                return "NULL"
            sql = _sub_outside_quotes(self._REF_CALL, ref, sql)
        upper = sql.upper()
        if "EXTENDED" not in upper and not (name == "mariadb" and "JSON" in upper):
            return sql
        out, i = [], 0
        while True:
            m = self._JSON_CALL.search(sql, i)
            if m is None or _inside_quote(sql, m.start()):
                if m is None:
                    out.append(sql[i:])
                    break
                out.append(sql[i:m.end()])
                i = m.end()
                continue
            inner, close = _balanced(sql, m.end() - 1)
            tail = re.search(r"\s+EXTENDED\s*$", inner or "", re.IGNORECASE)
            if inner is None or (tail is None and name != "mariadb"):
                out.append(sql[i:m.end()])
                i = m.end()
                continue
            arg = inner[:tail.start()] if tail else inner
            out.append(sql[i:m.start()])
            if name == "sqlite":
                out.append("json(sqlingpl_json_plain(%s))" % arg)
            elif name == "mariadb":
                out.append("(%s)" % arg)            # MariaDB has no JSON(): its JSON is text
            else:
                out.append("JSON(%s)" % arg)
            i = close
        return "".join(out)

    _SCALED_TYPE = re.compile(r"^\s*(?:NUMBER|DECIMAL|NUMERIC|DEC)\s*\(\s*(?:\*|\d+)\s*(?:,\s*(-?\d+)\s*)?\)", re.I)
    _DML_HEAD = re.compile(r"^\s*(INSERT\s+INTO|UPDATE)\s+", re.I)

    def _column_scales(self, table):
        """{COLUMN: scale} for a table's columns of a declared scale --
        NUMBER(p) (0), NUMBER(p,s), DECIMAL / NUMERIC(p[,s]); not a bare
        NUMBER, FLOAT or a type without one (a SQLite-made NUMERIC)."""
        key = table.replace('"', "").upper()
        if key in self._scale_cache:
            return self._scale_cache[key]
        scales = {}
        try:
            for name, declared in self.table_column_list(table) or []:
                m = self._SCALED_TYPE.match(str(declared or ""))
                if m:
                    scales[str(name).upper()] = int(m.group(1) or 0)
        except Exception:
            scales = {}
        self._scale_cache[key] = scales
        return scales

    def rewrite_numeric_scale(self, sql):
        """A value written to a NUMBER(p,s) column rounded to s places, as
        Oracle stores it: SQLite keeps 1.005 in a NUMBER(10,2) as 1.005
        (Oracle: 1.01), 2.5 in a NUMBER(5) as 2.5 (Oracle: 3).  Postgres's
        NUMERIC and MariaDB's DECIMAL round on their own; this is SQLite's.

        INSERT ... VALUES and UPDATE ... SET wrap the value in ROUND(v, s);
        INSERT ... SELECT rounds the query's columns, the query named in a
        WITH.  A value too big for the precision is not refused (Oracle's
        ORA-01438): a load is not stopped by it."""
        if self.adapter.name != "sqlite":
            return sql
        head = self._DML_HEAD.match(sql)
        if head is None:
            if self._scale_cache and re.match(r"(?i)\s*(CREATE|ALTER|DROP|RENAME)\b", sql):
                self._scale_cache.clear()           # a column's type may have changed
            return sql
        target = object_types._INSERT_HEAD.match(sql) if head.group(1).upper().startswith("INSERT") else None
        try:
            if target is not None:
                return self._scale_insert(sql, target)
            return self._scale_update(sql, head)
        except Exception:
            return sql

    def _scale_insert(self, sql, head):
        table = head.group("table")
        scales = self._column_scales(table)
        if not scales:
            return sql
        rest_at = head.start("rest")
        cursor = rest_at
        while cursor < len(sql) and sql[cursor].isspace():
            cursor += 1
        cols = None
        if cursor < len(sql) and sql[cursor] == "(":
            body, after = object_types._balanced_parens(sql, cursor)
            if body is None:
                return sql
            probe = sql[after:].lstrip().upper()
            if probe.startswith("VALUES") or probe.startswith("SELECT") or probe.startswith("WITH") \
                    or probe.startswith("("):
                cols = [c.strip().strip('"').upper() for c in object_types._split_top_level(body)]
                cursor = after
        if cols is None:
            cols = [str(n).upper() for n, _t in self.table_column_list(table)]
        if not any(c in scales for c in cols):
            return sql
        while cursor < len(sql) and sql[cursor].isspace():
            cursor += 1
        if sql[cursor:cursor + 6].upper() == "VALUES":
            out, i = [sql[:cursor + 6]], cursor + 6
            while True:
                j = i
                while j < len(sql) and sql[j].isspace():
                    j += 1
                if j >= len(sql) or sql[j] != "(":
                    out.append(sql[i:])
                    return "".join(out)
                body, after = object_types._balanced_parens(sql, j)
                if body is None:
                    return sql
                values = object_types._split_top_level(body)
                if len(values) != len(cols):
                    return sql
                out.append(sql[i:j] + "(" + ", ".join(
                    "ROUND(%s, %d)" % (v, scales[c]) if c in scales and v.strip().upper() not in ("NULL", "DEFAULT")
                    else v for c, v in zip(cols, values)) + ")")
                i = after
                k = i
                while k < len(sql) and sql[k].isspace():
                    k += 1
                if k < len(sql) and sql[k] == ",":
                    out.append(sql[i:k + 1])
                    i = k + 1
                    continue
                out.append(sql[i:])
                return "".join(out)
        query = sql[cursor:].rstrip()
        for found in self._UPSERT.finditer(query):
            if _depth_at(query, found.start()) == 0 and not _inside_quote(query, found.start()):
                return sql                    # an upsert's clauses stay on the INSERT: left as it is
        if not query or query.upper()[:6] not in ("SELECT", "WITH  ", "(") and not re.match(r"(?i)(SELECT|WITH)\b|\(", query):
            return sql
        names = ["c%d" % k for k in range(len(cols))]
        picks = ", ".join("ROUND(%s, %d)" % (n, scales[c]) if c in scales else n for n, c in zip(names, cols))
        return "%s(%s) WITH sqlingpl_scaled(%s) AS (%s) SELECT %s FROM sqlingpl_scaled" % (
            sql[:rest_at].rstrip() + " ", ", ".join('"%s"' % c for c in cols), ", ".join(names), query, picks)

    _UPDATE_TARGET = re.compile(
        r'^\s*UPDATE\s+((?:"[^"]+"|[A-Za-z_][\w$#]*)(?:\s*\.\s*(?:"[^"]+"|[A-Za-z_][\w$#]*))?)'
        r'(?:\s+(?:AS\s+)?(?!SET\b)([A-Za-z_][\w$#]*))?\s+SET\s+', re.I)
    _SET_END = re.compile(r"\b(WHERE|FROM|RETURNING|RETURN|LOG\s+ERRORS)\b", re.I)
    _UPSERT = re.compile(r"\b(ON\s+CONFLICT|RETURNING)\b", re.I)

    def _scale_update(self, sql, head):
        m = self._UPDATE_TARGET.match(sql)
        if m is None:
            return sql
        scales = self._column_scales(m.group(1))
        if not scales:
            return sql
        start = m.end()
        end = len(sql)
        for found in self._SET_END.finditer(sql, start):
            if _depth_at(sql[start:], found.start() - start) == 0 and not _inside_quote(sql, found.start()):
                end = found.start()
                break
        pieces = object_types._split_top_level(sql[start:end])
        out = []
        for piece in pieces:
            left, eq, right = piece.partition("=")
            col = left.strip().split(".")[-1].strip().strip('"').upper()
            if eq and left.strip().startswith("(") and right.strip().startswith("("):
                # (a, b) = (SELECT ...): the query's columns, by position
                targets = [t.strip().split(".")[-1].strip().strip('"').upper()
                           for t in object_types._split_top_level(left.strip()[1:-1])]
                inner, after = object_types._balanced_parens(right.strip(), 0)
                if inner is not None and not right.strip()[after:].strip() and any(t in scales for t in targets) \
                        and re.match(r"(?i)\s*(SELECT|WITH)\b", inner):
                    names = ["c%d" % k for k in range(len(targets))]
                    picks = ", ".join("ROUND(%s, %d)" % (n, scales[t]) if t in scales else n
                                      for n, t in zip(names, targets))
                    out.append("%s= (WITH sqlingpl_scaled(%s) AS (%s) SELECT %s FROM sqlingpl_scaled)"
                               % (left, ", ".join(names), inner, picks))
                    continue
                out.append(piece)
            elif eq and col in scales and not left.strip().startswith("(") and right.strip().upper() not in ("NULL", "DEFAULT"):
                out.append("%s= ROUND(%s, %d)" % (left, right.strip(), scales[col]))
            else:
                out.append(piece)
        tail = sql[end:]
        return sql[:start] + ", ".join(out) + (" " + tail.lstrip() if tail.strip() else "")

    _VECTOR_CALL = re.compile(r"\b(?:TO_VECTOR|FROM_VECTOR)\s*\(", re.IGNORECASE)

    def rewrite_vector_calls(self, sql):
        """``TO_VECTOR(text[, dims, format])`` and ``FROM_VECTOR(v[, ...])``:
        a VECTOR here is its text, so either is its first argument."""
        if "VECTOR" not in sql.upper():
            return sql
        out, i = [], 0
        while True:
            m = self._VECTOR_CALL.search(sql, i)
            if m is None:
                out.append(sql[i:])
                return "".join(out)
            inner, close = _balanced(sql, m.end() - 1)
            if inner is None or _inside_quote(sql, m.start()):
                out.append(sql[i:m.end()])
                i = m.end()
                continue
            depth, quoted, cut = 0, False, len(inner)
            for k, ch in enumerate(inner):
                if ch == "'":
                    quoted = not quoted
                elif not quoted and ch == "(":
                    depth += 1
                elif not quoted and ch == ")":
                    depth -= 1
                elif not quoted and ch == "," and depth == 0:
                    cut = k
                    break
            out.append(sql[i:m.start()])
            out.append("(%s)" % self.rewrite_vector_calls(inner[:cut]))
            i = close

    def rewrite_object_constructors(self, sql):
        """``TYP_NAME(args)`` in SQL -> NULL.

        Oracle's INSERT statements build an object value with its
        constructor: ``VALUES (..., cust_address_typ('123 Main', ...))``.
        sqlingpl can't instantiate those; the matching column is a CLOB
        after rewrite_unknown_column_types, so the natural landing is
        NULL.  The row still loads.

        The arguments can contain string literals (``'IN'``) and nested
        constructors (``MDSYS.SDO_GEOMETRY(..., MDSYS.SDO_POINT_TYPE
        (...), NULL)``), so the simpler regex-only path can't match
        across them.  Walks each opening ``TYP_NAME(`` / ``MDSYS.X(``
        and consumes the balanced parens that follow, string-literal
        and nested-paren aware.
        """
        return _collapse_object_constructors(sql)

    def rewrite_integer_division(self, sql):
        """Make ``/`` mean what Oracle means by it.

        Oracle has no integer division: 7/2 is 3.5, because every number is a
        NUMBER.  SQLite divides two integers into an integer, so the same
        query quietly returns 3 -- quietly being the problem, since nothing
        errors and the number is plausible.  DuckDB already agrees with
        Oracle and is left alone.

        The rewrite turns ``X / Y`` into ``X * 1.0 / Y``, which works without
        finding where X begins: ``*`` and ``/`` share a precedence level and
        associate left, so ``* 1.0`` attaches to exactly the left operand of
        the division and nothing wider.  ``a + b / c`` becomes ``a + b * 1.0 /
        c`` -- still ``a + (b/c)``, now in floating point.  Chains work for
        the same reason: ``a / b / c`` becomes ``a * 1.0 / b * 1.0 / c``.

        What must be stepped over is anything where a ``/`` is not division:
        string literals, quoted identifiers, and comments -- in particular an
        optimiser hint, ``/*+ INDEX(e) */``, which reaches us intact and would
        be mangled into nonsense by a blind replace.
        """
        if not self.adapter.integer_division_needs_float_lift or "/" not in sql:
            return sql
        out = []
        last = 0
        for skip in _NOT_DIVISION.finditer(sql):
            out.append(sql[last:skip.start()].replace("/", "* 1.0 /"))
            out.append(skip.group(0))
            last = skip.end()
        out.append(sql[last:].replace("/", "* 1.0 /"))
        return "".join(out)

    def strip_export_quotes(self, sql):
        """``"SALES"."ORDER_LOG"`` as ``SALES.ORDER_LOG`` on an engine that
        folds unquoted names (Postgres): an Oracle export quotes every name,
        and the quotes there only keep Oracle's upper case.  Also used for
        the SQL inside database copies of PL/SQL (sqlingpl.native), which
        reaches the database another way: a trigger reading "SALES"."X" found
        no table, the table having been made as sales.x."""
        if not self.adapter.strip_oracle_quotes:
            return sql
        # A name with # keeps its quotes, lowercased: Postgres takes # only
        # inside quotes, and lowercase is what the rest of the name folds to.
        return _sub_outside_string_literals(
            self._ORACLE_QUOTED_NAME,
            lambda m: '"%s"' % m.group(1).lower() if "#" in m.group(1) else m.group(1),
            sql)

    def rewrite_type_names_in_expressions(self, sql):
        """Oracle sized type spellings aren't only in DDL -- JSON_TABLE
        COLUMNS, XMLSERIALIZE ``AS``, XMLTABLE COLUMNS and bare CAST
        all take a type where a form writes ``VARCHAR2(30)`` or
        ``NUMBER(10,2)``.  Apply the DDL-path mapping to the whole
        statement outside quotes, so those contexts work on backends
        that need the rewrite.

        * Postgres has no VARCHAR2 / NUMBER(p,s) at all.
        * DuckDB has NUMBER / VARCHAR2 as plain type aliases (bare
          names only); any parameterised spelling needs the same
          rewrite the DDL path does.
        """
        if not self.adapter.needs_oracle_type_rewrite:
            return sql
        ddl = bool(re.match(r"\s*(?:CREATE|ALTER)\b", sql, re.IGNORECASE))
        if self.adapter.name == "duckdb":
            # bare NUMBER / FLOAT(p) as DOUBLE, not DuckDB's DECIMAL(18,3) -- in a
            # CAST as much as a column (see rewrite_ddl_types)
            substitute = _sub_types if ddl else _sub_outside_quotes
            sql = substitute(self._BARE_NUMBER, "DOUBLE", sql)
            sql = substitute(self._FLOAT_PRECISION, "DOUBLE", sql)
        for pattern, replacement in self._ORACLE_SIZED_TYPES:
            replacement = _decimal_replacement if replacement is None else replacement
            if ddl:
                sql = _sub_types(pattern, replacement, sql)
            elif self._UNRESERVED_TYPE_WORD.match(pattern.pattern):
                # CLOB, BLOB, BINARY_DOUBLE ... are names as well as types (a
                # column called CLOB): a type only where one is written --
                # after AS (CAST, XMLSERIALIZE) or RETURNING, or before PATH
                # in JSON_TABLE / XMLTABLE COLUMNS
                sql = _sub_outside_quotes(pattern, _in_type_position(replacement), sql)
            else:
                sql = _sub_outside_quotes(pattern, replacement, sql)
        return sql

    # the bare type words Oracle does not reserve, so a column may have the name
    _UNRESERVED_TYPE_WORD = re.compile(
        r"^\\b(?:N?CLOB|BLOB|BFILE|PLS_INTEGER|BINARY_INTEGER|BINARY_DOUBLE|BINARY_FLOAT)\\b")

    _TIMESTAMP_LTZ = re.compile(
        r"\bTIMESTAMP(\s*\(\s*\d+\s*\))?\s+WITH\s+LOCAL\s+TIME\s+ZONE\b",
        re.IGNORECASE)
    _TIMESTAMP_TZ = re.compile(
        r"\bTIMESTAMP(\s*\(\s*\d+\s*\))?\s+WITH\s+TIME\s+ZONE\b",
        re.IGNORECASE)

    def _rewrite_timestamp_tz(self, sql):
        """Oracle's ``TIMESTAMP(n) WITH LOCAL TIME ZONE`` -- a timestamp
        that stores an instant in UTC and renders in the session's
        time zone -- isn't understood anywhere else.  Collapse to
        ``TIMESTAMP WITH TIME ZONE`` on Postgres (its native
        timestamptz), to ``TIMESTAMP WITH TIME ZONE`` on DuckDB
        (native TIMESTAMPTZ, no precision), and all the way to plain
        ``TIMESTAMP`` on SQLite (which has no time-zone awareness --
        values round-trip as text).
        """
        if self.adapter.name == "sqlite":
            sql = self._TIMESTAMP_LTZ.sub("TIMESTAMP", sql)
            sql = self._TIMESTAMP_TZ.sub("TIMESTAMP", sql)
        elif self.adapter.name == "duckdb":
            sql = self._TIMESTAMP_LTZ.sub("TIMESTAMP WITH TIME ZONE", sql)
            sql = self._TIMESTAMP_TZ.sub("TIMESTAMP WITH TIME ZONE", sql)
        else:  # postgres / pglite -- strip LOCAL, keep precision.
            sql = self._TIMESTAMP_LTZ.sub(
                lambda m: "TIMESTAMP%s WITH TIME ZONE"
                           % (m.group(1) or ""), sql)
        return sql

    def rewrite_ddl_types(self, sql):
        """Translate Oracle column types into engine ones, for DDL only.

        Two separate jobs.  The length qualifier -- ``VARCHAR2(30 CHAR)``,
        ``CHAR(5 BYTE)`` -- is Oracle syntax that neither engine parses, so it
        is dropped for both; the qualifier only ever chose how Oracle counted
        a length these engines do not enforce anyway.  The rest translates
        spellings DuckDB rejects: ``sal NUMBER(10,2)`` and ``name
        VARCHAR2(30)`` are what a PL/SQL author writes, and SQLite accepts any
        type name where DuckDB does not.  Bare names are covered by type
        aliases installed at connect time, so only the parameterised spellings
        need rewriting here.  Scoped to CREATE/ALTER so that the substitution
        cannot reach ordinary query text.
        """
        word = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
        if word not in ("CREATE", "ALTER"):
            return sql
        sql = _sub_outside_quotes(self._CHAR_SEMANTICS, r"\1(\2)", sql)
        if self.adapter.name == "sqlite":
            sql = _parenthesize_call_defaults(sql)
        sql = _sub_outside_quotes(self._STAR_PRECISION, _star_precision, sql)
        sql = self._rewrite_timestamp_tz(sql)
        if not self.adapter.needs_oracle_type_rewrite:
            return sql
        if self.adapter.name == "duckdb":
            # Bare NUMBER and FLOAT(p): DuckDB's bare DECIMAL is DECIMAL(18,3),
            # which kept three decimals (1.23456789 was 1.235, 0.0001 was 0)
            # and overflowed past 15 integer digits.  DOUBLE, as SQLite holds a
            # NUMBER that is not whole: 15 significant digits, any magnitude.
            sql = _sub_types(self._BARE_NUMBER, "DOUBLE", sql)
            sql = _sub_types(self._FLOAT_PRECISION, "DOUBLE", sql)
        for pattern, replacement in self._ORACLE_SIZED_TYPES:
            sql = _sub_types(
                pattern,
                _decimal_replacement if replacement is None else replacement,
                sql)
        # Bare DATE -> TIMESTAMP for engines whose native DATE is day-only:
        # Postgres, and DuckDB, whose DATE column dropped '11:59:59' from
        # every row put in it.  SQLite has no DATE at all and keeps the text.
        if self.adapter.needs_date_to_timestamp or self.adapter.name == "duckdb":
            sql = _sub_types(self._ORACLE_DATE_TYPE, "TIMESTAMP", sql)
        return sql

    def _expand_object_table(self, sql, quiet=False):
        """``CREATE TABLE t OF some_type`` as the table its attributes are.

        Needs the interpreter, which is where a recorded type's source
        lives; without one -- an engine built on its own, which is how tests
        seed tables -- there is nothing to expand from and the statement is
        left as it was.
        """
        if self.plsql is None or not object_types.OBJECT_TABLE.match(sql):
            return sql
        expanded, note = object_types.expand(sql, self.plsql.schema_type_source)
        if note and not quiet:
            self.plsql.report(note)
        if expanded is not sql:
            # an INSERT of the type's value (VALUES (addr_t(...))) is its attributes
            found = object_types.OBJECT_TABLE.match(sql)
            type_name = ".".join(part.strip().strip('"').upper() for part in found.group("type").split("."))
            attrs = object_types.attributes(self.plsql.schema_type_source(type_name)) or []
            table_name = ".".join(part.strip().strip('"').upper() for part in found.group("name").split("."))
            info = {"logical_columns": [name for name, _ in attrs], "attrs": {},
                    "object_table": type_name.rpartition(".")[2]}
            self.plsql.object_columns[table_name] = info
            if "." in table_name:
                self.plsql.object_columns.setdefault(table_name.rpartition(".")[2], info)
        return expanded

    def rewrite_object_references(self, sql):
        """``p.home.city``, ``p.home``, ``SET home = addr_t(...)`` -- an object
        column named as Oracle names it -- as the flat columns that hold it."""
        if self.plsql is None or not self.plsql.object_columns:
            return sql
        return object_types.rewrite_references(sql, self.plsql.object_columns)

    @staticmethod
    def _object_table_key(name):
        """``"OWNER"."TBL"`` / ``owner.tbl`` as OWNER.TBL."""
        return ".".join(part.strip().strip('"').upper() for part in str(name).split("."))

    def _record_object_columns(self, sql):
        """A CREATE TABLE with columns of a known object type, those columns
        flattened into the type's attribute columns (``addr addr_t`` ->
        ``addr_street``, ``addr_city``), so the row holds the attributes --
        and which column became which, recorded on the interpreter so an
        INSERT can unpack a constructor and a query can name an attribute."""
        if self.plsql is None:
            return sql
        flattened, mapping = object_types.flatten_columns(sql, self.plsql.schema_type_source)
        if not mapping:
            return sql
        create_match = self._CREATE_TABLE.match(flattened)
        if create_match is not None:
            table_name = self._object_table_key(create_match.group(1))
            before = self.plsql.object_columns.get(table_name) or {}
            if before.get("object_table"):
                mapping["object_table"] = before["object_table"]
            self.plsql.object_columns[table_name] = mapping
            # Also under the bare name, since statements commonly omit the
            # schema qualifier.
            if "." in table_name:
                self.plsql.object_columns.setdefault(table_name.rpartition(".")[2], mapping)
        return flattened

    def restore_object_columns(self):
        """What each recorded table's object columns became, worked out again
        from its CREATE TABLE -- nothing is executed."""
        if self.plsql is None:
            return
        for _name, ddl in self.plsql.catalog.object_tables():
            try:
                self._record_object_columns(self._expand_object_table(ddl, quiet=True))
            except Exception:
                continue

    def _check_object_columns(self, sql):
        """A column of a schema-level type is refused, not quietly created."""
        if self.plsql is None:
            return
        object_types.check_columns(sql, self.plsql.schema_type_source)

    @staticmethod
    def positional_binds(sql):
        """Rewrite ``:1`` / ``:name`` placeholders in dynamic SQL into ``?``.

        In EXECUTE IMMEDIATE, Oracle binds USING arguments strictly by position
        -- even a repeated ``:1`` consumes another argument.  Left as-is, the
        drivers would treat these as *named* parameters and reject a positional
        argument list.  Placeholders inside string literals are left alone.
        """
        out = []
        for match in _IDENT_RE.finditer(sql):
            text = match.group(0)
            if (text.startswith("'") or text.startswith('"')
                    or text.startswith("--") or text.startswith("/*")):
                out.append(text)
            elif text.startswith(":") and len(text) > 1:
                out.append("?")
            else:
                out.append(text)
        return "".join(out)

    def _columns_in_scope(self, sql):
        """Union of the columns of every table named in the statement.

        Schema-qualified names are kept qualified -- ``SUMMIT.CONLABEL``
        resolves through ``table_columns`` where the rpartition drops
        the owner.  Capturing only ``SUMMIT`` here used to leave an
        INSERT INTO SUMMIT.CONLABEL (KEY, TITLE) ... with no columns
        in scope, so a bare TITLE in the column list resolved against
        the Forms built-in constant of the same name and became a
        bind -- the engine then received ``(KEY, ?)`` with the column
        name bound as a parameter, which SQLite rightly rejected.
        """
        columns = set()
        for match in re.finditer(
                r'\b(?:FROM|JOIN|UPDATE|INTO|TABLE)\s+'
                r'("?[A-Za-z_][\w$#]*"?(?:\.(?:"?[A-Za-z_][\w$#]*"?))?)',
                sql, re.IGNORECASE):
            table = match.group(1).replace('"', '')
            columns |= self.table_columns(table)
        return columns

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    def _execute_merge(self, sql, params, internal):
        """Run a MERGE as the statements it decomposes into.

        The rowcount Oracle reports for a MERGE is every row it touched,
        updated and inserted together, so they are summed rather than left as
        whichever statement happened to run last.
        """
        try:
            plan = merge_sql.plan(sql)
        except merge_sql.MergeUnsupported as exc:
            raise merge_sql.unsupported(exc) from None
        params = list(params or [])
        merged = 0
        for statement, indices in plan:
            if indices and max(indices) >= len(params):
                raise errors.PlsqlError(
                    -1008, "not all variables bound")
            self.execute(statement, [params[i] for i in indices],
                         internal=internal)
            merged += self.rowcount or 0
        # Last, so that an error message or a SQL log shows the MERGE the user
        # wrote rather than the second half of its translation.
        self.last_sql = sql
        self.rowcount = merged
        return None

    _TEMP_TABLE_HEAD = re.compile(
        r"^\s*CREATE\s+(?P<scope>GLOBAL|PRIVATE)\s+TEMPORARY\s+TABLE\s+"
        r"(?P<name>\"?[\w$#.]+\"?)",
        re.IGNORECASE)
    _ON_COMMIT_TAIL = re.compile(
        r"\s+ON\s+COMMIT\s+"
        r"(?:(?P<verb>PRESERVE|DELETE|DROP)\s+(?:ROWS|DEFINITION))?",
        re.IGNORECASE)

    def _handle_execute_immediate_temporary_table(self, sql):
        """Normalise ``CREATE {GLOBAL|PRIVATE} TEMPORARY TABLE ... ON
        COMMIT ...`` into plain ``CREATE TABLE ...`` and record the
        temp-table commit policy on the interpreter's catalog.

        Called for every CREATE this engine handles, so a PTT built
        via EXECUTE IMMEDIATE from inside a PL/SQL block gets the
        same disposal at COMMIT as one declared at the top level.
        """
        head = self._TEMP_TABLE_HEAD.match(sql)
        if head is None:
            return sql
        scope = head.group("scope").upper()
        name = head.group("name")
        # Default commit policy mirrors ``parse_temporary_table``.
        on_commit = "DROP" if scope == "PRIVATE" else "DELETE"
        tail_match = self._ON_COMMIT_TAIL.search(sql, head.end())
        if tail_match is not None:
            verb = tail_match.group("verb")
            if verb:
                on_commit = verb.upper()
            tail_text = sql[tail_match.start():tail_match.end()]
            sql = sql[:tail_match.start()] + sql[tail_match.end():]
        # Strip the GLOBAL / PRIVATE + TEMPORARY keywords so the
        # backend sees a plain CREATE TABLE -- or, for PRIVATE, a table of
        # this connection alone.
        prefix = sql[:head.start("scope")]
        rest = sql[head.end("scope"):]
        rest = re.sub(r"^\s+TEMPORARY", "", rest, count=1,
                      flags=re.IGNORECASE)
        sql = prefix.rstrip() + rest
        if scope == "PRIVATE":
            sql = re.sub(r"^(\s*)CREATE\s+TABLE", lambda m: m.group(1) + self.adapter.temp_table_create,
                         sql, count=1, flags=re.IGNORECASE)
        # Record the commit policy if we have an interpreter attached.
        if self.plsql is not None and scope == "PRIVATE":
            bare = name.rpartition(".")[2].strip('"').upper()
            if not bare.startswith("ORA$PTT_"):
                raise errors.PlsqlError(
                    -14451,
                    "ORA-14451: private temporary table name %s does "
                    "not start with the required prefix ORA$PTT_"
                    % name)
        if self.plsql is not None and scope == "PRIVATE":
            self.plsql._private_temp[name.upper()] = on_commit
        elif self.plsql is not None:
            try:
                self.plsql.catalog.record_temp_table(name, on_commit)
                self.plsql._temp_tables_exist = True
            except Exception:
                pass
            # Its copy for this session, made before the next statement.
            self._pending_session_temp.append(name)
        return sql

    def _execute_database_link(self, action, link):
        """CREATE / DROP / ALTER DATABASE LINK, recorded rather than carried out.

        Nothing can follow a link here, so none of these three can do what it
        says. They are still worth answering: a script full of useful DDL should
        not stop at one of them, and the link is real information about the
        application's shape -- kept in the catalog, where USER_DB_LINKS reads it
        and a backend that can follow links would find what it needs.
        """
        if self.plsql is None:
            # An engine on its own, with no interpreter to hold a catalog --
            # which is how tests seed tables. Nothing to record into, and
            # nothing that would read it.
            self.last_sql = self.last_sql
            self.rowcount = 0
            return None
        catalog = self.plsql.catalog
        if action == "drop":
            catalog.drop_link(link.name)
            self.rowcount = 0
            return None

        user, service = link.user, link.service
        if action == "alter":
            # ALTER changes the clauses it names and leaves the others, so what
            # is already on record fills the gaps. Taking the statement at face
            # value erased the user and the service of any link that was altered
            # for the other one.
            for name, was_user, was_host in catalog.links():
                if name == link.name:
                    user = user if user is not None else was_user
                    service = service if service is not None else was_host
                    break
        catalog.record_link(link.name, user, service)
        if action == "create":
            self.plsql.report(
                "database link %s recorded; this runtime has no remote"
                " database, so references through it read the local table"
                % link.name)
        self.rowcount = 0
        return None

    def without_links(self, sql):
        """`sql` with every ``@link`` dropped, reporting each one once.

        Called from both routes into the database. A cursor FOR loop does not
        go through execute() -- the interpreter prepares its query and hands it
        to open_cursor, which talks to the driver directly -- so a statement
        that worked as a standalone SELECT still failed on "@" inside a FOR.
        """
        stripped, links = db_links.strip(sql)
        for link in links:
            self._note_link_ignored(link)
        return stripped

    def _note_link_ignored(self, link):
        """Say once that a reference through this link was read locally.

        Once per link per session: a form or a script can name the same link in
        fifty statements, and fifty identical notes would bury everything else.
        Saying it at all matters -- a query answered from a local table when it
        asked for a remote one is the kind of substitution that has to be
        visible.
        """
        if link in self._links_noted or self.plsql is None:
            return
        self._links_noted.add(link)
        # Whether the link was ever declared changes what is true to say. A
        # script that creates its links says one thing; a script that references
        # a link it never created -- because the CREATE lives in some other file
        # -- must not be told the link is on record when it is not.
        try:
            known = any(row[0] == link for row in self.plsql.catalog.links())
        except Exception:
            known = False
        if known:
            self.plsql.report(
                "@%s ignored: read as the local table. The link itself is on"
                " record in USER_DB_LINKS." % link)
        else:
            self.plsql.report(
                "@%s ignored: read as the local table. No link of that name was"
                " declared in this session." % link)

    def _table_ddl(self, table):
        """The CREATE TABLE the engine holds for this table, or None."""
        return self.adapter.table_ddl(self, table)

    def _table_column_names(self, table):
        """The table's columns in order, for the copy a rebuild makes."""
        return self.adapter.table_column_names_ordered(self, table)

    def _table_extras(self, table):
        """Indexes and triggers on this table -- dropped before a rebuild
        and put back afterwards."""
        return self.adapter.table_extras(self, table)

    def _check_modify_columns(self, table, changes):
        """Every column the statement names has to be there.

        Asked before anything is changed, and asked the same way for both
        engines: one of them would otherwise have refused with a Binder Error
        naming its own internals, and the other only after a table had been
        staged. ORA-00904 is what Oracle says.
        """
        known = self.table_columns(table)
        if not known:
            return                         # unknown table: let the engine say so
        missing = [c.column for c in changes if c.column.upper() not in known]
        if missing:
            raise errors.PlsqlError(
                904, "invalid identifier: %s has no column %s"
                     % (table, ", ".join(missing)))

    # What DuckDB says when it will not alter a column in place. Not an error
    # in the statement -- Oracle does all of these -- so it is a reason to
    # rebuild rather than a reason to stop.
    _DUCKDB_WONT = ("has a check constraint", "entries that depend on it",
                    "cannot alter entry")

    def _duckdb_alter_columns(self, table, changes, internal):
        """Make the change with the engine's own ALTER COLUMN.  True if
        that worked.

        Named for DuckDB because it landed first; Postgres uses this
        path too (both set ``supports_native_alter_column``).  The
        rename isn't worth the churn; the method is called only from
        ``_execute_alter_modify``.

        Cheaper than a rebuild and the ordinary case, but either
        engine declines more than Oracle does -- DuckDB will not
        retype a column a CHECK mentions, for one -- and those
        refusals come back False so the rebuild can do it.
        """
        extras = self._table_extras(table)
        # Drop every index that's on the table before the ALTER; the
        # ALTER otherwise fails against the index's view of the column
        # shape.  The DROP has to carry the table's schema qualifier
        # when there is one -- the index lives in the table's schema,
        # and a bare ``DROP INDEX "x"`` searches search_path only,
        # which doesn't include a user schema by default on Postgres
        # or DuckDB.  Oracle imports with ``"OWNER"."TBL"`` need this
        # or the whole MODIFY cascade falls over.
        schema_prefix, _, _ = table.rpartition(".")

        def qualified(index_name):
            if schema_prefix:
                return '%s."%s"' % (schema_prefix, index_name)
            return '"%s"' % index_name

        for name, _ in extras:
            self.execute('DROP INDEX %s' % qualified(name), internal=internal)
        try:
            for statement in alter_modify.duckdb_statements(table, changes):
                self.execute(statement, internal=internal)
        except errors.PlsqlError as exc:
            if any(word in str(exc).lower() for word in self._DUCKDB_WONT):
                return False
            raise self._modify_failure(exc, table, None) from None
        finally:
            # Put them back whether the change went through or not: an ALTER
            # that failed must not also cost the table its indexes. The rebuild
            # reads them again for itself, so this is not doing its work twice.
            for _, ddl in extras:
                self.execute(ddl.rstrip().rstrip(";"), internal=internal)
        return True

    _MODIFY_LOB_STORAGE = re.compile(
        r"\s*ALTER\s+TABLE\s+\S+\s+MODIFY\s+LOB\s*\(", re.IGNORECASE)

    def _execute_alter_modify(self, sql, internal):
        """Oracle's ALTER TABLE ... MODIFY, as each engine can express it.

        DuckDB has ALTER COLUMN, which covers most of it. SQLite has no form of
        ALTER TABLE that changes a column at all, and DuckDB refuses some that
        Oracle allows, so both fall back on the same thing: rebuild the table
        from its own stored DDL, copy the rows over and put it back. That is
        SQLite's own prescribed procedure for this, and the only way to make a
        DEFAULT added after the fact apply to the inserts that follow.
        """
        if self._MODIFY_LOB_STORAGE.match(sql):
            # MODIFY LOB (col) (CACHE ...): where the LOB's bytes live -- the
            # physical layout the LOB clause of a CREATE TABLE is stripped for
            # (_strip_lob_clauses), here a statement of its own; the column is unchanged
            self.rowcount = 0
            return None
        try:
            parsed = alter_modify.parse(sql)
        except alter_modify.Unsupported as exc:
            raise errors.PlsqlError(1735, "invalid ALTER TABLE option: %s" % exc) \
                from None
        table, changes = parsed
        self._check_modify_columns(table, changes)

        # Some engines can carry the MODIFY with a native ALTER COLUMN
        # (DuckDB). Try that first when the adapter says the engine
        # supports it; fall back to the rebuild when the engine refuses
        # (a CHECK constraint on the column, most often) or when the
        # adapter has no such path.
        if self.adapter.supports_native_alter_column \
                and self._duckdb_alter_columns(table, changes, internal):
            self.last_sql = sql
            self.rowcount = 0
            return None

        existing = self._table_ddl(table)
        if existing is None:
            raise errors.PlsqlError(
                -942, "table or view does not exist: %s" % table)
        try:
            rebuilt = alter_modify.amend_create(existing, changes)
        except alter_modify.Unsupported as exc:
            raise errors.PlsqlError(-1735, "invalid ALTER TABLE option: %s" % exc) \
                from None
        self._rebuild_table(table, rebuilt, internal)
        self.last_sql = sql
        self.rowcount = 0
        return None

    def _rebuild_table(self, table, rebuilt, internal, failure=None):
        """Put ``table`` back as the CREATE TABLE ``rebuilt`` says, its rows,
        indexes and triggers with it -- SQLite's own procedure for a change its
        ALTER TABLE has no form for.  Foreign keys are off for the swap, as that
        procedure has them: with them on, dropping the old copy of a table
        other rows refer to is refused (a MODIFY of any parent table failed).
        ``failure(exc)``, when given, says what a failed copy means."""
        fk_off = False
        if self.adapter.name == "sqlite":
            # SQLite takes the pragma only between transactions -- and DDL
            # commits what came before it in Oracle too
            if getattr(self.connection, "in_transaction", False):
                self.commit()
        if self.adapter.name == "sqlite" and not getattr(self.connection, "in_transaction", True):
            try:
                self.connection.execute("PRAGMA foreign_keys = OFF")
                fk_off = True
            except Exception:
                fk_off = False
        try:
            self._rebuild_table_swap(table, rebuilt, internal, failure)
        finally:
            if fk_off:
                self.connection.execute("PRAGMA foreign_keys = ON")

    def _rebuild_table_swap(self, table, rebuilt, internal, failure):
        schema_prefix, _, bare_raw = table.rpartition(".")
        bare = bare_raw.replace('"', "")
        # The temp table has to live in the same schema as the real one,
        # or SQLite's ALTER TABLE RENAME (below) can't move a rebuilt
        # ``main.foo__sqlingpl_rebuild`` back to ``stocks.foo``.
        prefix = (schema_prefix + ".") if schema_prefix else ""
        temp_bare = "%s__sqlingpl_rebuild" % bare
        temp_qualified = '%s"%s"' % (prefix, temp_bare)
        original_qualified = ('%s"%s"' % (prefix, bare))
        extras = self._table_extras(table)
        names = self._table_column_names(table)
        columns = ", ".join('"%s"' % name.replace('"', '""') for name in names)

        staged = re.sub(r'(^\s*CREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE\s+)'
                        r'(?:IF\s+NOT\s+EXISTS\s+)?'
                        r'(?:(?:"[^"]+"|[A-Za-z_][\w$#]*)\s*\.\s*)?'
                        r'(?:"[^"]+"|[A-Za-z_][\w$#]*)',
                        lambda m: '%s%s' % (m.group(1), temp_qualified),
                        rebuilt, count=1, flags=re.I)
        original_dropped = False
        try:
            self.execute('DROP TABLE IF EXISTS %s' % temp_qualified,
                         internal=internal)
            self.execute(staged, internal=internal)
            # the rows move with their keys: a GENERATED ALWAYS identity column
            # is copied, not refused (ALTER TABLE ... MODIFY (pk NOT NULL) was
            # ORA-32795 on such a table) -- Oracle keeps them the same way
            self._copying_rows = True
            try:
                self.execute('INSERT INTO %s (%s) SELECT %s FROM %s'
                             % (temp_qualified, columns, columns,
                                original_qualified), internal=internal)
            finally:
                self._copying_rows = False
            self.execute('DROP TABLE %s' % original_qualified, internal=internal)
            original_dropped = True
            # SQLite's ALTER TABLE ... RENAME TO takes a bare new name;
            # the schema is inherited from the qualified LHS.
            self._rename_rebuilt(temp_qualified, bare, internal)
            original_dropped = False
            for _, ddl in extras:
                # SQLite's sqlite_master strips the schema qualifier
                # from the stored form of index / trigger DDL, so a
                # rebuild that pulls those back out gets a bare
                # ``CREATE INDEX foo ON tbl (col)`` even when the
                # original was ``CREATE INDEX stocks.foo ...``.  Put the
                # qualifier back on the index name so the extras land
                # in the same schema as the table they belong to.
                text = ddl.rstrip().rstrip(";")
                if prefix:
                    text = re.sub(
                        r'(^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+)'
                        r'(?:(?:"[^"]+"|[A-Za-z_][\w$#]*)\s*\.\s*)?'
                        r'("[^"]+"|[A-Za-z_][\w$#]*)',
                        r'\g<1>' + prefix + r'\g<2>',
                        text, count=1, flags=re.I)
                    text = re.sub(
                        r'(^\s*CREATE\s+TRIGGER\s+)'
                        r'(?:(?:"[^"]+"|[A-Za-z_][\w$#]*)\s*\.\s*)?'
                        r'("[^"]+"|[A-Za-z_][\w$#]*)',
                        r'\g<1>' + prefix + r'\g<2>',
                        text, count=1, flags=re.I)
                self.execute(text, internal=internal)
        except errors.PlsqlError as exc:
            if original_dropped:
                # The original is gone and the rebuilt copy holds the only
                # rows there are: put it back under the table's own name
                # rather than dropping it too.  (That drop is how a MODIFY
                # whose rename failed lost the whole table.)
                try:
                    self._rename_rebuilt(temp_qualified, bare, True)
                except Exception:
                    pass
            else:
                try:
                    self.connection.execute('DROP TABLE IF EXISTS %s'
                                            % temp_qualified)
                except Exception:
                    pass
            if failure is not None:
                mapped = failure(exc)
                if mapped is not None:
                    raise mapped from None
            raise self._modify_failure(exc, table, temp_bare) from None
        bare_key = bare.replace('"', "").upper()
        for key in [k for k in self._column_cache
                    if k.rpartition(".")[2] == bare_key]:
            del self._column_cache[key]

    def add_check_by_rebuild(self, table, name, condition):
        """ALTER TABLE ... ADD CONSTRAINT name CHECK (condition) on SQLite, which
        cannot add one to a table that exists: the table rebuilt with it, so it
        is enforced.  A row already breaking it is ORA-02293, as in Oracle."""
        from .ddl_order import _body_span
        from .merge import _Text
        existing = self._table_ddl(table)
        span = _body_span(_Text(existing)) if existing else None
        if span is None:
            return False
        end = span[1]                                  # the body's closing bracket
        clause = "CONSTRAINT %s CHECK (%s)" % (name, condition) if name else "CHECK (%s)" % condition
        rebuilt = existing[:end].rstrip() + ", " + clause + existing[end:]

        def failure(exc):
            if "CHECK" in str(exc).upper():
                return errors.PlsqlError(-2293, "cannot validate (%s) - check constraint violated"
                                         % (name or "CHECK").upper())
            return None
        self._rebuild_table(table, rebuilt, False, failure)
        return True

    def drop_check_by_rebuild(self, table, name):
        """ALTER TABLE ... DROP CONSTRAINT name, for a CHECK SQLite holds in the
        table's own DDL: the table rebuilt without it.  False when the table
        has no constraint of that name there."""
        from .ddl_order import _body_span, _pieces
        from .merge import _Text
        existing = self._table_ddl(table)
        text = _Text(existing) if existing else None
        span = _body_span(text) if existing else None
        if span is None:
            return False
        start, end = span
        pieces = [existing[a:b] for a, b in _pieces(text, start + 1, end)]
        wanted = re.compile(r'^\s*CONSTRAINT\s+"?%s"?\s+CHECK\b' % re.escape(name), re.IGNORECASE)
        kept = [p for p in pieces if not wanted.match(p)]
        if len(kept) == len(pieces):
            return False
        rebuilt = existing[:start + 1] + ",".join(kept) + existing[end:]
        self._rebuild_table(table, rebuilt, False)
        return True

    def _rename_rebuilt(self, temp_qualified, bare, internal):
        """Move a rebuilt table into its own name.

        Since SQLite 3.26, ALTER TABLE ... RENAME re-checks every view and
        trigger in the schema and refuses if any one of them names
        something missing -- "error in view X: no such table".  A schema
        loaded from an export is full of views over schemas that were not
        loaded (STOCKS's over ACCTS), so every MODIFY in it failed at the
        rename.  The rename here is a pure name swap that no view needs
        rewriting for, which is exactly what legacy_alter_table does.
        """
        legacy = self.adapter.name == "sqlite"
        if legacy:
            try:
                self.connection.execute("PRAGMA legacy_alter_table = ON")
            except Exception:
                legacy = False
        # Not the user's RENAME: a swap the rename hook in execute must let by.
        self.rename_bypass = True
        try:
            self.execute('ALTER TABLE %s RENAME TO "%s"'
                         % (temp_qualified, bare), internal=internal)
        finally:
            self.rename_bypass = False
            if legacy:
                try:
                    self.connection.execute("PRAGMA legacy_alter_table = OFF")
                except Exception:
                    pass

    @staticmethod
    def _modify_failure(exc, table, temporary):
        """A rebuild's failure, reported as the change the user asked for.

        Two things to hide: the working table's name, which is ours and means
        nothing to anyone, and the fact that the NOT NULL was rejected by an
        INSERT rather than by the ALTER. Oracle has a number for that last one
        -- ORA-02296, the column holds nulls -- and it is the reason a NOT NULL
        cannot be added, so it is worth saying properly.
        """
        text = getattr(exc, "message", None) or str(exc)
        if "NOT NULL" in text.upper():
            return errors.PlsqlError(
                -2296, "cannot enable NOT NULL on %s -- the column holds nulls"
                       % table)
        if temporary:
            text = text.replace(temporary, table)
        code = getattr(exc, "code", None)
        return errors.PlsqlError(code if isinstance(code, int) and code < 0 else -1735, text)

    _OWNED_VIEW = re.compile(
        r"\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NO)?FORCE\s+|(?:NON)?EDITIONABLE\s+)*"
        r"VIEW\s+\"?([A-Za-z_][\w$#]*)\"?\s*\.", re.IGNORECASE)

    def _in_view_owner_schema(self, sql, run):
        """``CREATE VIEW PURCH.X_V AS SELECT ... FROM tblvouchers`` on Postgres.

        Oracle reads the view's unqualified names in the view owner's schema;
        Postgres reads them along the session's search_path, and binds them
        when the view is created -- so an export's owner-qualified view over
        its own tables failed with "relation does not exist" unless the
        session happened to be in that schema.  The owner's schema goes first
        on the path for the one statement.  SET is transactional: if the
        CREATE fails inside a transaction, the rollback that follows restores
        the path as well."""
        m = self._OWNED_VIEW.match(sql)
        if m is None or self.adapter.name not in ("postgres", "pglite"):
            return run()
        owner = m.group(1).lower()
        try:
            path = self.connection.execute("SHOW search_path").fetchone()[0]
        except Exception:
            return run()
        rest = [p.strip() for p in path.split(",")
                if p.strip() and p.strip().strip('"').lower() != owner]
        if path.split(",")[0].strip().strip('"').lower() == owner:
            return run()
        self.connection.execute("SET search_path = %s" % ", ".join(['"%s"' % owner] + rest))
        try:
            return run()
        finally:
            try:
                self.connection.execute("SET search_path = %s" % path)
            except Exception:
                pass

    # Oracle keeps indexes in a namespace of their own, so an index may share its
    # table's name -- CREATE UNIQUE INDEX cli_prod ON cli_prod(cp_id), in a 1992
    # install script.  SQLite and Postgres put indexes beside tables, and refused it
    # ("there is already a table named cli_prod"), losing the uniqueness rule.  Such
    # an index is made as <name>_IDX, and DROP INDEX <name> finds it there.
    _SAME_NAME_INDEX = re.compile(
        r'^(\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:[\w$#]+\s*\.\s*)?)([\w$#]+)(\s+ON\s+(?:[\w$#]+\s*\.\s*)?)([\w$#]+)(\s*\()',
        re.IGNORECASE)
    _DROP_INDEX = re.compile(r'^\s*DROP\s+INDEX\s+(?:IF\s+EXISTS\s+)?(?:[\w$#]+\s*\.\s*)?([\w$#]+)\s*;?\s*$',
                             re.IGNORECASE)

    def _index_namespace(self, sql):
        if self.adapter.name not in ("sqlite", "postgres", "pglite"):
            return sql
        m = self._SAME_NAME_INDEX.match(sql)
        if m and m.group(2).upper() == m.group(4).upper():
            return sql[:m.start(2)] + m.group(2) + "_IDX" + sql[m.end(2):]
        return sql

    def execute(self, sql, params=None, fetch=False, internal=False,
                dry_run=False):
        if not internal:
            sql = self._index_namespace(sql)
            dropped = self._DROP_INDEX.match(sql) \
                if self.adapter.name in ("sqlite", "postgres", "pglite") else None
            if dropped is not None and not dry_run:
                try:
                    return self._execute(sql, params, fetch, internal, dry_run)
                except errors.PlsqlError as exc:
                    if "no such index" not in str(exc).lower() and "does not exist" not in str(exc).lower():
                        raise
                    renamed = sql[:dropped.start(1)] + dropped.group(1) + "_IDX" + sql[dropped.end(1):]
                    try:
                        return self._execute(renamed, params, fetch, internal, dry_run)
                    except errors.PlsqlError:
                        raise exc from None
        if not internal and not dry_run and not params and self.adapter.name == "sqlite":
            ctas = _CTAS.match(sql)
            if ctas is not None:
                handled, result = self._create_table_as_select(ctas)
                if handled:
                    return result
        if not internal and not dry_run and sql[:40].lstrip()[:6].upper() == "CREATE" \
                and self.adapter.name in ("postgres", "pglite"):
            if self._OWNED_VIEW.match(sql):
                return self._in_view_owner_schema(
                    sql, lambda: self._execute(sql, params, fetch, internal, dry_run))
            if _CREATE_INDEX.match(sql):
                return self._index_or_its_columns(sql, params, fetch)
        return self._execute(sql, params, fetch, internal, dry_run)

    def _create_table_as_select(self, match):
        """``CREATE TABLE t AS SELECT ...`` on SQLite, with Oracle's column types.

        SQLite builds a CTAS table from each value's storage class alone --
        VARCHAR2(40) comes back TEXT, which the dictionary reads as CLOB, and
        DATE and NUMBER(6) both come back NUM. So the SELECT is looked at
        first, as a temporary view: a column that is a column keeps its
        declared type there, as it does in any view. A computed one takes
        NUMBER or VARCHAR2(4000) from what it holds. The table is then created
        with those types and filled, each step by the usual route.

        ``(False, None)`` when the statement is not one this can read; the
        caller runs it as it stands.
        """
        name, names, select = match.group(1), match.group(2), match.group(3)
        try:
            rewritten = self.execute(select, dry_run=True)
        except errors.PlsqlError:
            return False, None
        if not isinstance(rewritten, str) or not rewritten.strip():
            return False, None
        probe = "sqlingpl_ctas_probe"
        conn = self.connection
        try:
            conn.execute('DROP VIEW IF EXISTS temp."%s"' % probe)
            conn.execute('CREATE TEMP VIEW "%s" AS %s' % (probe, rewritten))
            info = conn.execute('PRAGMA temp.table_info("%s")' % probe).fetchall()
            columns = []
            for _cid, column, declared, *_ in info:
                declared = (declared or "").strip()
                if not declared:
                    quoted = column.replace('"', '""')
                    seen = conn.execute(
                        'SELECT typeof("%s"), "%s" FROM temp."%s" WHERE "%s" IS NOT NULL LIMIT 20'
                        % (quoted, quoted, probe, quoted)).fetchall()
                    kinds = {k for k, _ in seen}
                    if kinds and kinds <= {"integer", "real"}:
                        declared = "NUMBER"
                    elif kinds == {"blob"}:
                        declared = "BLOB"
                    elif seen and all(_ISO_DATE.match(str(v)) for _, v in seen):
                        # a date is held as its ISO text: SYSDATE, ADD_MONTHS(...)
                        declared = "DATE"
                    else:
                        declared = "VARCHAR2(4000)"
                columns.append([column, declared])
        except Exception:
            return False, None
        finally:
            try:
                conn.execute('DROP VIEW IF EXISTS temp."%s"' % probe)
            except Exception:
                pass
        if names:
            listed = [n.strip() for n in names.split(",") if n.strip()]
            if len(listed) != len(columns):
                raise errors.PlsqlError(-1730, "invalid number of column names specified")
            for column, given in zip(columns, listed):
                column[0] = given.strip('"') if given.startswith('"') else given
        def ident(text):
            return text if re.match(r"^[A-Za-z_][\w$#]*$", text) else '"%s"' % text.replace('"', '""')
        self.execute("CREATE TABLE %s (%s)" % (
            name, ", ".join("%s %s" % (ident(c), t) for c, t in columns)))
        return True, self.execute("INSERT INTO %s SELECT * FROM (%s)" % (name, select))

    _INDEX_PARTS = re.compile(
        r"(\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:\"[^\"]+\"|[\w$#.]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?"
        r"\s+ON\s+)((?:\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?)\s*\(",
        re.IGNORECASE)
    _PLAIN_KEY = re.compile(r'^\s*(?:"[^"]+"|[A-Za-z_][\w$#]*)(?:\s+(?:ASC|DESC))?\s*$', re.IGNORECASE)
    # Postgres's refusals of an index expression: a function it cannot
    # prove IMMUTABLE (TO_DATE, TO_CHAR, anything date-format driven), or
    # an expression that comes out of the rewrites as something its index
    # grammar will not take.
    _UNINDEXABLE = re.compile(r"IMMUTABLE|syntax error|cannot be used|index expression",
                              re.IGNORECASE)

    def _index_or_its_columns(self, sql, params, fetch):
        """A function-based index Postgres will not build is built on the
        columns its expressions read.

        ``TO_DATE(TO_CHAR(effective_date, 'YYYY-MM-DD'), 'YYYY-MM-DD')`` is
        Oracle's way of indexing a date by its day; Postgres refuses it (the
        conversions depend on settings, so are not IMMUTABLE), and with it
        went the only index the column had.  On the column itself the index
        still serves every lookup that names the column, and a range on it
        serves the by-day ones.  A UNIQUE index stays UNIQUE: unique values
        of the expression mean unique values of the column, so no row the
        original allowed is refused -- the rule is looser, and the note says
        so.  DDL has committed by now, so the failed attempt aborts nothing.
        """
        try:
            return self._execute(sql, params, fetch)
        except errors.PlsqlError as exc:
            if "cannot create index on relation" in str(exc):
                # A materialized view is made as a plain view here, and
                # Postgres indexes no view; the view reads its tables' indexes.
                m = self._INDEX_PARTS.match(sql)
                if self.plsql is not None and m is not None:
                    self.plsql.report("-- NOTE: index on %s skipped: it is a view here "
                                      "(a materialized view is made as a view)."
                                      % m.group(2).replace('"', ""))
                return None
            if not self._UNINDEXABLE.search(str(exc)):
                raise
            fallback = self._index_on_columns(sql)
            if fallback is None:
                raise
            try:
                result = self._execute(fallback[0], params, fetch)
            except errors.PlsqlError:
                raise exc
            if self.plsql is not None:
                self.plsql.report(
                    "-- NOTE: index built on %s: Postgres cannot index %s%s."
                    % (", ".join(fallback[1]), "; ".join(fallback[2]),
                       " (still UNIQUE, on the column -- a looser rule)" if fallback[3] else ""))
            return result

    def _index_on_columns(self, sql):
        """(CREATE INDEX on the columns the expressions read, [columns],
        [expressions], unique) -- or None when an expression names no
        column of the table."""
        m = self._INDEX_PARTS.match(sql)
        if m is None:
            return None
        inner, close = _balanced(sql, m.end() - 1)
        if inner is None:
            return None
        table = [p.strip().strip('"').lower() for p in re.split(r"\s*\.\s*", m.group(2))]
        schema, name = (table[0], table[1]) if len(table) == 2 else (None, table[0])
        try:
            rows = self.connection.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = %s "
                "AND table_schema = COALESCE(%s, current_schema()) ORDER BY ordinal_position",
                [name, schema]).fetchall()
        except Exception:
            return None
        columns = {r[0].lower(): r[0] for r in rows}
        keys, expressions = [], []
        for key in _split_arguments(inner):
            if self._PLAIN_KEY.match(key):
                found = [key.strip()]
            else:
                expressions.append(re.sub(r"\s+", " ", key.strip()))
                code = re.sub(r"'(?:[^']|'')*'", "''", key)
                found = [w for w in re.findall(r'"[^"]+"|(?<![\w$#.])[A-Za-z_][\w$#]*(?!\s*\()', code)
                         if w.strip('"').lower() in columns]
            for f in found:
                bare = re.sub(r"(?i)\s+(ASC|DESC)$", "", f).strip('"').lower()
                if bare not in [k.strip('"').lower() for k in keys]:
                    keys.append(f if not f.startswith('"') else f)
        if not expressions or not any(
                re.sub(r"(?i)\s+(ASC|DESC)$", "", k).strip('"').lower() in columns for k in keys):
            return None
        unique = bool(re.match(r"\s*CREATE\s+UNIQUE", sql, re.IGNORECASE))
        rebuilt = sql[:m.end()] + ", ".join(keys) + sql[close - 1:]
        shown = [re.sub(r"(?i)\s+(ASC|DESC)$", "", k).strip('"').upper() for k in keys]
        return rebuilt, shown, expressions, unique

    def _execute(self, sql, params=None, fetch=False, internal=False,
                 dry_run=False):
        """Run one statement.  Returns a QueryResult when ``fetch`` is set.

        ``internal`` marks housekeeping the user did not ask for -- creating
        the program catalog, for instance.  Such statements must not start or
        commit a transaction: a user's pending INSERT being committed because
        the interpreter happened to create a bookkeeping table would be a
        silent and very confusing data change.

        ``dry_run=True`` is the "show me the backend SQL" switch: every
        rewrite still runs, but the finished SQL is returned instead of
        handed to the adapter.  CLI ``--rewrite`` uses this.  Catalog-
        aware preprocessing (DB-link resolution, object-table expansion)
        is skipped because it needs real schema state the dry run does
        not have.
        """
        source = self._prepared_from.get(sql)
        if self.adapter.native_oracle and not dry_run:
            # Everything between here and the execution is translation: Oracle
            # SQL carried onto a database that does not speak it. Against
            # Oracle it would translate the dialect into itself, and the
            # recovery around the execution -- savepoint emulation, schema
            # auto-creation, views parked because SQLite refuses to drop a
            # table one reads -- is for backends that lack what Oracle does
            # natively. The statement goes as written.
            return self._execute_native(sql, params, fetch=fetch,
                                        internal=internal, source=source)
        # Oracle's FROM is optional in DELETE (``DELETE purch.locks WHERE
        # ...``, as Forms code writes it); every engine here requires it.
        if sql[:12].lstrip()[:6].upper() == "DELETE":
            sql = _DELETE_WITHOUT_FROM.sub(r"\1 FROM ", sql, count=1)
        if not internal:
            sql = self.rewrite_object_references(sql)
        sql = oracle_dml_forms(sql)
        sql = rewrite_conversion_errors(sql, self.adapter.name)
        sql = rewrite_select_unique(sql)
        if self.adapter.name == "sqlite" \
                and sql[:12].lstrip()[:6].upper() in ("UPDATE", "DELETE"):
            sql = _DML_ALIAS.sub(r"\1 AS \2", sql, count=1)
        # Database links: the statement that declares one is recorded and does
        # nothing, and a reference through one is read as the local table. Both
        # before everything below, which would otherwise be handed an "@" that
        # no engine's grammar has a place for.
        if not internal and not dry_run:
            declared = db_links.statement(sql)
            if declared is not None:
                return self._execute_database_link(*declared)
            sql = self.without_links(sql)
            # ``CREATE {GLOBAL|PRIVATE} TEMPORARY TABLE ...`` arriving
            # here (via EXECUTE IMMEDIATE or any other direct route)
            # bypassed the Python parser, so strip the GLOBAL /
            # PRIVATE keyword pair and register the commit policy on
            # the catalog ourselves.  Without this, SQLite sees a
            # ``PRIVATE`` keyword it doesn't know and raises.
            sql = self._handle_execute_immediate_temporary_table(sql)
            # ``ALTER SESSION SET CURRENT_SCHEMA = X`` on SQLite moves
            # the owner column in the dictionary but not the storage:
            # a bare ``CREATE TABLE t`` still lands in ``main`` because
            # SQLite has no search_path.  When X is already an attached
            # database (the ``CREATE USER X`` path auto-attaches
            # X.db), prefix the bare name so the DDL routes to that
            # attached file the way an explicit ``X.t`` would -- the
            # closest honest emulation of Oracle's CURRENT_SCHEMA
            # here.  Postgres has search_path and does not need this.
            sql = self._apply_current_schema_to_bare_ddl(sql)

        # An object table, expanded into the plain table its attributes
        # describe. Before the type rewriting below, so the columns it
        # produces go through it like any others.
        if not internal and not dry_run:
            # The interpreter's own bookkeeping never names a schema-level
            # type, and keeping these off that path saves a lookup per
            # statement as well as the recursion it used to cause.
            original = sql
            sql = self._record_object_columns(self._expand_object_table(sql))
            # Kept, so a later session knows the table's object columns too.
            if sql is not original and self.plsql is not None:
                created = self._CREATE_TABLE.match(sql)
                if created is not None:
                    try:
                        self.plsql.catalog.record_object_table(
                            self._object_table_key(created.group(1)), original)
                    except Exception:
                        pass
            elif self.plsql is not None and self.plsql.object_columns:
                dropped = self._DROP_TABLE_HEAD.match(sql)
                if dropped is not None:
                    key = self._object_table_key(dropped.group("name"))
                    for name in {key, key.rpartition(".")[2]}:
                        self.plsql.object_columns.pop(name, None)
                    try:
                        self.plsql.catalog.forget_object_table(key)
                    except Exception:
                        pass
            # Flatten object / varray / MDSYS.* column types to CLOB
            # as the fallback for shapes that didn't match a recorded
            # type above -- varrays, nested tables, MDSYS spatials.
            # Data for those still lands as NULL via
            # rewrite_object_constructors; flattened columns take the
            # dedicated INSERT expansion below.
            sql = self.rewrite_unknown_column_types(sql)
            # ORGANIZATION EXTERNAL -- Oracle's "table is backed by a
            # CSV" clause.  Handled as a two-step: strip the clause,
            # recurse to create the plain table, then populate it from
            # LOCATION's file(s).  Done once at CREATE TABLE time, not
            # on every SELECT the way Oracle does it: sqlingpl's demo
            # scope doesn't need the reread hook and the eager shape
            # keeps the load traceable.
            if _ORGANIZATION_EXTERNAL_HEAD.search(sql):
                create_match = self._CREATE_TABLE.match(sql)
                if create_match is not None:
                    stripped, external_config = (
                        self._extract_organization_external(sql))
                    if external_config is not None:
                        table_name = create_match.group(1).strip('"')
                        result = self.execute(stripped, params=params,
                                              fetch=fetch, internal=internal,
                                              dry_run=dry_run)
                        self._populate_external_table(table_name,
                                                      external_config)
                        return result
            self._check_object_columns(sql)
        # Oracle's two-argument REPLACE, applied here as well as in prepare():
        # a query fed straight to engine.execute -- the sandbox runner does
        # this for report queries -- skips prepare's bind pass and would
        # otherwise miss the rewrite. Called on every statement, function-name
        # aware, so a REPLACE inside a CREATE TABLE default or a view body is
        # covered too.
        sql = rewrite_replace_two_arg(sql)
        if self.adapter.name == "duckdb":
            sql = rewrite_pad_for_duckdb(sql)
        if self.adapter.name in ("duckdb", "postgres", "pglite", "mariadb"):
            sql = rewrite_regexp_replace(sql, self.adapter.name)
        # Oracle accepts almost any identifier as a table alias without
        # quotes; SQLite reserves some of the same words.  ``FROM
        # some_table inner WHERE ...`` reads as ``FROM some_table
        # INNER JOIN ...`` and errors with "incomplete input".
        # Detect reserved-word aliases in FROM / JOIN positions and
        # quote them + every ``<alias>.`` reference in the statement.
        sql = _quote_reserved_aliases(sql)
        # Oracle-export quotes on plain uppercase identifiers -- strip them
        # for engines that fold to lowercase.  Applied here rather than in
        # rewrite_ddl_types because the quoted names also appear in DML that
        # references the tables (``INSERT INTO "EMP"``, ``SELECT * FROM
        # "EMP"``), not only in the CREATE.
        sql = self.strip_export_quotes(sql)
        # UTL_RAW.CAST_TO_RAW(x) -> utl_raw_cast_to_raw(x): Oracle's
        # dot-notation call for a supplied-package function.  No backend
        # here parses the dot form, so turn it into a plain function the
        # adapter's _install_functions registered under the system
        # schema.  Common in export dumps that store JSON / XML in BLOB
        # columns.  Extend the alt list here as the suite picks up more.
        sql = _sub_outside_quotes(_UTL_RAW_CAST_TO_RAW,
                                   "utl_raw_cast_to_raw(", sql)
        # NVL / NVL2 -> COALESCE / CASE.  Standard SQL under every supported
        # engine, and avoids the type-unification quirk that made a Postgres
        # SQL function definition too narrow (see PostgresAdapter._install_functions).
        sql = rewrite_nvl(sql)
        # DECODE -> CASE.  Same reason: universal, and dodges the Postgres
        # bytea-decoding function of the same name.
        sql = rewrite_decode(sql)
        # FETCH FIRST n ROWS ONLY / OFFSET n ROWS -> LIMIT n / OFFSET n.
        # SQL:2008 vs. LIMIT: universal rewrite so SQLite (which lacks the
        # FETCH form) works and the other engines see equivalent SQL.
        sql = rewrite_fetch_first(sql, self.adapter.bare_offset_needs_limit)
        # SELECT ... FOR UPDATE [OF cols] [NOWAIT | WAIT n | SKIP LOCKED]
        # stripped off the tail -- see strip_for_update for why.
        sql = strip_for_update(sql)
        # Oracle q-strings ``q'[...]'`` -> standard ``'...'`` -- neither
        # engine underneath knows the form.  Universal rewrite because
        # the shape is unambiguous and valid everywhere once converted.
        sql = rewrite_q_strings(sql)
        sql = rewrite_oracle_literals(sql, self.adapter.name)
        sql = self.route_temp_views(sql)
        sql = self.route_session_temp(sql)
        # ``DATE '2024-01-15'`` / ``TIMESTAMP '2024-01-15 10:00:00'`` on an
        # engine that doesn't know the typed-literal grammar (SQLite):
        # drop the keyword and keep the ISO string, which the engine (and
        # our date UDFs on top of it) read as the same instant.
        if not self.adapter.supports_typed_datetime_literal:
            sql = strip_date_literal_keyword(sql)
        # || chains -> CONCAT() for Oracle-null semantics.  Every supported
        # engine's CONCAT ignores NULL and coerces to text.
        sql = rewrite_string_concat(sql)
        sql = rewrite_minus(sql)
        sql = rewrite_empty_lobs(sql, self.adapter.name)
        if self.adapter.name not in ("postgres", "pglite"):
            sql = rewrite_parenthesized_set_operand(sql)
        # TO_DATE -> TO_TIMESTAMP::TIMESTAMP on engines whose native DATE
        # drops the time component.  Skipped where the engine's own TO_DATE
        # already keeps time (SQLite / DuckDB registered helpers).
        if self.adapter.needs_date_to_timestamp:
            sql = rewrite_to_date_to_timestamp(sql)
            sql = rewrite_to_char_masks(sql)
        if self.adapter.needs_jsonpath_rewrite:
            # col->>'$.a.b' shorthand -> Postgres jsonb operators.
            sql = rewrite_oracle_jsonpath(sql)
        # Oracle SQL/JSON members -- JSON_VALUE / JSON_QUERY / JSON_EXISTS
        # / JSON_OBJECT / JSON_ARRAY / aggregates / IS JSON -- translated
        # to the backend's JSON surface (json_* on SQLite + DuckDB,
        # jsonb_* on Postgres).
        sql = rewrite_oracle_json_functions(sql, self.adapter.name)
        sql = _oracle_text.rewrite_contains(sql)
        sql = _oracle_text.rewrite_text_index(sql, self.adapter.name)
        sql = rewrite_json_table(sql, self.adapter.name)
        sql = rewrite_is_json(sql, self.adapter.name)
        _pg_family = self.adapter.name in ("postgres", "pglite")
        if not _pg_family:
            sql = rewrite_xml_alias_args(sql)
            sql = rewrite_xmlelement_name(sql)
            sql = rewrite_xmltable(sql)
        if self.adapter.name == "sqlite":
            sql = rewrite_xmlagg_order_by(sql)
            sql = rewrite_hash_identifiers_for_sqlite(sql)
        if self.adapter.name in ("postgres", "pglite"):
            sql = rewrite_having_aliases(sql)
            if "#" in sql:
                sql = rewrite_hash_identifiers_for_postgres(sql)
            sql = rewrite_index_concat_for_postgres(sql)
            sql = rewrite_rowid_for_postgres(sql)
            # ``schema.pkg.func(args)`` crashes SQLite's parser.  Flatten
            # three-part calls only inside DDL statements the parser
            # itself handles -- CREATE VIEW is where Oracle exports put
            # them.  Live SELECTs with a package call still route through
            # sql_calls.rewrite below, which knows about registered
            # packages and does the right flatten per the catalog.
            if re.match(r"\s*CREATE\s+(?:OR\s+REPLACE\s+)?"
                        r"(?:FORCE\s+|NOFORCE\s+|EDITIONABLE\s+|NONEDITIONABLE\s+)*"
                        r"(?:TEMP(?:ORARY)?\s+)?VIEW\b", sql, re.IGNORECASE):
                sql = rewrite_three_part_calls_for_sqlite(sql)
        sql = rewrite_oracle_extract_xml(sql)
        if self.adapter.name == "duckdb":
            sql = rewrite_xmlagg_to_string_agg(sql)
            sql = rewrite_xml_names_for_duckdb(sql)
        if _pg_family:
            sql = rewrite_oracle_xml_for_postgres(
                sql, backend=self.adapter.name)
        if self.adapter.needs_explicit_recursive_with:
            sql = _ensure_recursive_with(sql)
        if self.adapter.name in ("sqlite", "mariadb"):
            sql = rewrite_cast_dates(sql, self.adapter.name)
            sql = rewrite_bar_chart_boolean(sql)
        if self.adapter.name in ("sqlite", "duckdb"):
            sql = rewrite_extract(sql, self.adapter.name)
        if self.adapter.name == "mariadb":
            sql = rewrite_dmon_literals(sql)
        sql = self.rewrite_integer_division(
            self.rewrite_ddl_types(
                self.strip_storage_clauses(
                    self.strip_drop_clauses(
                        self.rewrite_truncate(
                            self.rewrite_identity(
                                self.rewrite_default_on_null(self._strip_invisible(sql))))))))
        if not self.adapter.supports_schema_on_index_name:
            sql = self._strip_schema_from_index_name(sql)
        sql = self.rewrite_unknown_column_types(sql)
        sql = self._expand_object_insert(sql)
        sql = self.rewrite_object_constructors(sql)
        sql = self.rewrite_ref_and_json_extended(sql)
        sql = self.rewrite_vector_calls(sql)
        if not internal:
            sql = self.rewrite_numeric_scale(sql)
        # VARCHAR2(n) / NUMBER(p,s) also appear in SELECT contexts
        # (JSON_TABLE / XMLSERIALIZE / XMLTABLE / CAST); the DDL
        # rewrite above skips those, so apply the same mapping to
        # the whole statement outside quotes on engines that need it.
        sql = self.rewrite_type_names_in_expressions(sql)
        if self.adapter.name in ("duckdb", "mariadb"):
            sql = self._rewrite_insert_identity_nulls(sql)
        # Oracle takes a table's columns and its out-of-line constraints in
        # any order; SQLite stops at the first column that follows a
        # constraint. Reordered after the storage clauses are gone, so the
        # body being read is the one that will run.
        sql = ddl_order.reorder(sql)
        if "VIEW" in sql.upper()[:64]:
            sql = self.rewrite_view_ddl(sql)
            self._record_view_text_if_ddl(sql)
        # DROP <object> [IF EXISTS] <session_user>.<name>: the visible
        # owner is set from session_user, so a qualifier that names it
        # is meant as ``the current user's table'' -- not a real
        # attached-database reference.  Strip so the DROP targets
        # wherever CREATE TABLE landed (main), instead of an empty
        # SCOTT schema left over from ALTER SESSION.
        sql = self._strip_session_user_qualifier_up_front(sql)
        if multitable_sql.MULTITABLE_HEAD.match(sql) and not dry_run:
            # INSERT ALL / FIRST reaching the engine itself (dynamic SQL); the
            # interpreter's own path fires triggers (sqlingpl.multitable)
            def fetch(text, values):
                result = self.execute(text, values, fetch=True, internal=internal)
                return result.columns, result.rows

            def insert(text, values):
                self.execute(text, values, internal=internal)
                return self.rowcount or 0

            total = multitable_sql.run(sql, params, fetch, insert)
            self.last_sql = sql
            self.rowcount = total
            return None
        if merge_sql.MERGE_HEAD.match(sql):
            if dry_run:
                # Decompose MERGE into its UPDATE + INSERT the backend
                # would see, join with ``;`` for readability.
                try:
                    plan = merge_sql.plan(sql)
                except merge_sql.MergeUnsupported as exc:
                    raise merge_sql.unsupported(exc) from None
                rewritten = []
                for statement, _indices in plan:
                    rewritten.append(
                        self.execute(statement, dry_run=True).rstrip(";"))
                return ";\n".join(rewritten) + ";"
            return self._execute_merge(sql, params, internal)
        # ALTER TABLE <t> {DISABLE|ENABLE} ALL TRIGGERS -- the standard
        # Oracle "turn triggers off, load data, turn them back on" dance.
        # Neither engine here has a word for it; we flip the status
        # column in sqlingpl_trigger instead so the dispatch index skips
        # (or resumes) firing.
        if _ALTER_COMPILE.match(sql):
            # ``ALTER PROCEDURE / FUNCTION / PACKAGE [BODY] / TRIGGER /
            # TYPE [BODY] <name> COMPILE ...``  Oracle's recompile +
            # options.  sqlingpl compiles PL/SQL at CREATE time and
            # doesn't carry compile-time options between runs, so the
            # whole statement is a no-op here.
            if dry_run:
                return sql
            self._notify_trace(sql, params, 0, None, internal, source)
            return QueryResult([], []) if fetch else None
        # RENAME old TO new, and ALTER TABLE ... RENAME [COLUMN]: carried out
        # with everything that knew the old name brought along (rename.py).
        if not getattr(self, "rename_bypass", False) and rename.matches(sql):
            if dry_run:
                return sql
            rename.execute(self, sql)
            self._notify_trace(sql, params, 0, None, internal, source)
            return QueryResult([], []) if fetch else None
        all_triggers_match = _ALTER_TABLE_ALL_TRIGGERS.match(sql)
        if all_triggers_match is not None:
            if dry_run:
                return sql
            from .sql_functions import session_user
            table = all_triggers_match.group(1).strip('"')
            action = all_triggers_match.group(2).upper()
            enabled = action == "ENABLE"
            if self.plsql is not None:
                try:
                    self.plsql.catalog.set_table_triggers_status(
                        table, enabled, session_user())
                    self.plsql._invalidate_trigger_index()
                except Exception:
                    pass
            self._notify_trace(sql, params, 0, None, internal, source)
            return QueryResult([], []) if fetch else None
        # ALTER TABLE <t> ENABLE|DISABLE CONSTRAINT <c> -- Oracle's
        # per-constraint toggle used by dump-restore scripts.  Neither
        # engine underneath lets a constraint be turned off at runtime,
        # so this is a no-op; the statement is accepted so the restore
        # chain doesn't stop here.
        if _ALTER_OBJECT_ID.match(sql) or _ALTER_REF_SCOPE.match(sql):
            # an object table's object id (SYS_OP_GUID()), as an export
            # writes it: there are no object ids here
            if dry_run:
                return sql
            self._notify_trace(sql, params, 0, None, internal, source)
            return QueryResult([], []) if fetch else None
        if _ALTER_TABLE_CONSTRAINT.match(sql):
            if dry_run:
                return sql
            self._notify_trace(sql, params, 0, None, internal, source)
            return QueryResult([], []) if fetch else None
        visibility = self._MODIFY_VISIBILITY.match(sql) if self.adapter.name != "mariadb" else None
        if visibility is not None:
            # ALTER TABLE t MODIFY (c INVISIBLE | VISIBLE): only what SELECT * shows changes
            hidden = list((self._load_invisible() or {}).get(
                ".".join(p.strip('"').upper() for p in visibility.group(1).split(".")), []))
            column = visibility.group(2).upper()
            hidden = [c for c in hidden if c != column] + ([column] if visibility.group(3).upper() == "INVISIBLE" else [])
            self._set_invisible(visibility.group(1), hidden)
            self.rowcount = 0
            return QueryResult([], []) if fetch else None
        if not internal and sql.lstrip()[:6].upper().startswith(("SELECT", "INSERT", "WITH")) \
                and self._load_invisible():
            from . import modern_sql as _modern_sql
            sql = _modern_sql.rewrite_invisible(sql, self.visible_columns)
        view_if = self._VIEW_IF_ABSENT.match(sql) if self.adapter.name in ("postgres", "pglite") else None
        if view_if is not None:
            # 23ai's CREATE VIEW IF NOT EXISTS, which Postgres has not: nothing
            # when the view is there, else the CREATE without the words (ahead
            # of rewrite_view_ddl, which would make it CREATE OR REPLACE and so
            # replace a view that is there)
            found = self.execute("SELECT to_regclass('%s') IS NOT NULL" % view_if.group(2).replace("'", "''"),
                                 fetch=True, internal=True).rows
            if found and found[0][0]:
                self.rowcount = 0
                return QueryResult([], []) if fetch else None
            sql = sql[:view_if.start(1)] + sql[view_if.end(1):]
        if self.adapter.name == "sqlite" and not dry_run and self._IDENTITY_MODIFY.match(sql):
            self._modify_identity(sql)
            self.rowcount = 0
            self._notify_trace(sql, params, 0, None, internal, source)
            return QueryResult([], []) if fetch else None
        # Oracle's other ways of dropping columns: DROP (a, b), SET UNUSED
        # [COLUMN] a / (a, b), with CASCADE CONSTRAINTS and the like after --
        # one DROP COLUMN each; and DROP UNUSED COLUMNS, which then has nothing
        # left to do.
        dropped = _DROP_COLUMNS.match(sql)
        if dropped and not dry_run and (dropped.group("unused") or dropped.group("list") is not None
                                        or dropped.group("tail").strip()):
            columns = dropped.group("one") or dropped.group("list")
            for column in [c.strip() for c in columns.split(",") if c.strip()]:
                self.execute("ALTER TABLE %s DROP COLUMN %s" % (dropped.group("table"), column),
                             params, internal=internal)
            self.rowcount = 0
            return QueryResult([], []) if fetch else None
        if _DROP_UNUSED.match(sql) and not dry_run:
            self.rowcount = 0
            return QueryResult([], []) if fetch else None
        # Before anything below touches it: a MODIFY is carried out as other
        # statements, and those go back through here to be translated.
        if alter_modify.MODIFY_HEAD.match(sql):
            if dry_run:
                try:
                    statements = alter_modify.rewrite(sql)
                except Exception as exc:  # pragma: no cover
                    raise
                rewritten = [
                    self.execute(s, dry_run=True).rstrip(";")
                    for s in statements]
                return ";\n".join(rewritten) + ";"
            return self._execute_alter_modify(sql, internal)
        # Oracle's (+) outer join, which neither engine has. Rewritten here
        # rather than at the call site because every route into the database
        # passes through this method: a block's query, a record group behind
        # a list of values, a SELECT in a trigger.
        # A call to the session's own PL/SQL, made callable by the engine.
        # Before the outer-join rewrite: a call can sit in a WHERE clause,
        # and the predicate that moves into an ON must move as written.
        sql, params = self._calls_and_outer_joins(sql, params)
        # One Oracle statement can be several here: ADD (a, b) is two columns,
        # and no engine underneath adds two at once. Run all but the last, then
        # fall through with it so the bookkeeping below happens once.
        expanded = expand_alter_add(sql)
        if dry_run:
            # Dry-run joins the expanded statements with ``;`` so the
            # caller sees exactly what would reach the backend.  Apply
            # bare-function substitution so a static audit shows
            # SYSDATE -> sysdate() / USER -> current_user the way a
            # live run would see them -- otherwise the audit column
            # mis-advertises the SQL as unchanged.
            expanded = [self._rewrite_bare_functions(s) for s in expanded]
            return ";\n".join(expanded) if len(expanded) > 1 else expanded[0]
        if len(expanded) > 1:
            for statement in expanded[:-1]:
                self.execute(statement, internal=internal)
            sql = expanded[-1]
        else:
            sql = expanded[0]
        self.last_sql = sql
        params = list(params or [])
        if not internal and not self.nested:
            # A statement issued from inside a function call is part of the
            # outer statement, not a transaction of its own.
            self._begin_if_needed(sql)
        # Per-statement savepoint on engines that abort the whole
        # transaction when a single statement fails -- without this,
        # ``WHENEVER SQLERROR CONTINUE`` on Postgres leaves every later
        # statement rejected with "current transaction is aborted" and
        # earlier successes rolled back along with the failure.  Oracle
        # does statement-level rollback natively; the savepoint buys the
        # same semantics on backends that don't.
        self._tx_already_recovered = False
        savepoint_name = None
        if (not internal and not self.nested and self._in_transaction
                and self.adapter.aborts_transaction_on_constraint
                and self.adapter.supports_savepoints):
            savepoint_name = "sqlingpl_stmt"
            try:
                self.connection.execute("SAVEPOINT %s" % savepoint_name)
            except Exception:
                # If the SAVEPOINT itself fails, fall back to the pre-
                # savepoint behaviour rather than erroring on the user's
                # statement before it even runs.
                savepoint_name = None
        try:
            if self.adapter.name == "sqlite" and sql.lstrip()[:6].upper() in ("INSERT", "UPDATE") \
                    and not getattr(self, "_copying_rows", False):
                self._refuse_always_identity(sql)
            columns, rows, rowcount = self.adapter.execute_statement(
                self, sql, params, fetch)
            self.rowcount = rowcount
            if not internal and (self._create_pending or self._always_columns or self._invisible) \
                    and sql.lstrip()[:6].upper().startswith(("CREATE", "DROP", "ALTER")):
                self._after_ddl(sql)
            if savepoint_name is not None:
                try:
                    self.connection.execute(
                        "RELEASE SAVEPOINT %s" % savepoint_name)
                except Exception:
                    pass
            self._notify_trace(sql, params, rowcount, None, internal, source)
            pending = getattr(self, "_pending_dependents", None)
            if pending is not None:
                # A view just became a temp view: re-make the stored views
                # that read it (see _remake_dependents).
                self._pending_dependents = None
                self._remake_dependents(*pending)
            return QueryResult(columns, rows) if fetch else None
        except Exception as exc:
            # Rewind the savepoint so the connection stays usable; without
            # this, Postgres rejects every later statement with
            # "current transaction is aborted".  Also tells
            # translate_error below not to issue a full ROLLBACK on top
            # of our savepoint recovery -- that would discard every
            # earlier successful statement in the same transaction,
            # which is exactly what the savepoint was there to prevent.
            if savepoint_name is not None:
                try:
                    self.connection.execute(
                        "ROLLBACK TO SAVEPOINT %s" % savepoint_name)
                    self.connection.execute(
                        "RELEASE SAVEPOINT %s" % savepoint_name)
                    self._tx_already_recovered = True
                except Exception:
                    pass
            lost_work = self._recover_aborted_transaction()
            condition = self.translate_error(exc, sql)
            if lost_work and isinstance(condition, errors.PlsqlError):
                condition.message += (" (%s has no statement-level rollback: the transaction "
                                      "was rolled back, and its uncommitted changes with it)"
                                      % self.adapter.label)
                condition.args = (condition.sqlerrm,)
            schema = getattr(condition, "missing_schema", None)
            if schema and self.autoschema and self.create_schema(schema):
                # The statement named a schema that did not exist yet.  It
                # failed before doing anything -- the engine could not resolve
                # the name -- so running it again now is safe.
                return self.execute(sql, params, fetch=fetch, internal=internal)
            parked = self._park_broken_views(sql, exc)
            if parked:
                # SQLite checks every view in the schema on DROP / RENAME
                # COLUMN and refuses the lot if one reads a table that is gone
                # -- a view Oracle would only mark INVALID.  Set those views
                # aside for the statement and put them back as they were.
                try:
                    return self.execute(sql, params, fetch=fetch, internal=internal)
                finally:
                    self._restore_views(parked)
            missing_fn = re.search(r"no such function: ([\w$#]+)", str(exc))
            if missing_fn and self._provide_function(missing_fn.group(1)):
                # A view body calling a package function by its flattened
                # name: nothing in the outer statement named it, so it was
                # never put on this connection.  It is now; nothing ran.
                return self.execute(sql, params, fetch=fetch, internal=internal)
            # SQLite refuses ``CREATE VIEW V AS SELECT ... FROM stocks.foo``
            # with "view V cannot reference objects in database stocks"
            # even when stocks is not attached -- a view cannot cross
            # databases regardless.  Oracle exports emit these
            # schema-qualified references because they were taken
            # from a STOCKS-connected session; strip the offending
            # schema from FROM-list table positions and retry.  The
            # bare table name then resolves against ``main`` (or
            # wherever the CREATE TABLE landed).
            retry = self._strip_offending_schema_for_view(sql, condition)
            if retry is None:
                # A second class of the same problem: CREATE INDEX on a
                # schema-qualified table (``CREATE INDEX stocks.pk ON
                # stocks.tbl (col)``) errors with "near '.': syntax error"
                # because SQLite forbids the ON-side qualifier when the
                # index name is also qualified.  Strip every ``<schema>.``
                # for unattached schemas and retry.
                retry = self._strip_unattached_for_ddl(sql, condition)
            if retry is None:
                # ``SELECT * FROM scott.product`` from a script whose
                # ALTER SESSION SET CURRENT_SCHEMA declared SCOTT the
                # current user -- the table landed in main (bare
                # CREATE TABLE with no attached SCOTT), and the
                # qualified lookup falls through.  If the schema is
                # session_user AND the schema is not attached, drop
                # the qualifier and try again.
                retry = self._strip_session_user_qualifier(sql, condition)
            # Once per statement: a retry that comes back here as the same
            # statement (the bare name given the current schema again, an index
            # on a table not made yet) is the error, not another retry -- it
            # went round until Python's recursion limit.
            retrying = self.__dict__.setdefault("_retrying_sql", set())
            if retry is not None and retry != sql and sql not in retrying:
                retrying.add(sql)
                try:
                    return self.execute(retry, params, fetch=fetch,
                                        internal=internal)
                except errors.PlsqlError as nested:
                    # the retry's syntax error says less than the first answer:
                    # a table that is not there (yet) -- what the script has to know
                    if re.search(r"no such table|does not exist", str(condition), re.I) \
                            and not re.search(r"no such table|does not exist", str(nested), re.I):
                        raise condition from None
                    raise
                finally:
                    retrying.discard(sql)
            # ``DROP <object> IF EXISTS`` swallows "the object is
            # missing" errors only -- schema not attached, table not
            # there, cross-database qualifier the parser refused
            # because the schema doesn't exist.  Real errors that
            # would prevent the DROP if the object WERE present --
            # foreign-key constraints holding rows referenced from
            # elsewhere, a lock, a permission failure -- still
            # surface: the user needs to know the DROP did not
            # happen.  IF EXISTS was never meant to silence those.
            if self._is_drop_if_exists(sql) \
                    and self._is_missing_object_error(condition):
                self.rowcount = 0
                self._notify_trace(sql, params, 0, None, internal, source)
                return QueryResult([], []) if fetch else None
            # CREATE INDEX on a target that has been rewritten as a
            # view (Oracle MATERIALIZED VIEW -> plain view): SQLite
            # refuses "views may not be indexed".  The index would
            # not enforce anything useful on a view anyway -- Oracle
            # was materialising a stored answer and indexing it, but
            # a plain view has no rows to index.  Warn and continue.
            if "views may not be indexed" in str(condition).lower() \
                    and re.match(r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\b",
                                 sql, re.IGNORECASE):
                self.rowcount = 0
                self._notify_trace(sql, params, 0, None, internal, source)
                return QueryResult([], []) if fetch else None
            self._notify_trace(sql, params, None, condition, internal, source)
            raise condition from exc

    _DROP_IF_EXISTS = re.compile(
        r"^\s*DROP\s+(?:TABLE|VIEW|INDEX|SEQUENCE|SYNONYM|TRIGGER"
        r"|MATERIALIZED\s+VIEW|TYPE|FUNCTION|PROCEDURE|PACKAGE|USER"
        r"|ROLE|SCHEMA)\s+IF\s+EXISTS\b",
        re.IGNORECASE)

    def _is_drop_if_exists(self, sql):
        return bool(self._DROP_IF_EXISTS.match(sql or ""))

    # Error-message shapes that mean "the object the DROP named is
    # not there" -- across SQLite, DuckDB, Postgres and our own
    # translated ORAs.  Anything else is a real error IF EXISTS
    # should not silence (an FK preventing the drop, a lock, a
    # permission failure).
    _MISSING_OBJECT_MESSAGE = re.compile(
        r"no such (?:table|view|index|trigger)\b"
        r"|does not exist\b"
        r"|unknown database\b"
        r"|ora-00942\b"
        r"|ora-01418\b"                              # no such index
        r"|ora-04080\b"                              # no such trigger
        r"|ora-02289\b",                             # sequence does not exist
        re.IGNORECASE)

    def _is_missing_object_error(self, condition):
        return bool(self._MISSING_OBJECT_MESSAGE.search(str(condition or "")))

    # DROP head we consider for the pre-execution session_user strip:
    # anything that references a schema-qualified object name.
    _DROP_HEAD = re.compile(
        r"^\s*DROP\s+(?:TABLE|VIEW|INDEX|SEQUENCE|SYNONYM|TRIGGER"
        r"|MATERIALIZED\s+VIEW|TYPE|FUNCTION|PROCEDURE|PACKAGE)"
        r"(?:\s+IF\s+EXISTS)?\s+",
        re.IGNORECASE)

    def _strip_session_user_qualifier_up_front(self, sql):
        """DROP ... <session_user>.<name> -> DROP ... <name>.

        Only pre-rewrites DROP: the visible owner is set from
        session_user, and users read that as "the current user's
        table", not as a real cross-database reference.  Other DML
        that has to reach a schema-qualified name is handled by the
        error-driven retry -- pre-rewriting SELECT / INSERT would
        strip legitimate qualifiers on other attached schemas.
        """
        if not self._DROP_HEAD.match(sql or ""):
            return sql
        try:
            from .sql_functions import session_user
            schema = session_user().upper()
        except Exception:
            return sql
        if not schema:
            return sql
        pattern = re.compile(
            r'(?<![\w$#.])' + re.escape(schema)
            + r'\s*\.\s*(?P<name>"[^"]+"|[A-Za-z_][\w$#]*)',
            re.IGNORECASE)
        return pattern.sub(lambda m: m.group("name"), sql)

    _CREATE_INDEX_NAME = re.compile(
        r"(?P<head>^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+)"
        r"(?P<schema>\"[^\"]+\"|[A-Za-z_][\w$#]*)\s*\.\s*"
        r"(?P<name>\"[^\"]+\"|[A-Za-z_][\w$#]*)",
        re.IGNORECASE)

    def _strip_schema_from_index_name(self, sql):
        """``CREATE INDEX "S"."I" ON ...`` -> ``CREATE INDEX "I" ON ...``.

        Postgres and DuckDB don't accept a schema qualifier on the
        index name -- the index belongs to its table's schema, and
        qualifying it is a syntax error at the dot.  Oracle exports
        qualify both parts (``CREATE INDEX "NORTHWIND"."IDX_X" ON
        "NORTHWIND"."TBL" (...)``).  Strip only the index-name prefix;
        the ON-side table qualifier is valid on both targets and we
        leave it alone.
        """
        match = self._CREATE_INDEX_NAME.match(sql)
        if match is None:
            return sql
        return sql[:match.start("schema")] + match.group("name") + sql[match.end("name"):]

    def _strip_unattached_for_ddl(self, sql, condition):
        """For DDL that mixes schema-qualified names with an engine
        that rejects them, strip every ``<schema>.``.

        Two overlapping cases:

        * CREATE INDEX ``schema.idx ON schema.tbl (col)`` -- SQLite
          rejects the ON-side qualifier even when the schema IS
          attached (its grammar allows a qualifier on the index name
          only).  Strip both so the pair lands in a single schema.
        * Other DDL with unattached schema references -- strip only
          the qualifiers pointing at schemas that aren't attached, so
          a legitimate cross-attach reference (sqlingpl_sys, etc.)
          survives.

        Returns None when the pattern does not apply.
        """
        head = sql.lstrip()[:12].upper()
        if not (head.startswith("CREATE") or head.startswith("ALTER")
                or head.startswith("DROP")):
            return None
        message = str(condition).lower()
        if "syntax error" not in message and \
                "no such table" not in message and \
                "cannot reference" not in message:
            return None
        pattern = re.compile(
            r'(?<![\w$#."])(?P<schema>"[^"]+"|[A-Za-z_][\w$#]*)'
            r'\s*\.\s*(?P<name>"[^"]+"|[A-Za-z_][\w$#]*)'
            r'(?![\w$#."])')

        # CREATE [UNIQUE] INDEX: SQLite requires the index name
        # schema-qualified and the ON-side table unqualified -- when
        # the index is in a schema, unqualified name resolution is
        # scoped to that schema, so the ON table is found without a
        # qualifier.  Strip only the ``<schema>.`` in the ON clause
        # and leave the index's own qualifier in place.
        is_create_index = re.match(
            r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\b", sql, re.IGNORECASE)
        if is_create_index:
            on_match = re.search(r"\bON\b", sql, re.IGNORECASE)
            if on_match is None:
                return None
            head, tail = sql[:on_match.end()], sql[on_match.end():]
            rewritten_tail = pattern.sub(lambda m: m.group("name"), tail)
            rewritten = head + rewritten_tail
            return rewritten if rewritten != sql else None

        try:
            attached = {name.upper() for name in self.attached_names()}
        except Exception:
            return None
        keep = attached | {"MAIN"}

        def sub(m):
            bare = m.group("schema").strip('"').upper()
            if bare in keep:
                return m.group(0)
            return m.group("name")

        rewritten = pattern.sub(sub, sql)
        return rewritten if rewritten != sql else None

    _VIEW_SCHEMA_ERROR = re.compile(
        r"cannot reference objects in database (\w+)", re.IGNORECASE)

    def _strip_offending_schema_for_view(self, sql, condition):
        """When SQLite refuses a CREATE VIEW with 'cannot reference
        objects in database X', return the SQL with ``X.`` stripped
        from FROM-list positions (never from ON / WHERE / SELECT
        aliases).  Returns None when the pattern does not apply.
        """
        if "VIEW" not in sql.upper()[:64]:
            return None
        match = self._VIEW_SCHEMA_ERROR.search(str(condition))
        if not match:
            return None
        schema = match.group(1).upper()
        # Only strip at table positions: preceded by FROM, JOIN, or
        # a comma; followed by whitespace/comma/)/end.  This misses
        # a small class of edge cases (e.g. a sub-select in FROM)
        # but never touches an alias-qualified column.
        pattern = re.compile(
            r'(?P<pre>\b(?:FROM|JOIN)\b\s+|,\s*)'
            + re.escape(schema)
            + r'\s*\.\s*(?P<table>"[^"]+"|[A-Za-z_][\w$#]*)'
            + r'(?=\s|,|\)|$)',
            re.IGNORECASE)
        rewritten = pattern.sub(lambda m: m.group("pre") + m.group("table"),
                                 sql)
        return rewritten if rewritten != sql else None

    _MISSING_QUALIFIED = re.compile(
        r"no such table:\s*(\w+)\.(\w+)", re.IGNORECASE)

    _BARE_DDL_HEAD = re.compile(
        r"^\s*(?:"
        r"CREATE\s+(?:OR\s+REPLACE\s+)?"
        r"(?:FORCE\s+|NOFORCE\s+)?"
        r"(?:EDITIONABLE\s+|NONEDITIONABLE\s+)?"
        r"(?:GLOBAL\s+)?(?:PUBLIC\s+)?"
        r"(?:TEMP(?:ORARY)?\s+)?"
        r"(?:UNIQUE\s+)?"
        r"(?:MATERIALIZED\s+VIEW|TABLE|VIEW|INDEX|SEQUENCE|TRIGGER|SYNONYM)"
        r"(?:\s+IF\s+NOT\s+EXISTS)?"
        r"|"
        r"DROP\s+"
        r"(?:MATERIALIZED\s+VIEW|TABLE|VIEW|INDEX|SEQUENCE|TRIGGER|SYNONYM)"
        r"(?:\s+IF\s+EXISTS)?"
        r"|"
        r"ALTER\s+(?:TABLE|VIEW|INDEX|SEQUENCE|TRIGGER)"
        r")\s+",
        re.IGNORECASE)

    _CREATE_INDEX_ON = re.compile(
        r"(?i)\bON\s+(?P<obj>\"[^\"]+\"|[A-Za-z_][\w$#]*)\s*\(")

    # The target of an INSERT / UPDATE / DELETE: a bare name there resolves
    # on SQLite to the first database holding it, in attach order -- with the
    # same table in two schemas, the wrong one once CURRENT_SCHEMA moves on
    # (a full export loads HR's T, then FIN's T into HR's).
    _BARE_DML_HEAD = re.compile(r"^\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+", re.IGNORECASE)

    def _current_schema_holds(self, schema, name):
        """True when the attached ``schema`` has a table or view ``name`` and
        no TEMP object of that name (a global temporary table, a cross-schema
        view) comes first."""
        bare = name.strip('"')
        try:
            found = self.connection.execute(
                'SELECT 1 FROM "%s".sqlite_master WHERE type IN (\'table\', \'view\') '
                'AND lower(name) = lower(?)' % schema.replace('"', ''), (bare,)).fetchone()
            if not found:
                return False
            return not self.connection.execute(
                "SELECT 1 FROM sqlite_temp_master WHERE lower(name) = lower(?)", (bare,)).fetchone()
        except Exception:
            return False

    def _apply_current_schema_to_bare_ddl(self, sql):
        """When ``CURRENT_SCHEMA`` is an attached SQLite database, prefix
        a bare DDL object name with the schema so the statement routes
        to that file instead of landing in ``main``.

        Only runs on SQLite -- Postgres has ``search_path`` and
        resolves the same way without this.  DDL (CREATE / DROP /
        ALTER) always; the target of an INSERT / UPDATE / DELETE only
        when the schema holds it: SQLite falls through to the attached
        databases on its own, but to the first that has the name, so
        with the same table in two schemas a bare ``INSERT INTO t``
        reached the other schema's.
        """
        if self.adapter.name != "sqlite":
            return sql
        try:
            from .sql_functions import session_user
            schema = session_user()
        except Exception:
            return sql
        if not schema:
            return sql
        schema_lower = str(schema).strip().lower()
        if not schema_lower or schema_lower == "main":
            return sql
        # Only when the schema is actually attached as a database --
        # otherwise we would emit ``ledger.t`` and SQLite would reject
        # with "unknown database ledger" instead of silently landing in
        # main.
        if not self._is_attached(schema_lower):
            return sql
        head = self._BARE_DDL_HEAD.match(sql)
        dml = False
        if head is None:
            head = self._BARE_DML_HEAD.match(sql)
            if head is None:
                return sql
            dml = True
        name_start = head.end()
        n = len(sql)
        if name_start >= n:
            return sql
        if sql[name_start] == '"':
            close = sql.find('"', name_start + 1)
            if close < 0:
                return sql
            name_end = close + 1
            name_text = sql[name_start:name_end]
        elif sql[name_start].isalpha() or sql[name_start] == "_":
            k = name_start
            while k < n and (sql[k].isalnum() or sql[k] in "_$#"):
                k += 1
            name_end = k
            name_text = sql[name_start:name_end]
        else:
            return sql
        # If the next character is ``.`` the name is already
        # schema-qualified -- leave it alone.
        peek = name_end
        while peek < n and sql[peek] in " \t":
            peek += 1
        if peek < n and sql[peek] == ".":
            return sql
        if dml and not self._current_schema_holds(schema_lower, name_text):
            return sql
        rewritten = (sql[:name_start] + schema_lower + "." + name_text
                     + sql[name_end:])
        # CREATE INDEX ... ON t -- the ON side is a separate target
        # that lives in the same schema as the index.  Prefix it too
        # if it is bare.
        if re.match(r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX",
                    rewritten, re.IGNORECASE):
            on_match = self._CREATE_INDEX_ON.search(rewritten, name_start)
            if on_match is not None:
                obj = on_match.group("obj")
                if "." not in obj:
                    rewritten = (rewritten[:on_match.start("obj")]
                                 + schema_lower + "." + obj
                                 + rewritten[on_match.end("obj"):])
        return rewritten

    def repair_for_check(self, sql, condition):
        """What ``execute`` would do next with this statement, or None.

        A dry check goes straight to the adapter (``explain_statement``) so
        that nothing it does can change the database. That also means it
        misses the repairs ``execute`` makes on the way: attaching a schema
        the statement named, and dropping a qualifier that names the
        connected user's own objects. Without them, checking reported
        ORA-00942 for every one of Forms' generated constraint cursors --
        ``select 'x' from CLINIC.DEPARTMENTS`` in a form that runs
        perfectly well as CLINIC, five findings in one form of a sample
        application and none of them anything the form did wrong.

        Returns the statement to try again (the same text, when what changed
        was the schema list), or None when there is nothing left to try.
        Attaching is the one side effect, and it is the same one the first
        execution of that statement would have had.
        """
        schema = getattr(condition, "missing_schema", None)
        if schema and self.autoschema and self.create_schema(schema):
            return sql
        return self._strip_session_user_qualifier(sql, condition)

    def _strip_session_user_qualifier(self, sql, condition):
        """When a query fails with ``no such table: <schema>.<name>``
        and <schema> matches the current session_user, drop the
        qualifier and let the bare name resolve against main (or
        whichever attached DB actually holds the table).  Returns
        None when the pattern does not apply.

        This is the "the user set CURRENT_SCHEMA but bare CREATE TABLE
        still lands in main" case.  The dictionary makes the tables
        LOOK like they belong to SCOTT (owner column reads SCOTT via
        the session_user UDF) but their physical schema is main, so a
        qualified query like ``SELECT * FROM scott.product`` misses.
        Even after the auto-attach retry attaches SCOTT, the schema
        is empty -- the strip lets the query resolve wherever the
        table actually lives.
        """
        match = self._MISSING_QUALIFIED.search(str(condition))
        if not match:
            return None
        schema_upper = match.group(1).upper()
        try:
            from .sql_functions import session_user
            if session_user().upper() != schema_upper:
                return None
        except Exception:
            return None
        pattern = re.compile(
            r'(?<![\w$#.])' + re.escape(schema_upper)
            + r'\s*\.\s*(?P<name>"[^"]+"|[A-Za-z_][\w$#]*)',
            re.IGNORECASE)
        rewritten = pattern.sub(lambda m: m.group("name"), sql)
        return rewritten if rewritten != sql else None

    def _notify_trace(self, sql, params, rows, error, internal, source=None):
        """Feed the host-application trace hook, if one is set.

        Bookkeeping SQL (``internal=True``) is skipped: the host asked to
        see the operator's statements, not the interpreter's own
        catalog probes.
        """
        if internal or not self.trace_hook:
            return
        self.trace_source = source
        try:
            self.trace_hook(sql, params, rows, error)
        except Exception:                                    # pragma: no cover
            # A broken hook must never break the statement it is watching.
            pass
        finally:
            self.trace_source = None

    def attached_names(self):
        """Every database or schema this connection can address by name."""
        return self.adapter.attached_names(self)

    def _is_attached(self, name):
        """True when this name is already a schema of this connection.

        Asked of the adapter, which knows its engine's way of listing schemas.
        It used to be SQLite's pragma_database_list on every engine; on
        Postgres that statement fails, and a failed statement aborts the open
        transaction -- so ALTER SESSION SET CURRENT_SCHEMA (and every other
        caller) silently threw away the session's uncommitted work.
        """
        try:
            names = self.adapter.attached_names(self)
        except Exception:
            return False
        return name.lower() in {str(n).lower() for n in names}

    def create_schema(self, name):
        """Bring a schema into being, the way this engine has one.

        In Oracle a schema is simply there; the adapter handles each
        backend's way of making one.
        """
        return self.adapter.create_schema(self, name)

    def _schema_file(self, name):
        """Where a SQLite schema lives: beside the database it belongs to,
        in a filename derived from the main database's stem so two sqlingpl
        sessions in the same folder never collide on the schema's path.

        For ``-d /tmp/combined.db`` the STOCKS schema lands at
        ``/tmp/combined_stocks.db``, PURCH at ``/tmp/combined_purch.db``, and
        so on -- including the ``-d /tmp/purch.db`` + PURCH case: the schema
        file is ``purch_purch.db``, a different file from the main.  An
        earlier attempt to collapse that case into the main file failed
        silently -- SQLite refuses to ATTACH its own database file, the
        failure is caught, the schema is never registered, and every
        subsequent ``CREATE TABLE "PURCH"."X"`` lands nowhere.
        """
        if self.database == ":memory:":
            return ":memory:"
        folder = os.path.dirname(os.path.abspath(self.database))
        stem = os.path.splitext(os.path.basename(self.database))[0]
        return os.path.join(folder, "%s_%s.db" % (stem, name.lower()))

    def execute_many(self, sql, rows):
        """Insert many rows in one round trip.  Used by LOAD."""
        sql = self.rewrite_ddl_types(sql)
        self.last_sql = sql
        self._begin_if_needed(sql)
        try:
            self.rowcount = self.adapter.execute_many(self, sql, rows)
        except Exception as exc:
            raise self.translate_error(exc, sql) from exc

    def _calls_and_outer_joins(self, sql, params):
        """The two rewrites every route into the database needs: a call to
        the session's own PL/SQL made callable (sql_calls), and Oracle's (+)
        outer join turned into a JOIN -- with the parameters reordered when
        a predicate and its placeholders moved into an ON."""
        sql = sql_calls.rewrite(sql, self.plsql, self)
        if outer_join.has_outer_join(sql):
            try:
                sql, order = outer_join.rewrite(sql, self.columns_for_outer_join)
            except outer_join.OuterJoinUnsupported as exc:
                raise outer_join.unsupported(exc) from None
            if order is not None and params:
                # A predicate that moved into an ON took its placeholders
                # with it, so the parameters move the same way.
                supplied = list(params)
                if order and max(order) >= len(supplied):
                    raise errors.PlsqlError(-1008, "not all variables bound")
                params = [supplied[i] for i in order]
        return sql, params

    def open_cursor(self, sql, params=None):
        """Start a streaming query.  Returns (columns, row_iterator).

        Cursor FOR loops over large tables should not materialise
        everything on engines that can help it -- SQLite streams lazily,
        DuckDB fetches eagerly. Which one the adapter picks.
        """
        sql = self.without_links(sql)
        # Calls into the session's PL/SQL and Oracle's (+) outer join, as
        # execute() does.  Without them a cursor could call a stored function
        # only if an earlier statement had happened to register it
        # (SUM(get_volunteer_count(a.class_id)) failed "no such function" in
        # OPEN and worked as SELECT ... INTO), and a FOR loop over a query
        # with e.code_value(+) = a.class_topic was a syntax error.
        sql, params = self._calls_and_outer_joins(sql, params)
        # And views kept as temp views (a view reading another schema, on SQLite): execute()
        # routes OWNER.VIEW to them, a cursor did not -- every FOR loop over PURCH.USERS_V
        # failed "no such table" while SELECT ... INTO the same view worked (AMENDMENTS.fmb).
        sql = self.route_temp_views(sql)
        sql = self.route_session_temp(sql)
        # And an object column named the Oracle way (p.home.city), as execute()
        # has it.
        sql = self.rewrite_object_references(sql)
        # And Oracle's quoted upper-case names, on an engine that folds to lower
        # case: FOR r IN (SELECT "ENAME" FROM "EMP") found no such table on
        # Postgres while SELECT ... INTO the same query worked.
        sql = self.strip_export_quotes(sql)
        # And Oracle's division: SELECT 7/2 in a FOR loop was 3 on SQLite (3.5 in
        # SELECT ... INTO), and d - 1/24 an hour earlier only outside a cursor.
        # And EXTRACT, which SQLite has not got (execute() rewrites it too).
        if self.adapter.name in ("sqlite", "mariadb"):
            sql = rewrite_cast_dates(sql, self.adapter.name)
            sql = rewrite_bar_chart_boolean(sql)
        if self.adapter.name in ("sqlite", "duckdb"):
            sql = rewrite_extract(sql, self.adapter.name)
        if self.adapter.name == "mariadb":
            sql = rewrite_dmon_literals(sql)
        sql = self.rewrite_integer_division(sql)
        # And the set operators: FOR r IN (SELECT ... MINUS SELECT ...) reached
        # SQLite as MINUS, a syntax error there (execute() says EXCEPT).
        sql = rewrite_empty_lobs(rewrite_minus(sql), self.adapter.name)
        if self.adapter.name not in ("postgres", "pglite"):
            sql = rewrite_parenthesized_set_operand(sql)
        self.last_sql = sql
        params = list(params or [])
        try:
            result = self.adapter.open_cursor(self, sql, params)
        except Exception as exc:
            # a view's function, as execute() provides it: not named in the
            # statement, so never put on this connection
            result = None
            missing_fn = re.search(r"no such function: ([\w$#]+)", str(exc))
            while missing_fn and self._provide_function(missing_fn.group(1)):
                try:
                    result = self.adapter.open_cursor(self, sql, params)
                    break
                except Exception as again:
                    exc = again
                    missing_fn = re.search(r"no such function: ([\w$#]+)", str(again))
            if result is None:
                self._notify_trace(sql, params, None, exc, internal=False)
                raise self.translate_error(exc, sql) from exc
        # Fire the trace hook so Translate / Audit see the SELECTs that
        # cursor FOR loops and OPEN ... FOR run.  Without this the
        # Playground tape stayed empty for ``FOR r IN (SELECT ...) LOOP``
        # even though the SELECT really was sent to the backend.
        # Row count is unknown at open time -- the adapter may stream --
        # so pass None and let the hook record it as "sent, count later".
        self._notify_trace(sql, params, None, None, internal=False)
        return result

    # ------------------------------------------------------------------
    # Transactions
    #
    # Oracle's model: DML starts a transaction implicitly, DDL commits, and
    # nothing is durable until COMMIT.  Neither driver behaves that way on its
    # own, so BEGIN is issued explicitly before the first DML statement.
    # ------------------------------------------------------------------

    # First words that start a transaction, and ones that implicitly end it.
    # SAVEPOINT too: SQLite opens a transaction for one by itself, but
    # MariaDB ignores a savepoint taken outside one and Postgres refuses it,
    # so a later ROLLBACK TO found nothing (Forms' ISSUE_SAVEPOINT).
    _DML_WORDS = ("INSERT", "UPDATE", "DELETE", "MERGE", "REPLACE", "SAVEPOINT")
    _DDL_WORDS = ("CREATE", "DROP", "ALTER", "TRUNCATE", "VACUUM", "ATTACH",
                  "DETACH", "REINDEX")

    def _begin_if_needed(self, sql):
        word = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
        if word in self._DDL_WORDS and self._in_transaction:
            # DDL commits the pending transaction, as it does in Oracle.
            self._raw("COMMIT")
            self._in_transaction = False
            return
        if word in self._DML_WORDS and not self._in_transaction:
            self._raw(self.adapter.begin_transaction_sql)
            self._in_transaction = True

    def _recover_aborted_transaction(self):
        """After a failed statement on an engine with no savepoints (DuckDB):
        if the failure aborted the transaction, roll it back now.  DuckDB
        stays aborted until ROLLBACK -- an overflow, a cast error, anything
        at run time -- and the statement after it failed with "transaction
        is aborted" however innocent it was.  Oracle keeps the transaction's
        earlier work; DuckDB cannot, so the caller says it was lost.  A
        failure DuckDB did not abort for (one caught before anything ran)
        leaves the transaction as it was.  True when work was rolled back."""
        if not (self._in_transaction and not self.adapter.supports_savepoints
                and self.adapter.aborts_transaction_on_constraint):
            return False
        try:
            self.connection.execute("SELECT 1")
            return False
        except Exception:
            self._clear_aborted_transaction()
            self._tx_already_recovered = True      # nothing left to roll back
            return True

    def _clear_aborted_transaction(self):
        """Return the connection to a usable state after DuckDB aborts."""
        try:
            self.connection.execute("ROLLBACK")
        except Exception:
            pass
        self._in_transaction = False

    def _raw(self, statement):
        """Run a transaction-control statement, ignoring a benign no-op error."""
        if not statement:
            # Oracle opens a transaction on its own; there is nothing to send.
            return
        try:
            self.adapter.raw(self, statement)
        except Exception as exc:
            text = str(exc).lower()
            if "no transaction" in text or "cannot start a transaction" in text \
                    or "already" in text:
                return
            raise self.translate_error(exc, statement) from exc

    def commit(self):
        if not self._in_transaction:
            return
        self._raw("COMMIT")
        self._in_transaction = False

    def rollback(self, savepoint=None):
        if savepoint:
            self._require_savepoints()
            if not self._in_transaction:
                raise errors.PlsqlError(
                    -1086, "savepoint '%s' never established" % savepoint)
            self._raw("ROLLBACK TO SAVEPOINT %s" % savepoint)
            return
        if not self._in_transaction:
            return
        self._raw("ROLLBACK")
        self._in_transaction = False

    def _require_savepoints(self):
        """Engines without SAVEPOINT say so plainly instead of leaking a
        parser error from the driver."""
        if not self.adapter.supports_savepoints:
            raise errors.PlsqlError(
                -1086, "SAVEPOINT is not supported by the %s engine; "
                       "use COMMIT/ROLLBACK, or run on SQLite"
                       % self.adapter.label)

    def savepoint(self, name):
        self._require_savepoints()
        if not self._in_transaction:
            self._raw(self.adapter.begin_transaction_sql)
            self._in_transaction = True
        self._raw("SAVEPOINT %s" % name)

    # ------------------------------------------------------------------
    # Error translation
    # ------------------------------------------------------------------

    def _execute_native(self, sql, params=(), fetch=False, internal=False,
                        source=None):
        """Run one statement on a backend that is already Oracle.

        No rewriting, and none of the recovery the general path does: Oracle
        rolls back a failed statement by itself, resolves its own schemas, and
        never refuses a DROP because a view reads the table.  What is left is
        what every path does -- open a transaction if this is the first DML,
        run it, count the rows, tell the trace.
        """
        if internal:
            # The interpreter's own catalog DDL, written once in generic SQL.
            sql = self.adapter.internal_ddl(sql)
        self.last_sql = sql
        params = list(params or [])
        if not internal and not self.nested:
            self._begin_if_needed(sql)
        try:
            columns, rows, rowcount = self.adapter.execute_statement(
                self, sql, params, fetch)
        except Exception as exc:
            if internal and self.adapter.already_exists(exc):
                # CREATE TABLE IF NOT EXISTS, said the Oracle way: ask, and
                # take "it is already there" for the answer it is.
                self.rowcount = 0
                return QueryResult([], []) if fetch else None
            condition = self.translate_error(exc, sql)
            if condition is not None:
                raise condition from None
            raise
        self.rowcount = rowcount
        self._notify_trace(sql, params, rowcount, None, internal, source)
        return QueryResult(columns, rows) if fetch else None

    def translate_error(self, exc, sql=""):
        """Map a driver exception onto the PL/SQL condition scripts expect.

        A UNIQUE violation must surface as DUP_VAL_ON_INDEX, or
        ``WHEN DUP_VAL_ON_INDEX THEN`` -- the single most common handler in real
        PL/SQL -- would never fire.
        """
        hooked = self.adapter.translate_error(self, exc, sql)
        if hooked is not None:
            return hooked
        text = str(exc)
        lowered = text.lower()
        raised = re.match(r"(?:ERROR:\s*)?ORA-(\d{5}):\s*(.*)", text.strip())
        if raised:
            # RAISE(ABORT, 'ORA-01407: ...') in a SQLite trigger, RAISE EXCEPTION
            # in a Postgres one: the Oracle error it says it is
            return errors.PlsqlError(-int(raised.group(1)), raised.group(2).split("\n")[0])
        if "user-defined function raised exception" in lowered or "oraclesqlerror" in lowered:
            # SQLite's wording, and DuckDB's (it names the Python exception)
            from . import sql_functions
            raised, sql_functions.last_error = sql_functions.last_error, None
            if raised is not None:
                return errors.PlsqlError(raised.code, raised.message)
        if re.search(r"operator does not exist", lowered):
            # Postgres: an operator for these types -- timestamp + integer -- is a
            # type mismatch, not the missing table the "does not exist" rule took it for
            return errors.PlsqlError(-932, "inconsistent datatypes (%s)" % text.split("\n")[0])
        if "cannot compare values of type" in lowered or "no function matches the given name and argument types" in lowered and "binder error" in lowered:
            # DuckDB: VARCHAR > INTEGER without a cast -- Oracle would convert, DuckDB
            # refuses; a type mismatch, not the ORA-06512 it came out as
            return errors.PlsqlError(-932, "inconsistent datatypes (%s)" % text.split("\n")[0])
        if "cannot insert a non-default value into column" in lowered:
            return errors.PlsqlError(-32795, "cannot insert into a generated always identity column")
        if "can only be updated to default" in lowered:
            return errors.PlsqlError(-32796, "cannot update a generated always identity column")
        if "invalid number" in lowered or "invalid input syntax for type numeric" in lowered:
            # Postgres: our to_number(text) raises SQLSTATE 22018 'invalid number'.
            return errors.PlsqlError(-1722, text.split("\n")[0])
        unknown = re.search(r"no such function: (\w+)", lowered)
        if unknown:
            # SQLite: a function nobody defined is an invalid identifier, as in Oracle
            return errors.PlsqlError(-904, '"%s": invalid identifier (%s)'
                                     % (unknown.group(1).upper(), text.split("\n")[0]))
        if re.search(r"function \S+\(.*\) does not exist", lowered):
            # Postgres: an unknown function is an invalid identifier, not a missing table.
            return errors.PlsqlError(-904, "invalid identifier (%s)" % text.split("\n")[0])

        # A missing schema, reported differently by every engine.  SQLite
        # calls it an unknown database, DuckDB an unknown schema, Postgres
        # ``schema "xyz" does not exist``.  Normalise to one condition so
        # the autoschema retry fires regardless of which backend reported
        # it, and the error message says the thing worth saying -- the
        # schema has to exist before a table can be put in it.
        missing = (re.search(r"unknown database (\S+)", lowered)
                   or re.search(r"schema with name (\S+?) does not exist",
                                lowered)
                   or re.search(r'schema "([^"]+)" does not exist', lowered)
                   or re.search(r"schema '([^']+)' does not exist", lowered))
        if missing is None:
            # SQLite words it differently depending on the statement: CREATE
            # says "unknown database hr", but a query says "no such table:
            # hr.employees".  The prefix is a schema only if nothing is
            # attached under that name.
            qualified = re.search(r"no such table: (\w+)\.(\w+)", lowered)
            if qualified and not self._is_attached(qualified.group(1)):
                missing = qualified
        if missing:
            schema = missing.group(1).strip("\"'!")
            condition = errors.PlsqlError(
                -942, "table or view does not exist: there is no schema %s "
                      "(attach one with --attach %s=<file>, or ATTACH "
                      "DATABASE '<file>' AS %s%s)"
                      % (schema.upper(), schema, schema,
                         self.adapter.create_schema_hint()))
            condition.missing_schema = schema
            return condition

        # Sequence errors first: their wording overlaps the generic
        # "does not exist" rule below, which would claim them as missing
        # tables and report the wrong condition.
        if "sequence is not yet defined" in lowered:
            return errors.PlsqlError(
                -8002, "sequence CURRVAL is not yet defined in this session")
        if "sequence with name" in lowered and "does not exist" in lowered:
            return errors.PlsqlError(-2289, "sequence does not exist (%s)" % text)
        if "reached maximum value of sequence" in lowered \
                or "reached minimum value of sequence" in lowered:
            return errors.PlsqlError(
                -8004, "sequence exceeds its limit and cannot be "
                       "instantiated (%s)" % text)


        if "transaction is aborted" in lowered \
                or "current transaction is aborted" in lowered:
            # DuckDB and Postgres kill the whole transaction when a statement
            # violates a constraint, where Oracle and SQLite roll back only
            # that statement. The engine has already discarded the work, so
            # clear the state and explain, rather than let a cascade of
            # confusing errors follow.
            self._clear_aborted_transaction()
            return errors.PlsqlError(
                -6512, "the %s transaction was aborted by an earlier "
                       "constraint violation and its work has been rolled "
                       "back; %s does not support statement-level rollback "
                       "without an explicit SAVEPOINT"
                       % (self.adapter.label, self.adapter.label))

        if "unique constraint" in lowered or "duplicate key" in lowered \
                or "primary key" in lowered and "violat" in lowered:
            if self.adapter.aborts_transaction_on_constraint \
                    and not getattr(self, "_tx_already_recovered", False):
                # DuckDB discards the whole transaction here, and stays in an
                # aborted state until ROLLBACK is issued -- so issue it, or
                # every later statement fails with an unrelated message.
                # Skipped when the per-statement SAVEPOINT above already
                # recovered: a ROLLBACK on top of a healthy transaction
                # would wipe out every earlier successful statement.
                self._clear_aborted_transaction()
            self._tx_already_recovered = False
            return errors.predefined("DUP_VAL_ON_INDEX", text)
        if re.search(r"referenced (?:update )?column \S+ not found", lowered):
            # DuckDB: an unknown column -- "not found in table" is not the missing table
            return errors.PlsqlError(-904, "invalid identifier (%s)" % text.split("\n")[0])
        if re.search(r'column "[^"]+"(?: of relation "[^"]+")? does not exist', lowered):
            # Postgres: an unknown column is an invalid identifier, not the missing
            # table the rule below took it for
            return errors.PlsqlError(-904, "invalid identifier (%s)" % text.split("\n")[0])
        if "no such table" in lowered or "does not exist" in lowered \
                or "not found" in lowered and "table" in lowered:
            return errors.PlsqlError(-942, "table or view does not exist (%s)" % text)
        missing = re.search(r"scalar function with name (\w+) does not exist",
                            lowered)
        if missing:
            name = missing.group(1).upper()
            return errors.PlsqlError(
                -904, "invalid identifier: %s is not a function this engine "
                      "provides%s"
                      % (name, self.adapter.missing_function_hint(self)))
        if "no such column" in lowered or "not found in from clause" in lowered \
                or "referenced column" in lowered or "has no column named" in lowered:
            return errors.PlsqlError(-904, "invalid identifier (%s)" % text)
        if "file is not a database" in lowered or "not a valid" in lowered \
                and "database" in lowered:
            other = self.adapter.other_engine_hint(self)
            return errors.PlsqlError(
                -12154, "%r is not a %s database -- it may belong to the other "
                        "engine (try --engine %s)"
                        % (self.database, self.engine, other))
        if "unable to open database file" in lowered:
            return errors.PlsqlError(
                -12154, "cannot open database %r (check the path and "
                        "permissions)" % self.database)
        if "syntax error" in lowered or "parser error" in lowered:
            return errors.PlsqlError(-900, "invalid SQL statement: %s" % text)
        if "divide by zero" in lowered or "division by zero" in lowered:
            return errors.predefined("ZERO_DIVIDE")
        if re.search(r"^(?:table|index|view|trigger) \S+ already exists|relation \S+ already exists"
                     r"|already exists!?$", lowered):                  # DuckDB ends it with "!"
            # SQLite's "table T already exists" (Postgres "relation ..."): Oracle's ORA-00955
            return errors.PlsqlError(-955, "name is already used by an existing object (%s)" % text)
        # An INSERT whose value list does not match the column list. Oracle
        # has a code for each direction and scripts written against it read
        # them: ORA-00947 for too few, ORA-00913 for too many. SQLite says
        # "table t has 2 columns but 1 values were supplied", Postgres
        # "INSERT has more expressions than target columns"; both ended up
        # as the catch-all ORA-06512, which says nothing about what to fix.
        supplied = re.search(r"has (\d+) columns? but (\d+) values?", lowered)
        if supplied:
            if int(supplied.group(2)) > int(supplied.group(1)):
                return errors.PlsqlError(-913, "too many values (%s)" % text)
            return errors.PlsqlError(-947, "not enough values (%s)" % text)
        # The same mismatch against a named column list, which SQLite words
        # differently again: "2 values for 1 columns".
        against_list = re.search(r"^(\d+) values? for (\d+) columns?$", lowered.strip())
        if against_list:
            if int(against_list.group(1)) > int(against_list.group(2)):
                return errors.PlsqlError(-913, "too many values (%s)" % text)
            return errors.PlsqlError(-947, "not enough values (%s)" % text)
        if "more expressions than target columns" in lowered:
            return errors.PlsqlError(-913, "too many values (%s)" % text)
        if "more target columns than expressions" in lowered:
            return errors.PlsqlError(-947, "not enough values (%s)" % text)
        if "ambiguous column name" in lowered:
            return errors.PlsqlError(-918, "column ambiguously defined (%s)" % text)
        if "foreign key mismatch" in lowered:
            # SQLite took a REFERENCES to a column with no primary or unique key
            # (Oracle refuses that at CREATE) and then refuses every write
            # to the child table
            return errors.PlsqlError(
                -2270, "no matching unique or primary key for this column-list (%s)" % text)
        if "currval" in lowered and "not yet defined" in lowered:
            # Postgres: currval of sequence "s" is not yet defined in this session.
            return errors.PlsqlError(-8002, "sequence CURRVAL is not yet defined in this session")
        if "constraint" in lowered or "violat" in lowered:
            # as for a duplicate key above: not when the per-statement SAVEPOINT
            # already recovered -- a ROLLBACK then wipes out every earlier
            # statement of the transaction, the rows a caught CHECK or NOT NULL
            # error left standing in Oracle (FORALL ... SAVE EXCEPTIONS lost them)
            if self.adapter.aborts_transaction_on_constraint \
                    and not getattr(self, "_tx_already_recovered", False):
                self._clear_aborted_transaction()
            self._tx_already_recovered = False
            if "not null" in lowered or "not-null" in lowered:      # Postgres says not-null
                return errors.PlsqlError(-1400, "cannot insert NULL (%s)" % text)
            if "foreign key" in lowered:
                # Oracle tells the two apart: a DELETE (or an UPDATE of a parent's key) that
                # leaves children behind is ORA-02292; a row whose parent is missing, ORA-02291.
                # Postgres says which; SQLite does not, so the statement does.
                verb = (sql or "").lstrip().split(None, 1)[0].upper() if (sql or "").strip() else ""
                if "update or delete on" in lowered or (verb == "DELETE" and "insert or update" not in lowered):
                    return errors.PlsqlError(
                        -2292, "integrity constraint violated - child record found (%s)" % text)
                return errors.PlsqlError(
                    -2291, "integrity constraint violated - parent key not found (%s)" % text)
            return errors.PlsqlError(-2290, "check constraint violated (%s)" % text)
        if self.sequences is not None and self.sequences.pending_error:
            pending = self.sequences.pending_error
            self.sequences.pending_error = None
            return pending
        return errors.PlsqlError(-6512, text)


# ---------------------------------------------------------------------------
# Value conversion
# ---------------------------------------------------------------------------

def _skip_space(sql, position):
    while position < len(sql) and sql[position].isspace():
        position += 1
    return position


# ALTER TABLE t {DISABLE|ENABLE} ALL TRIGGERS -- the common seed
# idiom.  Table name may be bare, "quoted" or schema-qualified.  Kept
# at module scope so the pattern compiles once per import, not once
# per execute() call.
# ALTER PROCEDURE / FUNCTION / PACKAGE [BODY] / TRIGGER / TYPE [BODY]
# <name> COMPILE [options] -- Oracle's "recompile this stored unit"
# directive with optional ``PLSQL_OPTIMIZE_LEVEL=`` / ``REUSE SETTINGS``
# etc.  Nothing here caches or optimises PL/SQL at the engine level, so
# the whole thing is accepted as a no-op.
_ALTER_COMPILE = re.compile(
    r"^\s*ALTER\s+"
    r"(?:PROCEDURE|FUNCTION|PACKAGE(?:\s+BODY)?|TRIGGER|TYPE(?:\s+BODY)?)"
    r'\s+(?:"[^"]+"|[A-Za-z_][\w$#]*)(?:\s*\.\s*(?:"[^"]+"|[A-Za-z_][\w$#]*))?\s+COMPILE\b',
    re.IGNORECASE)


# ALTER TABLE t MODIFY ("SYS_NC_OID$" DEFAULT SYS_OP_GUID()) -- exp's
# statement for an object table's object identifiers, which nothing here has.
_ALTER_OBJECT_ID = re.compile(
    r"""^\s*ALTER\s+TABLE\s+\S+\s+MODIFY\s*\(\s*"?SYS_NC_OID\$"?\s+DEFAULT\s+\(?\s*SYS_OP_GUID\s*\(\s*\)\s*\)?\s*\)\s*;?\s*$""",
    re.IGNORECASE)


# ALTER TABLE t ADD (SCOPE FOR (col) IS ...): where a REF may point; a REF
# here is text, and points nowhere the engine checks.
_ALTER_REF_SCOPE = re.compile(r"""^\s*ALTER\s+TABLE\s+\S+\s+ADD\s*\(\s*SCOPE\s+FOR\b""", re.IGNORECASE)


_ALTER_TABLE_ALL_TRIGGERS = re.compile(
    r"""^\s*ALTER\s+TABLE\s+
         ("[^"]+"|[A-Za-z_][\w$#]*(?:\s*\.\s*[A-Za-z_][\w$#]*)?)
         \s+(DISABLE|ENABLE)\s+ALL\s+TRIGGERS\s*;?\s*$
    """,
    re.IGNORECASE | re.VERBOSE)


# ALTER TABLE <t> {DISABLE|ENABLE} [VALIDATE|NOVALIDATE] CONSTRAINT <c>
# -- Oracle's per-constraint toggle, the companion to the all-triggers
# dance.  Dump restore scripts emit a trailing block of ``ALTER TABLE t
# ENABLE CONSTRAINT c`` after bulk-loading data with the FKs disabled.
# Neither engine underneath here lets a constraint be turned off and
# back on at runtime, so this is accepted as a no-op (the constraint is
# always on from CREATE time, and nothing a user script does inside the
# session can make it misbehave).
_ALTER_TABLE_CONSTRAINT = re.compile(
    r"""^\s*ALTER\s+TABLE\s+
         ("[^"]+"|[A-Za-z_][\w$#]*(?:\s*\.\s*[A-Za-z_][\w$#]*)?)
         \s+(DISABLE|ENABLE)
         (?:\s+(?:NO)?VALIDATE)?
         \s+CONSTRAINT\s+
         ("[^"]+"|[A-Za-z_][\w$#]*)
         \s*(?:USING\s+INDEX(?:\s+[^;]*)?)?
         \s*;?\s*$
    """,
    re.IGNORECASE | re.VERBOSE)


_TABLE_NAME = r'(?:"[^"]+"|[A-Za-z_][\w$#]*)(?:\s*\.\s*(?:"[^"]+"|[A-Za-z_][\w$#]*))?'
_DROP_COLUMNS = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?P<table>%s)\s+(?:(?P<unused>SET\s+UNUSED)|DROP)\s+"
    r"(?:COLUMN\s+(?P<one>\"[^\"]+\"|[A-Za-z_][\w$#]*)|\((?P<list>[^()]*)\))"
    r"(?P<tail>(?:\s+(?:CASCADE\s+CONSTRAINTS|INVALIDATE|ONLINE|CHECKPOINT\s+\d+))*)\s*;?\s*$"
    % _TABLE_NAME, re.IGNORECASE)
_DROP_UNUSED = re.compile(
    r"^\s*ALTER\s+TABLE\s+%s\s+DROP\s+(?:UNUSED\s+COLUMNS|COLUMNS\s+CONTINUE)"
    r"(?:\s+CHECKPOINT\s+\d+)?\s*;?\s*$" % _TABLE_NAME, re.IGNORECASE)


def _collection_subquery(columns, rows, engine_name):
    """``(SELECT ? AS COLUMN_VALUE UNION ALL SELECT ? ...)`` and its binds: the
    rows of TABLE(coll).  An empty collection still has its columns.

    A plain name goes in unquoted, so it folds as the query's own references
    do: Postgres keeps a quoted "COLUMN_VALUE" upper case and folds an
    unquoted column_value to lower, and the two never met."""
    heads = [str(c).upper() if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(c))
             and str(c).upper() not in _SQL_WORDS else '"%s"' % str(c).upper()
             for c in columns]
    from_dual = " FROM DUAL" if engine_name == "mariadb" else ""
    if not rows:
        empty = ", ".join("NULL AS %s" % h for h in heads)
        return "(SELECT %s%s WHERE 1 = 0)" % (empty, " FROM DUAL" if engine_name == "mariadb" else ""), []
    one = "SELECT " + ", ".join("? AS %s" % h for h in heads) + from_dual
    values = [v for row in rows for v in row]
    return "(" + " UNION ALL ".join([one] * len(rows)) + ")", values


def _alias_follows(sql, position):
    """Whether a name follows ``position`` that is an alias, not the next clause."""
    found = re.match(r"\s*(?:AS\s+)?(\"[^\"]+\"|[A-Za-z_][\w$#]*)", sql[position:], re.IGNORECASE)
    if not found:
        return False
    word = found.group(1)
    return word.startswith('"') or word.upper() not in _SQL_WORDS | {
        "WHERE", "GROUP", "ORDER", "CONNECT", "START", "UNION", "MINUS", "INTERSECT", "EXCEPT",
        "FETCH", "OFFSET", "FOR", "WINDOW", "MODEL", "PIVOT", "UNPIVOT", "RETURNING", "LIMIT"}


# EXTRACT(field FROM value) as SQLite has it: strftime, which reads the ISO
# text a date is kept as here. Oracle returns a number; SECOND keeps its
# fraction, as Oracle's does for a TIMESTAMP.
_EXTRACT_FIELDS = {"YEAR": "%Y", "MONTH": "%m", "DAY": "%d",
                   "HOUR": "%H", "MINUTE": "%M"}
_EXTRACT_HEAD = re.compile(r"\bEXTRACT\s*\(", re.IGNORECASE)
_EXTRACT_BODY = re.compile(r"^\s*(YEAR|MONTH|DAY|HOUR|MINUTE|SECOND)\s+FROM\s+(.+?)\s*$",
                           re.IGNORECASE | re.DOTALL)


def rewrite_extract(sql, dialect="sqlite"):
    """``EXTRACT(YEAR FROM d)`` -> ``CAST(strftime('%Y', d) AS INTEGER)`` for
    SQLite, which has no EXTRACT: the statement was a syntax error at FROM.
    DuckDB has EXTRACT, but its SECOND is a whole number (30 for 30.25), so
    there SECOND alone is taken from the microseconds.  A field this cannot
    map (TIMEZONE_HOUR ...) is left for the engine."""
    if "extract" not in sql.lower():
        return sql
    code = re.sub(r"'(?:[^']|'')*'", lambda m: "'" + " " * (len(m.group(0)) - 2) + "'", sql)
    out, at = [], 0
    for m in _EXTRACT_HEAD.finditer(code):
        if m.start() < at:
            continue                                   # inside one already rewritten
        open_at = m.end() - 1
        inner, after = _balanced(sql, open_at)
        body = _EXTRACT_BODY.match(inner) if inner is not None else None
        if body is None:
            continue
        field, value = body.group(1).upper(), rewrite_extract(body.group(2), dialect)
        if dialect == "duckdb":
            if field != "SECOND":
                continue                               # DuckDB's own is right
            text = "(date_part('microseconds', %s) / 1000000.0)" % value
        elif field == "SECOND":
            text = "CAST(strftime('%%f', %s) AS REAL)" % value
        else:
            text = "CAST(strftime('%s', %s) AS INTEGER)" % (_EXTRACT_FIELDS[field], value)
        out.append(sql[at:m.start()])
        out.append(text)
        at = after
    out.append(sql[at:])
    return "".join(out)


# CAST(x AS DATE / TIMESTAMP) on SQLite, which gives an unknown type name
# NUMERIC affinity: '1950-06-15 11:59:59' became 1950.  A DATE keeps its time
# of day and loses a fraction, as Oracle's does; a TIMESTAMP keeps both.
_CAST_HEAD = re.compile(r"\bCAST\s*\(", re.IGNORECASE)
_CAST_TO_DATE = re.compile(
    r"^(?P<value>.+)\s+AS\s+(?P<type>DATE|TIMESTAMP)\s*(?:\(\s*\d+\s*\))?"
    r"(?:\s+WITH\s+(?:LOCAL\s+)?TIME\s+ZONE)?\s*$", re.IGNORECASE | re.DOTALL)


def rewrite_cast_dates(sql, backend="sqlite"):
    """``CAST(x AS DATE)`` -> ``datetime(x)``, ``CAST(x AS TIMESTAMP[(n)])`` ->
    ``strftime('%Y-%m-%d %H:%M:%f', x)``, for SQLite; nested casts in turn.
    MariaDB has no TIMESTAMP to cast to -- its type is DATETIME -- and failed
    the statement; there CAST(x AS TIMESTAMP) is CAST(x AS DATETIME(6))."""
    if not _CAST_HEAD.search(sql):
        return sql
    code = re.sub(r"'(?:[^']|'')*'", lambda m: "'" + " " * (len(m.group(0)) - 2) + "'", sql)
    out, at = [], 0
    for m in _CAST_HEAD.finditer(code):
        if m.start() < at:
            continue
        inner, after = _balanced(sql, m.end() - 1)
        found = _CAST_TO_DATE.match(inner) if inner is not None else None
        if found is None:
            continue
        value = rewrite_cast_dates(found.group("value").strip(), backend)
        if backend == "mariadb":
            if found.group("type").upper() == "DATE":
                continue
            text = "CAST(%s AS DATETIME(6))" % value
        elif found.group("type").upper() == "DATE":
            text = "datetime(%s)" % value
        else:
            text = "strftime('%%Y-%%m-%%d %%H:%%M:%%f', %s)" % value
        out.append(sql[at:m.start()])
        out.append(text)
        at = after
    out.append(sql[at:])
    return "".join(out)


# A date written as Oracle's default format shows it -- '28-FEB-07' -- as an
# argument to one of Oracle's date functions. MariaDB reads only ISO text as a
# date, so MONTHS_BETWEEN('28-feb-07', ...), ADD_MONTHS, LAST_DAY ... were NULL
# there; SQLite's and DuckDB's functions are sqlingpl's and read it already.
_DMON_FUNCTIONS = re.compile(
    r"\b(MONTHS_BETWEEN|ADD_MONTHS|LAST_DAY|NEXT_DAY)\s*\(", re.IGNORECASE)
_DMON_LITERAL = re.compile(r"'(\d{1,2})-([A-Za-z]{3})-(\d{2}|\d{4})'")
_MONTHS = {m: i for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}


def rewrite_dmon_literals(sql):
    """``'28-feb-07'`` inside MONTHS_BETWEEN / ADD_MONTHS / LAST_DAY / NEXT_DAY
    as ``'2007-02-28'``.  A two-digit year is Oracle's RR: 00-49 the 2000s,
    50-99 the 1900s.  Any other string is left alone."""
    if not _DMON_FUNCTIONS.search(sql):
        return sql
    out, at = [], 0
    for m in _DMON_FUNCTIONS.finditer(sql):
        if m.start() < at:
            continue
        inner, after = _balanced(sql, m.end() - 1)
        if inner is None:
            continue

        def iso(lit):
            day, mon, year = int(lit.group(1)), lit.group(2).upper(), lit.group(3)
            if mon not in _MONTHS:
                return lit.group(0)
            y = int(year)
            if len(year) == 2:
                y += 2000 if y < 50 else 1900
            return "'%04d-%02d-%02d'" % (y, _MONTHS[mon], day)
        out.append(sql[at:m.end()])
        out.append(_DMON_LITERAL.sub(iso, inner))
        out.append(")")
        at = after
    out.append(sql[at:])
    return "".join(out)


def _balanced(sql, open_position):
    """Text inside the parentheses at ``open_position``, and the index past ``)``.

    Returns (None, None) if they are not balanced.  Quotes are respected so a
    bracket inside a literal does not confuse the count.
    """
    depth = 0
    position = open_position
    in_string = False
    while position < len(sql):
        char = sql[position]
        if in_string:
            in_string = char != "'"
        elif char == "'":
            in_string = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return sql[open_position + 1:position], position + 1
        position += 1
    return None, None


def _dotted_reference(matches, index):
    """At ``index``, is the next thing ``. name``?  Returns (name, consumed)."""
    i = index
    while i < len(matches) and matches[i].group(0).isspace():
        i += 1
    if i >= len(matches) or matches[i].group(0) != ".":
        return None
    i += 1
    while i < len(matches) and matches[i].group(0).isspace():
        i += 1
    if i >= len(matches):
        return None
    name = matches[i].group(0)
    if not (name[:1].isalpha() or name[:1] == "_"):
        return None
    return name, (i - index) + 1


def detect_engine(connection):
    """Name the engine behind a driver connection.  Defaults to sqlite."""
    if connection is None:
        return "sqlite"
    if isinstance(connection, sqlite3.Connection):
        return "sqlite"
    if "duckdb" in type(connection).__module__.lower():
        return "duckdb"
    return "sqlite"


def _decimal_replacement(match):
    """``NUMBER(p[,s])`` -> an engine type that fits.

    Scale-zero columns promote to native integer types where they fit:
    ``INTEGER`` for p ≤ 9 (32-bit signed max 2_147_483_647, so 9 digits
    always fits), ``BIGINT`` for p ≤ 18 (64-bit signed max
    9_223_372_036_854_775_807, so 18 digits always fits).  Postgres
    stores those in 4 and 8 bytes rather than the variable-length
    numeric arithmetic the fallback DECIMAL would require, and
    sqlingpl's ``X / Y`` rewrite keeps division Oracle-shaped
    regardless of operand type.  Scale > 0 or precision > 18 falls
    back to DECIMAL(p,s), clamped to DuckDB's 38-digit limit.  Oracle
    allows a negative scale (round to tens, hundreds); DuckDB does
    not, so it is clamped to zero -- which then promotes to integer.
    """
    precision = min(int(match.group(1)), 38)
    scale_raw = match.group(2)
    scale = int(scale_raw) if scale_raw is not None else 0
    scale = min(max(scale, 0), precision)
    if scale == 0:
        if precision <= 9:
            return "INTEGER"
        if precision <= 18:
            return "BIGINT"
    return "DECIMAL(%d,%d)" % (precision, scale)


def _star_precision(match):
    """NUMBER(*[,s]) -> NUMBER(38[,s]).

    Oracle's asterisk means "the default precision", and the default is 38 --
    which is also its maximum. DDL generated from the dictionary writes columns
    that way, so real scripts carry it.

    Left spelled NUMBER rather than converted here: the DuckDB pass turns
    NUMBER(38,2) into DECIMAL like any other sized number, and SQLite keeps a
    type name it can read back from PRAGMA table_info.
    """
    scale = match.group(1)
    return "NUMBER(38%s)" % (scale.rstrip() if scale else "")


def _decimal_to_sqlite(value):
    """Store integral Decimals as INTEGER so COUNT(*) comparisons behave."""
    if value == value.to_integral_value():
        try:
            return int(value)
        except (ValueError, OverflowError):
            return float(value)
    return float(value)


def _from_db(value):
    """Convert a driver value into its PL/SQL runtime representation: a
    float as the decimal it stands for (types.float_decimal)."""
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return Decimal(repr(value))
        from .types import float_decimal
        return float_decimal(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)
    # A whole object column read in a query arrives as tagged JSON
    # (object_types.rewrite_references) and leaves here an object again.
    if isinstance(value, str) and value.startswith("{") and '"__type__"' in value:
        return object_types.to_object(value)
    return value


def _duckdb_rowcount(result):
    """DuckDB reports affected rows as a single-cell result, when at all."""
    try:
        rows = result.fetchall()
    except Exception:
        return 0
    if rows and rows[0] and isinstance(rows[0][0], int):
        return rows[0][0]
    return 0


def _plsql_session_scoped(method):
    """The engine, called by a host directly (formsrt's block queries), still
    formats dates the way its interpreter's session says (NLS_DATE_FORMAT)."""
    import functools

    @functools.wraps(method)
    def scoped(self, *args, **kwargs):
        date_format = getattr(getattr(self, "plsql", None), "nls_date_format", None)
        if date_format is None:
            return method(self, *args, **kwargs)
        with _formats.session_formats(date_format):
            return method(self, *args, **kwargs)
    return scoped


for _name in ("execute", "open_cursor"):
    setattr(SqlEngine, _name, _plsql_session_scoped(getattr(SqlEngine, _name)))
del _name
