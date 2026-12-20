"""The MariaDB backend: a translated PL/SQL function as an Oracle-mode routine.

MariaDB's sql_mode=ORACLE takes stored functions in PL/SQL's own syntax --
``RETURN`` type, ``AS``, declarations before ``BEGIN``, ``:=``, ``ELSIF``,
cursors and cursor FOR loops, ``%TYPE`` / ``%ROWTYPE``, ``EXCEPTION WHEN
NO_DATA_FOUND``, ``SQL%ROWCOUNT``, ``c%NOTFOUND``.  So far more carries over
as written than on Postgres; this supplies the rest.  The SQL inside goes
through the engine's own Oracle -> MariaDB rewrite, and the whole CREATE
through the connection's final pass (sqlingpl.mariadb.to_mariadb), as every
other statement does.

What changes on the way:

* ZERO_DIVIDE is no predefined condition here; a function that handles it
  declares it, for SQLSTATE 22012.
* SQL%FOUND / SQL%NOTFOUND are not there; SQL%ROWCOUNT is.
* RAISE_APPLICATION_ERROR -> SIGNAL with the code as MYSQL_ERRNO, which the
  adapter turns back into ORA-20xxx.
* Labels are renamed: OUTER, and other words Oracle allows as a label, are
  reserved in MariaDB.
* DATE + n and DATE - DATE as INTERVAL / TIMESTAMPDIFF arithmetic.
* A variable or parameter with the name of a column the SQL reads is refused:
  MariaDB reads the variable where Oracle reads the column, so the copy would
  give different answers.

Row-level triggers are created in the database too, so they fire for every
client.  Oracle mode takes :NEW / :OLD, INSERT OR UPDATE, UPDATE OF and
INSERTING / UPDATING / DELETING as written; a WHEN clause becomes an IF
around the body, which MariaDB's CREATE TRIGGER has no place for.  MariaDB
has no statement-level triggers and cannot disable one: statement triggers
keep firing in the engine, and a disabled trigger is dropped from the
database and made again when it is enabled.

A package body's functions become a MariaDB package of the same name, in
the session's database, so SQL calls pkg.f(x) as written.  Only functions
are translated: one that uses package state or calls a package procedure is
refused (the engine keeps the state; a database copy would keep its own),
and MariaDB packages cannot overload a name.

Not translated yet (the unit keeps running in PL/SQL, and says so):
OUT parameters, DBMS_OUTPUT, SQLCODE / SQLERRM, INSTEAD OF triggers.
"""
import re

from .. import ast_nodes as ast
from .translate import Unsupported

# Oracle's predefined exceptions as MariaDB's Oracle mode names them.  Those
# mapped to a tuple are declared as conditions for an SQLSTATE.
EXCEPTIONS = {
    "NO_DATA_FOUND": "NO_DATA_FOUND",
    "TOO_MANY_ROWS": "TOO_MANY_ROWS",
    "DUP_VAL_ON_INDEX": "DUP_VAL_ON_INDEX",
    "INVALID_CURSOR": "INVALID_CURSOR",
    "OTHERS": "OTHERS",
    "ZERO_DIVIDE": ("sqlingpl_zero_divide", "22012"),
    "CASE_NOT_FOUND": ("sqlingpl_case_not_found", "20000"),
}

# Named types beyond what the column-type mapping takes.
NAMED = {
    "PLS_INTEGER": "INT", "BINARY_INTEGER": "INT", "SIMPLE_INTEGER": "INT",
    "NATURAL": "INT", "NATURALN": "INT", "POSITIVE": "INT", "POSITIVEN": "INT",
    "SIGNTYPE": "INT", "BOOLEAN": "BOOLEAN", "STRING": "VARCHAR2(32767)",
}

# Built-ins whose result is always a number.
_NUMBER_BUILTINS = {"ABS", "CEIL", "FLOOR", "ROUND", "TRUNC", "MOD", "REMAINDER", "POWER",
                    "SQRT", "EXP", "LN", "LOG", "SIGN", "LENGTH", "LENGTHB", "INSTR",
                    "TO_NUMBER", "COUNT", "SUM", "AVG", "BITAND", "MONTHS_BETWEEN",
                    "REGEXP_COUNT", "REGEXP_INSTR", "ASCII", "VSIZE", "ORA_HASH"}

_LABEL = re.compile(r"<<\s*([A-Za-z_][\w$#]*)\s*>>")
_TABLES_IN_SQL = re.compile(
    r"\b(?:FROM|JOIN|UPDATE|INTO)\s+((?:[A-Za-z_][\w$#]*\s*\.\s*)?[A-Za-z_][\w$#]*)",
    re.IGNORECASE)
_SQL_LITERAL = re.compile(r"'(?:[^']|'')*'")


class MariaDbBackend:
    # MariaDB refuses a stored function that calls itself (error 1424); its
    # procedures may, as deep as max_sp_recursion_depth.  translate.Translator
    # writes such a function through recursive_function.
    self_calls_via_procedure = True

    name = "mariadb"
    ROWCOUNT = "SQL%ROWCOUNT"
    # Translated here: standalone functions, package functions (as a MariaDB
    # package; see install_package) and row-level triggers.
    triggers = True
    packages = True
    # No ALTER TABLE ... DISABLE TRIGGER here: see interpreter's
    # _native_trigger_switch, which drops and remakes instead.
    toggles_triggers = False

    def __init__(self, engine):
        self.engine = engine
        self.conditions = {}             # condition name -> SQLSTATE, for function()
        self.raises = False              # RAISE_APPLICATION_ERROR used
        self.translator = None           # set by bind_translator
        self.columns_cache = {}

    def bind_translator(self, translator):
        """The translator walking the function: its ``locals`` (parameters,
        variables, loop records) are what _check_shadowing tests."""
        self.translator = translator

    # -- SQL and expressions through the engine's own rewrite ------------

    def sql(self, sql, line=None):
        from .. import outer_join
        self._check_shadowing(sql, line)
        rewritten, binds = self.engine.prepare(sql.strip().rstrip(";"), _no_binds)
        if binds:
            raise Unsupported("a bind variable in embedded SQL", line)
        if outer_join.has_outer_join(rewritten):
            try:
                rewritten, _order = outer_join.rewrite(rewritten, self.engine.columns_for_outer_join)
            except outer_join.OuterJoinUnsupported as exc:
                raise Unsupported("an outer join (+) this rewrite cannot place: %s" % exc, line)
        trigger = self.translator.trigger if self.translator is not None else None
        if trigger:
            # NEW.bal || '' in a trigger's own SQL: the table says bal is a
            # number (see concat_operand for the PL/SQL side).
            from ..mariadb import wrap_number_concat
            numbers = self._number_columns(trigger)
            rewritten = wrap_number_concat(
                rewritten, lambda arg: bool(re.match(r"(?i)^(NEW|OLD)\.(\w+)$", arg))
                and arg.split(".")[1].upper() in numbers)
        return rewritten

    def expression(self, oracle_text, line=None):
        rewritten = self.sql("SELECT " + oracle_text, line)
        if not rewritten.upper().startswith("SELECT "):
            raise Unsupported("an expression the SQL rewrite reshaped", line)
        return rewritten[len("SELECT "):].strip()

    def _check_shadowing(self, sql, line):
        """In Oracle a name that is both a column and a variable means the
        column; in a MariaDB routine it means the variable.  Refuse rather
        than give a copy that answers differently."""
        names = self.translator.locals if self.translator is not None else set()
        if not names or not re.search(r"\b(?:FROM|UPDATE|INTO)\b", sql, re.IGNORECASE):
            return
        code = _SQL_LITERAL.sub("''", sql)
        columns = set()
        for m in _TABLES_IN_SQL.finditer(code):
            table = re.sub(r"\s+", "", m.group(1))
            if table not in self.columns_cache:
                try:
                    self.columns_cache[table] = self.engine.adapter.table_columns(
                        self.engine, table)
                except Exception:
                    self.columns_cache[table] = set()
            columns |= self.columns_cache[table]
        for name in sorted(names & {c.upper() for c in columns}):
            if re.search(r"(?<![\w$#.])%s(?![\w$#])" % re.escape(name), code, re.IGNORECASE):
                raise Unsupported(
                    "%s is both a variable and a column the SQL reads; MariaDB would "
                    "read the variable where Oracle reads the column" % name, line)

    def schema_exists(self, name):
        """A dotted call x.f() runs only if database x exists."""
        try:
            return name.lower() in [n.lower() for n in
                                    self.engine.adapter.attached_names(self.engine)]
        except Exception:
            return True                  # cannot tell: do not refuse on a guess

    def create_package_schema(self, name):
        """A MariaDB package needs no schema of its own (see install_package)."""
        return None

    def install_package(self, package, results, public):
        """Create the package from ``results`` (native.compile_package's
        ``[(decl, text or None, reason or None)]``): a spec declaring the
        public functions that translated, and a body holding them and the
        private ones they may call.  Returns ``{FUNCTION: None or why not}``.
        """
        connection = self.engine.connection
        name = package.lower()
        members, texts = {}, {}
        counts = {}
        for decl, _text, _why in results:
            counts[decl.name.upper()] = counts.get(decl.name.upper(), 0) + 1
        for decl, text, why in results:
            key = decl.name.upper()
            if counts[key] > 1:
                members[key] = ("an overloaded package function (a MariaDB package "
                                "cannot have two of a name)")
            elif text is None:
                members[key] = why
            else:
                texts[key] = text
        # A function that calls a sibling with no copy would fail when it ran.
        changed = True
        while changed:
            changed = False
            for key, text in list(texts.items()):
                for other, why in members.items():
                    if why and re.search(r"(?<![\w$#])(?:%s\.)?%s\s*\(" % (
                            re.escape(name), re.escape(other.lower())), text, re.IGNORECASE):
                        members[key] = "it calls %s.%s, which has no MariaDB copy (%s)" % (
                            package, other, why)
                        del texts[key]
                        changed = True
                        break
        public = {p.upper() for p in public}
        if not any(key in public for key in texts):
            try:
                connection.execute("DROP PACKAGE IF EXISTS %s" % name)
            except Exception:
                pass
            for key in texts:
                members[key] = "a private function of a package with nothing to call it"
            return members
        signature = {key: _signature(text) for key, text in texts.items()}
        spec = ["CREATE OR REPLACE PACKAGE %s AS" % name]
        spec += ["  %s;" % signature[k] for k in texts if k in public]
        spec.append("END;")
        # Private functions are declared first: a MariaDB package body calls
        # only what it has already seen.
        body = ["CREATE OR REPLACE PACKAGE BODY %s AS" % name]
        body += ["  %s;" % signature[k] for k in texts if k not in public]
        body += [texts[k] for k in texts]
        body.append("END;")
        try:
            connection.execute("\n".join(spec))
            connection.execute("\n".join(body))
        except Exception as exc:
            reason = "the database refused the package: %s" % str(exc).splitlines()[0]
            try:
                connection.execute("DROP PACKAGE IF EXISTS %s" % name)
            except Exception:
                pass
            for key in texts:
                members[key] = reason
            return members
        for key in texts:
            members[key] = None
        return members

    # -- types -----------------------------------------------------------

    def scalar_type(self, t, param=False):
        name = t.name.upper()
        if name in NAMED:
            return NAMED[name]
        spelled = name
        if t.precision is not None:
            spelled += "(%d%s)" % (t.precision, ",%d" % t.scale if t.scale is not None else "")
        elif name in ("VARCHAR2", "NVARCHAR2", "VARCHAR") and not param:
            raise Unsupported("a %s variable without a length" % name)
        if name in ("NUMBER", "NVARCHAR2", "NCLOB", "BINARY_DOUBLE", "BINARY_FLOAT",
                    "TIMESTAMP", "RAW", "FLOAT"):
            from ..mariadb import rewrite_types
            ddl = rewrite_types("CREATE TABLE sqlingpl_t (c %s)" % spelled)
            head = "CREATE TABLE sqlingpl_t (c "
            if ddl.startswith(head) and ddl.endswith(")"):
                return ddl[len(head):-1].strip()
        return spelled

    def anchored_type(self, t, cursors=()):
        # Oracle mode reads table.column%TYPE, table%ROWTYPE and cursor%ROWTYPE.
        return "%s%%%s" % (".".join(t.parts), t.kind.upper())

    def named_type(self, t):
        return NAMED.get(".".join(t.parts).upper())

    # -- declarations ----------------------------------------------------

    def variable(self, name, type_, constant, not_null, default):
        # No CONSTANT in MariaDB: the value is the same, only not guarded.
        return "%s%s %s%s%s;" % (name, "", type_,
                                 " NOT NULL" if not_null else "",
                                 " := %s" % default if default is not None else "")

    def cursor(self, name, params, query):
        args = "(%s)" % ", ".join("%s %s" % p for p in params) if params else ""
        return "CURSOR %s%s IS %s;" % (name, args, query)

    # -- statements ------------------------------------------------------

    def line(self, depth, text):
        return "  " * depth + text

    def for_range(self, var, reverse, low, high):
        return "FOR %s IN %s%s..%s LOOP" % (var, "REVERSE " if reverse else "", low, high)

    def open_cursor(self, name, args):
        return "%s%s" % (name, "(%s)" % ", ".join(args) if args else "")

    def for_query(self, query):
        """A cursor FOR loop's query goes in brackets in MariaDB's Oracle mode."""
        return "(%s)" % query

    def select_into(self, select_sql, targets):
        # INTO at the end is MariaDB's; no row is NO_DATA_FOUND and two are
        # TOO_MANY_ROWS, as in Oracle.
        if len(targets) == 1 and targets[0].upper().startswith(("NEW.", "OLD.")):
            # a trigger's SELECT seq.NEXTVAL INTO :NEW.id FROM dual: MariaDB
            # takes no NEW.col after INTO ("Undeclared variable: NEW")
            return "SET %s = (%s);" % (targets[0], select_sql)
        return "%s INTO %s;" % (select_sql, ", ".join(targets))

    def after_dml(self):
        return None                      # SQL%ROWCOUNT is native

    def open_statement(self, cursor, args):
        return ["OPEN %s%s;" % (cursor, "(%s)" % ", ".join(args) if args else "")]

    def fetch_statement(self, cursor, targets):
        return ["FETCH %s INTO %s;" % (cursor, ", ".join(targets))]

    def close_statement(self, cursor):
        return ["CLOSE %s;" % cursor]

    def cursor_attribute(self, cursor, attr):
        if attr in ("FOUND", "NOTFOUND", "ISOPEN", "ROWCOUNT"):
            return "%s%%%s" % (cursor, attr)
        return None

    def raise_named(self, name):
        return "RAISE %s;" % name

    def raise_application_error(self, code, message):
        # SIGNAL takes only a variable or a literal for each of its values.
        self.raises = True
        return ("sqlingpl_errno := ABS(%s); sqlingpl_errmsg := %s; "
                "SIGNAL SQLSTATE '45000' SET MYSQL_ERRNO = sqlingpl_errno, "
                "MESSAGE_TEXT = sqlingpl_errmsg;" % (code, message))

    def put_line(self, value):
        raise Unsupported("DBMS_OUTPUT (a database function has nowhere to print)")

    def exception(self, name):
        mapped = EXCEPTIONS.get(name)
        if isinstance(mapped, tuple):
            self.conditions[mapped[0]] = mapped[1]
            return mapped[0]
        return mapped

    # -- expression pieces -----------------------------------------------

    def identifier(self, name):
        if name in ("SQLERRM", "SQLCODE"):
            raise Unsupported("%s (MariaDB reports its own error numbers)" % name)
        return None

    def attribute(self, owner, attr):
        if owner == "SQL":
            return {"ROWCOUNT": self.ROWCOUNT, "FOUND": "(SQL%ROWCOUNT > 0)",
                    "NOTFOUND": "(SQL%ROWCOUNT = 0)", "ISOPEN": "FALSE"}.get(attr)
        return None

    def date_plus_days(self, date, op, days):
        # Oracle: DATE + n adds n days; a fraction is hours and minutes.
        return "(%s %s INTERVAL ROUND((%s) * 86400) SECOND)" % (date, op, days)

    def date_difference(self, later, earlier):
        # Oracle: DATE - DATE is a number of days.
        return ("(CAST(TIMESTAMPDIFF(SECOND, %s, %s) AS DECIMAL(65,30)) / 86400)"
                % (earlier, later))

    # -- triggers ---------------------------------------------------------

    # INSERTING / UPDATING / DELETING are not used as MariaDB has them: in
    # 12.3 a trigger for several events reads INSERTING as true for every
    # event in the session that made it and all three as false in every
    # other session.  An Oracle trigger for several events becomes one
    # trigger per event instead (see trigger), each with the predicates
    # written as the constants they are there.
    _EVENT_MARK = "sqlingpl_event_%s"

    def trigger_event(self, op):
        return self._EVENT_MARK % op

    def updating_column(self, column, row):
        # Oracle: the column is in the UPDATE's SET list.  A trigger cannot
        # see the SET list; "its value changed" is the nearest it has (they
        # differ only for a column set to the value it already held).
        if not row:
            return self._EVENT_MARK % "UPDATE"
        return "(%s AND NOT (NEW.%s <=> OLD.%s))" % (
            self._EVENT_MARK % "UPDATE", column, column)

    def trigger_returns(self, row, timing):
        return None                      # RETURN in a trigger body: not translated

    def trigger(self, name, table, timing, events, row, when, declarations, body,
                handlers, records, uses_rowcount, cursors):
        """[DROP TRIGGER IF EXISTS ..., CREATE TRIGGER ...]."""
        if not row:
            raise Unsupported("a statement-level trigger (MariaDB has only FOR EACH ROW)")
        if timing == "INSTEAD OF":
            raise Unsupported("an INSTEAD OF trigger (MariaDB has none)")
        # A trigger lives in its table's database.  "STOCKS"."CATST_X" ON lu_x:
        # the owner's table, as in Oracle.
        owner, _, bare_name = name.replace('"', "").rpartition(".")
        table = table.replace('"', "")
        if owner and "." not in table:
            table = "%s.%s" % (owner, table)
        schema = table.rpartition(".")[0]
        qualified_name = ("%s.%s" % (schema, bare_name) if schema else bare_name).lower()
        declare = ["%s CONDITION FOR SQLSTATE '%s';" % (c, s)
                   for c, s in sorted(self.conditions.items())]
        if self.raises:
            declare += ["sqlingpl_errno INT;", "sqlingpl_errmsg VARCHAR2(2048);"]
        declare += list(declarations)
        inner = list(body)
        if handlers:
            inner = ["  BEGIN"] + ["  " + l for l in body] + ["  " + l for l in handlers] \
                + ["  END;"]
        if when:
            # CREATE TRIGGER has no WHEN here: the body runs only when it holds.
            inner = ["  IF COALESCE((%s), FALSE) THEN" % when] + ["  " + l for l in inner] \
                + ["  END IF;"]
        spelled = [e.strip() for e in re.split(r"(?i)\s+OR\s+", events)]
        statements = list(self.drop_trigger_sql(qualified_name, table.lower()))
        for event in spelled:
            kind = event.split()[0].upper()
            name_here = qualified_name if len(spelled) == 1 \
                else "%s%s" % (qualified_name, _EVENT_SUFFIX[kind])
            lines = ["CREATE TRIGGER %s %s %s ON %s FOR EACH ROW"
                     % (name_here, timing, event, table.lower())]
            if declare:
                lines.append("DECLARE")
                lines.extend("  " + d for d in declare)
            lines.append("BEGIN")
            lines.extend(inner or ["  NULL;"])
            lines.append("END;")
            text = "\n".join(lines)
            for other in ("INSERT", "UPDATE", "DELETE"):
                text = text.replace(self._EVENT_MARK % other,
                                    "TRUE" if other == kind else "FALSE")
            # Oracle reads :OLD in an INSERT trigger and :NEW in a DELETE one
            # as NULLs; MariaDB refuses the trigger ("There is no OLD row")
            absent = {"INSERT": "OLD", "DELETE": "NEW"}.get(kind)
            if absent:
                text = _absent_row_as_null(text, absent)
            statements.append(_rename_labels(text))
        return statements

    def drop_trigger_sql(self, name, table):
        """DROP TRIGGER for the trigger and the per-event copies it may have
        been split into; a trigger is named in its table's database, not ON
        the table."""
        schema = (table or "").rpartition(".")[0]
        bare = name.lower().replace('"', "").rpartition(".")[2]
        prefix = schema + "." if schema else ""
        return ["DROP TRIGGER IF EXISTS %s%s" % (prefix, _quoted(bare + suffix))
                for suffix in ("",) + tuple(_EVENT_SUFFIX.values())]

    def order_triggers(self, table, names):
        """Have the table's triggers ``names`` fire in that order.  MariaDB fires
        one timing and event's triggers in the order they were made and cannot
        rename or move one, so a group out of order is made again in order,
        from the database's own SHOW CREATE TRIGGER -- nothing at all when the
        order is already right."""
        schema, _, bare_table = table.rpartition(".")
        rank = {n.upper(): k for k, n in enumerate(names)}
        rows = self.engine.connection.execute(
            "SELECT trigger_schema, trigger_name, action_timing, event_manipulation, action_order "
            "FROM information_schema.triggers WHERE event_object_table = ?"
            + (" AND event_object_schema = ?" if schema else " AND event_object_schema = DATABASE()")
            + " ORDER BY action_order", [bare_table] + ([schema] if schema else [])).fetchall()
        groups = {}
        for trigger_schema, trigger_name, timing, event, _ in rows:
            if _unsplit(trigger_name).upper() in rank:
                groups.setdefault((timing, event), []).append((trigger_schema, trigger_name))
        from ..mariadb import SQL_MODE
        cursor = self.engine.connection.raw.cursor()
        cursor.execute("SELECT DATABASE()")
        home = cursor.fetchone()[0]
        try:
            for members in groups.values():
                wanted = sorted(members, key=lambda m: rank[_unsplit(m[1]).upper()])
                if wanted == members:
                    continue
                texts = []
                for trigger_schema, trigger_name in wanted:
                    cursor.execute("SHOW CREATE TRIGGER `%s`.`%s`" % (trigger_schema, trigger_name))
                    found = cursor.fetchone()           # name, sql_mode, statement, ...
                    texts.append((trigger_schema, trigger_name, found[1], found[2]))
                for trigger_schema, trigger_name, _, _ in texts:
                    cursor.execute("DROP TRIGGER IF EXISTS `%s`.`%s`" % (trigger_schema, trigger_name))
                for trigger_schema, _, mode, text in texts:
                    cursor.execute("USE `%s`" % trigger_schema)
                    cursor.execute("SET SESSION sql_mode = %s", [mode])
                    cursor.execute(text)
        finally:
            cursor.execute("SET SESSION sql_mode = '%s'" % SQL_MODE)
            if home:
                cursor.execute("USE `%s`" % home)
            cursor.close()

    def native_trigger_names(self):
        """Upper-case names of the triggers the database itself runs."""
        schemas = self._own_schemas()
        try:
            names = [r[0] for r in self.engine.connection.execute(
                "SELECT trigger_name FROM information_schema.triggers "
                "WHERE trigger_schema IN (%s)" % ", ".join("?" * len(schemas)),
                schemas).fetchall()]
        except Exception:
            return set()
        return {_unsplit(n).upper() for n in names}

    def _own_schemas(self):
        """The databases this session's objects live in: its own, and the
        schemas it has made (the catalog's register).  Never the whole
        server -- another workspace's trigger of the same name is not ours."""
        schemas = []
        try:
            current = self.engine.connection.execute("SELECT DATABASE()").fetchone()[0]
            if current:
                schemas.append(current.lower())
        except Exception:
            pass
        try:
            schemas += [name.lower() for name, _ in self.engine.registered_schemas()]
        except Exception:
            pass
        return sorted(set(schemas)) or [""]

    def trigger_table(self, name):
        """The table a native trigger is on, as schema.table, or None."""
        bare = name.replace('"', "").rpartition(".")[2].lower()
        try:
            schemas = self._own_schemas()
            row = self.engine.connection.execute(
                "SELECT event_object_schema, event_object_table FROM "
                "information_schema.triggers WHERE trigger_name IN (?, ?, ?, ?) "
                "AND trigger_schema IN (%s) "
                "ORDER BY trigger_schema = DATABASE() DESC" % ", ".join("?" * len(schemas)),
                [bare] + [bare + s for s in _EVENT_SUFFIX.values()] + schemas).fetchone()
            return "%s.%s" % (row[0], row[1]) if row else None
        except Exception:
            return None

    def concat_operand(self, translator, node, text):
        """One side of ``||``.  MariaDB turns a DECIMAL into text with every
        place it has -- a NUMBER parameter 7 reads 7.000000000000000000000000000000
        -- where Oracle writes 7.  A side that is a number goes through TO_CHAR,
        which writes it Oracle's way; anything else is left as it is."""
        if isinstance(node, ast.Ident) and len(node.parts) == 1 \
                and node.parts[0].upper() in translator.numbers:
            return "TO_CHAR(%s)" % text
        if isinstance(node, ast.Ident) and len(node.parts) == 2 \
                and translator.row_reference(node.parts) is not None \
                and node.parts[1].upper() in self._number_columns(translator.trigger):
            return "TO_CHAR(%s)" % text
        if isinstance(node, ast.Binary) and node.op in ("+", "-", "*", "/") \
                and not translator.is_date(node):
            return "TO_CHAR(%s)" % text
        if isinstance(node, ast.Call) and self._returns_number(translator, node.parts):
            return "TO_CHAR(%s)" % text
        return text

    def _returns_number(self, translator, parts):
        """Does a call to ``parts`` give a number?  A built-in that always
        does, a sibling in the package being translated, or one of the
        session's functions, by its declared RETURN type."""
        from .translate import _is_number
        name = parts[-1].upper()
        if len(parts) == 1 and name in _NUMBER_BUILTINS:
            return True
        package = translator.package
        if package is not None and name in package.returns and (
                len(parts) == 1 or parts[-2].upper() == package.name.upper()):
            return _is_number(package.returns[name])
        plsql = getattr(self.engine, "plsql", None)
        if plsql is None:
            return False
        try:
            if len(parts) == 1:
                overloads = plsql.globals.lookup_subprograms(name) or \
                    plsql.load_stored_subprogram(name) or []
            else:
                pkg = plsql.get_package(".".join(parts[:-1]), required=False)
                overloads = pkg.scope.lookup_subprograms(name) if pkg is not None else []
        except Exception:
            return False
        kinds = {_is_number(getattr(s.decl, "return_type", None)) for s in overloads
                 if getattr(s.decl, "is_function", False)}
        return kinds == {True}

    def _number_columns(self, trigger):
        """Upper-case names of the trigger table's numeric columns."""
        if not trigger or not trigger.get("table"):
            return set()
        if "numbers" not in trigger:
            table = trigger["table"].replace('"', "")
            try:
                columns = self.engine.adapter.table_column_list(self.engine, table)
            except Exception:
                columns = []
            trigger["numbers"] = {name.upper() for name, kind in columns
                                  if re.match(r"(NUMBER|INTEGER|BINARY_)", kind or "")}
        return trigger["numbers"]

    def operator(self, op):
        if op == "**":
            raise Unsupported("the ** operator")
        return {"!=": "<>", "~=": "<>", "^=": "<>"}.get(op, op)

    # -- the whole function ----------------------------------------------

    def function(self, name, params, returns, declarations, body, handlers,
                 records, uses_rowcount, cursors=(), package=None):
        signature = ", ".join("%s %s%s" % (p, t, " DEFAULT %s" % d if d is not None else "")
                              for p, t, d in params)
        declare = ["%s CONDITION FOR SQLSTATE '%s';" % (c, s)
                   for c, s in sorted(self.conditions.items())]
        if self.raises:
            declare += ["sqlingpl_errno INT;", "sqlingpl_errmsg VARCHAR2(2048);"]
        declare += list(declarations)
        text_body = list(body)
        if not any(re.match(r"\s*RETURN\b", l, re.IGNORECASE) for l in body + list(handlers)):
            # MariaDB refuses a function with no RETURN at all; one that only
            # raises has none.  It never reaches this one.
            text_body.append("  RETURN NULL;")
        # Every routine that reads a table says so; with binary logging on, a
        # server refuses one that does not declare what it does.
        writes = any(re.match(r"\s*(INSERT|UPDATE|DELETE|MERGE)\b", l, re.IGNORECASE)
                     for l in body + list(handlers))
        head = "%s%s RETURN %s" % (name, "(%s)" % signature if signature else "", returns)
        if package:
            # A member, for install_package to place in its package's body.
            lines = ["FUNCTION " + head, "AS"]
        else:
            lines = ["CREATE OR REPLACE FUNCTION " + head,
                     "NOT DETERMINISTIC %s SQL DATA" % ("MODIFIES" if writes else "READS"),
                     "AS"]
        # Each function declares what it uses: the backend serves every member
        # of a package in turn.
        self.conditions, self.raises = {}, False
        lines.extend("  " + d for d in declare)
        lines.append("BEGIN")
        lines.extend(text_body)
        lines.extend(handlers)
        lines.append("END;")
        return _rename_labels("\n".join(lines))


    def recursive_function(self, name, proc, params, returns, declarations, temps, body,
                           handlers, records, uses_rowcount, cursors=()):
        """A function that calls itself, as two statements: the body as a
        procedure ``name$rec`` with an OUT result (which may recurse), and a
        function ``name`` that calls it -- turning recursion on for the call,
        so any client's SQL can use it -- and returns the result."""
        # an unsized VARCHAR2 result held in a variable: as long as one may be
        # in utf8mb4 (16383 characters; VARCHAR2(32767) is refused)
        local = returns if "(" in returns or returns.upper() not in ("VARCHAR2", "NVARCHAR2", "VARCHAR") \
            else "VARCHAR2(16383)"
        signature = ", ".join("%s %s" % (p, t) for p, t, _ in params)
        procedure = self.function(proc, list(params) + [("sqlingpl_result OUT", returns, None)], returns,
                                  list(declarations) + ["%s %s;" % (v, local) for v in temps],
                                  body, handlers, records, uses_rowcount, cursors)
        lines = procedure.split("\n")
        head = "CREATE OR REPLACE FUNCTION " + proc
        if not lines[0].startswith(head) or not lines[0].endswith(" RETURN " + returns):
            raise Unsupported("a function that calls itself (its head could not be rewritten)")
        lines[0] = "CREATE OR REPLACE PROCEDURE " + proc + lines[0][len(head):-len(" RETURN " + returns)]
        # a function with no RETURN gets RETURN NULL added; a procedure's is bare
        lines = ["  RETURN;" if line == "  RETURN NULL;" else line for line in lines]
        characteristic = lines[1]
        wrapper = "\n".join([
            "CREATE OR REPLACE FUNCTION %s%s RETURN %s" % (name, "(%s)" % signature if signature else "",
                                                       returns),
            characteristic,
            "AS",
            "  sqlingpl_result %s;" % local,
            "  sqlingpl_depth INT;",
            "BEGIN",
            "  sqlingpl_depth := @@max_sp_recursion_depth;",
            "  SET max_sp_recursion_depth = 255;",
            "  CALL %s(%s);" % (proc, ", ".join([p for p, _, _ in params] + ["sqlingpl_result"])),
            "  SET max_sp_recursion_depth = sqlingpl_depth;",
            "  RETURN sqlingpl_result;",
            "END;"])
        return ["\n".join(lines), wrapper]


# The copies a trigger for several events is split into (see trigger).
_EVENT_SUFFIX = {"INSERT": "$ins", "UPDATE": "$upd", "DELETE": "$del"}


def _unsplit(name):
    """The Oracle trigger a per-event copy belongs to."""
    for suffix in _EVENT_SUFFIX.values():
        if name.lower().endswith(suffix):
            return name[:-len(suffix)]
    return name


def _quoted(name):
    """A trigger name: plain if it can be, else in backquotes ($ is fine bare)."""
    return name if re.match(r"^[a-z_][a-z0-9_$]*$", name) else "`%s`" % name.replace("`", "``")


def _signature(text):
    """FUNCTION name(args) RETURN type, from a package member's text."""
    return text.split("\n", 1)[0].strip()


def _absent_row_as_null(text, row):
    """``OLD.col`` (or ``NEW.col``) as NULL, outside quoted text."""
    from ..mariadb import _skip_quoted
    pattern = re.compile(r"%s\s*\.\s*[A-Za-z_][\w$#]*" % row, re.IGNORECASE)
    out, i = [], 0
    while i < len(text):
        if text[i] in "'\"`":
            end = _skip_quoted(text, i)
            out.append(text[i:end])
            i = end
            continue
        m = pattern.match(text, i)
        if m and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in "_$#.")):
            out.append("NULL")
            i = m.end()
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _rename_labels(text):
    """<<outer>> ... END LOOP outer: OUTER is reserved in MariaDB, as are
    other words Oracle takes as labels.  Every label gets a prefix."""
    labels = {m.group(1) for m in _LABEL.finditer(text)}
    for label in labels:
        new = "sqlingpl_" + label.lower()
        text = re.sub(r"<<\s*%s\s*>>" % re.escape(label), "<<%s>>" % new, text)
        text = re.sub(r"(?i)\b(END\s+LOOP|EXIT|CONTINUE)\s+%s\b" % re.escape(label),
                      r"\1 " + new, text)
    return text


def _no_binds(name):
    return (False, None)
