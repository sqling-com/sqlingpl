"""An Oracle script translated for another database, statement by statement.

    from sqlingpl.translate_script import translate_script, render
    print(render(translate_script(text, "postgres")))

Each statement is translated the way it is:

* SQL -- through the same rewrite the engine applies when it runs a statement there
  (``prepare`` then the backend's own pass): CONNECT BY, ROWNUM, DECODE, NVL, data types,
  a function named without brackets (``select xyz from dual`` -> ``xyz()``);
* a function, procedure or anonymous block -- compiled to the database's own language
  (PL/pgSQL on Postgres, as the engine does for its native functions);
* SQL*Plus commands -- shown, with what they mean there.

``plain=True`` (the default) appco at the database on its own, without SQLing's helpers:
``sysdate`` becomes ``LOCALTIMESTAMP``, ``FROM dual`` goes, and any helper function the
SQL still calls (Oracle's INSTR, TO_NUMBER, TRUNC of a date ...) is defined at the top, so
the output runs as it stands. ``plain=False`` shows what the engine itself sends.
"""
import re

from . import adapters, ast_nodes as _ast
from .parser import parse
from .sql_engine import SqlEngine, _IDENT_RE

_ADAPTERS = {"postgres": adapters.PostgresAdapter, "sqlite": adapters.SqliteAdapter,
             "duckdb": adapters.DuckdbAdapter, "mariadb": adapters.MariaDbAdapter}
_LABEL = {"postgres": "Postgres", "sqlite": "SQLite", "duckdb": "DuckDB", "mariadb": "MariaDB"}

# helpers that are only an expression: put the expression in their place
_INLINE = {"sysdate": "LOCALTIMESTAMP", "systimestamp": "CURRENT_TIMESTAMP"}


def _engine(target):
    if target not in _ADAPTERS:
        raise ValueError("unknown target %r (want %s)" % (target, ", ".join(sorted(_ADAPTERS))))
    engine = SqlEngine(database=":memory:", engine="sqlite")
    engine.adapter = _ADAPTERS[target]()
    return engine


def _source_of(lines, start, end):
    text = "\n".join(lines[start - 1:end - 1]).rstrip()
    return re.sub(r"\n\s*/\s*$", "", text).rstrip()


def _call_bare_functions(sql, names):
    """``xyz`` -> ``xyz()`` for the script's own functions that take no arguments, where
    the name is not already called, qualified, or a qualifier."""
    if not names:
        return sql
    out, tokens = [], list(_IDENT_RE.finditer(sql))
    for k, m in enumerate(tokens):
        t = m.group(0)
        out.append(t)
        if t.upper() in names:
            nxt = next((x.group(0) for x in tokens[k + 1:] if not x.group(0).isspace()), "")
            prv = next((x.group(0) for x in reversed(tokens[:k]) if not x.group(0).isspace()), "")
            if nxt not in ("(", ".") and prv != ".":
                out.append("()")
    return "".join(out)


def _helpers(target):
    if target != "postgres":
        return {}
    found = {}
    for entry in adapters.PostgresAdapter._POSTGRES_FUNCTIONS:
        name, signature, returns, body, volatility = entry[:5]
        language = entry[5] if len(entry) > 5 else "sql"
        found.setdefault(name, []).append(
            "CREATE OR REPLACE FUNCTION %s(%s) RETURNS %s LANGUAGE %s %s AS $sqling$%s$sqling$;"
            % (name, signature, returns, language, volatility, body))
    return found


def _plain(sql, target):
    if target != "postgres":
        return sql
    for name, expr in _INLINE.items():
        sql = re.sub(r"\b%s\s*\(\s*\)" % name, expr, sql, flags=re.I)
    # FROM dual, when it is the whole FROM clause: Postgres needs no table to select from
    sql = re.sub(r"\s+FROM\s+dual\b(?=\s*(?:$|;|\)|WHERE\b|GROUP\b|ORDER\b|UNION\b|INTO\b))", "", sql, flags=re.I)
    return sql


def translate_script(text, target="postgres", plain=True):
    """``[{line, kind, source, sql, notes}]`` -- one per statement of ``text``."""
    from . import native
    from .native.translate import Translator, Unsupported
    engine = _engine(target)
    lines = text.split("\n")
    try:
        items = parse(text, "worksheet").items
    except Exception as exc:
        return [{"line": 1, "kind": "error", "source": text, "sql": None,
                 "notes": ["Not translated: the script does not parse (%s)." % exc]}]
    starts = [getattr(it, "line", 1) or 1 for it in items] + [len(lines) + 2]
    # the script's own functions that may be named without brackets
    bare = set()
    for it in items:
        decl = getattr(it, "subprogram", None)
        if decl is not None and decl.is_function and all(
                p.default is not None or p.mode != "IN" for p in (decl.params or [])):
            bare.add(decl.name.upper().split(".")[-1])
    backend = native.backend_for(engine)
    label = _LABEL[target]
    out = []
    try:
        for k, it in enumerate(items):
            source = _source_of(lines, starts[k], starts[k + 1])
            entry = {"line": starts[k], "source": source, "sql": None, "notes": []}
            kind = type(it).__name__
            try:
                if isinstance(it, _ast.SqlPassthrough):
                    entry["kind"] = "sql"
                    sql = _call_bare_functions(it.sql, bare)
                    rewritten, _ = engine.prepare(sql, lambda _n: (False, None))
                    entry["sql"] = engine.execute(rewritten, dry_run=True)
                elif kind == "CreateSubprogram":
                    decl = it.subprogram
                    entry["kind"] = "function" if decl.is_function else "procedure"
                    if backend is None:
                        entry["notes"].append("%s has no stored procedures of SQLing's kind: the PL/SQL runs in "
                                              "SQLing, which calls it from SQL." % label)
                    elif decl.is_function:
                        sql, reason = native.compile_function(engine, decl)
                        if sql is None:
                            raise Unsupported(reason)
                        if isinstance(sql, list):
                            # a function that calls itself, on MariaDB: its procedure, then it
                            sql = "\n\n".join(s.rstrip().rstrip(";") + ";" for s in sql[:-1]) \
                                + "\n\n" + sql[-1]
                        entry["sql"] = sql
                    else:
                        tr = Translator(backend); tr.call_procedures = True
                        entry["sql"] = tr.procedure(decl)
                elif isinstance(it, _ast.Block):
                    entry["kind"] = "block"
                    if backend is None or target != "postgres":
                        entry["notes"].append("An anonymous block runs in SQLing; %s has no DO block for it." % label)
                    else:
                        tr = Translator(backend); tr.call_procedures = True
                        entry["sql"] = tr.anonymous(it)
                elif kind in ("HostCommand", "SetCommand", "SetServerOutput", "Prompt", "Spool", "Whenever",
                              "DefineCommand", "Variable", "Print", "Column", "Exit"):
                    entry["kind"] = "sqlplus"
                    entry["notes"].append("A SQL*Plus command: %s has none. (DBMS_OUTPUT lines arrive as "
                                          "RAISE NOTICE messages in the translation.)" % label
                                          if target == "postgres" else "A SQL*Plus command: %s has none." % label)
                else:
                    entry["kind"] = "other"
                    entry["notes"].append("Not translated: %s statements are run by SQLing itself." % kind)
            except Unsupported as exc:
                entry["notes"].append("Not translated automatically: %s." % str(exc).rstrip("."))
            except Exception as exc:
                entry["notes"].append("Not translated: %s." % str(exc).split("\n")[0].rstrip("."))
            if entry["sql"] and plain:
                entry["sql"] = _plain(entry["sql"], target)
            out.append(entry)
    finally:
        engine.close(commit=False)
    if plain and target == "postgres":
        helpers, used = _helpers(target), []
        for entry in out:
            for name in helpers:
                if entry["sql"] and name not in used and name not in _INLINE and \
                        re.search(r"(?<![\w.$])%s\s*\(" % re.escape(name), entry["sql"], re.I):
                    used.append(name)
        if used:
            out.insert(0, {"line": 0, "kind": "helpers", "source": "",
                           "sql": "\n".join(d for n in used for d in helpers[n]),
                           "notes": ["Oracle functions Postgres lacks, which the statements below call: "
                                     + ", ".join(used) + ". Create them once."]})
    return out


def render(entries, target="postgres"):
    """The translation as one script, each statement's notes as comments above it."""
    parts = ["-- translated to %s" % _LABEL.get(target, target)]
    for e in entries:
        parts.append("")
        for n in e["notes"]:
            parts.append("-- " + n)
        if e["sql"]:
            parts.append(e["sql"].rstrip().rstrip(";") + ";")
        elif e["kind"] != "helpers":
            parts.append("-- " + e["source"].replace("\n", "\n-- "))
    return "\n".join(parts) + "\n"
