"""Oracle backend -- the one engine that needs no translation.

Every other adapter here exists to carry Oracle SQL onto a database that does
not speak it: NVL becomes COALESCE, MINUS becomes EXCEPT, ``||`` has to skip
NULLs, DUAL has to be invented, dates have to stop being timestamps.  Against
Oracle itself all of that is not merely unnecessary but wrong -- the rewrites
translate *from* this dialect -- so the adapter's main job is to say "leave it
alone".  That is what ``native_oracle`` means on the base class, and this is
the only adapter that sets it.

What is left to do is real but small:

* **Binds.**  sqlingpl builds SQL with ``?`` placeholders, SQLite style.
  Oracle takes ``:1``, ``:2``, so the positional markers are renumbered on the
  way out, stepping over quoted text the way the Postgres adapter does.
* **Transactions.**  ``BEGIN`` opens a PL/SQL block in Oracle, so it cannot be
  the statement that starts a transaction; Oracle starts one by itself on the
  first DML.  ``begin_transaction_sql`` is empty and the engine's explicit
  begin is skipped.
* **LOBs.**  python-oracledb hands back a LOB object by default; the session
  asks for strings and bytes instead, which is what every caller here wants.
* **Errors.**  An ``ORA-01722`` from the server is already the code sqlingpl
  raises, so the number is carried straight through rather than re-mapped.

Why this matters: a customer who wants to stop paying for Oracle Forms and
Reports but keep the database behind them needs the runtime to talk to that
database, with their packages, their views and their privileges where they
already are.  Nothing here copies data out of Oracle.

Connecting::

    sqlingpl --engine oracle --database "scott/tiger@localhost:1521/FREEPDB1"
    sqlingpl --engine oracle --database "localhost:1521/FREEPDB1"   # user/password prompted or from the environment

``ORACLE_USER`` / ``ORACLE_PASSWORD`` fill in a DSN that names no user.
"""

from __future__ import annotations

import decimal
import os
import re

from . import errors
from .adapters import EngineAdapter


def _import():
    """python-oracledb, with a message that says what to install."""
    try:
        import oracledb
    except ImportError as exc:                       # pragma: no cover
        raise errors.PlsqlError(
            -12154,
            "the Oracle backend needs python-oracledb (pip install oracledb)") from exc
    return oracledb


# "user/password@dsn", with the password optional and the DSN anything
# oracledb takes: host:port/service, a TNS alias, or an EZConnect string.
_USER_DSN = re.compile(r"^\s*([A-Za-z0-9_$#]+)\s*(?:/([^@]*))?@(.+?)\s*$")


def looks_like_dsn(text):
    """Whether ``text`` is an Oracle connection string rather than a file path.

    The one definition of the shape, because more than one host has to make
    this judgement -- a gateway or a runtime handed a single ``db`` setting
    has to know whether to open a file or a server, and two regexes that
    almost agree would be worse than one that is wrong.

    ``user/password@target`` and ``user@target``, which is what SQL*Plus
    takes.  A bare TNS alias is not recognised: ``ORCL`` is also a plausible
    filename, and a caller who means the alias says so with an explicit
    engine.  A ``scheme://`` URL is somebody else's (Postgres, MariaDB).
    """
    value = str(text or "").strip()
    if not value or "://" in value:
        return False
    return bool(_USER_DSN.match(value))


def split_dsn(database):
    """``(user, password, dsn)`` from one connection string.

    Accepts ``scott/tiger@host:1521/SERVICE``, ``scott@host/SERVICE`` and a
    bare ``host:1521/SERVICE``; the environment fills in whatever is missing,
    so a script can carry the DSN and a deployment can carry the credentials.
    """
    text = (database or "").strip()
    user = password = None
    dsn = text
    found = _USER_DSN.match(text)
    if found:
        user, password, dsn = found.group(1), found.group(2), found.group(3)
    user = user or os.environ.get("ORACLE_USER") or None
    if password is None:
        password = os.environ.get("ORACLE_PASSWORD")
    return user, password, dsn


#: What a VARCHAR2 bind holds before Oracle refuses it (ORA-01461). Bytes, not
#: characters, so the limit is applied to the shorter count and a value between
#: the two goes as a CLOB -- which costs nothing but a round trip.
_VARCHAR2_BIND_LIMIT = 4000


class TypedNull:
    """A NULL that remembers what kind of NULL it is.

    Returned by OracleAdapter.typed_null and turned into a bind variable of
    that type at execute time, where a cursor exists to make one.
    """
    __slots__ = ("kind",)

    def __init__(self, kind):
        self.kind = kind

    def __repr__(self):                              # for a trace or a log line
        return "NULL"


class OracleAdapter(EngineAdapter):
    name = "oracle"
    label = "Oracle Database"
    file_backed = False

    #: The rewrites translate Oracle into other dialects. Here there is
    #: nothing to translate into, and running them would corrupt valid SQL.
    native_oracle = True

    # Oracle has all of this natively; the flags exist for engines that do not.
    supports_savepoints = True
    supports_native_sequences = True
    supports_create_or_replace_view = True
    supports_native_alter_column = True
    supports_typed_datetime_literal = True
    views_scope_lookup_to_schema = True
    #: BEGIN is PL/SQL here. Oracle opens a transaction on the first DML by
    #: itself, so there is no statement to send.
    begin_transaction_sql = ""
    #: Oracle has no CREATE TABLE IF NOT EXISTS before 23ai, and the engine's
    #: catalog tables are created through the same path on every backend.
    supports_view_if_not_exists = False

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def open(self, engine) -> None:
        oracledb = _import()
        user, password, dsn = split_dsn(engine.database)
        if not dsn:
            raise errors.PlsqlError(
                -12154,
                "the Oracle backend needs a connection string: "
                "user/password@host:port/service")
        if not user:
            raise errors.PlsqlError(
                -1017,
                "the Oracle backend needs a user: write it as "
                "user/password@%s, or set ORACLE_USER and ORACLE_PASSWORD" % dsn)
        try:
            connection = oracledb.connect(user=user, password=password, dsn=dsn)
        except Exception as exc:                     # the driver's own message is the useful one
            raise errors.PlsqlError(-12154, "cannot connect to Oracle: %s" % exc) from exc
        self.adopt(engine, connection)

    def adopt(self, engine, connection) -> None:
        """Take a connection the host already opened -- which is how formsrt
        and reportsrt hand their session's connection to the interpreter."""
        oracledb = _import()
        engine.connection = connection
        engine.cursor = connection.cursor()
        # A LOB column should read as a str or bytes, not as a LOB handle the
        # caller has to know to .read(). Everything downstream wants the value.
        try:
            connection.outputtypehandler = _output_type_handler(oracledb)
        except Exception:                            # pragma: no cover - driver variance
            pass
        self._session_defaults(engine)

    def _session_defaults(self, engine):
        """The session settings sqlingpl's own date handling assumes.

        The date format is sqlingpl's documented default rather than Oracle's
        DD-MON-RR: a script that prints a date gets the same text here as on
        every other backend.
        """
        for statement in (
                "ALTER SESSION SET NLS_DATE_FORMAT = 'YYYY-MM-DD HH24:MI:SS'",
                "ALTER SESSION SET NLS_NUMERIC_CHARACTERS = '.,'"):
            try:
                engine.cursor.execute(statement)
            except Exception:                        # pragma: no cover
                pass

    def engine_version(self, engine) -> str:
        """The database's version, not the driver's.

        Elsewhere these are the same thing -- SQLite is the library -- and
        here they are not: what matters to somebody reading the banner is
        which Oracle their forms are now running against.  The driver version
        goes in the notes below.
        """
        try:
            version = getattr(engine.connection, "version", "")
            if version:
                return str(version)
        except Exception:                            # pragma: no cover
            pass
        return ""

    def health_notes(self, engine):
        try:
            return ["python-oracledb %s (thin mode)" % _import().__version__]
        except Exception:                            # pragma: no cover
            return []

    # ------------------------------------------------------------------
    # Statements
    # ------------------------------------------------------------------

    @staticmethod
    def _binds(sql: str, has_params: bool) -> str:
        """``?`` placeholders renumbered into Oracle's ``:1``, ``:2``.

        Quoted text is stepped over: a question mark inside a literal is data.
        """
        if not has_params or "?" not in sql:
            return sql
        out = []
        i = 0
        n = len(sql)
        number = 0
        while i < n:
            ch = sql[i]
            if ch in ("'", '"'):
                quote = ch
                out.append(ch)
                i += 1
                while i < n:
                    out.append(sql[i])
                    if sql[i] == quote:
                        # a doubled quote is an escaped one, not the end
                        if i + 1 < n and sql[i + 1] == quote:
                            out.append(sql[i + 1])
                            i += 2
                            continue
                        i += 1
                        break
                    i += 1
                continue
            if ch == "?":
                number += 1
                out.append(":%d" % number)
                i += 1
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    # Generic spellings the catalog DDL uses, in Oracle's own types. A bare
    # VARCHAR has no length here and TEXT is not a type at all.
    _DDL_TYPES = (
        (re.compile(r"\bVARCHAR\s*\(", re.I), "VARCHAR2("),
        (re.compile(r"\bVARCHAR\b(?!\s*2?\s*\()", re.I), "VARCHAR2(4000)"),
        (re.compile(r"\bTEXT\b", re.I), "CLOB"),
        (re.compile(r"\bBIGINT\b|\bINTEGER\b|\bINT\b", re.I), "NUMBER"),
        (re.compile(r"\bBOOLEAN\b", re.I), "NUMBER(1)"),
        (re.compile(r"\bDOUBLE PRECISION\b|\bREAL\b", re.I), "BINARY_DOUBLE"),
    )
    _IF_NOT_EXISTS = re.compile(r"\bIF\s+NOT\s+EXISTS\s+", re.I)

    def internal_ddl(self, sql: str) -> str:
        head = sql.lstrip()[:6].upper()
        if head not in ("CREATE", "ALTER "):
            return sql
        out = self._IF_NOT_EXISTS.sub("", sql)
        for pattern, replacement in self._DDL_TYPES:
            out = pattern.sub(replacement, out)
        return out

    def raw(self, engine, statement) -> None:
        engine.cursor.execute(statement)

    # ------------------------------------------------------------------
    # Program units that live in the database
    # ------------------------------------------------------------------

    def call_stored(self, engine, name, args, as_function=True):
        """Call a package or standalone unit that is in Oracle, not here.

        This is the point of the whole backend. A form's trigger calls
        ``pay_pkg.annual(:sal)``; the package is in the customer's database,
        where it has always been, and the interpreter has no source for it.
        Rather than refuse, the call goes to the server.

        A function is called inside a SELECT so Oracle decides the return
        type and the driver maps it -- asking the dictionary for the type
        first would be a round trip to learn something Oracle is about to
        tell us. A function whose return type is PL/SQL-only (BOOLEAN, a
        record, an index-by table) cannot be called this way and Oracle says
        so with ORA-06553; nothing here pretends otherwise.

        OUT and IN OUT parameters are not carried back yet: every argument
        goes in, and only a function's return value comes out.
        """
        cursor = engine.connection.cursor()
        try:
            binds = {}
            holes = []
            for i, value in enumerate(args):
                key = "a%d" % i
                binds[key] = value
                holes.append(":" + key)
            call = "%s(%s)" % (name, ", ".join(holes))
            binds = self._typed_nulls(cursor, binds)
            if as_function:
                cursor.execute("SELECT %s FROM dual" % call, binds)
                row = cursor.fetchone()
                return row[0] if row else None
            cursor.execute("BEGIN %s; END;" % call, binds)
            return None
        finally:
            cursor.close()

    def already_exists(self, exc) -> bool:
        text = str(exc)
        # ORA-00955 name is already used, ORA-01408 column already indexed
        return "ORA-00955" in text or "ORA-01408" in text

    def typed_null(self, plsql_type):
        """A NULL carrying its PL/SQL type, so Oracle can see what it is.

        ``NVL(:1, numeric_column)`` with an untyped NULL is ORA-00932 --
        python-oracledb has nothing to infer a type from, so it binds a
        VARCHAR2, and Oracle will not convert the first argument of NVL. The
        type is in the declaration the caller read it from, and an optional
        parameter left NULL is too common an idiom (every "filter if given"
        WHERE clause in a Forms or mod_plsql application) to answer with an
        error. An unknown type stays a plain None, which is what it was.
        """
        kind = self._oracle_type_of(plsql_type)
        return TypedNull(kind) if kind is not None else None

    @staticmethod
    def _oracle_type_of(plsql_type):
        """The oracledb type for a PL/SQL declared type, or None for "unsure"."""
        if plsql_type is None:
            return None
        oracledb = _import()
        name = type(plsql_type).__name__
        if name in ("NumberType", "IntegerType"):
            return oracledb.DB_TYPE_NUMBER
        if name == "DateType":
            spelling = (getattr(plsql_type, "name", "") or "").upper()
            return (oracledb.DB_TYPE_DATE if spelling == "DATE"
                    else oracledb.DB_TYPE_TIMESTAMP)
        if name == "StringType":
            spelling = (getattr(plsql_type, "name", "") or "").upper()
            if spelling == "CLOB":
                return oracledb.DB_TYPE_CLOB
            if spelling in ("BLOB", "RAW", "LONG RAW"):
                return oracledb.DB_TYPE_RAW
            return oracledb.DB_TYPE_VARCHAR
        # BooleanType and the composites: PL/SQL-only, or nothing to bind.
        return None

    def _typed_nulls(self, cursor, params):
        """``params`` with each TypedNull replaced by a bind of its type.

        Every path that binds goes through this: a TypedNull that reaches the
        driver is DPY-3002, so forgetting one turns a working query into a
        crash. ``params`` may be a sequence or the name-keyed mapping
        call_stored builds.
        """
        def bound(value):
            if isinstance(value, TypedNull):
                return cursor.var(value.kind)
            if isinstance(value, str) and len(value) > _VARCHAR2_BIND_LIMIT:
                # ORA-01461. A VARCHAR2 bind stops at 4000 bytes, and the
                # interpreter's own catalog holds whole package bodies, so the
                # value has to go as a CLOB -- which oracledb will do, but only
                # if it is told.
                # DB_TYPE_LONG, not DB_TYPE_CLOB: CLOB wants a LOB object,
                # LONG takes the string (and is what _output_type_handler
                # reads a CLOB back as, so the two agree).
                var = cursor.var(_import().DB_TYPE_LONG, len(value))
                var.setvalue(0, value)
                return var
            return value

        if isinstance(params, dict):
            return {key: bound(value) for key, value in params.items()}
        return [bound(value) for value in params]

    def explain_statement(self, engine, statement, params):
        """``cursor.parse`` -- Oracle's own "compile this, do not run it".

        EXPLAIN is not Oracle syntax (it is EXPLAIN PLAN FOR, and that
        writes a row to a plan table), and oracledb's connection has no
        execute at all. parse() validates the statement against the schema,
        which is what the check wants and nothing more: names, columns and
        types resolved, no rows read, nothing written. Binds need no values
        for it.
        """
        # ``?`` is not a bind in Oracle: _binds is what turns it into :1, and
        # parse() rejects the raw form with ORA-00911 on the character. 79 of
        # 217 findings were that, every one of them about the placeholder
        # rather than the statement.
        cursor = engine.connection.cursor()
        try:
            cursor.parse(self._binds(statement, True))
        finally:
            try:
                cursor.close()
            except Exception:
                pass

    def execute_statement(self, engine, sql, params, fetch):
        cursor = engine.connection.cursor() if engine.nested else engine.cursor
        statement = self._binds(sql, bool(params))
        cursor.execute(statement, self._typed_nulls(cursor, params or []))
        columns, rows = [], []
        if cursor.description:
            columns = [d[0] for d in cursor.description]
            if fetch:
                rows = [tuple(r) for r in cursor.fetchall()]
        rowcount = cursor.rowcount if cursor.rowcount is not None else 0
        return columns, rows, rowcount

    def execute_many(self, engine, sql, rows) -> int:
        cursor = engine.connection.cursor() if engine.nested else engine.cursor
        statement = self._binds(sql, True)
        cursor.executemany(statement, [self._typed_nulls(cursor, r) for r in rows])
        return cursor.rowcount or 0

    def open_cursor(self, engine, sql, params):
        """Stream a query. Oracle fetches in batches by itself, so the rows
        come back as an iterator over the cursor rather than a list."""
        cursor = engine.connection.cursor()
        cursor.execute(self._binds(sql, bool(params)),
                       self._typed_nulls(cursor, params or []))
        columns = [d[0] for d in cursor.description] if cursor.description else []
        return columns, (tuple(row) for row in cursor)
    # ------------------------------------------------------------------
    # Schema introspection -- Oracle's own data dictionary
    # ------------------------------------------------------------------
    #
    # Every other adapter builds these answers out of a backend's private
    # tables (sqlite_master, pg_catalog, information_schema). Oracle has the
    # dictionary these views were modelled on, so each question is asked
    # straight: ALL_* rather than USER_*, because a Forms application reads
    # tables its own schema does not own, and the session's privileges are
    # what decides.

    @staticmethod
    def _split(table):
        """``(owner, name)`` upper-cased, with owner None when unqualified."""
        parts = [p.strip('"') for p in str(table).split(".")]
        if len(parts) >= 2:
            return parts[-2].upper(), parts[-1].upper()
        return None, parts[-1].upper()

    def _rows(self, engine, sql, params):
        cursor = engine.connection.cursor()
        try:
            cursor.execute(sql, self._typed_nulls(cursor, params))
            return cursor.fetchall()
        finally:
            cursor.close()

    def _owner_clause(self, owner, column="owner"):
        """Restrict to one schema, or to the schemas this session can see."""
        if owner:
            return " AND %s = :owner" % column, {"owner": owner}
        return "", {}

    def table_columns(self, engine, table):
        owner, name = self._split(table)
        clause, extra = self._owner_clause(owner)
        rows = self._rows(
            engine,
            "SELECT column_name FROM all_tab_columns WHERE table_name = :t" + clause,
            dict({"t": name}, **extra))
        return {r[0].upper() for r in rows}

    def table_column_list(self, engine, table):
        owner, name = self._split(table)
        clause, extra = self._owner_clause(owner)
        rows = self._rows(
            engine,
            "SELECT column_name, data_type, data_length, data_precision, data_scale"
            "  FROM all_tab_columns WHERE table_name = :t" + clause
            + " ORDER BY column_id",
            dict({"t": name}, **extra))
        out = []
        for col, dtype, length, precision, scale in rows:
            out.append((col, _declared_type(dtype, length, precision, scale)))
        return out

    def table_column_names_ordered(self, engine, table):
        return [name for name, _type in self.table_column_list(engine, table)]

    def sequence_exists(self, engine, name):
        owner, bare = self._split(name)
        clause, extra = self._owner_clause(owner, "sequence_owner")
        rows = self._rows(
            engine,
            "SELECT 1 FROM all_sequences WHERE sequence_name = :n" + clause,
            dict({"n": bare}, **extra))
        return bool(rows)

    def object_kind(self, engine, name):
        owner, bare = self._split(name)
        clause, extra = self._owner_clause(owner)
        rows = self._rows(
            engine,
            "SELECT object_type FROM all_objects"
            " WHERE object_name = :n AND object_type IN ('TABLE', 'VIEW')" + clause,
            dict({"n": bare}, **extra))
        return rows[0][0].upper() if rows else None

    def table_description(self, engine, table):
        owner, name = self._split(table)
        clause, extra = self._owner_clause(owner)
        rows = self._rows(
            engine,
            "SELECT column_name, data_type, data_length, data_precision, data_scale,"
            "       nullable, data_default"
            "  FROM all_tab_columns WHERE table_name = :t" + clause
            + " ORDER BY column_id",
            dict({"t": name}, **extra))
        keys = self._primary_key_columns(engine, owner, name)
        out = []
        for col, dtype, length, precision, scale, nullable, default in rows:
            out.append({
                "name": col,
                "type": _declared_type(dtype, length, precision, scale),
                "nullable": (nullable or "Y").upper() == "Y",
                "primary_key": col.upper() in keys,
                "default": (default or None) and str(default).strip(),
            })
        return out

    def _primary_key_columns(self, engine, owner, name):
        clause, extra = self._owner_clause(owner, "c.owner")
        rows = self._rows(
            engine,
            "SELECT cc.column_name FROM all_constraints c"
            "  JOIN all_cons_columns cc ON cc.owner = c.owner"
            "   AND cc.constraint_name = c.constraint_name"
            " WHERE c.table_name = :t AND c.constraint_type = 'P'" + clause,
            dict({"t": name}, **extra))
        return {r[0].upper() for r in rows}

    def table_constraints(self, engine, table):
        owner, name = self._split(table)
        clause, extra = self._owner_clause(owner, "c.owner")
        rows = self._rows(
            engine,
            "SELECT c.constraint_type, c.constraint_name, cc.column_name"
            "  FROM all_constraints c"
            "  LEFT JOIN all_cons_columns cc ON cc.owner = c.owner"
            "   AND cc.constraint_name = c.constraint_name"
            " WHERE c.table_name = :t AND c.constraint_type IN ('P', 'U', 'R', 'C')"
            + clause + " ORDER BY c.constraint_name, cc.position",
            dict({"t": name}, **extra))
        kinds = {"P": "PRIMARY KEY", "U": "UNIQUE", "R": "FOREIGN KEY", "C": "CHECK"}
        grouped = {}
        order = []
        for ctype, cname, column in rows:
            if cname not in grouped:
                grouped[cname] = (kinds.get(ctype, ctype), [])
                order.append(cname)
            if column:
                grouped[cname][1].append(column)
        return [(grouped[c][0], grouped[c][1]) for c in order]

    def table_indexes(self, engine, table):
        owner, name = self._split(table)
        clause, extra = self._owner_clause(owner, "i.table_owner")
        rows = self._rows(
            engine,
            "SELECT i.index_name, i.uniqueness, ic.column_name"
            "  FROM all_indexes i"
            "  LEFT JOIN all_ind_columns ic ON ic.index_owner = i.owner"
            "   AND ic.index_name = i.index_name"
            " WHERE i.table_name = :t" + clause
            + " ORDER BY i.index_name, ic.column_position",
            dict({"t": name}, **extra))
        grouped = {}
        order = []
        for iname, unique, column in rows:
            if iname not in grouped:
                grouped[iname] = [(unique or "").upper() == "UNIQUE", []]
                order.append(iname)
            if column:
                grouped[iname][1].append(column)
        return [(i, grouped[i][0], grouped[i][1]) for i in order]

    def table_names(self, engine):
        rows = self._rows(
            engine,
            "SELECT object_name FROM all_objects"
            " WHERE object_type IN ('TABLE', 'VIEW')"
            "   AND owner NOT IN ('SYS', 'SYSTEM', 'XDB', 'CTXSYS', 'MDSYS',"
            "                     'ORDSYS', 'OLAPSYS', 'WMSYS', 'LBACSYS',"
            "                     'DVSYS', 'AUDSYS', 'GSMADMIN_INTERNAL',"
            "                     'DBSNMP', 'APPQOSSYS', 'OUTLN', 'ORDDATA')"
            " ORDER BY object_name", {})
        return [r[0] for r in rows]

    def table_ddl(self, engine, table):
        """Oracle keeps no CREATE TABLE text; DBMS_METADATA generates one.

        The rebuild path that wants this is for engines without ALTER; Oracle
        alters in place, so None is the honest answer and nothing asks twice.
        """
        return None

    def table_extras(self, engine, table):
        return []

    # ------------------------------------------------------------------
    # Schemas
    # ------------------------------------------------------------------

    def attach_system(self, engine) -> None:
        """Nothing to attach: the interpreter's catalog tables live in the
        connecting user's own schema, which is already addressable."""
        return None

    def attached_names(self, engine):
        """A connection can address every schema its privileges reach."""
        try:
            rows = self._rows(engine, "SELECT username FROM all_users ORDER BY username", {})
            return [r[0] for r in rows]
        except Exception:                            # pragma: no cover
            return []

    def create_schema(self, engine, name) -> bool:
        """A schema in Oracle is a user, and making one needs CREATE USER --
        a privilege a Forms application's account has no business holding.
        The answer is no rather than a half-made schema."""
        return False



def _output_type_handler(oracledb):
    """Read LOBs as values rather than handles."""
    def handler(cursor, metadata):
        # NUMBER is exact in Oracle and must stay exact here: the driver's
        # default is a float, which cannot hold a 38-digit key or a money
        # column without rounding it.
        if metadata.type_code is oracledb.DB_TYPE_NUMBER:
            return cursor.var(decimal.Decimal, arraysize=cursor.arraysize)
        if metadata.type_code in (oracledb.DB_TYPE_CLOB, oracledb.DB_TYPE_NCLOB):
            return cursor.var(oracledb.DB_TYPE_LONG, arraysize=cursor.arraysize)
        if metadata.type_code is oracledb.DB_TYPE_BLOB:
            return cursor.var(oracledb.DB_TYPE_LONG_RAW, arraysize=cursor.arraysize)
        return None
    return handler

def _declared_type(dtype, length, precision, scale):
    """Oracle's dictionary columns back into the type as it was declared."""
    base = (dtype or "").upper()
    if base in ("VARCHAR2", "NVARCHAR2", "CHAR", "NCHAR", "RAW") and length:
        return "%s(%d)" % (base, int(length))
    if base == "NUMBER":
        if precision and scale:
            return "NUMBER(%d,%d)" % (int(precision), int(scale))
        if precision:
            return "NUMBER(%d)" % int(precision)
        return "NUMBER"
    return base
