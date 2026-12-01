"""The Postgres backend: a translated PL/SQL function as PL/pgSQL.

PL/pgSQL was modelled on PL/SQL, so most of a function carries over as written;
this supplies the differences.  The SQL inside -- every query, every
expression -- goes through the engine's own Oracle -> Postgres rewrite, the one
its statements already take, so NVL, DECODE, SYSDATE, TO_DATE and the rest come
out the way they do everywhere else.

What changes on the way:

* ``SELECT ... INTO`` gets STRICT, so no row is NO_DATA_FOUND and two are
  TOO_MANY_ROWS, as in Oracle (plain PL/pgSQL takes the first row, or NULLs).
* ``#variable_conflict use_column``: in Oracle a name that is both a column and
  a variable means the column; PL/pgSQL would otherwise refuse the statement.
* ``FOR i IN REVERSE lo..hi`` counts hi down to lo in Oracle; PL/pgSQL wants the
  bounds the other way round.
* SQL%ROWCOUNT, SQL%FOUND -- GET DIAGNOSTICS after each DML, and FOUND.
* RAISE_APPLICATION_ERROR -> RAISE EXCEPTION with Oracle's "ORA-20001: text".
* DBMS_OUTPUT.PUT_LINE -> RAISE NOTICE.
* The function keeps the search_path it was created with (SET search_path
  FROM CURRENT), so the Oracle-compatibility types and functions the engine
  installs (number, varchar2, sysdate(), instr() ...) resolve however the
  caller has its own path set -- psql included.
"""
import re

from .. import ast_nodes as ast

# Oracle's predefined exceptions, by their Postgres condition names.
EXCEPTIONS = {
    "NO_DATA_FOUND": "no_data_found",
    "TOO_MANY_ROWS": "too_many_rows",
    "ZERO_DIVIDE": "division_by_zero",
    "DUP_VAL_ON_INDEX": "unique_violation",
    "INVALID_NUMBER": "invalid_text_representation",
    "VALUE_ERROR": "data_exception",
    "CASE_NOT_FOUND": "case_not_found",
    "OTHERS": "others",
}

# Named types beyond what the DDL mapping takes.
NAMED = {
    "PLS_INTEGER": "integer", "BINARY_INTEGER": "integer", "SIMPLE_INTEGER": "integer",
    "NATURAL": "integer", "NATURALN": "integer", "POSITIVE": "integer", "POSITIVEN": "integer",
    "SIGNTYPE": "integer", "BOOLEAN": "boolean", "STRING": "varchar",
}


class PostgresBackend:
    name = "postgres"
    ROWCOUNT = "sqlingpl_rowcount"

    def __init__(self, engine):
        self.engine = engine

    # -- SQL and expressions through the engine's own rewrite ------------

    def sql(self, sql, line=None):
        from .. import outer_join
        from .translate import Unsupported
        sql = self.engine.strip_export_quotes(sql)
        rewritten, binds = self.engine.prepare(sql.strip().rstrip(";"), _no_binds)
        if binds:
            raise Unsupported("a bind variable in embedded SQL", line)
        from ..sql_calls import cast_native_arguments
        rewritten = cast_native_arguments(rewritten, self)
        # Oracle's (+) outer join, which the engine turns into a JOIN when a
        # statement executes rather than in prepare().
        if outer_join.has_outer_join(rewritten):
            try:
                rewritten, _order = outer_join.rewrite(rewritten, self.engine.columns_for_outer_join)
            except outer_join.OuterJoinUnsupported as exc:
                raise Unsupported("an outer join (+) this rewrite cannot place: %s" % exc, line)
        return rewritten

    def expression(self, oracle_text, line=None):
        rewritten = self.sql("SELECT " + oracle_text, line)
        if not rewritten.upper().startswith("SELECT "):
            from .translate import Unsupported
            raise Unsupported("an expression the SQL rewrite reshaped", line)
        return rewritten[len("SELECT "):].strip()

    # -- calling a native function with Oracle's implicit conversions --------

    def overloads(self, qualifier, name):
        """[(arg names, arg types, required count)] for the PL/pgSQL function(s)
        a call to [qualifier.]name reaches -- the first schema on the search
        path that has one, or the qualifier's schema.  Only PL/pgSQL functions:
        the native copies this module makes, never Postgres's own."""
        cache = self.engine.__dict__.setdefault("_native_overloads", {})
        try:
            path = self.engine.connection.execute("SHOW search_path").fetchone()[0]
        except Exception:
            path = ""
        key = (path, (qualifier or "").lower(), name.lower())
        if key in cache:
            return cache[key]
        found = []
        try:
            rows = self.engine.connection.execute(
                "SELECT n.nspname, p.proargnames, p.pronargs, p.pronargdefaults, "
                "       ARRAY(SELECT format_type(t, NULL) FROM unnest(p.proargtypes) "
                "             WITH ORDINALITY AS u(t, i) ORDER BY i), "
                "       array_position(current_schemas(false), n.nspname::name) "
                "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                "JOIN pg_language l ON l.oid = p.prolang "
                "WHERE p.proname = %s AND l.lanname = 'plpgsql' AND p.prokind = 'f' "
                "  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'sqlingpl_sys')",
                [name.lower()]).fetchall()
        except Exception:
            try:
                self.engine.connection.rollback()
            except Exception:
                pass
            rows = []
        if qualifier:
            chosen = [r for r in rows if r[0] == qualifier.lower()]
        else:
            on_path = [r for r in rows if r[5] is not None]
            first = min((r[5] for r in on_path), default=None)
            chosen = [r for r in on_path if r[5] == first]
        for nsp, names, nargs, ndefaults, types, _pos in chosen:
            arg_names = [(n or "").upper() for n in (names or [])][:nargs]
            found.append((arg_names, list(types), nargs - (ndefaults or 0)))
        cache[key] = found
        return found

    def current_path(self):
        try:
            return self.engine.connection.execute("SHOW search_path").fetchone()[0]
        except Exception:
            return "public, sqlingpl_sys"

    def _path_clause(self, home):
        """The search_path a function keeps: its own schema first, as Oracle
        resolves an owner's unqualified names in that owner's schema, then the
        path it was created with."""
        if not home:
            return "SET search_path FROM CURRENT"
        current = self.current_path()
        rest = [p.strip() for p in current.split(",") if p.strip()
                and p.strip().strip('"').lower() != home]
        return "SET search_path = %s" % ", ".join([home] + rest)

    def create_package_schema(self, name):
        """The package's schema, emptied of the functions an earlier version
        put there -- functions only: a schema of that name may hold tables."""
        conn = self.engine.connection
        schema = name.lower()
        conn.execute("CREATE SCHEMA IF NOT EXISTS %s" % schema)
        for (signature,) in conn.execute(
                "SELECT p.oid::regprocedure::text FROM pg_proc p JOIN pg_namespace n "
                "ON n.oid = p.pronamespace WHERE n.nspname = %s AND p.prokind = 'f'",
                [schema]).fetchall():
            conn.execute("DROP FUNCTION IF EXISTS %s" % signature)

    def schema_exists(self, name):
        """A dotted call x.f() runs on Postgres only if schema x exists."""
        try:
            row = self.engine.connection.execute(
                "SELECT 1 FROM pg_namespace WHERE nspname = %s", [name.lower()]).fetchone()
            return row is not None
        except Exception:
            try:
                self.engine.connection.rollback()
            except Exception:
                pass
            return True                  # cannot tell: do not refuse on a guess

    # -- types -----------------------------------------------------------

    def scalar_type(self, t, param=False):
        name = t.name.upper()
        if name in NAMED:
            return NAMED[name]
        spelled = name
        if t.precision is not None and not param:
            spelled += "(%d%s)" % (t.precision, ",%d" % t.scale if t.scale is not None else "")
        ddl = self.engine.rewrite_ddl_types("CREATE TABLE sqlingpl_t (c %s)" % spelled)
        head = "CREATE TABLE sqlingpl_t (c "
        if ddl.startswith(head) and ddl.endswith(")"):
            return ddl[len(head):-1].strip()
        return spelled.lower()

    def anchored_type(self, t, cursors=()):
        # Postgres reads table.column%TYPE and table%ROWTYPE as Oracle does --
        # but not cursor%ROWTYPE: a record of whatever the cursor returns.
        if t.kind.upper() == "ROWTYPE" and len(t.parts) == 1 and t.parts[0].upper() in cursors:
            return "RECORD"
        return "%s%%%s" % (".".join(t.parts), t.kind.upper())

    def named_type(self, t):
        return NAMED.get(".".join(t.parts).upper())

    # -- declarations ----------------------------------------------------

    def variable(self, name, type_, constant, not_null, default):
        return "%s%s %s%s%s;" % (name, " CONSTANT" if constant else "", type_,
                                 " NOT NULL" if not_null else "",
                                 " := %s" % default if default is not None else "")

    def cursor(self, name, params, query):
        args = "(%s)" % ", ".join("%s %s" % p for p in params) if params else ""
        return "%s CURSOR%s FOR %s;" % (name, args, query)

    # -- statements ------------------------------------------------------

    def line(self, depth, text):
        return "  " * depth + text

    def for_range(self, var, reverse, low, high):
        if reverse:
            return "FOR %s IN REVERSE %s..%s LOOP" % (var, high, low)
        return "FOR %s IN %s..%s LOOP" % (var, low, high)

    def open_cursor(self, name, args):
        return "%s%s" % (name, "(%s)" % ", ".join(args) if args else "")

    def select_into(self, select_sql, targets):
        # INTO may follow the whole statement in PL/pgSQL; STRICT gives Oracle's
        # NO_DATA_FOUND / TOO_MANY_ROWS.
        return "%s INTO STRICT %s;" % (select_sql, ", ".join(targets))

    def after_dml(self):
        return "GET DIAGNOSTICS %s = ROW_COUNT;" % self.ROWCOUNT

    # Oracle's MERGE may name the target's alias in its UPDATE SET list
    # (SET d.v = s.v); Postgres's MERGE takes the bare column there and
    # refuses the alias as 'column "d" of relation ... does not exist'.
    # Only the assigned names lose it -- the values keep theirs.
    _MERGE_TARGET = re.compile(
        r'^\s*MERGE\s+INTO\s+(?:"[^"]+"|[\w$#.]+)\s+(?:AS\s+)?("[^"]+"|[A-Za-z_][\w$#]*)',
        re.IGNORECASE)
    _UPDATE_SET = re.compile(r"\bTHEN\s+UPDATE\s+SET\b", re.IGNORECASE)

    def dml(self, sql):
        target = self._MERGE_TARGET.match(sql)
        if not target:
            return sql
        alias = target.group(1)
        if alias.upper() in ("USING", "ON"):
            return sql
        assigned = re.compile(r"(^|,)(\s*)%s\s*\.\s*" % re.escape(alias), re.IGNORECASE)
        out, at = [], 0
        for head in self._UPDATE_SET.finditer(sql):
            stop = re.compile(r"\bWHEN\b|\bDELETE\b|\bWHERE\b", re.IGNORECASE).search(sql, head.end())
            end = stop.start() if stop else len(sql)
            out.append(sql[at:head.end()])
            items = _split_top_level(sql[head.end():end])
            out.append(",".join(assigned.sub(r"\1\2", item, count=1) if "=" in item else item
                                for item in items))
            at = end
        out.append(sql[at:])
        return "".join(out)

    # Explicit cursors.  PL/pgSQL has one FOUND for everything, which the next
    # statement overwrites; Oracle keeps %FOUND per cursor.  So each cursor gets
    # its own flags, set straight after the statement that changes them.

    def _flag(self, cursor, what):
        return "sqlingpl_%s_%s" % (cursor.replace(".", "_").lower(), what)

    def open_statement(self, cursor, args):
        return ["OPEN %s%s;" % (cursor, "(%s)" % ", ".join(args) if args else ""),
                "%s := TRUE; %s := NULL; %s := 0;" % (
                    self._flag(cursor, "open"), self._flag(cursor, "found"), self._flag(cursor, "count"))]

    def fetch_statement(self, cursor, targets):
        found = self._flag(cursor, "found")
        return ["FETCH %s INTO %s;" % (cursor, ", ".join(targets)),
                "%s := FOUND;" % found,
                "IF %s THEN %s := %s + 1; END IF;" % (
                    found, self._flag(cursor, "count"), self._flag(cursor, "count"))]

    def close_statement(self, cursor):
        return ["CLOSE %s;" % cursor, "%s := FALSE;" % self._flag(cursor, "open")]

    def cursor_attribute(self, cursor, attr):
        return {"FOUND": self._flag(cursor, "found"),
                "NOTFOUND": "(NOT %s)" % self._flag(cursor, "found"),
                "ISOPEN": self._flag(cursor, "open"),
                "ROWCOUNT": self._flag(cursor, "count")}.get(attr)

    def raise_named(self, name):
        return "RAISE %s;" % name

    def raise_application_error(self, code, message):
        return ("RAISE EXCEPTION USING MESSAGE = 'ORA' || to_char(%s, 'FM00000') || ': ' || %s, "
                "ERRCODE = 'P0001';" % (code, message))

    def put_line(self, value):
        # the hint marks it as DBMS_OUTPUT, apart from the server's own notices
        # ("relation already exists, skipping"): the engine hands only these on
        # to the session's DBMS_OUTPUT (PostgresAdapter._notice)
        return "RAISE NOTICE '%%', COALESCE((%s)::text, '') USING HINT = 'dbms_output';" % value

    def exception(self, name):
        return EXCEPTIONS.get(name)

    # -- expression pieces -----------------------------------------------

    def identifier(self, name):
        if name == "SQLERRM":
            return "SQLERRM"
        if name == "SQLCODE":
            from .translate import Unsupported
            raise Unsupported("SQLCODE (Postgres reports SQLSTATE, a different code)")
        return None

    def attribute(self, owner, attr):
        if owner == "SQL":
            return {"ROWCOUNT": self.ROWCOUNT, "FOUND": "FOUND",
                    "NOTFOUND": "(NOT FOUND)", "ISOPEN": "FALSE"}.get(attr)
        return None

    def date_plus_days(self, date, op, days):
        # Oracle: DATE + n adds n days (fractions are hours and minutes).
        return "(%s %s (%s) * INTERVAL '1 day')" % (date, op, days)

    def date_difference(self, later, earlier):
        # Oracle: DATE - DATE is a number of days.
        return "(EXTRACT(EPOCH FROM (%s - %s)) / 86400)" % (later, earlier)

    # -- triggers ---------------------------------------------------------

    def trigger_event(self, op):
        return "(TG_OP = '%s')" % op

    def updating_column(self, column, row):
        # Oracle: the column is in the UPDATE's SET list.  A Postgres trigger
        # cannot see the SET list; "its value changed" is the nearest it has
        # (they differ only for a column set to the value it already held).
        if not row:
            return "(TG_OP = 'UPDATE')"
        return "(TG_OP = 'UPDATE' AND NEW.%s IS DISTINCT FROM OLD.%s)" % (column, column)

    def trigger(self, name, table, timing, events, row, when, declarations, body,
                handlers, records, uses_rowcount, cursors):
        """[CREATE FUNCTION ..., DROP TRIGGER IF EXISTS ..., CREATE TRIGGER ...]."""
        # Exported triggers are named "STOCKS"."CATST_X": the bare name is the
        # trigger's (Postgres puts a trigger in its table's schema), and the
        # owner, else the table's schema, holds its function.
        owner, _, bare_name = name.replace('"', "").rpartition(".")
        table = table.replace('"', "")
        if owner and "." not in table:
            # ON lu_funds in a trigger LEDGER.BI_LU_FUNDS: LEDGER's table, as in Oracle.
            table = "%s.%s" % (owner, table)
        schema, _, bare_table = table.rpartition(".")
        home = (owner or schema).lower()
        name = bare_name
        function = "%s%s_trg" % (home + "." if home else "", bare_name.lower())
        declare = list(declarations) + ["%s RECORD;" % r for r in records]
        if uses_rowcount:
            declare.append("%s integer := 0;" % self.ROWCOUNT)
        for c in cursors:
            declare += ["%s boolean;" % self._flag(c, "found"),
                        "%s boolean := FALSE;" % self._flag(c, "open"),
                        "%s integer := 0;" % self._flag(c, "count")]
        returns = (["  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;", "  RETURN NEW;"]
                   if row and timing in ("BEFORE", "INSTEAD OF") else ["  RETURN NULL;"])
        lines = ["CREATE OR REPLACE FUNCTION %s() RETURNS trigger" % function,
                 "LANGUAGE plpgsql",
                 self._path_clause(home),
                 "AS $sqlingpl$",
                 "#variable_conflict use_column"]
        if declare:
            lines.append("DECLARE")
            lines.extend("  " + d for d in declare)
        lines.append("BEGIN")
        if when:
            # WHEN as a guard inside the function rather than on CREATE TRIGGER:
            # Postgres refuses a WHEN that names OLD on an INSERT trigger (or NEW
            # on a DELETE one), which Oracle allows -- there they are NULL, as
            # they are inside a PL/pgSQL trigger function.
            lines.append("  IF NOT COALESCE((%s), FALSE) THEN" % when)
            lines.extend("  " + r for r in returns)
            lines.append("  END IF;")
        if handlers:
            # The body and its handlers in a block of their own, the RETURN
            # after it: a handler that catches and carries on, as Oracle
            # allows, would otherwise run off the end of a trigger function.
            lines.append("  BEGIN")
            lines.extend("  " + l for l in body)
            lines.extend("  " + l for l in handlers)
            lines.append("  END;")
        else:
            lines.extend(body)
        lines.extend(returns)
        lines.append("END;")
        lines.append("$sqlingpl$")
        create = "CREATE TRIGGER %s %s %s ON %s FOR EACH %s EXECUTE FUNCTION %s()" % (
            name.lower(), timing, events, table.lower(), "ROW" if row else "STATEMENT", function)
        drops = ["DROP TRIGGER IF EXISTS %s ON %s" % (name.lower(), table.lower())]
        current = self.pg_trigger_name(name)
        if current and current != name.lower():
            # renamed for its firing order (order_triggers): made again under its own name
            drops.append('DROP TRIGGER IF EXISTS "%s" ON %s' % (current, table.lower()))
        return ["\n".join(lines)] + drops + [create]

    # Postgres fires a table's triggers by name, so one renamed for FOLLOWS /
    # PRECEDES carries its place first: o01$t_b (order_triggers).
    _ORDER_PREFIX = re.compile(r"^o\d+\$")

    def pg_trigger_name(self, name):
        """The name the database knows a trigger by, or None."""
        bare = name.replace('"', "").rpartition(".")[2].lower()
        try:
            rows = self.engine.connection.execute(
                "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND "
                "(tgname = %s OR tgname LIKE %s)", [bare, "o%$" + bare]).fetchall()
        except Exception:
            try:
                self.engine.connection.rollback()
            except Exception:
                pass
            return None
        for (tgname,) in rows:
            if self._ORDER_PREFIX.sub("", tgname) == bare:
                return tgname
        return None

    def order_triggers(self, table, names):
        """Rename the table's triggers ``names`` (in firing order) so that
        Postgres, which fires by name, fires them in that order.  Left by their
        own names when those are already in order."""
        plain = [n.lower() for n in names]
        targets = plain if plain == sorted(plain) else \
            ["o%02d$%s" % (k + 1, n) for k, n in enumerate(plain)]
        current = [self.pg_trigger_name(n) for n in names]
        moves = [(c, t) for c, t in zip(current, targets) if c is not None and c != t]
        conn = self.engine.connection
        for k, (c, _) in enumerate(moves):                # by way of names nobody has
            conn.execute('ALTER TRIGGER "%s" ON %s RENAME TO "sqlingpl_tmp%d"' % (c, table, k))
        for k, (_, t) in enumerate(moves):
            conn.execute('ALTER TRIGGER "sqlingpl_tmp%d" ON %s RENAME TO "%s"' % (k, table, t))

    def drop_trigger_sql(self, name, table):
        actual = self.pg_trigger_name(name) or name.replace('"', "").rpartition(".")[2].lower()
        return 'DROP TRIGGER IF EXISTS "%s" ON %s' % (actual, table)

    def native_trigger_names(self):
        """Upper-case names of the triggers the database itself runs."""
        try:
            return {self._ORDER_PREFIX.sub("", r[0]).upper() for r in self.engine.connection.execute(
                "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal").fetchall()}
        except Exception:
            try:
                self.engine.connection.rollback()
            except Exception:
                pass
            return set()

    def trigger_table(self, name):
        """The table a native trigger is on, or None."""
        try:
            row = self.engine.connection.execute(
                "SELECT tgrelid::regclass::text FROM pg_trigger "
                "WHERE NOT tgisinternal AND tgname = %s",
                # Postgres names a trigger without its schema: "SALES"."ORDERS_AI"
                # is orders_ai, and looked up whole it was never found -- so
                # SET TRIGGERS OFF left it running.
                [self.pg_trigger_name(name) or name.replace('"', "").rpartition(".")[2].lower()]).fetchone()
            return row[0] if row else None
        except Exception:
            try:
                self.engine.connection.rollback()
            except Exception:
                pass
            return None

    def operator(self, op):
        return {"**": "^", "!=": "<>", "~=": "<>", "^=": "<>"}.get(op, op)

    # -- the whole function ----------------------------------------------

    def function(self, name, params, returns, declarations, body, handlers,
                 records, uses_rowcount, cursors=(), package=None):
        signature = ", ".join("%s %s%s" % (p, t, " DEFAULT %s" % d if d is not None else "")
                              for p, t, d in params)
        declare = list(declarations)
        declare += ["%s RECORD;" % r for r in records]
        if uses_rowcount:
            declare.append("%s integer := 0;" % self.ROWCOUNT)
        for c in cursors:
            declare += ["%s boolean;" % self._flag(c, "found"),
                        "%s boolean := FALSE;" % self._flag(c, "open"),
                        "%s integer := 0;" % self._flag(c, "count")]
        if package:
            # A package member lives in a schema named for its package, and
            # finds its siblings there first.
            path = "%s, %s" % (package.lower(), self.current_path())
            lines = ["CREATE OR REPLACE FUNCTION %s.%s(%s) RETURNS %s"
                     % (package.lower(), name, signature, returns),
                     "LANGUAGE plpgsql",
                     "SET search_path = %s" % path]
        else:
            home = name.replace('"', "").rpartition(".")[0].lower()
            lines = ["CREATE OR REPLACE FUNCTION %s(%s) RETURNS %s" % (name, signature, returns),
                     "LANGUAGE plpgsql",
                     self._path_clause(home)]
        lines += [
                  "AS $sqlingpl$",
                  "#variable_conflict use_column"]
        if declare:
            lines.append("DECLARE")
            lines.extend("  " + d for d in declare)
        lines.append("BEGIN")
        lines.extend(body)
        lines.extend(handlers)
        lines.append("END;")
        lines.append("$sqlingpl$")
        return "\n".join(lines)


def _no_binds(name):
    return (False, None)


def _split_top_level(text):
    """``text`` split at commas outside brackets and quotes, commas kept out."""
    items, depth, quote, start = [], 0, None, 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            items.append(text[start:i])
            start = i + 1
    items.append(text[start:])
    return items
