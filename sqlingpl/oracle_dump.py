"""A loaded database, written back out as Oracle scripts.

An export as a customer sends it rarely runs end to end: views come before
the views they read, files depend on each other in both directions, data
arrives before the tables its foreign keys point at.  Once it has been
loaded here (formsrt's Save database bundle), everything it holds is known --
every table, row, constraint, view, program unit, trigger and grant -- and
can be written out again in an order that runs:

    01_users.sql        users and roles
    02_tables.sql       sequences, then tables (columns, defaults, NOT NULL)
    03_data_<owner>.sql the rows, one file per schema
    04_standins.sql     (optional) stand-ins for objects the export lacks --
                        before the keys, which may point at them
    05_keys.sql         indexes, then primary/unique keys, foreign keys, checks
    06_views.sql        views, each FORCE, in dependency order
    07_plsql.sql        types, package specs, functions, procedures, bodies
    08_triggers.sql     triggers -- after the data, so none fires on the load
    09_grants.sql       grants and comments
    10_compile.sql      DBMS_UTILITY.COMPILE_SCHEMA for each schema
    run_all.sql         all of the above, in order

The text comes from the engine's own catalog: program units and triggers as
they were written; tables, views and indexes from SQLite, with the SQLite
spellings the load introduced turned back into Oracle (``SYSDATE()``,
``CONCAT(a, b, c)``, ``nextval('S')``, ``datetime(d, ... ' days')``,
``temp."V"``, ``LIMIT n``).  Whatever cannot be turned back is listed in the
report rather than guessed at.

The bundle is SQLite, which does not hold a VARCHAR2 to its length; a value
longer than its column would be refused by Oracle, so the column is widened
(and reported).  Keys the load could not enforce are checked against the
data, and any that the rows break are reported before anyone runs them.
"""
import os
import re
from decimal import Decimal

from .sql_engine import _balanced, _rewrite_nested, _split_arguments

SKIP_SCHEMAS = {"MAIN", "TEMP", "SQLINGPL_SYS"}
DEFAULT_PASSWORD = "Change_Me_1"


def oracle_case(name):
    """A name made unquoted is upper case in Oracle; the engine kept it as
    typed (``emp``).  A name in mixed or upper case was quoted on purpose."""
    name = name.replace('"', "")
    return name.upper() if name == name.lower() else name


# Oracle's reserved words (V$RESERVED_WORDS, RESERVED = 'Y'): a name that is
# one has to stay quoted.  COLUMN_VALUE and NESTED_TABLE_ID are pseudo-column
# names, not reserved: tables use them as ordinary columns (one export's error logs).
RESERVED = set("""ACCESS ADD ALL ALTER AND ANY AS ASC AUDIT BETWEEN BY CHAR CHECK CLUSTER
COLUMN COMMENT COMPRESS CONNECT CREATE CURRENT DATE DECIMAL DEFAULT DELETE DESC
DISTINCT DROP ELSE EXCLUSIVE EXISTS FILE FLOAT FOR FROM GRANT GROUP HAVING IDENTIFIED
IMMEDIATE IN INCREMENT INDEX INITIAL INSERT INTEGER INTERSECT INTO IS LEVEL LIKE LOCK LONG
MAXEXTENTS MINUS MLSLABEL MODE MODIFY NOAUDIT NOCOMPRESS NOT NOWAIT NULL NUMBER
OF OFFLINE ON ONLINE OPTION OR ORDER PCTFREE PRIOR PUBLIC RAW RENAME RESOURCE REVOKE ROW ROWID
ROWNUM ROWS SELECT SESSION SET SHARE SIZE SMALLINT START SUCCESSFUL SYNONYM SYSDATE TABLE THEN
TO TRIGGER UID UNION UNIQUE UPDATE USER VALIDATE VALUES VARCHAR VARCHAR2 VIEW WHENEVER WHERE
WITH""".split())
_PLAIN = re.compile(r"^[A-Z][A-Z0-9_$#]*$")


# While a dump runs, a name that needs quotes is written as clean_name has
# it instead: {old: new} as decided (or as a --renames file said), and the
# names left quoted because two would clean to one.
_NAMES = {}
_KEEP = set()
_RENAMING = [False]


# Roles every Oracle database has: granted by name, never created or renamed.
ORACLE_ROLES = {"CONNECT", "RESOURCE", "DBA", "PUBLIC", "SELECT_CATALOG_ROLE",
                "EXECUTE_CATALOG_ROLE", "EXP_FULL_DATABASE", "IMP_FULL_DATABASE",
                "DATAPUMP_EXP_FULL_DATABASE", "DATAPUMP_IMP_FULL_DATABASE",
                "SCHEDULER_ADMIN", "AQ_ADMINISTRATOR_ROLE", "AQ_USER_ROLE", "JAVAUSERPRIV"}


def role_name(name):
    """A role as GRANT and CREATE ROLE write it.  Oracle's own (CONNECT,
    RESOURCE ...) are reserved words that are still written bare; any other
    role is named like everything else."""
    bare = oracle_case(name)
    return bare.upper() if bare.upper() in ORACLE_ROLES else q(bare)


def needs_quotes(name):
    return not (_PLAIN.match(name) and name not in RESERVED and len(name) <= 128)


def q(name):
    """The name as Oracle reads it, unquoted wherever it can be.  During a
    dump a name that would need quotes -- mixed case, a space or other
    character an unquoted name cannot hold, a reserved word -- is renamed
    (clean_name); outside one, it is quoted."""
    name = oracle_case(name)
    if not needs_quotes(name):
        return name
    if _RENAMING[0] and name not in _KEEP:
        new = _NAMES.get(name)
        if new is None:
            new = _NAMES[name] = clean_name(name, "NAME")
        return new
    return '"%s"' % name


# A string literal or comment (left as it is), or a double-quoted name.
_IDENT_OR_SKIP = re.compile("'(?:[^']|'')*'|--[^\\n]*|/\\*.*?\\*/|\"([^\"]+)\"", re.DOTALL)


def _upper_quoted(text):
    """A name list as the catalog keeps it (``"EMP_ID", "placed"``), each name
    through q(): ``EMP_ID, PLACED``.  A lower-case quoted name is one the
    engine kept as typed, unquoted -- upper case in Oracle."""
    return re.sub(r'"([^"]+)"', lambda m: q(m.group(1)), text)


# Tables and views renamed for this dump: {(OWNER, name as Oracle reads it):
# new name}.  Set by OracleDump.run for the length of a dump.
_RENAMES = {}


def qq(owner, name):
    new = _RENAMES.get((oracle_case(owner), oracle_case(name)))
    return "%s.%s" % (q(owner), new or q(name))


def clean_name(name, kind="TABLE"):
    """A name that needs no quotes: upper case, runs of whitespace as one
    underscore, every other character an unquoted name cannot hold dropped,
    a letter first, never a reserved word."""
    s = re.sub(r"\s+", "_", name.replace('"', "").strip()).upper()
    s = re.sub(r"[^A-Z0-9_$#]", "", s)
    s = re.sub(r"_{2,}", "_", s).strip("_")
    if not s or not s[0].isalpha():
        s = ("V_" if kind == "VIEW" else "T_") + s
    if s in RESERVED:
        s += "_"
    return s[:128]


# -- SQLite spellings back to Oracle ------------------------------------------

_BARE_CALLS = re.compile(r"(?i)\b(SYSDATE|SYSTIMESTAMP|USER|UID|LOCALTIMESTAMP|CURRENT_DATE"
                         r"|CURRENT_TIMESTAMP)\s*\(\s*\)")
_NEXTVAL = re.compile(r"(?i)\bnextval\s*\(\s*'([^']+)'\s*\)")
_TEMP_REF = re.compile(r'(?i)(?<![\w$#."])temp\s*\.\s*"([^"]+)"')
_ROWNUM_LIMIT = re.compile(r"(?i)\bAND\s+1\s*=\s*1\s+LIMIT\s+(\d+)")
_LIMIT = re.compile(r"(?i)\bLIMIT\s+(\d+)\b")
_CONCAT = re.compile(r"(?<![\w.$#])CONCAT\s*\(", re.IGNORECASE)
_DATETIME = re.compile(r"(?<![\w.$#])datetime\s*\(", re.IGNORECASE)
_DAYS = re.compile(r"(?is)^\s*CONCAT\s*\(\s*(.*?)\s*,\s*'\s*days\s*'\s*\)\s*$")
SQLITE_ONLY = re.compile(r"(?i)\b(julianday|strftime|ifnull|printf|datetime|date\s*\(|"
                         r"group_concat|sqlingpl_\w+)")


def _concat(arguments):
    return "(%s)" % " || ".join(a.strip() for a in arguments)


def _datetime(arguments):
    if len(arguments) == 2:
        days = _DAYS.match(arguments[1])
        if days:
            return "(%s + %s)" % (arguments[0].strip(), days.group(1))
    if len(arguments) == 1:
        # SQLite's own datetime(x): a date written as text, or a column.
        arg = arguments[0].strip()
        m = re.match(r"^'(\d{4}-\d\d-\d\d)( \d\d:\d\d(?::\d\d)?)?'$", arg)
        if m:
            if m.group(2):
                mask = "YYYY-MM-DD HH24:MI:SS" if m.group(2).count(":") == 2 else "YYYY-MM-DD HH24:MI"
                return "TO_DATE('%s%s', '%s')" % (m.group(1), m.group(2), mask)
            return "TO_DATE('%s', 'YYYY-MM-DD')" % m.group(1)
        if not arg.startswith("'"):
            return arg
    return "datetime(%s)" % ", ".join(arguments)


def to_oracle(sql, temp_names=None):
    """SQL as the load stored it for SQLite, back in Oracle's words."""
    if not sql:
        return sql
    sql = sqlite_quotes(sql)
    sql = _BARE_CALLS.sub(lambda m: m.group(1), sql)
    sql = _NEXTVAL.sub(lambda m: "%s.NEXTVAL" % ".".join(q(p) for p in m.group(1).split(".")), sql)
    if temp_names:
        def temp(m):
            owner_view = temp_names.get(m.group(1))
            if owner_view is None and "$" in m.group(1):
                owner_view = tuple(m.group(1).split("$", 1))
            return qq(*owner_view) if owner_view else m.group(0)
        sql = _TEMP_REF.sub(temp, sql)
    sql = _ROWNUM_LIMIT.sub(r"AND ROWNUM <= \1", sql)
    sql = _LIMIT.sub(r"FETCH FIRST \1 ROWS ONLY", sql)
    if _DATETIME.search(sql):
        sql = _rewrite_nested(sql, [(_DATETIME, _datetime)])
    if _CONCAT.search(sql):
        sql = _rewrite_nested(sql, [(_CONCAT, _concat)])
    return sql


# -- table DDL ----------------------------------------------------------------

_TABLE_HEAD = re.compile(r'(?is)^\s*CREATE\s+TABLE\s+(?:"[^"]+"|[\w$#]+)(?:\s*\.\s*(?:"[^"]+"|[\w$#]+))?\s*\(')
_ITEM_NAME = re.compile(r'(?s)^\s*("([^"]+)"|([A-Za-z_][\w$#]*))\s*(.*)$')
_TABLE_ITEM = re.compile(r"(?i)^\s*(CONSTRAINT|PRIMARY\s+KEY|UNIQUE|CHECK|FOREIGN\s+KEY)\b")
_TYPE = re.compile(r"(?is)^([A-Z][A-Z0-9_]*(?:\s+PRECISION)?(?:\s*\(\s*[\d*]+\s*(?:,\s*\d+\s*)?"
                   r"(?:BYTE|CHAR)?\s*\))?(?:\s+WITH(?:\s+LOCAL)?\s+TIME\s+ZONE)?)")
_LENGTHED = re.compile(r"(?i)^(VARCHAR2|VARCHAR|NVARCHAR2|CHAR|NCHAR|RAW)\s*\(\s*(\d+)\s*(BYTE|CHAR)?\s*\)$")


# The types SQLite gives a CREATE TABLE ... AS SELECT's columns (and a
# column declared with no type at all), as Oracle types.
SQLITE_TYPES = {"NUM": "NUMBER", "INT": "NUMBER", "REAL": "NUMBER", "NUMERIC": "NUMBER",
                "DATETIME": "DATE", "BOOLEAN": "NUMBER(1)", "DOUBLE": "NUMBER",
                "TEXT": "VARCHAR2(4000)", "": "VARCHAR2(4000)", "BLOB": "BLOB"}


_IDENTITY_DEFAULT = re.compile(r"(?i)\bDEFAULT\s*\(\s*nextval\s*\(\s*'(ISEQ\$\$_[^']+)'\s*\)\s*\)")


class Column:
    def __init__(self, name, type_, rest):
        self.name, self.type, self.rest = name, type_, rest
        self.identity = False
        self.identity_sequence = None
        self.sqlite_type = None

    @property
    def base(self):
        return re.match(r"[A-Za-z0-9_]+", self.type or "VARCHAR2").group(0).upper()


def sqlite_quotes(sql):
    """``[Order Details]`` and backticks -- SQLite's other ways of quoting a
    name -- as Oracle's double quotes, outside string literals."""
    if "[" not in sql and "`" not in sql:
        return sql
    out, i = [], 0
    for m in re.finditer(r"'(?:[^']|'')*'|\[([^\]]+)\]|`([^`]+)`", sql):
        out.append(sql[i:m.start()])
        if m.group(0).startswith("'"):
            out.append(m.group(0))
        else:
            out.append('"%s" ' % (m.group(1) or m.group(2)))
        i = m.end()
    out.append(sql[i:])
    return "".join(out)


_FK_ACTIONS = re.compile(r"(?is)\s+ON\s+(?:UPDATE|DELETE)\s+NO\s+ACTION|\s+ON\s+UPDATE\s+"
                         r"(?:CASCADE|SET\s+NULL|SET\s+DEFAULT|RESTRICT)|\s+ON\s+DELETE\s+"
                         r"(?:RESTRICT|SET\s+DEFAULT)|\s+MATCH\s+(?:SIMPLE|FULL|PARTIAL)")
_COLUMN_FK = re.compile(r'(?is)(?:\bCONSTRAINT\s+("[^"]+"|[\w$#]+)\s+)?\bREFERENCES\s+'
                        r'("[^"]+"|[\w$#]+(?:\s*\.\s*(?:"[^"]+"|[\w$#]+))?)\s*(\([^)]*\))?'
                        r'((?:\s+ON\s+(?:DELETE|UPDATE)\s+(?:NO\s+ACTION|CASCADE|SET\s+NULL|'
                        r'SET\s+DEFAULT|RESTRICT))*)')
_DEFAULT = re.compile(r"(?is)\bDEFAULT\s+(\((?:[^()]|\([^()]*\))*\)|'(?:[^']|'')*'|[^\s,]+)")


def oracle_fk(text):
    """A foreign key's clauses as Oracle takes them: no ON UPDATE (Oracle has
    none), no NO ACTION (its default, not a word it accepts), no MATCH."""
    return _FK_ACTIONS.sub("", text).strip()


def default_first(rest):
    """Oracle wants DEFAULT ahead of the column's constraints; SQLite takes
    ``NOT NULL DEFAULT 0`` too."""
    m = _DEFAULT.search(rest)
    if m is None or m.start() == 0:
        return rest
    return ("DEFAULT %s %s" % (m.group(1), (rest[:m.start()] + rest[m.end():]).strip())).strip()


def parse_table(sql):
    """([Column], [table-level item]) from a stored CREATE TABLE."""
    sql = sqlite_quotes(sql)
    m = _TABLE_HEAD.match(sql)
    inner, _close = _balanced(sql, m.end() - 1)
    columns, items = [], []
    for item in _split_arguments(inner):
        if not item.strip():
            continue
        if _TABLE_ITEM.match(item):
            items.append(item.strip())
            continue
        named = _ITEM_NAME.match(item)
        name = named.group(2) or named.group(3).upper()
        rest = named.group(4).strip()
        t = _TYPE.match(rest)
        type_ = re.sub(r"\s+", " ", t.group(1)).strip() if t else ""
        column = Column(name, type_, rest[t.end():].strip() if t else rest)
        iseq = _IDENTITY_DEFAULT.search(column.rest)
        if iseq:
            # an identity column made since 2026-10-19: a sequence of its own behind it
            # (sql_engine._rewrite_identity_sqlite), its kind in the definition
            column.identity = ("ALWAYS" if "sqlingpl:identity always" in column.rest
                               else "BY DEFAULT ON NULL" if re.search(r"(?i)ON\s+CONFLICT\s+REPLACE", column.rest)
                               else "BY DEFAULT")
            column.identity_sequence = iseq.group(1)
            column.rest = _IDENTITY_DEFAULT.sub("", column.rest)
            column.rest = re.sub(r"(?i)\bNOT\s+NULL(\s+ON\s+CONFLICT\s+REPLACE)?|/\*sqlingpl:identity always\*/",
                                 "", column.rest)
            column.rest = re.sub(r"\s{2,}", " ", column.rest).strip()
            if type_.upper() == "INT":
                column.type = type_ = "INTEGER"
        elif type_.upper() == "INTEGER" and re.search(r"(?i)\bPRIMARY\s+KEY\b", column.rest):
            # The load's spelling of an IDENTITY column (SQLite numbers a
            # column only when it is INTEGER PRIMARY KEY), and SQLite's own
            # AUTOINCREMENT key.
            column.identity = True
            column.rest = re.sub(r"(?i)\bPRIMARY\s+KEY(\s+AUTOINCREMENT)?", "", column.rest)
            column.rest = re.sub(r"(?i)\bNOT\s+NULL\b", "", column.rest).strip()
        sqlite_type = SQLITE_TYPES.get(column.type.upper())
        if sqlite_type is not None:
            column.sqlite_type = column.type or "(none)"
            column.type = sqlite_type
        columns.append(column)
    return columns, items


# -- literals -------------------------------------------------------------------

_DATE = re.compile(r"^(-?\d{4})-(\d\d)-(\d\d)(?:[ T](\d\d):(\d\d)(?::(\d\d)(\.\d+)?)?)?$")
_NUMBER = re.compile(r"^[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$")
CHUNK = 1000


def string_literal(text, clob=False):
    """``'...'`` that SQL*Plus and Oracle both take: no raw line breaks (a
    blank line ends a statement in SQL*Plus), no line over its limit, and
    past 4000 bytes TO_CLOB pieces -- a VARCHAR2 literal stops there."""
    clob = clob or len(text.encode("utf-8")) > 4000
    pieces = []
    for n, line in enumerate(text.replace("\r\n", "\n").split("\n")):
        if n:
            pieces.append("CHR(10)")
        line_pieces = [line[i:i + CHUNK] for i in range(0, len(line), CHUNK)] or ([""] if not n else [])
        for chunk in line_pieces:
            chunk = chunk.replace("\r", "' || CHR(13) || '")
            lit = "'%s'" % chunk.replace("'", "''")
            pieces.append("TO_CLOB(%s)" % lit if clob else lit)
    pieces = [p for p in pieces if p != "''"] or ["''"]
    if clob and pieces[0] == "CHR(10)":
        pieces.insert(0, "TO_CLOB('')")
    return "\n  || ".join(pieces) if len(pieces) > 1 else pieces[0]


def literal(value, column):
    if value is None or value == "":
        return "NULL"            # Oracle's '' is NULL; say so outright
    base = column.base
    if base in ("DATE", "TIMESTAMP"):
        text = str(value).strip()
        m = _DATE.match(text)
        if m:
            y, mo, d, h, mi, s, frac = m.groups()
            stamp = "%s-%s-%s %s:%s:%s" % (y, mo, d, h or "00", mi or "00", s or "00")
            if base == "TIMESTAMP" or frac:
                return "TO_TIMESTAMP('%s%s', 'YYYY-MM-DD HH24:MI:SS.FF')" % (stamp, frac or ".0")
            return "TO_DATE('%s', 'YYYY-MM-DD HH24:MI:SS')" % stamp
        return string_literal(text)
    if base in ("NUMBER", "INTEGER", "INT", "FLOAT", "DECIMAL", "NUMERIC", "BINARY_DOUBLE",
                "BINARY_FLOAT", "SMALLINT", "REAL", "DOUBLE"):
        if isinstance(value, bool):
            return "1" if value else "0"
        if isinstance(value, int):
            return str(value)
        if isinstance(value, (float, Decimal)):
            text = repr(value) if isinstance(value, float) else str(value)
            return text[:-2] if text.endswith(".0") else text
        text = str(value).strip()
        return text if _NUMBER.match(text) else string_literal(text)
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        if len(data) <= 1000:
            return "HEXTORAW('%s')" % data.hex().upper()
        return "NULL"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return string_literal(str(value), clob=base in ("CLOB", "NCLOB"))


def wrap(items, width=200):
    """``a, b, c`` over as many lines as keep each under ``width`` -- SQL*Plus
    refuses a line past 2499 characters."""
    lines, line = [], ""
    for item in items:
        piece = item if not line else ", " + item
        if line and len(line) + len(piece) > width:
            lines.append(line + ",")
            line = item
        else:
            line += piece
    lines.append(line)
    return "\n  ".join(lines)


def short_lines(text, limit=2000):
    """Break any line past ``limit`` after a comma that is outside quotes and
    before any ``--`` comment, so SQL*Plus (2499 a line) takes it."""
    out = []
    for line in text.split("\n"):
        while len(line) > limit:
            cut, quote, i = -1, None, 0
            while i < min(len(line), limit):
                ch = line[i]
                if quote:
                    if ch == quote:
                        quote = None
                elif ch in "'\"":
                    quote = ch
                elif line.startswith("--", i):
                    break
                elif ch == ",":
                    cut = i
                i += 1
            if cut < 0:
                break
            out.append(line[:cut + 1])
            line = "  " + line[cut + 1:].lstrip()
        out.append(line)
    return "\n".join(out)


# -- the dump -------------------------------------------------------------------

class OracleDump:
    def __init__(self, engine, out_dir, widen=None, standins=None, data=True,
                 skip_data=(), password=DEFAULT_PASSWORD, say=None, renames=None,
                 main_owner=None):
        self.engine = engine
        self.conn = engine.connection
        self.out = out_dir
        self.widen = {k.upper(): int(v) for k, v in (widen or {}).items()}
        self.standins = standins
        self.data = data
        self.skip_data = {s.upper() for s in skip_data}
        self.password = password
        self.say = say or (lambda *a: None)
        self.notes = []
        self.counts = {}
        self.sys = "sqlingpl_sys"
        temp = getattr(engine, "temp_views", {}) or {}
        self.temp_names = {t: ov for ov, t in temp.items()}
        self.renames_file = renames
        # Tables in SQLite's main schema belong to no Oracle user (a bundle
        # made from SQLite, like the Northwind sample); written under this
        # owner when one is given.
        self.main_owner = main_owner.upper() if main_owner else None
        self.renames = {}          # (owner, old) -> (kind, new)
        self._rename_re = None

    # -- reading ---------------------------------------------------------

    def rows(self, sql, params=()):
        return self.conn.execute(sql, params).fetchall()

    def schemas(self):
        names = [r[1] for r in self.rows("PRAGMA database_list")]
        out = [(n, n.upper()) for n in names if n.upper() not in SKIP_SCHEMAS]
        if self.main_owner and self.main_owner not in {o for _, o in out}:
            out.insert(0, ("main", self.main_owner))
        return out

    def note(self, text):
        self.notes.append(text)

    def write(self, name, chunks):
        path = os.path.join(self.out, name)
        with open(path, "w", encoding="utf-8") as fh:
            for chunk in chunks:
                fh.write(chunk)
        return name

    # -- run -------------------------------------------------------------

    def run(self):
        os.makedirs(self.out, exist_ok=True)
        self.tables = {}          # owner -> [(name, columns, items)]
        for db, owner in self.schemas():
            found = []
            for name, sql in self.rows('SELECT name, sql FROM "%s".sqlite_master '
                                       "WHERE type = 'table' AND sql IS NOT NULL "
                                       "AND name NOT LIKE 'sqlite%%'" % db):
                if name.upper() == "DUAL" or name.lower() == "sqlite_sequence":
                    continue
                columns, items = parse_table(sql)
                found.append((db, name, columns, items))
            self.tables[owner] = found
        # Tables whose primary key the catalog records (an Oracle export's
        # ALTER TABLE ... ADD CONSTRAINT); any other key is the table's own.
        self.cataloged_pk = {(o.upper(), t.upper()) for o, t in self.rows(
            "SELECT owner, table_name FROM %s.sqlingpl_constraint WHERE constraint_type = 'P'"
            % self.sys)}
        self.later_keys = []        # foreign keys out of CREATE TABLE
        self.view_sources = self._view_sources()
        # Grants and comments are kept with the name upper-cased; this finds
        # the object they mean ("ORDER DETAILS" is "Order Details").
        self.spelled = {}
        for owner, tables in self.tables.items():
            for db, name, columns, items in tables:
                self.spelled[(owner, name.upper())] = oracle_case(name)
        for owner, name in self.view_sources:
            self.spelled.setdefault((owner, name.upper()), name)
        _RENAMES.clear()
        _NAMES.clear()
        _KEEP.clear()
        self.plan_renames()
        _RENAMES.update({k: new for k, (kind, new) in self.renames.items()})
        _RENAMING[0] = True
        try:
            return self._write_all()
        finally:
            self.names = dict(_NAMES)
            _NAMES.clear()
            _KEEP.clear()
            _RENAMING[0] = False
            _RENAMES.clear()

    def _write_all(self):
        files = [self.write("01_users.sql", self.users())]
        files.append(self.write("02_tables.sql", self.ddl()))
        if self.data:
            for owner in sorted(self.tables):
                if owner in self.skip_data or not self.tables[owner]:
                    continue
                files.append(self.write("03_data_%s.sql" % owner.lower(), self.rows_of(owner)))
        if self.standins:
            with open(self.standins, encoding="utf-8") as fh:
                text = fh.read()
            files.append(self.write("04_standins.sql", ["SET DEFINE OFF\nSET SQLBLANKLINES ON\n"
                                                         "WHENEVER SQLERROR CONTINUE\n\n", text,
                                                         "\n"]))
        for key, n in sorted((self.blobs_dropped or {}).items()):
            self.note("%s: %d binary value(s) over 1000 bytes written as NULL -- a script "
                      "literal cannot carry them; load them with SQL*Loader or DBMS_LOB" % (key, n))
        files.append(self.write("05_keys.sql", self.keys()))
        files.append(self.write("06_views.sql", self.views()))
        files.append(self.write("07_plsql.sql", self.plsql()))
        files.append(self.write("08_triggers.sql", self.triggers()))
        files.append(self.write("09_grants.sql", self.grants()))
        files.append(self.write("10_compile.sql", self.compile()))
        self.write("run_all.sql", self.run_all(files))
        if self.renames or _NAMES:
            self.write("renames.csv", self.renames_csv())
        self.write("README.txt", self.report(files))
        return files

    # -- renaming --------------------------------------------------------

    def plan_renames(self):
        """A new name for each table or view whose name has to be quoted --
        spaces, punctuation, mixed case, a reserved word.  A --renames file
        (owner,kind,old_name,new_name -- what renames.csv holds) decides
        first; every other such name is cleaned (clean_name)."""
        import csv
        given = {}
        if self.renames_file:
            with open(self.renames_file, newline="", encoding="utf-8") as fh:
                for row in csv.reader(fh):
                    if len(row) < 4 or row[0].strip().lower() == "owner":
                        continue
                    if not row[0].strip():           # a name, wherever it is used
                        _NAMES[oracle_case(row[2])] = clean_name(row[3].strip(), "NAME")
                        continue
                    given[(row[0].strip().upper(), row[2])] = row[3].strip()
        objects = {}
        for owner, tables in self.tables.items():
            for db, name, columns, items in tables:
                objects.setdefault(owner, {})[oracle_case(name)] = "TABLE"
                # Two columns that would clean to one name keep their quotes.
                cleaned = {}
                for c in columns:
                    old = oracle_case(c.name)
                    new = _NAMES.get(old) or (clean_name(old, "NAME") if needs_quotes(old) else old)
                    cleaned.setdefault(new, []).append(old)
                for new, olds in cleaned.items():
                    if len(olds) > 1:
                        _KEEP.update(o for o in olds if needs_quotes(o))
                        self.note("%s.%s: columns %s would all be %s; left quoted"
                                  % (owner, name, ", ".join(olds), new))
        for (owner, name) in self.view_sources:
            objects.setdefault(owner, {}).setdefault(name, "VIEW")
        for owner, names in sorted(objects.items()):
            taken = {n for n in names if q(n) == n}
            for name in sorted(names):
                kind = names[name]
                new = given.get((owner, name))
                if new is None:
                    if q(name) == name:
                        continue
                    new = clean_name(name, kind)
                elif q(new) != new.upper():
                    self.note("renames file: %s for %s.%s needs quoting itself; using %s"
                              % (new, owner, name, clean_name(new, kind)))
                    new = clean_name(new, kind)
                new = new.upper()
                base, k = new, 2
                while new in taken:
                    new = "%s_%d" % (base[:124], k)
                    k += 1
                taken.add(new)
                self.renames[(owner, name)] = (kind, new)
        if self.renames:
            olds = {}
            for (owner, old), (kind, new) in self.renames.items():
                olds.setdefault(old, new)
            self._rename_map = olds
            self._rename_re = re.compile('"(%s)"' % "|".join(
                re.escape(o) for o in sorted(olds, key=len, reverse=True)))

    def rename_text(self, text):
        """``"Order Details"`` -> ``ORDER_DETAILS`` in free text (view bodies,
        PL/SQL, checks).  A name that needs quotes can only be written
        quoted, so the quoted form is every reference there is."""
        if not text or '"' not in text:
            return text
        objects = getattr(self, "_rename_map", {})

        def one(m):
            name = m.group(1)
            if name is None:
                return m.group(0)                 # a string or a comment
            return objects.get(name) or q(name)
        return _IDENT_OR_SKIP.sub(one, text)

    def renames_csv(self):
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(["owner", "kind", "old_name", "new_name"])
        for (owner, old), (kind, new) in sorted(self.renames.items()):
            w.writerow([owner, kind, old, new])
        objects = {old for (owner, old) in self.renames}
        for old, new in sorted(_NAMES.items()):
            if old not in objects:
                w.writerow(["", "NAME", old, new])
        return [buf.getvalue()]

    # -- 01 users and roles ---------------------------------------------

    def users(self):
        owners = sorted(o for o, t in self.tables.items())
        roles = sorted(r[0] for r in self.rows("SELECT role FROM %s.sqlingpl_role" % self.sys))
        grantees = {r[0] for r in self.rows(
            "SELECT DISTINCT grantee FROM %s.sqlingpl_grant WHERE grantee_type = 'USER'" % self.sys)}
        others = sorted(grantees - set(owners) - set(roles) - {"PUBLIC"})
        out = ["-- Users and roles.  Each fails harmlessly if it exists already.\n",
               "-- Change the password %s before use.\n" % self.password,
               "SET DEFINE OFF\nWHENEVER SQLERROR CONTINUE\n\n"]
        for user in owners + others:
            out.append('CREATE USER %s IDENTIFIED BY "%s";\n' % (q(user), self.password))
            out.append("GRANT CREATE SESSION TO %s;\n" % q(user))
        for user in owners:
            out.append("ALTER USER %s QUOTA UNLIMITED ON USERS;\n" % q(user))
        out.append("\n")
        for role in roles:
            if role.upper() in ORACLE_ROLES:
                continue
            out.append("CREATE ROLE %s;\n" % role_name(role))
        self.counts["users"] = len(owners) + len(others)
        self.counts["roles"] = len(roles)
        return out

    # -- 02 sequences and tables -----------------------------------------

    def ddl(self):
        out = ["SET DEFINE OFF\n\n-- Sequences, at the value the next NEXTVAL would have given.\n"]
        owners = set(self.tables)
        n = 0
        for name, inc, lo, hi, cyc, cache, start, last in self.rows(
                "SELECT name, increment_by, min_value, max_value, cycle_flag, cache_size, "
                "start_with, last_number FROM %s.sqlingpl_sequence ORDER BY name" % self.sys):
            owner, _, bare = name.rpartition(".")
            if owner.upper() not in owners:
                continue
            nxt = start if last is None else int(last) + int(inc or 1)
            parts = ["CREATE SEQUENCE %s" % qq(owner.upper(), bare.upper()),
                     "START WITH %s" % nxt, "INCREMENT BY %s" % (inc or 1)]
            if lo is not None:
                parts.append("MINVALUE %s" % lo)
            if hi is not None:
                parts.append("MAXVALUE %s" % hi)
            parts.append("CACHE %s" % cache if cache and int(cache) > 1 else "NOCACHE")
            parts.append("CYCLE" if (cyc or "N").upper() == "Y" else "NOCYCLE")
            out.append(" ".join(parts) + ";\n")
            n += 1
        self.counts["sequences"] = n
        out.append("\n")
        n = 0
        for owner in sorted(self.tables):
            for db, name, columns, items in self.tables[owner]:
                out.append(self.create_table(db, owner, name, columns, items))
                n += 1
        self.counts["tables"] = n
        return out

    def create_table(self, db, owner, name, columns, items):
        self.infer_types(db, owner, name, columns)
        self.measure(db, owner, name, columns)
        loose = [c.name for c in columns if c.sqlite_type]
        if loose:
            self.note("%s.%s: %d column(s) with SQLite types (TEXT, INT, DATETIME ... -- a "
                      "table made in SQLite, or by CREATE TABLE ... AS SELECT), written as "
                      "Oracle types: %s"
                      % (owner, name, len(loose), ", ".join(loose[:6]) + (" ..." if len(loose) > 6 else "")))
        lines = []
        for c in columns:
            type_ = c.type
            if c.identity_sequence:
                found = self.rows("SELECT start_with, last_number, increment_by FROM %s.sqlingpl_sequence"
                                  " WHERE upper(name) = '%s'" % (self.sys, c.identity_sequence.upper()))
                start, last, inc = found[0] if found else (1, None, 1)
                type_ = "NUMBER GENERATED %s AS IDENTITY (START WITH %s%s)" % (
                    c.identity, start if last is None else int(last) + int(inc or 1),
                    "" if int(inc or 1) == 1 else " INCREMENT BY %s" % inc)
            elif c.identity:
                top = self.rows('SELECT MAX("%s") FROM "%s"."%s"' % (c.name, db, name))[0][0]
                type_ = ("NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY (START WITH %d)"
                         % ((int(top) if top is not None else 0) + 1))
                if (owner, name.upper()) not in self.cataloged_pk:
                    type_ += " PRIMARY KEY"
            rest = to_oracle(c.rest, self.temp_names)
            fk = _COLUMN_FK.search(rest)
            if fk:
                # A foreign key goes in with the other keys, after every
                # table and its rows: the parent may come later.
                rest = (rest[:fk.start()] + rest[fk.end():]).strip()
                self.later_keys.append((owner, name, fk.group(1), "FOREIGN KEY (%s) %s" % (
                    q(c.name), oracle_fk("REFERENCES %s%s%s" % (fk.group(2), (" " + fk.group(3)) if
                                                                  fk.group(3) else "", fk.group(4))))))
            rest = default_first(self.rename_text(rest))
            lines.append("  %s %s%s" % (q(c.name), type_, (" " + rest) if rest else ""))
        for item in items:
            item = to_oracle(item, self.temp_names)
            fk = re.match(r'(?is)^(?:CONSTRAINT\s+("[^"]+"|[\w$#]+)\s+)?(FOREIGN\s+KEY\b.*)$',
                          item.strip())
            if fk:
                self.later_keys.append((owner, name, fk.group(1), oracle_fk(fk.group(2))))
                continue
            lines.append("  " + self.rename_text(self.qualify_references(item, owner)))
        return "CREATE TABLE %s (\n%s\n);\n\n" % (qq(owner, name), ",\n".join(lines))

    @staticmethod
    def qualify_references(item, owner):
        return re.sub(r'(?i)\bREFERENCES\s+("[^"]+"|[A-Za-z_][\w$#]*)(?!\s*\.)',
                      lambda m: "REFERENCES %s" % qq(owner, m.group(1)), item)

    def infer_types(self, db, owner, name, columns):
        """A column SQLite typed NUM / INT / REAL can hold text -- Orders_Temp's
        dates, made by CREATE TABLE ... AS SELECT.  Oracle cannot: the type is
        read off the values instead."""
        for c in columns:
            if not c.sqlite_type or c.base != "NUMBER":
                continue
            text, dated = self.rows(
                'SELECT COUNT(*), SUM(CASE WHEN "%s" GLOB \'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*\' '
                'THEN 1 ELSE 0 END) FROM "%s"."%s" WHERE typeof("%s") = \'text\''
                % (c.name, db, name, c.name))[0]
            if not text:
                continue
            c.type = "DATE" if dated == text else "VARCHAR2(4000)"
            self.note("%s.%s.%s: typed %s, but holds %d text value(s); written as %s"
                      % (owner, name, c.name, c.sqlite_type, text, c.type))

    def measure(self, db, owner, name, columns):
        """Widen a VARCHAR2 that holds longer values than it declares -- the
        load did not hold them to it; Oracle would refuse the row."""
        sized = [(c, _LENGTHED.match(c.type)) for c in columns]
        sized = [(c, m) for c, m in sized if m]
        if not sized:
            return
        probes = ", ".join('MAX(LENGTH(CAST("%s" AS BLOB)))' % c.name for c, _ in sized)
        longest = self.rows('SELECT %s FROM "%s"."%s"' % (probes, db, name))[0]
        for (c, m), have in zip(sized, longest):
            key = "%s.%s.%s" % (owner, name.upper(), c.name.upper())
            declared = int(m.group(2))
            want = self.widen.get(key)
            if want is None and have is not None and int(have) > declared:
                want = (int(have) + 9) // 10 * 10
            if want is not None and want > declared:
                unit = " %s" % m.group(3).upper() if m.group(3) else ""
                if want > 4000 and m.group(1).upper() in ("VARCHAR2", "VARCHAR", "NVARCHAR2"):
                    c.type = "CLOB"     # past the most a VARCHAR2 holds
                    self.note("%s holds %s bytes; written as CLOB" % (key, have))
                    continue
                c.type = "%s(%d%s)" % (m.group(1).upper(), want, unit)
                self.note("widened %s from %d to %d (longest value: %s bytes)"
                          % (key, declared, want, have))

    # -- 03 rows ----------------------------------------------------------

    blobs_dropped = None

    def rows_of(self, owner):
        if self.blobs_dropped is None:
            self.blobs_dropped = {}
        yield ("-- Rows of %s.\nSET DEFINE OFF\nSET FEEDBACK OFF\nSET SQLBLANKLINES ON\n"
               "WHENEVER SQLERROR CONTINUE\n\n" % owner)
        total = 0
        for db, name, columns, items in self.tables[owner]:
            names = [c.name for c in columns]
            head = "INSERT INTO %s (%s) VALUES (" % (qq(owner, name), wrap([q(n) for n in names]))
            select = 'SELECT %s FROM "%s"."%s"' % (", ".join('"%s"' % n for n in names), db, name)
            count = 0
            cursor = self.conn.execute(select)
            while True:
                batch = cursor.fetchmany(2000)
                if not batch:
                    break
                for row in batch:
                    values = [literal(v, c) for v, c in zip(row, columns)]
                    for v, c, lit in zip(row, columns, values):
                        if lit == "NULL" and isinstance(v, (bytes, bytearray, memoryview)):
                            key = "%s.%s.%s" % (owner, name, c.name)
                            self.blobs_dropped[key] = self.blobs_dropped.get(key, 0) + 1
                    line = head + ", ".join(values) + ");\n"
                    if max(len(x) for x in line.split("\n")) > 1500:
                        line = head + "\n  " + ",\n  ".join(values) + ");\n"
                    yield line
                    count += 1
                    if count % 500 == 0:
                        yield "COMMIT;\n"
            if count:
                yield "COMMIT;\n"
            total += count
            self.counts.setdefault("rows", {})["%s.%s" % (owner, name.upper())] = count
        self.counts.setdefault("rows_by_owner", {})[owner] = total

    # -- 04 indexes and keys ---------------------------------------------

    def keys(self):
        out = ["SET DEFINE OFF\nWHENEVER SQLERROR CONTINUE\n\n-- Indexes.\n"]
        n = 0
        for db, owner in self.schemas():
            for name, table, sql in self.rows('SELECT name, tbl_name, sql FROM "%s".sqlite_master '
                                              "WHERE type = 'index' AND sql IS NOT NULL" % db):
                sql = sqlite_quotes(sql)
                m = re.match(r'(?is)^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?'
                             r'(?:"[^"]+"|[\w$#]+)\s+ON\s+(?:"[^"]+"|[\w$#]+)\s*\(', sql)
                if m is None:
                    self.note("index %s.%s not written: %s" % (owner, name, sql[:80]))
                    continue
                inner, close = _balanced(sql, m.end() - 1)
                keys = _upper_quoted(to_oracle(inner, self.temp_names))
                out.append("CREATE %sINDEX %s ON %s (%s)%s;\n" % (
                    "UNIQUE " if m.group(1) else "", qq(owner, name), qq(owner, table),
                    keys, sql[close:].rstrip().rstrip(";")))
                n += 1
        self.counts["indexes"] = n
        inline = set()
        for owner, tables in self.tables.items():
            for db, name, columns, items in tables:
                for item in items:
                    m = re.match(r'(?i)CONSTRAINT\s+"?([\w$#]+)"?', item)
                    if m:
                        inline.add((owner, m.group(1).upper()))
        order = {"P": 1, "U": 2, "R": 3, "C": 4}
        constraints = sorted(self.rows(
            "SELECT owner, table_name, constraint_name, constraint_type, columns, references_what "
            "FROM %s.sqlingpl_constraint" % self.sys), key=lambda r: (order.get(r[3], 9), r[0], r[1], r[2]))
        out.append("\n-- Keys.  Foreign keys and checks are ENABLE NOVALIDATE: rows already\n"
                   "-- loaded are not re-checked (see README.txt for the ones they break).\n")
        n = 0
        for owner, table, cname, body in self.later_keys:
            body = self.rename_text(self.qualify_references(body, owner))
            out.append("ALTER TABLE %s ADD %s%s ENABLE NOVALIDATE;\n" % (
                qq(owner, table), ("CONSTRAINT %s " % q(cname)) if cname else "", body))
            n += 1
        for owner, table, cname, kind, cols, refs in constraints:
            if (owner, cname.upper()) in inline or owner not in self.tables:
                continue
            target = qq(owner, table)
            self.check_key(owner, table, cname, kind, cols or "", refs or "")
            cols = _upper_quoted(cols or "")
            refs = _upper_quoted(refs or "")
            if kind == "P":
                body = "PRIMARY KEY (%s)" % cols
            elif kind == "U":
                body = "UNIQUE (%s)" % cols
            elif kind == "R":
                m = re.match(r'^\s*([^(]+?)\s*\((.*)\)\s*$', refs or "")
                if not m:
                    self.note("foreign key %s.%s not written: references %r" % (owner, cname, refs))
                    continue
                parent = [oracle_case(p.strip()) for p in m.group(1).split(".")]
                if len(parent) == 1:
                    parent = [owner] + parent
                body = "FOREIGN KEY (%s) REFERENCES %s (%s) ENABLE NOVALIDATE" % (
                    cols, qq(*parent), m.group(2))
            elif kind == "C":
                body = "CHECK (%s) ENABLE NOVALIDATE" % self.rename_text(cols)
            else:
                continue
            out.append("ALTER TABLE %s ADD CONSTRAINT %s %s;\n" % (target, q(cname), body))
            n += 1
        self.counts["constraints"] = n
        return out

    def _db_of(self, owner):
        for db, o in self.schemas():
            if o == owner:
                return db
        return None

    def check_key(self, owner, table, cname, kind, cols, refs):
        """Say now which keys the data breaks -- the load never enforced them."""
        db = self._db_of(owner)
        if db is None or kind not in ("P", "U", "R"):
            return
        try:
            if kind in ("P", "U"):
                where = " AND ".join("%s IS NOT NULL" % c.strip() for c in cols.split(","))
                dupes = self.rows('SELECT COUNT(*) FROM (SELECT 1 FROM "%s"."%s" WHERE %s GROUP BY %s '
                                  'HAVING COUNT(*) > 1)' % (db, table, where, cols))[0][0]
                if dupes:
                    self.note("%s %s.%s.%s (%s): %d duplicated value(s) -- Oracle will refuse it"
                              % ("primary key" if kind == "P" else "unique key", owner, table, cname,
                                 cols, dupes))
            else:
                m = re.match(r'^\s*([^(]+?)\s*\((.*)\)\s*$', refs or "")
                parent = [oracle_case(p.strip()) for p in m.group(1).split(".")]
                if len(parent) == 1:
                    parent = [owner] + parent
                pdb = self._db_of(parent[0])
                if pdb is None:
                    self.note("foreign key %s.%s.%s points at %s, which is not in the database"
                              % (owner, table, cname, ".".join(parent)))
                    return
                child = [c.strip() for c in cols.split(",")]
                pcols = [c.strip() for c in m.group(2).split(",")]
                on = " AND ".join("p.%s = c.%s" % (pc, cc) for pc, cc in zip(pcols, child))
                notnull = " AND ".join("c.%s IS NOT NULL" % cc for cc in child)
                orphans = self.rows('SELECT COUNT(*) FROM "%s"."%s" c WHERE %s AND NOT EXISTS '
                                    '(SELECT 1 FROM "%s"."%s" p WHERE %s)'
                                    % (db, table, notnull, pdb, parent[1], on))[0][0]
                if orphans:
                    self.note("foreign key %s.%s.%s: %d row(s) with no parent in %s (kept: "
                              "NOVALIDATE)" % (owner, table, cname, orphans, ".".join(parent)))
        except Exception as exc:
            self.note("could not check %s.%s.%s: %s" % (owner, table, cname, exc))

    # -- 06 views ---------------------------------------------------------

    _VIEW_HEAD = re.compile(
        r'(?is)^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NO)?FORCE\s+)?(?:(?:NON)?EDITIONABLE\s+)?'
        r'(?:TEMP(?:ORARY)?\s+)?(?:MATERIALIZED\s+)?VIEW\s+(?:"[^"]+"|[\w$#]+)'
        r'(?:\s*\.\s*(?:"[^"]+"|[\w$#]+))?\s*')

    def _view_sources(self):
        found = {}
        for db, owner in self.schemas():
            for name, sql in self.rows('SELECT name, sql FROM "%s".sqlite_master WHERE type = '
                                       "'view' AND sql IS NOT NULL" % db):
                found[(owner, oracle_case(name))] = sql
        for owner, name, text in self.rows("SELECT owner, view_name, text FROM %s.sqlingpl_xview"
                                           % self.sys):
            if owner.upper() in self.tables:
                # The catalog keys the view by its name upper-cased; its own
                # CREATE has the name as written ("Big Orders").
                m = re.match(r'(?is)^\s*CREATE\s+.*?\bVIEW\s+(?:(?:"[^"]+"|[\w$#]+)\s*\.\s*)?'
                             r'("[^"]+"|[\w$#]+)', text)
                spelled = oracle_case(m.group(1)) if m else oracle_case(name)
                if spelled.upper() != name.upper():
                    spelled = oracle_case(name)
                found.pop((owner.upper(), name.upper()), None)
                found[(owner.upper(), spelled)] = text
        return found

    def views(self):
        bodies = {}
        for (owner, name), sql in self.view_sources.items():
            sql = sqlite_quotes(sql)
            m = self._VIEW_HEAD.match(sql)
            if m is None:
                self.note("view %s.%s not written: unreadable head" % (owner, name))
                continue
            rest = sql[m.end():]
            columns = ""
            if rest.startswith("("):
                inner, close = _balanced(rest, 0)
                columns, rest = " (%s)" % _upper_quoted(inner.strip()), rest[close:]
            body = re.sub(r"(?is)^\s*AS\b", "", rest, count=1).strip().rstrip(";").rstrip()
            body = self.rename_text(to_oracle(body, self.temp_names))
            left = SQLITE_ONLY.search(re.sub(r"'(?:[^']|'')*'", "''", body))
            if left:
                self.note("view %s.%s still has %r -- check it by hand" % (owner, name, left.group(0)))
            bodies[(owner, name)] = (columns, body)
        order = self._view_order(bodies)
        out = ["SET DEFINE OFF\nSET SQLBLANKLINES ON\nWHENEVER SQLERROR CONTINUE\n\n"]
        for owner, name in order:
            columns, body = bodies[(owner, name)]
            out.append(short_lines("CREATE OR REPLACE FORCE VIEW %s%s AS\n%s;" % (qq(owner, name), columns, body))
                       + "\n\n")
        self.counts["views"] = len(order)
        return out

    @staticmethod
    def _view_order(bodies):
        """Each view after the views it reads (FORCE makes Oracle take any
        order; engines that check at CREATE need this one)."""
        names = {}
        for owner, name in bodies:
            names.setdefault(name, []).append(owner)
        needs = {}
        for (owner, name), (_c, body) in bodies.items():
            code = re.sub(r"'(?:[^']|'')*'", "''", body).upper()
            deps = set()
            for word in set(re.findall(r'"?([A-Z_][\w$#]*)"?\s*\.\s*"?([A-Z_][\w$#]*)"?', code)):
                if (word[0], word[1]) in bodies:
                    deps.add((word[0], word[1]))
            for word in set(re.findall(r'[A-Z_][\w$#]*', code)):
                if (owner, word) in bodies and word != name:
                    deps.add((owner, word))
            deps.discard((owner, name))
            needs[(owner, name)] = deps
        done, order = set(), []
        pending = sorted(bodies)
        while pending:
            ready = [v for v in pending if needs[v] <= done]
            if not ready:          # a cycle: the rest in name order
                ready = pending[:1]
            for v in ready:
                done.add(v)
                order.append(v)
            pending = [v for v in pending if v not in done]
        return order

    # -- 07 PL/SQL, 08 triggers ------------------------------------------

    _UNIT_HEAD = re.compile(
        r'(?is)^(\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NON)?EDITIONABLE\s+)?'
        r'(?:PACKAGE\s+BODY|PACKAGE|FUNCTION|PROCEDURE|TYPE\s+BODY|TYPE|TRIGGER)\s+)'
        r'("[^"]+"|[\w$#]+)(\s*\.\s*(?:"[^"]+"|[\w$#]+))?')

    def unit_text(self, owner, source):
        text = source.strip()
        text = re.sub(r"\n\s*/\s*$", "", text).rstrip()
        if not text.endswith(";"):
            text += ";"             # the catalog keeps the unit up to its last END
        if not re.match(r"(?i)\s*CREATE\b", text):
            text = "CREATE OR REPLACE " + text
        m = self._UNIT_HEAD.match(text)
        if m and not m.group(3):
            text = text[:m.start(2)] + qq(owner, m.group(2)) + text[m.end(2):]
        return self.rename_text(text)

    def plsql(self):
        rank = {"TYPE": 1, "PACKAGE": 2, "FUNCTION": 3, "PROCEDURE": 4, "PACKAGE BODY": 5,
                "TYPE BODY": 6}
        units = []
        for name, type_, source in self.rows("SELECT name, type, source FROM %s.sqlingpl_source"
                                             % self.sys):
            if type_ == "TRIGGER" or type_ not in rank:
                continue
            owner = name.split(".")[0].upper() if "." in name else ""
            if owner not in self.tables:
                continue
            units.append((rank[type_], name, owner, source))
        out = ["SET DEFINE OFF\nSET SQLBLANKLINES ON\nWHENEVER SQLERROR CONTINUE\n\n"]
        for _r, name, owner, source in sorted(units):
            out.append(short_lines(self.unit_text(owner, source)) + "\n/\n\n")
        self.counts["program units"] = len(units)
        return out

    def triggers(self):
        out = ["SET DEFINE OFF\nSET SQLBLANKLINES ON\nWHENEVER SQLERROR CONTINUE\n\n"]
        sources = {n.upper(): s for n, s in self.rows(
            "SELECT name, source FROM %s.sqlingpl_source WHERE type = 'TRIGGER'" % self.sys)}
        n = 0
        disabled = []
        for owner, name, towner, table, description, body, status in self.rows(
                "SELECT owner, trigger_name, table_owner, table_name, description, trigger_body, "
                "status FROM %s.sqlingpl_trigger ORDER BY owner, trigger_name" % self.sys):
            if owner.upper() not in self.tables:
                continue
            source = sources.get("%s.%s" % (owner.upper(), name.upper()))
            if source is None:
                source = "CREATE OR REPLACE TRIGGER %s\n%s" % (description, body)
            text = self.unit_text(owner.upper(), source)
            # ON an unqualified table means the running user's in Oracle.
            target = _RENAMES.get(((towner or owner).upper(), oracle_case(table)))
            spelled = "|".join(re.escape(t) for t in filter(None, [table, '"%s"' % table, target]))
            text = re.sub(r'(?is)(\bON\s+)(%s)(?=\s|$)(?!\s*\.)' % spelled,
                          lambda m: m.group(1) + qq((towner or owner).upper(), table),
                          text, count=1)
            out.append(short_lines(text) + "\n/\n\n")
            if (status or "").upper() == "DISABLED":
                disabled.append("ALTER TRIGGER %s DISABLE;\n" % qq(owner.upper(), name.upper()))
            n += 1
        out.extend(disabled)
        self.counts["triggers"] = n
        return out

    # -- 09 grants and comments ------------------------------------------

    def grants(self):
        out = ["SET DEFINE OFF\nSET SQLBLANKLINES ON\nWHENEVER SQLERROR CONTINUE\n\n"]
        n = 0
        for grantee, gtype, kind, priv, owner, obj, col, admin, grantable in self.rows(
                "SELECT grantee, grantee_type, grant_type, privilege, owner, object_name, "
                "column_name, admin_option, grantable FROM %s.sqlingpl_grant "
                "ORDER BY grant_type, owner, object_name, grantee" % self.sys):
            who = role_name(grantee)            # PUBLIC, CONNECT ... as they are
            if kind == "ROLE":
                out.append("GRANT %s TO %s%s;\n" % (role_name(priv), who,
                                                     " WITH ADMIN OPTION" if admin == "YES" else ""))
            elif kind == "OBJECT":
                cols = " (%s)" % q(col) if col else ""
                obj = self.spelled.get((owner.upper(), obj.upper()), obj)
                out.append("GRANT %s%s ON %s TO %s%s;\n" % (
                    priv, cols, qq(owner, obj), who, " WITH GRANT OPTION" if grantable == "YES" else ""))
            else:
                out.append("GRANT %s TO %s%s;\n" % (priv, who,
                                                    " WITH ADMIN OPTION" if admin == "YES" else ""))
            n += 1
        self.counts["grants"] = n
        out.append("\n")
        n = 0
        for obj, col, otype, text in self.rows("SELECT object_name, column_name, object_type, comments "
                                               "FROM %s.sqlingpl_comment" % self.sys):
            if text is None:
                continue
            parts = [oracle_case(p) for p in obj.split(".", 1)]
            parts[0] = parts[0].upper()
            if len(parts) == 2:
                parts[1] = self.spelled.get((parts[0], parts[1].upper()), parts[1])
            if len(parts) != 2 or parts[0] not in self.tables:
                continue
            target = qq(*parts)
            # COMMENT takes a literal, not an expression: line breaks stay in
            # it (SQLBLANKLINES ON keeps a blank one from ending the statement).
            lit = "'%s'" % text.replace("\r\n", "\n").replace("'", "''")[:4000]
            if col:
                out.append("COMMENT ON COLUMN %s.%s IS %s;\n" % (target, q(col), lit))
            else:
                out.append("COMMENT ON TABLE %s IS %s;\n" % (target, lit))
            n += 1
        self.counts["comments"] = n
        links = self.rows("SELECT name, host FROM %s.sqlingpl_db_link" % self.sys)
        if links:
            out.append("\n-- Database links the export used (credentials are not kept):\n")
            for name, host in links:
                out.append("-- CREATE DATABASE LINK %s CONNECT TO <user> IDENTIFIED BY <password> "
                           "USING '%s';\n" % (name, host or ""))
        return out

    def compile(self):
        out = ["-- Recompile what FORCE and the load order left invalid.\nWHENEVER SQLERROR CONTINUE\n\n"]
        for owner in sorted(self.tables):
            out.append("BEGIN DBMS_UTILITY.COMPILE_SCHEMA('%s', FALSE); END;\n/\n" % owner)
        return out

    # -- run_all and the report -------------------------------------------

    def run_all(self, files):
        out = ["-- Runs every script here, in order.  In SQL*Plus or SQLcl, connected as a\n"
               "-- DBA:   @run_all.sql\n",
               "SET DEFINE OFF\nSET SQLBLANKLINES ON\nWHENEVER SQLERROR CONTINUE\n"
               "SPOOL run_all.log\n\n"]
        for f in files:
            out.append("PROMPT %s\n@@%s\n" % (f, f))
        out.append("\nSPOOL OFF\n")
        return out

    def report(self, files):
        c = self.counts
        lines = ["Oracle scripts written from a loaded database.", "",
                 "Run run_all.sql in SQL*Plus or SQLcl as a DBA; it spools run_all.log.", "",
                 "Contents:"]
        for key in ("users", "roles", "sequences", "tables", "indexes", "constraints", "views",
                    "program units", "triggers", "grants", "comments"):
            if key in c:
                lines.append("  %-14s %s" % (key, c[key]))
        if c.get("rows_by_owner"):
            lines.append("  rows:")
            for owner, n in sorted(c["rows_by_owner"].items()):
                lines.append("    %-12s %s" % (owner, n))
        if self.skip_data:
            lines.append("  rows not written for: %s" % ", ".join(sorted(self.skip_data)))
        lines += ["", "Files:"] + ["  " + f for f in files] + [""]
        objects = {old for (owner, old) in self.renames}
        others = sorted((o, n) for o, n in (_NAMES or getattr(self, "names", {})).items()
                        if o not in objects)
        if self.renames or others:
            lines += ["Renamed -- names that would need quotes in Oracle.  The full list is",
                      "renames.csv; an edited copy can be given back with --renames.", ""]
            lines += ["  %s %s.%s -> %s" % (kind.lower(), owner, old, new)
                      for (owner, old), (kind, new) in sorted(self.renames.items())]
            if others:
                lines.append("  and %d other name(s) -- columns, keys, indexes ... -- wherever used:"
                             % len(others))
                lines += ['    "%s" -> %s' % (o, n) for o, n in others[:40]]
                if len(others) > 40:
                    lines.append("    ... (%d more in renames.csv)" % (len(others) - 40))
            lines.append("")
        if self.notes:
            lines += ["Notes (%d):" % len(self.notes)] + ["  - " + n for n in self.notes]
        return ["\n".join(lines) + "\n"]


def dump(engine, out_dir, **options):
    d = OracleDump(engine, out_dir, **options)
    d.run()
    return d
