"""PL/SQL function -> a function the database itself runs, engine-neutral part.

The interpreter runs PL/SQL.  On SQLite and DuckDB that is enough even inside a
SQL statement -- a PL/SQL function is registered with the connection as a
Python function -- but a database server cannot call back into this process,
so on Postgres ``SELECT get_name(id) FROM emp`` found no function at all.  The
fix is the one a migration does by hand: give the database its own copy.

``Translator`` walks a parsed function and asks a ``Backend`` (one per target
engine) for the text of each part.  Everything it does not understand stops the
translation with ``Unsupported`` -- the reason and the line -- rather than
guessing: a function the database runs wrongly is worse than one it does not
have, and the PL/SQL version keeps working inside PL/SQL either way.
"""
import re

from .. import ast_nodes as ast

# name( in embedded SQL text -- outside string literals, which are blanked first.
_CALL_IN_SQL = re.compile(r"(?<![\w$#.\"])([A-Za-z_][\w$#]*(?:\s*\.\s*[A-Za-z_][\w$#]*)*)\s*\((?!\s*\+\s*\))")
_SQL_LITERAL = re.compile(r"'(?:[^']|'')*'")


class Unsupported(Exception):
    """This function cannot be translated: what, and where."""

    def __init__(self, what, line=None):
        super().__init__("%s%s" % (what, " (line %d)" % line if line else ""))
        self.what = what
        self.line = line


class Translator:
    _case_selectors = ()

    def _case_selector(self, selector, line):
        """While a dangling-predicate CASE is written: its selector's text."""
        import contextlib
        if not _case_selector_ok(selector):
            raise Unsupported("a CASE with dangling predicates (23ai) on an expression", line)
        text = self.oracle(selector)

        @contextlib.contextmanager
        def bound():
            self._case_selectors = list(self._case_selectors) + [text]
            try:
                yield text
            finally:
                self._case_selectors = self._case_selectors[:-1]
        return bound()

    def _case_choices(self, node):
        tests = []
        for choice, predicate in zip(node.choices, node.predicates):
            tests.append(self.oracle(choice) if predicate
                         else "(%s = %s)" % (self._case_selectors[-1], self.oracle(choice)))
        return "(%s)" % " OR ".join(tests)

    def __init__(self, backend, callee=None, package=None, externals=None):
        """``callee(parts)`` -> None when the database can call that name (a
        built-in, a function with a copy there, or one not known to be
        without), else why not.  Supplied by the interpreter, which knows the
        session's packages and functions."""
        self.b = backend
        self.callee = callee or (lambda parts: None)
        # The package a member function belongs to, or None: its name, its
        # constants (NAME -> Oracle text, inlined where used), its variables
        # (state a database function cannot keep), and its functions (called
        # unqualified from one another).
        self.package = package
        # Another package's spec item, PKG.NAME: externals(parts) -> None, or
        # ("constant", default expression node) to inline, or ("variable", why).
        self.externals = externals or (lambda parts: None)
        # A trigger being translated (see trigger()): its row aliases, and
        # what a RETURN in its body must give back.
        self.trigger = None
        self.records = []          # cursor-loop variables the backend must declare
        self.uses_rowcount = False
        self.cursors = set()       # explicit cursors declared in this function
        self.locals = set()        # parameters, variables, loop records: never callees
        self.dates = set()         # those of them that are DATEs (date arithmetic)
        self.numbers = set()       # and those that are numbers (see concat_operand)
        self.cursor_state = []     # those OPENed / FETCHed: their %FOUND etc. are tracked
        # A function that calls itself, for a backend whose functions may not
        # (MariaDB): written as a procedure, see _recursive_function.
        self.recursion = None
        if hasattr(backend, "bind_translator"):
            backend.bind_translator(self)

    # -- entry point -----------------------------------------------------

    def function(self, decl):
        """CREATE text for a standalone FUNCTION's SubprogramDecl."""
        if not decl.is_function or decl.body is None:
            raise Unsupported("only functions with a body are translated", decl.line)
        params = []
        defaulted = False
        self.locals.update(p.name.upper() for p in decl.params)
        self.dates.update(p.name.upper() for p in decl.params if _is_date(p.datatype))
        self.numbers.update(p.name.upper() for p in decl.params if _is_number(p.datatype))
        for p in decl.params:
            if p.mode != "IN":
                raise Unsupported("%s parameter %s" % (p.mode, p.name), p.line)
            default = None
            if p.default is not None:
                default = self.expr(p.default)
                defaulted = True
            elif defaulted:
                raise Unsupported("a parameter without a default after one with a default "
                                  "(%s)" % p.name, p.line)
            params.append((p.name, self.type(p.datatype, p.line, param=True), default))
        returns = self.type(decl.return_type, decl.line, param=True)
        if getattr(self.b, "self_calls_via_procedure", False) and _calls_itself(decl):
            return self._recursive_function(decl, params, returns)
        declarations = self.declarations(decl.declarations)
        body = self.statements(decl.body, 1)
        handlers = self.handlers(decl.handlers, 1)
        return self.b.function(decl.name, params, returns, declarations, body, handlers,
                               self.records, self.uses_rowcount, self.cursor_state,
                               package=self.package.name if self.package else None)

    def _recursive_function(self, decl, params, returns):
        """A function that calls itself, where the database's functions may
        not (MariaDB: "Recursive stored functions and triggers are not
        allowed") and its procedures may.  The body becomes a procedure with
        an OUT result; each call to itself, a CALL put before the statement
        that uses it, into a variable; RETURN x, setting the result.  A
        function of the same name calls the procedure, so SQL is unchanged.

        Moving a call ahead of its statement is only right where Oracle would
        evaluate it anyway: inside CASE, AND / OR, COALESCE, DECODE, NVL2, a
        later ELSIF or a WHILE condition, it might not -- run it there and the
        recursion's base case may never stop it -- so those are refused."""
        if self.package:
            raise Unsupported("a function in a package that calls itself", decl.line)
        if any(default is not None for _, _, default in params):
            raise Unsupported("a function that calls itself with a parameter default", decl.line)
        self.recursion = {"name": decl.name.upper(), "proc": decl.name + "$rec",
                          "arity": len(params), "temps": [], "pending": None, "guard": 0}
        declarations = self.declarations(decl.declarations)
        body = self.statements(decl.body, 1)
        handlers = self.handlers(decl.handlers, 1)
        temps = self.recursion["temps"]
        return self.b.recursive_function(decl.name, self.recursion["proc"], params, returns,
                                         declarations, temps, body, handlers, self.records,
                                         self.uses_rowcount, self.cursor_state)

    def _guarded(self, translate):
        """Translate where Oracle may not evaluate: no call to itself is moved out."""
        if self.recursion is None:
            return translate()
        self.recursion["guard"] += 1
        try:
            return translate()
        finally:
            self.recursion["guard"] -= 1

    def _self_call(self, n):
        """A call to the function being written, as a procedure CALL ahead of the
        statement, and its variable in its place."""
        rec = self.recursion
        if rec["guard"] or rec["pending"] is None:
            raise Unsupported("a call to itself where Oracle might not evaluate it (in a "
                              "CASE, AND / OR, COALESCE, DECODE, NVL2, ELSIF, WHILE "
                              "condition or a declaration)", n.line)
        if any(isinstance(a, ast.NamedArg) for a in n.args) or len(n.args) != rec["arity"]:
            raise Unsupported("a call to itself with named or omitted arguments", n.line)
        args = [self.oracle(a) for a in n.args]
        temp = "sqlingpl_r%d" % (len(rec["temps"]) + 1)
        rec["temps"].append(temp)
        rec["pending"].append("CALL %s(%s);" % (rec["proc"], ", ".join(args + [temp])))
        return temp

    def procedure(self, decl):
        """CREATE PROCEDURE text for a standalone PROCEDURE's SubprogramDecl (Postgres 11+,
        which also takes OUT and INOUT parameters). Used by Translate, not by the engine,
        which runs procedures itself."""
        if decl.is_function or decl.body is None:
            raise Unsupported("only procedures with a body are translated here", decl.line)
        params = []
        self.locals.update(p.name.upper() for p in decl.params)
        self.dates.update(p.name.upper() for p in decl.params if _is_date(p.datatype))
        self.numbers.update(p.name.upper() for p in decl.params if _is_number(p.datatype))
        for p in decl.params:
            mode = {"IN": "", "OUT": "OUT ", "IN OUT": "INOUT "}.get(p.mode)
            if mode is None:
                raise Unsupported("%s parameter %s" % (p.mode, p.name), p.line)
            default = self.expr(p.default) if p.default is not None else None
            params.append((mode + p.name, self.type(p.datatype, p.line, param=True), default))
        declarations = self.declarations(decl.declarations)
        body = self.statements(decl.body, 1)
        handlers = self.handlers(decl.handlers, 1)
        text = self.b.function(decl.name, params, "void", declarations, body, handlers,
                               self.records, self.uses_rowcount, self.cursor_state)
        head, _, rest = text.partition("\n")
        head = head.replace("CREATE OR REPLACE FUNCTION", "CREATE OR REPLACE PROCEDURE", 1)
        head = head[:head.rindex(" RETURNS void")]
        return head + "\n" + rest

    def anonymous(self, block):
        """An anonymous block as Postgres's DO block."""
        declarations = self.declarations(block.declarations)
        body = self.statements(block.body, 1)
        handlers = self.handlers(block.handlers, 1)
        text = self.b.function("sqlingpl_anonymous", [], "void", declarations, body, handlers,
                               self.records, self.uses_rowcount, self.cursor_state)
        inner = text.split("AS $sqlingpl$\n", 1)[1].rsplit("$sqlingpl$", 1)[0]
        return "DO $sqlingpl$\n" + inner + "$sqlingpl$"

    def trigger_body(self, block, info):
        """A trigger's PL/SQL block -> (declarations, body lines, handlers) for
        the backend's trigger function.  ``info`` has new_alias, old_alias,
        row (FOR EACH ROW), returns (the text a RETURN gives back)."""
        self.trigger = info
        declarations = self.declarations(block.declarations)
        body = self.statements(block.body, 1)
        handlers = self.handlers(block.handlers, 1)
        return declarations, body, handlers

    def row_reference(self, parts):
        """:NEW.col / :OLD.col (or their REFERENCING aliases) -> NEW.col / OLD.col."""
        t = self.trigger
        if t is None or not parts or not parts[0].startswith(":"):
            return None
        alias = parts[0][1:].upper()
        if alias == t["new_alias"]:
            which = "NEW"
        elif alias == t["old_alias"]:
            which = "OLD"
        else:
            return None
        if not t["row"]:
            raise Unsupported(":%s in a statement-level trigger" % alias)
        return ".".join([which] + list(parts[1:]))

    def row_references_in_sql(self, sql):
        """The same, inside embedded SQL text (outside its string literals)."""
        t = self.trigger
        if t is None or ":" not in sql:
            return sql
        from ..oracle_text import _code_mask
        # Code positions only -- not inside a string literal or a comment.  A
        # comment holding an apostrophe ("-- don't ...") threw a quote-pairing
        # split off by one, and every :OLD after it was left as a bind.
        mask = _code_mask(sql)
        pattern = re.compile(r"(?i):(%s|%s)\s*\." % (re.escape(t["new_alias"]),
                                                      re.escape(t["old_alias"])))
        out, last = [], 0
        for m in pattern.finditer(sql):
            if not mask[m.start()]:
                continue
            which = "NEW" if m.group(1).upper() == t["new_alias"] else "OLD"
            out.append(sql[last:m.start()])
            out.append(which + ".")
            last = m.end()
        out.append(sql[last:])
        return "".join(out)

    # -- declarations ----------------------------------------------------

    def declarations(self, items):
        out = []
        for d in items:
            if isinstance(d, ast.NullStmt):
                # A PRAGMA the interpreter keeps as a no-op.  Most change nothing
                # a database copy needs (UDF, INLINE, SERIALLY_REUSABLE); an
                # autonomous transaction does, and Postgres has none.
                if (d.pragma or "").upper() == "AUTONOMOUS_TRANSACTION":
                    raise Unsupported("PRAGMA AUTONOMOUS_TRANSACTION (Postgres has no "
                                      "autonomous transactions)", d.line)
                continue
            if getattr(d, "name", None):
                self.locals.add(d.name.upper())
                if isinstance(d, ast.VarDecl) and _is_date(d.datatype):
                    self.dates.add(d.name.upper())
                if isinstance(d, ast.VarDecl) and _is_number(d.datatype):
                    self.numbers.add(d.name.upper())
            if isinstance(d, ast.VarDecl):
                default = self.expr(d.default) if d.default is not None else None
                out.append(self.b.variable(d.name, self.type(d.datatype, d.line),
                                           d.constant, d.not_null, default))
            elif isinstance(d, ast.CursorDecl):
                if d.query is None:
                    raise Unsupported("a cursor declared without its query", d.line)
                params = [(p.name, self.type(p.datatype, p.line, param=True)) for p in d.params]
                out.append(self.b.cursor(d.name, params, self.embedded(d.query, d.line)))
                self.cursors.add(d.name.upper())
            else:
                raise Unsupported(_DECLARATION_NAMES.get(_kind(d), "a %s declaration" % _kind(d)),
                                  getattr(d, "line", None))
        return out

    def type(self, datatype, line, param=False):
        name = getattr(datatype, "name", None) or ".".join(getattr(datatype, "parts", []) or [])
        if self.package is not None and name and name.split(".")[-1].upper() in self.package.types:
            raise Unsupported("it uses the package type %s, which the database does not have"
                              % name.upper(), line)
        if isinstance(datatype, ast.ScalarType):
            return self.b.scalar_type(datatype, param)
        if isinstance(datatype, ast.AnchoredType):
            return self.b.anchored_type(datatype, self.cursors)
        if isinstance(datatype, ast.NamedType):
            mapped = self.b.named_type(datatype)
            if mapped is None:
                raise Unsupported("the type %s" % ".".join(datatype.parts), line)
            return mapped
        raise Unsupported("the type %r" % (datatype,), line)

    # -- what a function calls --------------------------------------------

    def check_callee(self, parts, line):
        parts = [p.strip().strip('"') for p in parts]
        if parts and parts[-1].upper() in ("NEXTVAL", "CURRVAL"):
            return                     # seq.NEXTVAL: the SQL rewrite's, not a call
        pkg = self.package
        if pkg is not None:
            upper = [p.upper() for p in parts]
            # collection(i) reads as a call; a package collection is state.
            self.package_item(parts, line)
            # A sibling, called bare or through its own package's name.
            if (len(upper) == 1 and upper[0] in pkg.functions) or \
                    (len(upper) >= 2 and upper[-2] == pkg.name.upper() and upper[-1] in pkg.functions):
                return
            if len(upper) == 1 and upper[0] in pkg.procedures:
                raise Unsupported("it calls the package procedure %s" % upper[0], line)
        reason = self.callee(parts)
        if reason:
            raise Unsupported(reason, line)

    def check_sql_calls(self, sql, line):
        for match in _CALL_IN_SQL.finditer(_SQL_LITERAL.sub("''", sql)):
            self.check_callee(re.split(r"\s*\.\s*", match.group(1)), line)

    _EVENTS_IN_SQL = re.compile(r"(?i)(?<![\w$#.\"])(INSERTING|UPDATING|DELETING)(?![\w$#\"])(?!\s*\()")

    def trigger_events_in_sql(self, sql):
        """INSERTING / UPDATING / DELETING inside a trigger's embedded SQL --
        ``VALUES (CASE WHEN UPDATING THEN 'UPDATE' ...)`` -- as the PL/SQL side
        has them (see oracle()); the database has never heard of the words."""
        if self.trigger is None or not self._EVENTS_IN_SQL.search(sql):
            return sql
        from ..oracle_text import _code_mask
        mask = _code_mask(sql)
        out, last = [], 0
        for m in self._EVENTS_IN_SQL.finditer(sql):
            if not mask[m.start()]:
                continue
            out.append(sql[last:m.start()])
            out.append(self.b.trigger_event({"INSERTING": "INSERT", "UPDATING": "UPDATE",
                                             "DELETING": "DELETE"}[m.group(1).upper()]))
            last = m.end()
        out.append(sql[last:])
        return "".join(out)

    def embedded(self, sql, line):
        """Embedded SQL: what it calls checked, then the backend's rewrite."""
        sql = self.trigger_events_in_sql(self.row_references_in_sql(sql))
        self.check_sql_calls(sql, line)
        return self.b.sql(sql, line)

    # -- statements ------------------------------------------------------

    def statements(self, body, depth):
        out = []
        for st in body or []:
            out.extend(self.statement(st, depth))
        return out

    def statement(self, st, depth):
        if self.recursion is None:
            return self._statement(st, depth)
        outer, self.recursion["pending"] = self.recursion["pending"], []
        try:
            lines = self._statement(st, depth)
            hoisted = [self.b.line(depth, call) for call in self.recursion["pending"]]
        finally:
            self.recursion["pending"] = outer
        return hoisted + lines

    def _statement(self, st, depth):
        b, line = self.b, getattr(st, "line", None)
        if isinstance(st, ast.NullStmt):
            return [b.line(depth, "NULL;")]
        if isinstance(st, ast.Assign):
            return [b.line(depth, "%s := %s;" % (self.target(st.target), self.expr(st.expr)))]
        if isinstance(st, ast.ReturnStmt):
            if self.trigger is not None:
                if self.trigger["returns"] is None:
                    raise Unsupported("RETURN in a trigger body", line)
                return [b.line(depth, line) for line in self.trigger["returns"]]
            if self.recursion is not None and st.expr is not None:
                return [b.line(depth, "sqlingpl_result := %s;" % self.expr(st.expr)),
                        b.line(depth, "RETURN;")]
            return [b.line(depth, "RETURN%s;" % (" " + self.expr(st.expr) if st.expr is not None else ""))]
        if isinstance(st, ast.If):
            out = []
            for i, (cond, body) in enumerate(st.branches):
                test = self.expr(cond) if i == 0 else self._guarded(lambda: self.expr(cond))
                out.append(b.line(depth, "%s %s THEN" % ("IF" if i == 0 else "ELSIF", test)))
                out.extend(self.statements(body, depth + 1) or [b.line(depth + 1, "NULL;")])
            if st.else_body is not None:
                out.append(b.line(depth, "ELSE"))
                out.extend(self.statements(st.else_body, depth + 1) or [b.line(depth + 1, "NULL;")])
            out.append(b.line(depth, "END IF;"))
            return out
        if isinstance(st, ast.CaseStmt) and st.selector is not None \
                and any(isinstance(w, ast.CaseChoices) for w, _ in st.whens):
            out = [b.line(depth, "CASE")]
            for when, body in st.whens:
                with self._case_selector(st.selector, st.line) as selector:
                    test = ast.CaseChoices(choices=[when], predicates=[False]) \
                        if not isinstance(when, ast.CaseChoices) else when
                    out.append(b.line(depth + 1, "WHEN %s THEN"
                                      % self._guarded(lambda: self.expr(test))))
                out.extend(self.statements(body, depth + 2) or [b.line(depth + 2, "NULL;")])
            if st.else_body is not None:
                out.append(b.line(depth + 1, "ELSE"))
                out.extend(self.statements(st.else_body, depth + 2) or [b.line(depth + 2, "NULL;")])
            out.append(b.line(depth, "END CASE;"))
            return out
        if isinstance(st, ast.CaseStmt):
            out = [b.line(depth, "CASE%s" % (" " + self.expr(st.selector) if st.selector is not None else ""))]
            for when, body in st.whens:
                out.append(b.line(depth + 1, "WHEN %s THEN" % self._guarded(lambda: self.expr(when))))
                out.extend(self.statements(body, depth + 2) or [b.line(depth + 2, "NULL;")])
            if st.else_body is not None:
                out.append(b.line(depth + 1, "ELSE"))
                out.extend(self.statements(st.else_body, depth + 2) or [b.line(depth + 2, "NULL;")])
            else:
                # PL/SQL raises CASE_NOT_FOUND when nothing matches, as does
                # PL/pgSQL; nothing to add.
                pass
            out.append(b.line(depth, "END CASE;"))
            return out
        if isinstance(st, ast.LoopStmt):
            return self.loop(st, depth, b.line(depth, "%sLOOP" % self.label(st.label)))
        if isinstance(st, ast.WhileLoop):
            return self.loop(st, depth, b.line(depth, "%sWHILE %s LOOP" % (
                self.label(st.label), self._guarded(lambda: self.expr(st.condition)))))
        if isinstance(st, ast.ForLoop):
            self.locals.add(st.var.upper())
            self.numbers.add(st.var.upper())
            return self.loop(st, depth, b.line(depth, "%s%s" % (
                self.label(st.label),
                b.for_range(st.var, st.reverse, self.expr(st.low), self.expr(st.high)))))
        if isinstance(st, ast.ForCursorLoop):
            self.locals.add(st.var.upper())
            if st.query is not None:
                source = self.embedded(st.query, line)
                # FOR r IN SELECT ... (Postgres) / FOR r IN (SELECT ...) (MariaDB)
                source = getattr(b, "for_query", lambda q: q)(source)
                if st.var.upper() not in (r.upper() for r in self.records):
                    self.records.append(st.var)
            elif st.cursor_name:
                if ".".join(st.cursor_name).upper() not in self.cursors:
                    raise Unsupported("a FOR loop over %s, a cursor not declared in this function"
                                      % ".".join(st.cursor_name), line)
                args = [self.expr(a) for a in st.cursor_args]
                source = b.open_cursor(".".join(st.cursor_name), args)
            else:
                raise Unsupported("a FOR loop without a query or cursor", line)
            return self.loop(st, depth, b.line(depth, "%sFOR %s IN %s LOOP" % (
                self.label(st.label), st.var, source)))
        if isinstance(st, ast.ExitStmt):
            return [b.line(depth, "EXIT%s%s;" % (" " + st.label if st.label else "",
                                                  " WHEN " + self.expr(st.when) if st.when is not None else ""))]
        if isinstance(st, ast.ContinueStmt):
            return [b.line(depth, "CONTINUE%s;" % (" WHEN " + self.expr(st.when)
                                                    if getattr(st, "when", None) is not None else ""))]
        if isinstance(st, ast.SelectInto):
            if st.bulk_collect:
                raise Unsupported("SELECT ... BULK COLLECT INTO", line)
            targets = [self.target(t) for t in st.targets]
            out = [b.line(depth, b.select_into(self.embedded(st.sql, line), targets))]
            # SQL%ROWCOUNT after SELECT ... INTO is 1 (none and two raise), and
            # PL/pgSQL keeps it in ROW_COUNT as it does for DML.
            capture = b.after_dml()
            if capture:
                self.uses_rowcount = True
                out.append(b.line(depth, capture))
            return out
        if isinstance(st, ast.DmlStmt):
            if st.returning_targets:
                raise Unsupported("DML ... RETURNING INTO", line)
            sql = self.embedded(st.sql, line)
            # A backend whose DML differs from Oracle's in a way the SQL
            # rewrites do not cover (Postgres's MERGE) adjusts it here.
            if hasattr(b, "dml"):
                sql = b.dml(sql)
            out = [b.line(depth, "%s;" % sql)]
            capture = b.after_dml()
            if capture:
                self.uses_rowcount = True
                out.append(b.line(depth, capture))
            return out
        if isinstance(st, ast.CallStmt):
            return [b.line(depth, self.call_statement(st.call, line))]
        if isinstance(st, ast.Block):
            out = []
            if st.declarations:
                out.append(b.line(depth, "%sDECLARE" % self.label(st.label)))
                out.extend(b.line(depth + 1, d) for d in self.declarations(st.declarations))
                out.append(b.line(depth, "BEGIN"))
            else:
                out.append(b.line(depth, "%sBEGIN" % self.label(st.label)))
            out.extend(self.statements(st.body, depth + 1) or [b.line(depth + 1, "NULL;")])
            out.extend(self.handlers(st.handlers, depth))
            out.append(b.line(depth, "END;"))
            return out
        if isinstance(st, (ast.OpenStmt, ast.FetchStmt, ast.CloseStmt)):
            return [b.line(depth, text) for text in self.cursor_statement(st, line)]
        if isinstance(st, ast.RaiseStmt):
            if st.name is None:
                return [b.line(depth, "RAISE;")]
            return [b.line(depth, b.raise_named(self.exception_name(st.name, line)))]
        raise Unsupported(_STATEMENT_NAMES.get(type(st).__name__, "a %s statement" % _kind(st)), line)

    def cursor_statement(self, st, line):
        """OPEN / FETCH / CLOSE of a cursor this function declares."""
        name = ".".join(st.name)
        if name.upper() not in self.cursors:
            raise Unsupported("%s of %s, which is not a cursor declared here"
                              % (type(st).__name__[:-4].upper(), name), line)
        if name.upper() not in (c.upper() for c in self.cursor_state):
            self.cursor_state.append(name)
        if isinstance(st, ast.OpenStmt):
            return self.b.open_statement(name, [self.expr(a) for a in st.args])
        if isinstance(st, ast.FetchStmt):
            if st.bulk_collect:
                raise Unsupported("FETCH ... BULK COLLECT", line)
            return self.b.fetch_statement(name, [self.target(t) for t in st.targets])
        return self.b.close_statement(name)

    def loop(self, st, depth, head):
        body = self.statements(st.body, depth + 1) or [self.b.line(depth + 1, "NULL;")]
        return [head] + body + [self.b.line(depth, "END LOOP%s;" % (" " + st.label if st.label else ""))]

    def label(self, label):
        return "<<%s>> " % label if label else ""

    def handlers(self, handlers, depth):
        if not handlers:
            return []
        out = [self.b.line(depth, "EXCEPTION")]
        for h in handlers:
            names = " OR ".join(self.exception_name(n, h.line) for n in h.names)
            out.append(self.b.line(depth + 1, "WHEN %s THEN" % names))
            out.extend(self.statements(h.body, depth + 2) or [self.b.line(depth + 2, "NULL;")])
        return out

    def exception_name(self, parts, line):
        name = ".".join(parts).upper()
        mapped = self.b.exception(name)
        if mapped is None:
            raise Unsupported("the exception %s" % name, line)
        return mapped

    def call_statement(self, call, line):
        name = ".".join(call.parts).upper()
        args = [self.expr(a) for a in call.args]
        if name == "RAISE_APPLICATION_ERROR":
            if len(args) < 2:
                raise Unsupported("RAISE_APPLICATION_ERROR without a message", line)
            return self.b.raise_application_error(args[0], args[1])
        if name in ("DBMS_OUTPUT.PUT_LINE", "DBMS_OUTPUT.PUT"):
            return self.b.put_line(args[0] if args else "''")
        if getattr(self, "call_procedures", False) and not name.startswith(("DBMS_", "UTL_", "OWA", "HTP.", "HTF.", "APEX_")):
            # Translate's output, where the script's own procedures exist as procedures too
            return "CALL %s(%s);" % (".".join(call.parts).lower(), ", ".join(args))
        raise Unsupported("calling the procedure %s" % name, line)

    # -- expressions -----------------------------------------------------
    #
    # Rebuilt as Oracle SQL text, then handed to the backend's SQL rewrite as a
    # whole: NVL, DECODE, SYSDATE, TO_DATE, || with NULLs ... become whatever
    # the engine's SQL already becomes, by the same code.

    def expr(self, node):
        return self.b.expression(self.oracle(node), getattr(node, "line", None))

    def target(self, node):
        if isinstance(node, ast.Ident):
            row = self.row_reference(node.parts)
            if row is not None:
                return row
            self.package_item(node.parts, node.line)      # refuses a package variable
            return ".".join(node.parts)
        if isinstance(node, ast.Field):
            return "%s.%s" % (self.target(node.base), node.name)
        raise Unsupported("assigning to %s" % _kind(node), getattr(node, "line", None))

    def package_item(self, parts, line):
        """A package constant's value (inlined), or None.  A package variable
        is refused: a database function keeps no state between calls."""
        pkg = self.package
        if pkg is None:
            return None
        upper = [p.upper() for p in parts]
        if upper[0] in self.locals:
            return None
        if len(upper) >= 2 and upper[0] == pkg.name.upper():
            upper = upper[1:]
        if upper[0] in pkg.variables:
            # a collection's element or .COUNT, a record's field: still state
            raise Unsupported("it uses the package variable %s, and a database function "
                              "keeps no state between calls" % upper[0], line)
        if len(upper) != 1:
            return None
        if upper[0] in pkg.constants:
            return "(%s)" % pkg.constants[upper[0]]
        if upper[0] in pkg.variables:
            raise Unsupported("it uses the package variable %s, and a database function "
                              "keeps no state between calls" % upper[0], line)
        return None

    def is_date(self, n):
        """Is this expression a DATE, as far as the function's own names say?"""
        if isinstance(n, ast.Ident) and len(n.parts) == 1:
            return n.parts[0].upper() in self.dates or n.parts[0].upper() in ("SYSDATE",)
        if isinstance(n, ast.Call) and len(n.parts) == 1:
            return n.parts[0].upper() in ("TO_DATE", "TRUNC", "SYSDATE", "LAST_DAY",
                                          "ADD_MONTHS", "NEXT_DAY") and \
                (n.parts[0].upper() != "TRUNC" or (n.args and self.is_date(n.args[0])))
        if isinstance(n, ast.Binary) and n.op in ("+", "-"):
            return self.is_date(n.left) != (n.op == "-" and self.is_date(n.right))
        return False

    def oracle(self, n):
        if self.recursion is not None and isinstance(n, ast.CaseExpr) \
                and self.recursion.get("case") is not n:
            # a CASE evaluates only the branch it takes
            outer, self.recursion["case"] = self.recursion.get("case"), n
            try:
                return self._guarded(lambda: self.oracle(n))
            finally:
                self.recursion["case"] = outer
        if isinstance(n, ast.Literal):
            v = n.value
            if v is None:
                return "NULL"
            if isinstance(v, bool):
                return "TRUE" if v else "FALSE"
            if isinstance(v, str):
                return "'%s'" % v.replace("'", "''")
            return str(v)
        if isinstance(n, ast.Ident):
            name = ".".join(n.parts)
            row = self.row_reference(n.parts)
            if row is not None:
                return row
            if self.trigger is not None and name.upper() in ("INSERTING", "UPDATING", "DELETING"):
                return self.b.trigger_event({"INSERTING": "INSERT", "UPDATING": "UPDATE",
                                             "DELETING": "DELETE"}[name.upper()])
            special = self.b.identifier(name.upper())
            if special is not None:
                return special
            constant = self.package_item(n.parts, n.line)
            if constant is not None:
                return constant
            if n.parts[0].upper() not in self.locals and not n.parts[0].startswith(":") \
                    and len(n.parts) <= 3:
                found = self.externals(n.parts)
                if found is not None:
                    kind, value = found
                    if kind == "constant":
                        return "(%s)" % self.oracle(value)
                    if kind == "call":
                        # get_user_id, or pkg.f: a function called without
                        # brackets, as PL/SQL allows -- bare, the database
                        # would read it as a column.
                        self.check_callee(n.parts, n.line)
                        return "%s()" % ".".join(n.parts[-2:] if len(n.parts) == 3 else n.parts)
                    raise Unsupported(value, n.line)
            if len(n.parts) == 1 and n.parts[0].upper() not in self.locals \
                    and n.parts[0].upper() not in _NOT_CALLS \
                    and not (self.package and (n.parts[0].upper() in self.package.constants
                                               or n.parts[0].upper() in self.package.variables)):
                # In a PL/SQL expression a bare name that is no variable,
                # parameter or built-in can only be a function called without
                # brackets -- even one created later in the script, which the
                # catalog cannot answer for yet.
                self.check_callee(n.parts, n.line)
                return "%s()" % name
            # A function called without brackets reads as a name -- f, or
            # pkg.f; rec.field and loop_record.column are this function's own.
            if n.parts[0].upper() not in self.locals and len(n.parts) <= 2:
                self.check_callee(n.parts, n.line)
            return name
        if isinstance(n, ast.Call):
            name = ".".join(n.parts)
            upper = name.upper()
            if self.trigger is not None and upper == "UPDATING" and len(n.args) == 1 \
                    and isinstance(n.args[0], ast.Literal):
                return self.b.updating_column(str(n.args[0].value), self.trigger["row"])
            # Two SQL forms the parser keeps as calls with a keyword argument.
            if upper == "EXTRACT" and len(n.args) == 2 and isinstance(n.args[0], ast.Literal):
                return "EXTRACT(%s FROM %s)" % (n.args[0].value, self.oracle(n.args[1]))
            if upper == "TRIM_QUALIFIED" and len(n.args) in (2, 3) \
                    and isinstance(n.args[0], ast.Literal):
                what = "%s " % self.oracle(n.args[2]) if len(n.args) == 3 else ""
                return "TRIM(%s %sFROM %s)" % (n.args[0].value, what, self.oracle(n.args[1]))
            if self.recursion is not None and n.parts[-1].upper() == self.recursion["name"] \
                    and len(n.parts) == 1:
                return self._self_call(n)
            if self.recursion is not None and upper in ("COALESCE", "DECODE", "NVL2") and n.args:
                # evaluated only as far as needed: the first argument always
                first = self.oracle(n.args[0]) if not isinstance(n.args[0], ast.NamedArg) else None
                rest = self._guarded(lambda: [self.oracle(a) for a in n.args[1:]])
                if first is not None:
                    return "%s(%s)" % (name, ", ".join([first] + rest))
            self.check_callee(n.parts, n.line)
            if len(n.parts) == 3:
                # OWNER.PACKAGE.FUNCTION: the package is a schema of its own in
                # the database, which has no third level.
                name = ".".join(n.parts[1:])
            args = []
            for a in n.args:
                if isinstance(a, ast.NamedArg):
                    args.append("%s => %s" % (a.name, self.oracle(a.expr)))
                else:
                    args.append(self.oracle(a))
            return "%s(%s)" % (name, ", ".join(args))
        if isinstance(n, ast.Field):
            return "%s.%s" % (self.oracle(n.base), n.name)
        if isinstance(n, ast.Attribute):
            owner = ".".join(n.parts)
            if owner.upper() in self.cursors:
                if owner.upper() not in (c.upper() for c in self.cursor_state):
                    self.cursor_state.append(owner)
                mapped = self.b.cursor_attribute(owner, n.attr.upper())
                if mapped is None:
                    raise Unsupported("%s%%%s" % (owner, n.attr), n.line)
                return mapped
            mapped = self.b.attribute(owner.upper(), n.attr.upper())
            if mapped is None:
                raise Unsupported("%s%%%s" % (".".join(n.parts), n.attr), n.line)
            if mapped == self.b.ROWCOUNT:
                self.uses_rowcount = True
            return mapped
        if isinstance(n, ast.Unary):
            op = n.op.upper()
            return "(%s %s)" % (op, self.oracle(n.operand)) if op == "NOT" else \
                "(%s%s)" % (op, self.oracle(n.operand))
        if isinstance(n, ast.Binary) and n.op == "||" and hasattr(self.b, "concat_operand"):
            # A backend whose numbers turn into text unlike Oracle's (MariaDB
            # writes a DECIMAL's every place) is given each side.
            return "(%s || %s)" % (self.b.concat_operand(self, n.left, self.oracle(n.left)),
                                   self.b.concat_operand(self, n.right, self.oracle(n.right)))
        if isinstance(n, ast.Binary) and self.recursion is not None and n.op.upper() in ("AND", "OR"):
            left = self.oracle(n.left)              # always evaluated; the right side may not be
            right = self._guarded(lambda: self.oracle(n.right))
            return "(%s %s %s)" % (left, self.b.operator(n.op.upper()), right)
        if isinstance(n, ast.Binary):
            op = self.b.operator(n.op.upper())
            if op in ("+", "-"):
                left_date, right_date = self.is_date(n.left), self.is_date(n.right)
                if left_date and right_date and op == "-":
                    return self.b.date_difference(self.oracle(n.left), self.oracle(n.right))
                if left_date and not right_date:
                    return self.b.date_plus_days(self.oracle(n.left), op, self.oracle(n.right))
                if right_date and not left_date and op == "+":
                    return self.b.date_plus_days(self.oracle(n.right), "+", self.oracle(n.left))
            return "(%s %s %s)" % (self.oracle(n.left), op, self.oracle(n.right))
        if isinstance(n, ast.Between):
            return "(%s %sBETWEEN %s AND %s)" % (self.oracle(n.expr), "NOT " if n.negated else "",
                                               self.oracle(n.low), self.oracle(n.high))
        if isinstance(n, ast.InExpr):
            return "(%s %sIN (%s))" % (self.oracle(n.expr), "NOT " if n.negated else "",
                                       ", ".join(self.oracle(i) for i in n.items))
        if isinstance(n, ast.LikeExpr):
            escape = " ESCAPE %s" % self.oracle(n.escape) if n.escape is not None else ""
            return "(%s %sLIKE %s%s)" % (self.oracle(n.expr), "NOT " if n.negated else "",
                                         self.oracle(n.pattern), escape)
        if isinstance(n, ast.IsNull):
            return "(%s IS %sNULL)" % (self.oracle(n.expr), "NOT " if n.negated else "")
        if isinstance(n, ast.CaseSelector):
            return self._case_selectors[-1]
        if isinstance(n, ast.CaseChoices):
            return self._case_choices(n)
        if isinstance(n, ast.CaseExpr) and n.selector is not None \
                and any(isinstance(w, ast.CaseChoices) for w, _ in n.whens):
            # 23ai's dangling predicates, as a searched CASE on the selector
            with self._case_selector(n.selector, n.line) as selector:
                parts = ["CASE"]
                for when, then in n.whens:
                    test = self._case_choices(when) if isinstance(when, ast.CaseChoices) \
                        else "(%s = %s)" % (selector, self.oracle(when))
                    parts.append("WHEN %s THEN %s" % (test, self.oracle(then)))
            if n.else_expr is not None:
                parts.append("ELSE %s" % self.oracle(n.else_expr))
            parts.append("END")
            return "(%s)" % " ".join(parts)
        if isinstance(n, ast.CaseExpr):
            parts = ["CASE"]
            if n.selector is not None:
                parts.append(self.oracle(n.selector))
            for when, then in n.whens:
                parts.append("WHEN %s THEN %s" % (self.oracle(when), self.oracle(then)))
            if n.else_expr is not None:
                parts.append("ELSE %s" % self.oracle(n.else_expr))
            parts.append("END")
            return "(%s)" % " ".join(parts)
        if isinstance(n, ast.ScalarSubquery):
            self.check_sql_calls(n.sql, n.line)
            return "(%s)" % n.sql
        if isinstance(n, ast.Cast):
            return "CAST(%s AS %s)" % (self.oracle(n.expr), self.type(n.datatype, n.line, param=True))
        raise Unsupported(_kind(n) + " in an expression", getattr(n, "line", None))


def _calls_itself(decl):
    """True when a function's body, declarations or handlers call it by name."""
    own = decl.name.upper()
    seen = set()

    def walk(node):
        if id(node) in seen:
            return False
        seen.add(id(node))
        if isinstance(node, ast.Call) and len(node.parts) == 1 and node.parts[0].upper() == own:
            return True
        if isinstance(node, (list, tuple)):
            return any(walk(x) for x in node)
        if hasattr(node, "__dict__") and type(node).__module__ == ast.__name__:
            return any(walk(v) for v in vars(node).values())
        return False
    return walk([decl.declarations, decl.body, decl.handlers])


def _case_selector_ok(node):
    """A selector that may be written once per WHEN: it has no side effects."""
    return isinstance(node, (ast.Ident, ast.Literal))


_DECLARATION_NAMES = {
    "SubprogramDecl": "a function or procedure declared inside it",
    "CollectionTypeDecl": "a local collection type",
    "RecordTypeDecl": "a local record type",
    "RefCursorTypeDecl": "a REF CURSOR type",
    "SubtypeDecl": "a local SUBTYPE",
    "ExceptionDecl": "a user-defined exception",
    "PragmaExceptionInit": "PRAGMA EXCEPTION_INIT",
}

_STATEMENT_NAMES = {
    "OpenForStmt": "OPEN ... FOR (a REF CURSOR)",
    "ExecuteImmediate": "EXECUTE IMMEDIATE",
    "CommitStmt": "COMMIT",
    "RollbackStmt": "ROLLBACK",
    "SavepointStmt": "SAVEPOINT",
    "ForallStmt": "FORALL",
    "GotoStmt": "GOTO",
    "LabelStmt": "a GOTO label",
}


def _kind(node):
    return type(node).__name__


class PackageContext:
    """What a package member's translation needs to know about its package."""

    def __init__(self, name, constants=None, variables=(), functions=(), procedures=(), types=(),
                 returns=None):
        self.name = name
        # FUNCTION -> its RETURN datatype node, for backends that need to know
        # whether a sibling's result is a number.
        self.returns = dict(returns or {})
        self.constants = dict(constants or {})
        self.variables = {v.upper() for v in variables}
        self.types = {t.upper() for t in types}
        self.functions = {f.upper() for f in functions}
        self.procedures = {p.upper() for p in procedures}


def _is_date(datatype):
    return isinstance(datatype, ast.ScalarType) and datatype.name.upper() == "DATE"


_NUMBER_TYPES = {"NUMBER", "NUMERIC", "DECIMAL", "DEC", "INTEGER", "INT", "SMALLINT",
                 "FLOAT", "REAL", "DOUBLE PRECISION", "PLS_INTEGER", "BINARY_INTEGER",
                 "SIMPLE_INTEGER", "NATURAL", "NATURALN", "POSITIVE", "POSITIVEN",
                 "SIGNTYPE", "BINARY_DOUBLE", "BINARY_FLOAT"}


def _is_number(datatype):
    return isinstance(datatype, ast.ScalarType) and datatype.name.upper() in _NUMBER_TYPES


# Bare names in a PL/SQL expression that are not calls to the session's functions.
_NOT_CALLS = {"TRUE", "FALSE", "NULL", "SYSDATE", "SYSTIMESTAMP", "CURRENT_DATE",
              "CURRENT_TIMESTAMP", "LOCALTIMESTAMP", "USER", "UID", "SQLERRM", "SQLCODE",
              "ROWNUM", "LEVEL", "INSERTING", "UPDATING", "DELETING", "DBTIMEZONE",
              "SESSIONTIMEZONE"}
