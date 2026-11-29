"""Native copies of PL/SQL functions, for databases that cannot call back.

``compile_function(engine, create_item)`` returns ``(sql, None)`` -- the CREATE
the database should run -- or ``(None, reason)`` when the function cannot be
translated, or when the engine needs no native copy at all (SQLite and DuckDB
call the interpreter's own function from SQL).

One backend per engine: Postgres (and pgLite, which is Postgres), and MariaDB
for standalone functions and row-level triggers.  A new
engine is a new backend module beside postgres.py -- the walk in translate.py
is shared.
"""
from .. import ast_nodes as _ast
from .translate import PackageContext, Translator, Unsupported


def backend_for(engine):
    """The native backend for this engine, or None when it needs none."""
    name = getattr(getattr(engine, "adapter", None), "name", "")
    if name in ("postgres", "pglite"):
        from .postgres import PostgresBackend
        return PostgresBackend(engine)
    if name == "mariadb":
        from .mariadb import MariaDbBackend
        return MariaDbBackend(engine)
    return None


def makes_triggers(backend):
    """Whether this backend creates native triggers at all."""
    return backend is not None and getattr(backend, "triggers", True)


def compile_function(engine, decl, callee=None, externals=None):
    backend = backend_for(engine)
    if backend is None:
        return None, None
    try:
        return Translator(backend, callee, externals=externals).function(decl), None
    except Unsupported as exc:
        return None, str(exc)


def compile_package(engine, body, spec=None, callee=None, externals=None):
    """``[(SubprogramDecl, sql or None, reason or None)]`` for each FUNCTION in a
    package body, or ``None`` when the engine needs no native copies.

    Constants (spec or body) are inlined where used; a function that touches a
    package variable, or calls a package procedure, is refused with the reason.
    """
    backend = backend_for(engine)
    if backend is None or not getattr(backend, "packages", True):
        return None
    declarations = list(spec.declarations if spec is not None else []) + list(body.declarations)
    functions, procedures, variables, types = set(), set(), set(), set()
    returns = {}
    constant_decls = []
    for d in declarations:
        if isinstance(d, (_ast.RecordTypeDecl, _ast.CollectionTypeDecl, _ast.SubtypeDecl,
                          _ast.RefCursorTypeDecl)):
            types.add(d.name.upper())
        elif isinstance(d, _ast.CursorDecl):
            variables.add(d.name.upper())     # a package cursor is state too
        elif isinstance(d, _ast.SubprogramDecl):
            (functions if d.is_function else procedures).add(d.name.upper())
            if d.is_function:
                returns[d.name.upper()] = d.return_type
        elif isinstance(d, _ast.VarDecl):
            if d.constant and d.default is not None:
                constant_decls.append(d)
            else:
                variables.add(d.name.upper())
    # The package's own name, without an owner: OWNER.PKG is schema PKG in the
    # database, which has no third level.
    context = PackageContext(body.name.split(".")[-1].strip('"'), {}, variables,
                             functions, procedures, types, returns)
    # Constants in order: each may use the ones before it.
    for d in constant_decls:
        try:
            context.constants[d.name.upper()] = Translator(backend, callee, context,
                                                           externals).oracle(d.default)
        except Unsupported:
            context.variables.add(d.name.upper())
    out = []
    for d in body.declarations:
        if not (isinstance(d, _ast.SubprogramDecl) and d.is_function and d.body is not None):
            continue
        if d.call_spec:
            out.append((d, None, "%s, which sqling does not run" % _ast.call_spec_description(d)))
            continue
        try:
            out.append((d, Translator(backend, callee, context, externals).function(d), None))
        except Unsupported as exc:
            out.append((d, None, str(exc)))
    return out


_EVENTS = ("INSERT", "UPDATE", "DELETE")


def compile_trigger(engine, header, callee=None, externals=None):
    """``(statements, None)`` to create a native trigger from a parsed Oracle
    trigger (``triggers.parse``), ``(None, reason)`` when it cannot be, or
    ``(None, None)`` when the engine needs none."""
    import re
    from ..parser import parse
    from ..trigger_dispatch import parse_trigger_type
    backend = backend_for(engine)
    if not makes_triggers(backend):
        return None, None
    try:
        if (header.base_object_type or "TABLE").upper() not in ("TABLE", "VIEW"):
            raise Unsupported("a %s trigger (database and schema event triggers have no "
                              "table to attach to)" % header.base_object_type)
        if "COMPOUND" in (header.trigger_type or "").upper():
            raise Unsupported("a COMPOUND trigger")
        timing, level = parse_trigger_type(header.trigger_type or "")
        if timing is None:
            raise Unsupported("a trigger type of %r" % header.trigger_type)
        row = level == "ROW" or timing == "INSTEAD OF"
        events = [e.strip().upper() for e in re.split(r"\s+OR\s+", header.triggering_event or "", flags=re.I)]
        if not events or any(e not in _EVENTS for e in events):
            raise Unsupported("the triggering event %s" % header.triggering_event)
        spelled = []
        for e in events:
            if e == "UPDATE" and header.update_columns:
                spelled.append("UPDATE OF %s" % ", ".join(c.lower() for c in header.update_columns))
            else:
                spelled.append(e)
        new_alias, old_alias = "NEW", "OLD"
        referencing = header.referencing_names or ""
        m = re.search(r"(?i)\bNEW\s+AS\s+(\w+)", referencing)
        if m:
            new_alias = m.group(1).upper()
        m = re.search(r"(?i)\bOLD\s+AS\s+(\w+)", referencing)
        if m:
            old_alias = m.group(1).upper()
        block = next((x for x in parse(header.body, "trigger %s" % header.name).items
                      if type(x).__name__ == "Block"), None)
        if block is None:
            raise Unsupported("a trigger body that is not a PL/SQL block")
        translator = Translator(backend, callee, externals=externals)
        if hasattr(backend, "trigger_returns"):
            returns = backend.trigger_returns(row, timing)
        else:
            returns = (["IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;", "RETURN NEW;"]
                       if row and timing in ("BEFORE", "INSTEAD OF") else ["RETURN NULL;"])
        info = {"new_alias": new_alias, "old_alias": old_alias, "row": row,
                "returns": returns, "table": header.table_name}
        declarations, body, handlers = translator.trigger_body(block, info)
        when = None
        if header.when_clause:
            text = header.when_clause
            text = re.sub(r"(?i)(?<![\w.:])%s\s*\." % re.escape(new_alias), "NEW.", text)
            text = re.sub(r"(?i)(?<![\w.:])%s\s*\." % re.escape(old_alias), "OLD.", text)
            when = backend.expression(text)
        return backend.trigger(header.name, header.table_name, timing, " OR ".join(spelled), row,
                               when, declarations, body, handlers, translator.records,
                               translator.uses_rowcount, translator.cursor_state), None
    except Unsupported as exc:
        return None, str(exc)


__all__ = ["backend_for", "makes_triggers", "compile_trigger", "compile_function", "compile_package", "PackageContext",
           "Translator", "Unsupported"]
