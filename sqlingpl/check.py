"""Compile-time check of PL/SQL against a database, without running it.

What Form Builder's Compile and SQL*Plus's ``SHOW ERRORS`` give a developer:
the unit parses, every name it uses means something, and every SQL statement
in it would prepare against the schema it runs on.  Nothing is executed --
no statement runs, no subprogram is called, no default is evaluated.

    from sqlingpl.check import check_source
    for d in check_source(interpreter, "BEGIN SELECT x INTO v FROM t; END;"):
        print(d)           # line 1: PLS-00201: identifier 'V' must be declared

Three things are checked.

* Syntax: the parser's own error, with its line.
* Names: a reference must be a variable, constant, parameter, cursor,
  exception, type or label declared in an enclosing block; a subprogram the
  interpreter can find (one declared here, a package member, a stored unit, a
  supplied package or a built-in -- the order ``try_call_by_name`` uses); or a
  ``:bind`` the context accepts.  Record fields and collection methods past a
  declared name are not followed: a declared root is taken at its word.
* SQL: each static statement (SELECT INTO, DML, a cursor's query, a FOR
  loop's query, OPEN FOR) has its PL/SQL names turned into binds exactly as
  ``SqlEngine.prepare`` would at run time, goes through every rewrite
  (``execute(dry_run=True)``), and is handed to the backend under EXPLAIN --
  which compiles it against the schema without running it.  A missing table
  or column comes back as ORA-00942 / ORA-00904, through the engine's own
  error translation.

What the caller knows and this module does not -- which ``:binds`` exist,
which more names are callable -- comes in through a ``CheckContext``.  The
Forms one (formsrt.compile) knows the form's items, ``:SYSTEM``,
``:GLOBAL``, ``:PARAMETER`` and its program units.
"""
import re
from dataclasses import dataclass, field

from . import ast_nodes as ast
from . import builtins as bi
from . import errors
from . import packages
from . import trigger_dispatch
from .errors import PlsqlError, PlsqlSyntaxError
from .parser import parse


@dataclass
class Diagnostic:
    """One finding: where (line in the unit), Oracle's code, and what."""
    line: int
    code: str
    message: str
    severity: str = "error"           # "error" | "warning"

    def __str__(self):
        return "line %s: %s: %s" % (self.line, self.code, self.message)


@dataclass
class CheckContext:
    """What the caller knows about the code's surroundings.

    ``check_bind(name)`` is given a bind's name without the colon, upper case
    (``ORDERS.CUST_ID``); it returns None when the bind exists, else a message.
    The default accepts none: plain PL/SQL has no binds of its own.
    ``callables`` are more names that may be called; ``values`` more names
    that may be read.
    """
    check_bind: object = None
    callables: set = field(default_factory=set)
    values: set = field(default_factory=set)

    def bind_problem(self, name):
        if self.check_bind is None:
            return "bad bind variable '%s'" % name
        return self.check_bind(name)


# Names PL/SQL reads without declaring them.
_VALUE_NAMES = {"TRUE", "FALSE", "NULL", "SYSDATE", "SYSTIMESTAMP", "CURRENT_DATE",
                "CURRENT_TIMESTAMP", "LOCALTIMESTAMP", "USER", "UID", "SQLCODE",
                "SQLERRM", "SQL", "DBTIMEZONE", "SESSIONTIMEZONE"}
_BIND = re.compile(r"""('(?:[^']|'')*'|"[^"]*"|--[^\n]*|/\*.*?\*/)|(?<![\w:]):([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)*)""", re.S)


def check_source(interpreter, source, context=None, first_line=1):
    """Diagnostics for PL/SQL source -- an anonymous block, or CREATE units."""
    try:
        program = parse(source, "<check>", first_line=first_line)
    except PlsqlSyntaxError as exc:
        return [Diagnostic(exc.line or first_line, getattr(exc, "code", "PLS-00103"), exc.message)]
    return check_program(interpreter, program, context)


def check_program(interpreter, program, context=None):
    walker = _Walker(interpreter, context or CheckContext())
    for item in program.items:
        walker.item(item)
    return walker.found


class _Walker:
    def __init__(self, interpreter, context):
        self.interp = interpreter
        self.engine = interpreter.engine
        self.context = context
        self.scopes = [{}]
        self.found = []
        self._seen = set()

    # ---- findings ---------------------------------------------------------------------------
    def report(self, line, code, message, severity="error"):
        key = (line, code, message)
        if key not in self._seen:
            self._seen.add(key)
            self.found.append(Diagnostic(line or 0, code, message, severity))

    # ---- scopes -----------------------------------------------------------------------------
    def push(self):
        self.scopes.append({})

    def pop(self):
        self.scopes.pop()

    def declare(self, name, kind):
        if name:
            self.scopes[-1][name.upper()] = kind

    def lookup(self, name):
        name = name.upper()
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        return None

    def visible_names(self):
        names = {}
        for scope in self.scopes:
            names.update(scope)
        return names

    # ---- what the interpreter can find ------------------------------------------------------
    def _package(self, name):
        try:
            return self.interp.get_package(name, required=False)
        except PlsqlError:
            return None

    def callable(self, parts):
        """Would ``try_call_by_name`` find something by this name?"""
        up = [p.upper() for p in parts]
        if len(up) >= 2 and up[0] == "STANDARD":           # Oracle's built-ins' own package
            return up[1:] == ["COMMIT"] or self.callable(up[1:])
        qualified = ".".join(up)
        if qualified in self.context.callables or qualified in packages.SUPPLIED:
            return True
        if len(up) == 1:
            if self.lookup(up[0]) == "subprogram" or up[0] in bi.BUILTINS:
                return True
            try:
                return bool(self.interp.lookup_unqualified_subprogram(self.interp.globals, up[0]))
            except PlsqlError:
                return False
        package = self._package(".".join(up[:-1]))
        if package is not None and (up[-1] in package.scope.subprograms or up[-1] in package.scope.variables):
            return True
        try:
            if self.interp.globals.lookup_subprograms(qualified) or self.interp.load_stored_subprogram(qualified):
                return True
        except PlsqlError:
            pass
        # SCHEMA.UNIT / SCHEMA.PKG.UNIT
        return len(up) > 2 and self.callable(up[1:]) or (len(up) == 2 and self.callable(up[1:]) and
                                                         up[0] == str(self.interp._current_user_upper()))

    def readable(self, parts):
        """A name read as a value: declared, a built-in value, a package member, a constant."""
        up = [p.upper() for p in parts]
        if self.lookup(up[0]) is not None or self.interp.globals.lookup_variable(up[0]) is not None:
            return True                                     # declared here, or a global (a host's constants)
        qualified = ".".join(up)
        if qualified in self.context.values or qualified in packages.SUPPLIED_CONSTANTS:
            return True
        if len(up) == 1 and up[0] in _VALUE_NAMES:
            return True
        if len(up) >= 2:
            if up[-1] in ("NEXTVAL", "CURRVAL"):          # a sequence; the SQL check sees whether it exists
                return True
            package = self._package(".".join(up[:-1]))
            if package is not None and (up[-1] in package.scope.variables or up[-1] in package.scope.subprograms):
                return True
            package = self._package(up[0])
            if package is not None and len(up) > 2 and (up[1] in package.scope.variables or up[1] in package.scope.subprograms):
                return True                                 # pkg.var.field, pkg.coll.DELETE
        return self.callable(up)                            # a function called without brackets

    # ---- declarations -----------------------------------------------------------------------
    def declarations(self, decls):
        for d in decls:
            if isinstance(d, ast.VarDecl):
                if d.default is not None:
                    self.expr(d.default)
                self.declare(d.name, "variable")
            elif isinstance(d, ast.CursorDecl):
                self.declare(d.name, "cursor")
                if d.query:
                    self.push()
                    for p in d.params or []:
                        self.declare(p.name, "parameter")
                    self.sql(d.query, d.line)
                    self.pop()
            elif isinstance(d, ast.ExceptionDecl):
                self.declare(d.name, "exception")
            elif isinstance(d, (ast.RecordTypeDecl, ast.CollectionTypeDecl, ast.RefCursorTypeDecl, ast.SubtypeDecl)):
                self.declare(d.name, "type")
            elif isinstance(d, ast.SubprogramDecl):
                self.declare(d.name, "subprogram")
                self.subprogram(d)
            elif isinstance(d, ast.PragmaExceptionInit):
                pass

    def subprogram(self, d):
        if d.body is None:                                   # a forward declaration
            return
        if d.call_spec:
            self.report(d.line, "PLS-00999", "implementation restriction: %s -- stored, but "
                        "sqling does not run it" % ast.call_spec_description(d), "warning")
            return
        self.push()
        for p in d.params or []:
            if p.default is not None:
                self.expr(p.default)
            self.declare(p.name, "parameter")
        self.declare(d.name, "subprogram")                  # recursion
        self.declarations(d.declarations or [])
        self.statements(d.body)
        self.handlers(d.handlers)
        self.pop()

    def item(self, item):
        if isinstance(item, ast.Block):
            self.block(item)
        elif isinstance(item, ast.CreateSubprogram):
            self.declare(item.subprogram.name, "subprogram")
            self.subprogram(item.subprogram)
        elif isinstance(item, ast.CreatePackage):
            self.push()
            if item.is_body:                                 # its spec's names are in scope in the body
                package = self._package(item.name)
                if package is not None:
                    for n in list(package.scope.variables) + list(package.scope.subprograms):
                        self.declare(n, "variable")
            for d in item.declarations or []:                # declare everything first: members call each other
                if isinstance(d, ast.SubprogramDecl):
                    self.declare(d.name, "subprogram")
            self.declarations(item.declarations or [])
            if item.init_body:
                self.statements(item.init_body)
                self.handlers(item.init_handlers)
            self.pop()
        elif isinstance(item, ast.SqlPassthrough):
            self.sql(item.sql, item.line)
        elif isinstance(item, ast.CreateTrigger):
            self.trigger(item)
        else:
            self.statement(item)

    def trigger(self, item):
        """A trigger's body, with :NEW and :OLD (or what REFERENCING calls
        them) and :PARENT as its binds: each must name a column of the table."""
        from . import triggers
        header = triggers.parse(item.source or "")
        body = header.body or ""
        if not body.strip() or re.search(r"\bCOMPOUND\s+TRIGGER\b", item.source or "", re.IGNORECASE):
            return
        first_line = (item.line or 1) + (item.source or "").count("\n", 0, max((item.source or "").find(body), 0))
        try:
            program = parse(body, "<trigger %s>" % header.name, first_line=first_line)
        except PlsqlSyntaxError as exc:
            self.report(exc.line or first_line, getattr(exc, "code", "PLS-00103"), exc.message)
            return
        columns = None
        if header.table_name and header.base_object_type in ("TABLE", "VIEW"):
            try:
                columns = {c.upper() for c in self.engine.table_columns(header.table_name)}
            except Exception:
                columns = None
            if not columns:
                self.report(item.line, "ORA-00942", "table or view %s does not exist" % header.table_name.upper())
                columns = None
        names = {"NEW", "OLD", "PARENT"}
        for m in re.finditer(r"\b(NEW|OLD|PARENT)\s+AS\s+([A-Za-z_][\w$#]*)", header.referencing_names or "", re.IGNORECASE):
            names.discard(m.group(1).upper())
            names.add(m.group(2).upper())
        outer = self.context

        def check_bind(name):
            parts = name.split(".")
            if parts[0] in names and len(parts) == 2:
                if columns is None or parts[1] in columns:
                    return None
            return outer.bind_problem(name)
        predicates = {"INSERTING", "UPDATING", "DELETING"}  # UPDATING('COL') too
        self.context = CheckContext(check_bind=check_bind, callables=set(outer.callables) | predicates,
                                    values=set(outer.values) | predicates)
        try:
            for x in program.items:
                self.item(x)
        finally:
            self.context = outer

    def block(self, b):
        self.push()
        if b.label:
            self.declare(b.label, "label")
        self.declarations(b.declarations or [])
        self.statements(b.body)
        self.handlers(b.handlers)
        self.pop()

    def handlers(self, handlers):
        for h in handlers or []:
            for name in h.names:
                self.exception(name, h.line)
            self.statements(h.body)

    def exception(self, parts, line):
        up = [p.upper() for p in parts]
        if up == ["OTHERS"] or (len(up) == 1 and (up[0] in errors.PREDEFINED or self.lookup(up[0]) == "exception")):
            return
        qualified = ".".join(up)
        if qualified in self.context.values or qualified in packages.SUPPLIED_CONSTANTS or qualified == "FORM_TRIGGER_FAILURE":
            return
        package = self._package(".".join(up[:-1])) if len(up) > 1 else None
        if package is not None and up[-1] in package.scope.variables:
            return
        if len(up) > 1 and package is not None:
            return                                          # pkg.exception: exceptions are package members too
        self.report(line, "PLS-00201", "identifier '%s' must be declared" % qualified)

    # ---- statements -------------------------------------------------------------------------
    def statements(self, body):
        for s in body or []:
            self.statement(s)

    def statement(self, s):
        if isinstance(s, ast.Block):
            self.block(s)
        elif isinstance(s, ast.Assign):
            self.target(s.target)
            self.expr(s.expr)
        elif isinstance(s, ast.If):
            for cond, body in s.branches:
                self.expr(cond)
                self.statements(body)
            self.statements(s.else_body)
        elif isinstance(s, ast.CaseStmt):
            if s.selector is not None:
                self.expr(s.selector)
            for when, body in s.whens:
                self.expr(when)
                self.statements(body)
            self.statements(s.else_body)
        elif isinstance(s, (ast.LoopStmt,)):
            self.push()
            if s.label:
                self.declare(s.label, "label")
            self.statements(s.body)
            self.pop()
        elif isinstance(s, ast.WhileLoop):
            self.expr(s.condition)
            self.push()
            if s.label:
                self.declare(s.label, "label")
            self.statements(s.body)
            self.pop()
        elif isinstance(s, ast.ForLoop):
            self.expr(s.low)
            self.expr(s.high)
            self.push()
            self.declare(s.var, "variable")
            if s.label:
                self.declare(s.label, "label")
            self.statements(s.body)
            self.pop()
        elif isinstance(s, ast.ForCursorLoop):
            if s.query:
                self.sql(s.query, s.line)
            elif s.cursor_name:
                if self.lookup(s.cursor_name[0]) is None and not self.readable(s.cursor_name):
                    self.report(s.line, "PLS-00201", "identifier '%s' must be declared" % ".".join(s.cursor_name).upper())
            for a in s.cursor_args or []:
                self.expr(a)
            self.push()
            self.declare(s.var, "record")
            if s.label:
                self.declare(s.label, "label")
            self.statements(s.body)
            self.pop()
        elif isinstance(s, (ast.ExitStmt, ast.ContinueStmt)):
            if s.when is not None:
                self.expr(s.when)
        elif isinstance(s, ast.ReturnStmt):
            if s.expr is not None:
                self.expr(s.expr)
        elif isinstance(s, ast.RaiseStmt):
            if s.name:
                self.exception(s.name, s.line)
        elif isinstance(s, ast.CallStmt):
            self.call(s.call, statement=True)
        elif isinstance(s, ast.SelectInto):
            self.sql(s.sql, s.line)
            for t in s.targets:
                self.target(t)
        elif isinstance(s, ast.DmlStmt):
            self.sql(s.sql, s.line)
            for t in s.returning_targets:
                self.target(t)
        elif isinstance(s, (ast.OpenStmt, ast.FetchStmt, ast.CloseStmt)):
            if self.lookup(s.name[0]) is None and not self.readable(s.name):
                self.report(s.line, "PLS-00201", "identifier '%s' must be declared" % ".".join(s.name).upper())
            for a in getattr(s, "args", []) or []:
                self.expr(a)
            for t in getattr(s, "targets", []) or []:
                self.target(t)
        elif isinstance(s, ast.OpenForStmt):
            if self.lookup(s.name[0]) is None and not str(s.name[0]).startswith(":"):
                self.report(s.line, "PLS-00201", "identifier '%s' must be declared" % ".".join(s.name).upper())
            if s.sql:
                self.sql(s.sql, s.line)
            elif s.expr is not None:
                self.expr(s.expr)
            for u in s.using or []:
                self.expr(u.expr if isinstance(u, ast.UsingArg) else u)
        elif isinstance(s, ast.ExecuteImmediate):
            self.expr(s.sql_expr)
            for t in list(s.into or []) + list(s.returning or []):
                self.target(t)
            for u in s.using or []:
                self.expr(u.expr if isinstance(u, ast.UsingArg) else u)
        elif isinstance(s, ast.ForallStmt):
            self.expr(s.low)
            self.expr(s.high)
            self.push()
            self.declare(s.var, "variable")
            self.statement(s.statement)
            self.pop()
        elif isinstance(s, ast.LabelStmt):
            self.declare(s.name, "label")
        elif isinstance(s, ast.SqlPassthrough):
            self.sql(s.sql, s.line)
        # NULL, COMMIT, ROLLBACK, SAVEPOINT, GOTO: nothing to resolve

    def target(self, t):
        """The left side of an assignment, an INTO, an OUT argument."""
        if isinstance(t, ast.Ident):
            self.name(t.parts, t.line, assigning=True)
        elif isinstance(t, ast.Call):                       # coll(i) := ..., pkg.coll(i) := ...
            if self.lookup(t.parts[0]) is None and not t.parts[0].startswith(":") and not self.readable(t.parts):
                self.report(t.line, "PLS-00201", "identifier '%s' must be declared" % ".".join(t.parts).upper())
            for a in t.args:
                self.expr(a.expr if isinstance(a, ast.NamedArg) else a)
        elif isinstance(t, ast.Field):
            self.target(t.base)
        else:
            self.expr(t)

    # ---- expressions ------------------------------------------------------------------------
    def name(self, parts, line, assigning=False):
        if parts[0].startswith(":"):
            self.bind([parts[0][1:]] + list(parts[1:]), line)
            return
        if assigning:
            if self.lookup(parts[0]) is None and not self.readable(parts):
                self.report(line, "PLS-00201", "identifier '%s' must be declared" % ".".join(parts).upper())
            return
        if not self.readable(parts):
            self.report(line, "PLS-00201", "identifier '%s' must be declared" % ".".join(parts).upper())

    def bind(self, parts, line):
        name = ".".join(p.upper() for p in parts)
        problem = self.context.bind_problem(name)
        if problem:
            self.report(line, "PLS-00049", problem)

    def call(self, node, statement=False):
        if isinstance(node, ast.Ident):
            self.name(node.parts, node.line)
            return
        if not isinstance(node, ast.Call):
            self.expr(node)
            return
        parts = node.parts
        if parts[0].startswith(":"):
            self.bind([parts[0][1:]] + list(parts[1:]), node.line)
        elif self.lookup(parts[0]) is not None and self.lookup(parts[0]) != "subprogram":
            pass                                             # a collection subscript, a record's method
        elif len(parts) >= 2 and self._package(parts[0]) is not None and parts[1].upper() in self._package(parts[0]).scope.variables:
            pass                                             # pkg.coll(i), pkg.coll.DELETE, pkg.coll.EXISTS(i)
        elif not self.callable(parts) and not (len(parts) == 1 and self.lookup(parts[0]) == "type"):
            self.report(node.line, "PLS-00201", "identifier '%s' must be declared" % ".".join(parts).upper())
        for a in node.args:
            self.expr(a.expr if isinstance(a, ast.NamedArg) else a)

    def expr(self, e):
        if e is None or isinstance(e, ast.Literal):
            return
        if isinstance(e, ast.Ident):
            self.name(e.parts, e.line)
        elif isinstance(e, ast.Call):
            self.call(e)
        elif isinstance(e, ast.NamedArg):
            self.expr(e.expr)
        elif isinstance(e, ast.Field):
            self.expr(e.base)
        elif isinstance(e, ast.MethodCall):
            self.expr(e.base)
            for a in e.args:
                self.expr(a.expr if isinstance(a, ast.NamedArg) else a)
        elif isinstance(e, ast.Attribute):                   # SQL%ROWCOUNT, cur%FOUND, x%TYPE
            if e.parts and e.parts[0].upper() != "SQL" and self.lookup(e.parts[0]) is None and not self.readable(e.parts):
                self.report(e.line, "PLS-00201", "identifier '%s' must be declared" % ".".join(e.parts).upper())
        elif isinstance(e, ast.Unary):
            self.expr(e.operand)
        elif isinstance(e, ast.Binary):
            self.expr(e.left)
            self.expr(e.right)
        elif isinstance(e, ast.Between):
            self.expr(e.expr); self.expr(e.low); self.expr(e.high)
        elif isinstance(e, ast.InExpr):
            self.expr(e.expr)
            for i in e.items:
                self.expr(i)
        elif isinstance(e, ast.LikeExpr):
            self.expr(e.expr); self.expr(e.pattern); self.expr(e.escape)
        elif isinstance(e, ast.IsNull):
            self.expr(e.expr)
        elif isinstance(e, ast.CaseExpr):
            self.expr(e.selector)
            for w, v in e.whens:
                self.expr(w); self.expr(v)
            self.expr(e.else_expr)
        elif isinstance(e, ast.ScalarSubquery):
            self.sql(e.sql, e.line)
        elif isinstance(e, ast.Cast):
            self.expr(e.expr)
        elif isinstance(e, ast.Conversion):
            self.expr(e.expr)
            self.expr(e.default)
            for a in e.args:
                self.expr(a)
        else:
            for value in vars(e).values() if hasattr(e, "__dict__") else ():
                if isinstance(value, ast.Node):
                    self.expr(value)

    # ---- SQL --------------------------------------------------------------------------------
    def sql(self, sql, line):
        """Prepare the statement as the interpreter would, then let the backend compile it."""
        binds = set()
        for m in _BIND.finditer(sql):
            if m.group(2):
                name = m.group(2).upper()
                binds.add(name)
                self.bind(name.split("."), line)
        visible = self.visible_names()

        def resolve(name):
            up = name.upper()
            if up in binds:
                return True, None
            parts = up.split("(")[0].split(".")
            root = parts[0]
            if root in visible and visible[root] not in ("subprogram", "exception", "type", "label", "cursor"):
                return True, None
            if len(parts) > 1 and visible.get(root) in ("subprogram", "label") \
                    and visible.get(parts[1]) not in (None, "subprogram", "exception", "type", "label", "cursor"):
                return True, None                             # proc_name.param, block_label.var
            if "." in up:
                # pkg.var in static SQL is a bind, as in Oracle; pkg.f(...) is a call
                try:
                    variable, _rest = self.interp._package_variable_in_sql(up.split("."))
                except PlsqlError:
                    variable = None
                if variable is not None:
                    return True, None
            return False, None
        try:
            prepared, params = self.engine.prepare(sql, resolve)
            # DML takes the interpreter's path: a write to a simple view is rewritten onto its
            # base table, and an INSERT a view's INSTEAD OF trigger takes is the trigger's.
            event, owner, table = trigger_dispatch.classify_dml(prepared)
            if event is not None and table is not None:
                prepared = self.interp._rewrite_view_dml(event, table, prepared) or prepared
                event, owner, table = trigger_dispatch.classify_dml(prepared)
                if event == "INSERT" and self.interp._get_trigger_index().for_dml(owner, table, event, "INSTEAD OF", "ROW"):
                    return
            backend = self.engine.execute(prepared, params, dry_run=True)
        except PlsqlError as exc:
            self.report(line, _code(exc), _text(exc))
            return
        except Exception as exc:                              # a rewrite that could not read the statement
            self.report(line, "PLS-00103", str(exc).split("\n")[0], "warning")
            return
        for statement in _split(backend):
            self._compile(statement, line)

    def _compile(self, statement, line):
        engine = self.engine
        params = [None] * _placeholders(statement)
        # Up to three goes at it, because a statement that runs is not an
        # error however many repairs running it takes: the engine attaches a
        # schema the statement named, then drops a qualifier naming the
        # connected user's own objects, and each repair is only visible once
        # the one before it has been made. Checking without them reported
        # every schema-qualified name in a form as a missing table.
        attempt, text = 0, statement
        while True:
            try:
                engine.adapter.explain_statement(engine, text, params)
                return
            except Exception as exc:
                translated = engine.translate_error(exc, text)
                if engine.adapter.name in ("postgres", "pglite"):
                    try:
                        engine.connection.rollback()           # a failed statement aborts the transaction there
                    except Exception:
                        pass
                attempt += 1
                repaired = None
                if attempt <= 3:
                    try:
                        repaired = engine.repair_for_check(text, translated)
                    except Exception:
                        repaired = None
                if repaired is not None:
                    text = repaired
                    continue
                if isinstance(translated, PlsqlError):
                    self.report(line, _code(translated), _text(translated))
                else:
                    self.report(line, "ORA-00900", str(exc).split("\n")[0])
                return


def _code(exc):
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return "ORA-%05d" % abs(code) if abs(code) != 6550 else "PLS-00201"
    return "ORA-00900"


def _text(exc):
    text = str(exc).split("\n")[0]
    return re.sub(r"^ORA-\d+:\s*", "", text)


def _split(sql):
    """The statements a dry run joined with ";\n" -- a ";" inside a string or a comment is text."""
    out, start, i, n = [], 0, 0, len(sql)
    while i < n:
        c = sql[i]
        if c in "'\"":
            j = sql.find(c, i + 1)
            while j != -1 and sql[j + 1:j + 2] == c:                  # '' is a quote inside the string
                j = sql.find(c, j + 2)
            i = n if j == -1 else j + 1
            continue
        if sql.startswith("--", i):
            j = sql.find("\n", i); i = n if j == -1 else j; continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2); i = n if j == -1 else j + 2; continue
        if c == ";" and sql[i + 1:i + 2] == "\n":
            out.append(sql[start:i]); start = i + 2; i += 2; continue
        i += 1
    out.append(sql[start:])
    return [s for s in out if s.strip()]


def _placeholders(sql):
    """? and %s outside quotes: how many parameters the backend expects."""
    n, i, q = 0, 0, None
    while i < len(sql):
        c = sql[i]
        if q:
            if c == q:
                q = None
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = len(sql) if j == -1 else j
            continue
        elif c in "'\"":
            q = c
        elif c == "?":
            n += 1
        elif c == "%" and sql[i + 1:i + 2] == "s":
            n += 1
        i += 1
    return n
