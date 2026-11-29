"""Calling the session's own PL/SQL functions from a SQL statement.

Oracle lets a query call a stored function as if it were built in:

    SELECT purch.pkg_contracts.get_vendor_name(cc.pk), cc.contract_number
      FROM stocks.contracts_v cc

Neither engine underneath has any notion of the package, and worse, neither
can even *parse* the call: SQLite reads ``a.b(...)`` as a qualified name
followed by a bracket and stops at the bracket, so the statement fails with
a syntax error rather than "no such function".  A bare ``get_vendor_name(x)``
parses but resolves to nothing.

Both are fixed the same way.  A name in call position that the interpreter
has a function body for is registered on the connection as a user-defined
function, and the call site is rewritten to the flat name it was registered
under -- ``pkg_contracts.get_vendor_name(x)`` becomes
``__plsql_pkg_contracts__get_vendor_name(x)``, which is a name the engine
can lex.

Three rules keep this from taking over statements it has no business in:

* the interpreter must have a *function* by that name, with a body.  A
  procedure returns nothing and cannot appear in an expression, and a
  declaration with no body is not callable;
* a name SQL already provides is left alone.  A PL/SQL function called
  LENGTH does not get to shadow the engine's, because a query that has
  always meant the built-in must go on meaning it;
* the schema qualifier is ignored when resolving.  The interpreter's
  packages are not schema-scoped, so ``purch.pkg_contracts.f`` and
  ``pkg_contracts.f`` are the same function -- which is what a module
  written against one schema expects when it runs against this one.
"""

import datetime
import re
from decimal import Decimal

from . import errors
from .merge import _Text
from .sql_functions import _FUNCTIONS


class SqlCallsUnavailable(Exception):
    """This engine cannot be given a function to call."""


# A name in call position: up to three dotted parts, then an opening bracket.
_CALL = re.compile(
    r'(?<![\w$#."])((?:"[^"]+"|[A-Za-z_][\w$#]*)'
    r'(?:\s*\.\s*(?:"[^"]+"|[A-Za-z_][\w$#]*)){0,2})\s*\(')
# ``(<whitespace>+<whitespace>)`` -- the Oracle outer-join mark that
# _CALL would otherwise read as a zero-arg function call on the
# preceding identifier.  Positioned at the ``(`` itself so a caller
# can test ``_OUTER_JOIN_MARK.match(sql, call_paren_pos)``.
_OUTER_JOIN_MARK = re.compile(r'\(\s*\+\s*\)')

# Names SQL owns. Everything sqlingpl registers itself, plus the engine's own
# vocabulary -- the aggregates and core functions a statement may use without
# anyone having declared them.
_SQL_OWNED = {name.upper() for name, _, _ in _FUNCTIONS} | {
    "COUNT", "SUM", "MIN", "MAX", "AVG", "TOTAL", "GROUP_CONCAT", "LISTAGG",
    "ABS", "COALESCE", "IFNULL", "NULLIF", "LENGTH", "LOWER", "UPPER",
    "SUBSTR", "SUBSTRING", "REPLACE", "TRIM", "LTRIM", "RTRIM", "INSTR",
    "ROUND", "TRUNC", "FLOOR", "CEIL", "CEILING", "MOD", "POWER", "SQRT",
    "CAST", "IIF", "GREATEST", "LEAST", "RANDOM", "HEX", "QUOTE", "PRINTF",
    "FORMAT", "DATE", "TIME", "DATETIME", "STRFTIME", "JULIANDAY",
    "ROW_NUMBER", "RANK", "DENSE_RANK", "OVER", "PARTITION",
    # Keywords that are followed by a bracket and are not calls at all.
    "IN", "VALUES", "EXISTS", "ALL", "ANY", "SOME", "AND", "OR", "NOT",
    "SELECT", "WHERE", "ON", "USING", "WHEN", "THEN", "ELSE", "CASE", "END",
    "FROM", "JOIN", "BY", "SET", "INTO", "AS", "DECIMAL", "NUMERIC",
    "VARCHAR", "VARCHAR2", "CHAR", "NUMBER", "INTEGER", "FLOAT", "BLOB",
}

_PREFIX = "__plsql_"


def _flat(parts):
    """The name a dotted call is registered under.

    Both parts go into it: two packages may each have a `get_name`, and a
    single flattened `get_name` would hand one package's rows to the other.
    """
    return _PREFIX + "__".join(p.upper() for p in parts).replace('"', "")


def _to_sql(value):
    """A PL/SQL value in the driver's own domain.

    The drivers take numbers, text, bytes and NULL. A Decimal is none of
    those, and handing one over aborts the statement -- so a whole number
    goes back as an int and anything else as a float, which is what every
    other value crossing this boundary already does.
    """
    if value is None or isinstance(value, (int, float, str, bytes)):
        return int(value) if isinstance(value, bool) else value
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat(sep=" ")
    return str(value)


def _function(plsql, name):
    """The interpreter's function of this name, or None.

    None covers every way a name can fail to be one: no such program unit, a
    procedure rather than a function, a declaration with no body. Resolution
    itself must not raise -- this runs on the way past every statement, and
    a name that turns out to be a column is the normal case, not an error.
    """
    try:
        subprogram = plsql._find_subprogram(name)
    except Exception:
        return None
    declaration = getattr(subprogram, "decl", subprogram)
    if not getattr(declaration, "is_function", False):
        return None
    return subprogram


def _resolve(parts, plsql):
    """The name to call, for a one-, two- or three-part reference."""
    names = [p.strip().strip('"') for p in parts]
    if len(names) == 1:
        if names[0].upper() in _SQL_OWNED:
            return None
        return names[0] if _function(plsql, names[0]) else None
    # The whole name: PURCH.GET_USER_ID is a standalone function stored under
    # its schema, PURCH.PKG.F a package stored as PURCH.PKG.  The interpreter's
    # resolver tries each form as written and with the schema dropped.  (The
    # last-two-parts shortcut read PURCH.GET_USER_ID as package PURCH, found
    # nothing, and the call was stubbed to NULL.)
    qualified = ".".join(names)
    return qualified if _function(plsql, qualified) else None


def _supplied_function(parts):
    """``PACKAGE.FUNCTION`` when the call names a supplied package's function
    (with or without SYS.), else None."""
    from . import packages
    names = [p.strip().strip('"').upper() for p in parts]
    if len(names) == 3 and names[0] in ("SYS", "PUBLIC"):
        names = names[1:]
    if len(names) != 2:
        return None
    name = ".".join(names)
    return name if name in packages.SUPPLIED and name in packages.FUNCTIONS else None


def _from_function_error(exc):
    """A PL/SQL function called from SQL failed.  NO_DATA_FOUND gives NULL,
    as Oracle's SQL engine takes it; any other error is kept for
    translate_error, so the statement fails with it rather than with SQLite's
    "user-defined function raised exception"."""
    from . import sql_functions
    if exc.code == 100:
        return None
    sql_functions.last_error = sql_functions.OracleSqlError(exc.code, exc.message)
    raise exc


def _register_supplied(engine, plsql, name, flat):
    from . import packages
    func = packages.SUPPLIED[name]

    def call(*args):
        engine.nested += 1
        try:
            return _to_sql(func(plsql, list(args)))
        except errors.PlsqlError as exc:
            return _from_function_error(exc)
        finally:
            engine.nested -= 1

    # A Python function on the connection: SQLite's alone (Postgres's
    # variadic functions are the native copies, which a supplied one has not).
    if not engine.adapter.supports_variadic_udfs or not hasattr(engine.connection, "create_function"):
        raise SqlCallsUnavailable(engine.engine)
    engine.connection.create_function(flat, -1, call)
    return flat


def _register(engine, plsql, qualified, flat):
    """Put the function on the connection under its flat name."""
    def call(*args):
        # Marked so a statement the function issues itself knows not to use
        # the cursor the outer query is still stepping through.
        engine.nested += 1
        try:
            return _to_sql(plsql.call(qualified, *args))
        except errors.PlsqlError as exc:
            return _from_function_error(exc)
        finally:
            engine.nested -= 1

    connection = engine.connection
    if not engine.adapter.supports_variadic_udfs:
        # DuckDB needs the signature up front and has no variadic form, so
        # there is nothing to register against a name whose arity is not
        # known here. Left to fail as it does today rather than guessed at.
        raise SqlCallsUnavailable(engine.engine)
    # -1 is SQLite's "any number of arguments", which is what a function with
    # defaults needs: the same name is legitimately called with two arguments
    # in one query and three in the next.
    connection.create_function(flat, -1, call)
    return flat


_NUMERIC_TYPES = ("numeric", "integer", "bigint", "smallint", "double precision", "real")
_TEXT_TYPES = ("character varying", "text", "character", "varchar", "bpchar")
_NUMBER_LITERAL = re.compile(r"\s*-?\d+(?:\.\d+)?\s*\Z")
_STRING_LITERAL = re.compile(r"\s*'(?:[^']|'')*'\s*\Z")
_NAMED_ARGUMENT = re.compile(r"\s*([A-Za-z_][\w$#]*)\s*=>(.*)\Z", re.DOTALL)


def cast_native_arguments(sql, backend):
    """Oracle converts a call's arguments to the parameters' types -- f(region)
    with region a CHAR and f taking a NUMBER just works.  Postgres resolves
    functions by argument type and has no such conversion: "function
    f(character) does not exist".  So a call to a native copy (sqlingpl.native)
    gets each argument CAST to its parameter's type: the conversion Oracle
    made, written out.  Casting a value to its own type changes nothing, and
    a literal that already fits is left as written.

    Only where exactly one version of the function fits the call's argument
    count: with overloads, Postgres's own choice among them is the right one.
    """
    if "(" not in sql:
        return sql
    from .sql_engine import _balanced, _split_arguments
    text = _Text(sql)
    out, last = [], 0
    for match in _CALL.finditer(sql):
        at = match.start()
        if at < last or not text.code[at]:
            continue
        if _OUTER_JOIN_MARK.match(sql, match.end() - 1):
            continue
        parts = [p.strip().strip('"') for p in re.split(r"\s*\.\s*", match.group(1))]
        if len(parts) == 1 and parts[0].upper() in _SQL_OWNED:
            continue
        inner, close = _balanced(sql, match.end() - 1)
        if inner is None:
            continue
        qualifier = parts[-2] if len(parts) >= 2 else None
        overloads = backend.overloads(qualifier, parts[-1])
        if not overloads:
            continue
        arguments = [] if not inner.strip() else _split_arguments(inner)
        fitting = [o for o in overloads if o[2] <= len(arguments) <= len(o[1])]
        if len(fitting) != 1:
            continue
        names, types, _required = fitting[0]
        cast = []
        for position, argument in enumerate(arguments):
            argument = cast_native_arguments(argument, backend)   # calls inside
            named = _NAMED_ARGUMENT.match(argument)
            if named and named.group(1).upper() in names:
                index = names.index(named.group(1).upper())
                cast.append("%s => %s" % (named.group(1),
                                          _cast_to(named.group(2), types[index])))
            elif position < len(types) and not named:
                cast.append(_cast_to(argument, types[position]))
            else:
                cast.append(argument)
        out.append(sql[last:match.end()])
        out.append(", ".join(cast))
        out.append(")")
        last = close
    if not out:
        return sql
    out.append(sql[last:])
    return "".join(out)


def _cast_to(argument, pg_type):
    stripped = argument.strip()
    if pg_type == "character":
        pg_type = "bpchar"        # CAST(x AS character) is CHAR(1): it cut '10' to '1'
    if pg_type == "character varying":
        pg_type = "varchar"
    if pg_type in _NUMERIC_TYPES and _NUMBER_LITERAL.match(stripped):
        return stripped
    if pg_type in _TEXT_TYPES and _STRING_LITERAL.match(stripped):
        return stripped
    if stripped.upper() == "NULL":
        return "CAST(NULL AS %s)" % pg_type
    return "CAST(%s AS %s)" % (stripped, pg_type)


def rewrite(sql, plsql, engine):
    """`sql` with calls to the session's own functions made callable.

    Returns the statement unchanged when it names none -- which is almost
    every statement, so the scan stops at the first thing that rules a name
    out rather than resolving everything it sees.

    A dotted call to a function that isn't defined -- ``purch.pkg.f(x)`` in
    a DDL-only dump where no PL/SQL has been loaded -- gets a NULL-returning
    stub instead of being left to fail parse.  A view or trigger that
    references the function can then be created; querying it returns
    NULL where the real function would compute a value.  Better than
    refusing the whole CREATE VIEW.
    """
    if plsql is None:
        return sql
    from . import native
    backend = native.backend_for(engine)
    if backend is not None and hasattr(backend, "overloads"):
        sql = cast_native_arguments(sql, backend)
    sql = _add_empty_parens(sql, plsql, engine)
    if "(" not in sql:
        return sql
    # The quote/comment scan is the costly part, so it is made only for a
    # name that survives the cheap tests -- an INSERT dump of half a million
    # rows has a dozen TO_DATE( per row and no function of its own.
    text = None
    pieces, last, changed = [], 0, False
    for match in _CALL.finditer(sql):
        at = match.start()
        if at < last:
            continue                          # inside a call already rewritten whole
        # Oracle's ``(+)`` outer-join mark sits where a function call
        # would in ``PR.REQUEST_EID(+)`` -- but it's a join predicate,
        # not a call.  Skip so the (+) rewriter (which runs after)
        # can see the mark as written.
        if _OUTER_JOIN_MARK.match(sql, match.end() - 1):
            continue
        parts = [p for p in re.split(r"\s*\.\s*", match.group(1))]
        if len(parts) == 1 and parts[0].upper() in _SQL_OWNED:
            continue
        native = getattr(plsql, "native_packages", None)
        if len(parts) == 3 and native and parts[1].strip('"').upper() in native:
            # OWNER.PACKAGE.FUNCTION on a database where the package is a schema
            # of its own (sqlingpl.native): there is no third level, so the
            # owner goes -- purch.pkg_contracts.f(x) becomes pkg_contracts.f(x).
            if text is None:
                text = _Text(sql)
            if text.code[at]:
                pieces.append(sql[last:match.start(1)])
                pieces.append("%s.%s" % (parts[1], parts[2]))
                last = match.end(1)
                changed = True
            continue
        qualified = _resolve(parts, plsql)
        if qualified is not None and engine.adapter.name == "mariadb":
            # its own copy in the database (sqlingpl.native), which takes
            # arguments by position only
            positional = _positional_call(sql, match, plsql, engine, qualified)
            if positional is not None:
                pieces.append(sql[last:match.start(1)])
                pieces.append(positional[0])
                last = positional[1]
                changed = True
                continue
        stub = False
        supplied = _supplied_function(parts) if qualified is None else None
        if supplied is not None:
            # DBMS_LOB.GETLENGTH, UTL_URL.ESCAPE ...: a supplied package's
            # function, which SQL may call as Oracle's does. Not the NULL stub
            # below -- that is for a package nobody has loaded.
            if text is None:
                text = _Text(sql)
            if not text.code[at]:
                continue
            flat = _flat(supplied.split("."))
            try:
                _register_supplied(engine, plsql, supplied, flat)
            except SqlCallsUnavailable:
                continue
            pieces.append(sql[last:match.start(1)])
            pieces.append(flat)
            last = match.end(1)
            changed = True
            continue
        if qualified is None:
            # Dotted calls are worth stubbing when the surrounding SQL
            # is a query context (SELECT, view body, trigger body) --
            # a real ``purch.pkg.f(x)`` reference the caller cannot
            # resolve without loading the packages, and a NULL stub
            # is better than refusing the whole CREATE VIEW.  In a
            # CREATE TABLE / ALTER TABLE / DROP / INSERT INTO context
            # ``schema.table(cols...)`` is not a call at all -- it is
            # the table's own name-and-column-list.  Skip stubbing
            # there so the name is left as written.
            if len(parts) < 2:
                continue
            if _is_object_definition_head(sql):
                continue
            qualified = ".".join(p.strip().strip('"') for p in parts)
            stub = True
        if text is None:
            text = _Text(sql)
        # A quoted name ("PURCH"."GET_USER_ID"(...)) starts on a quote the
        # scanner counts as not-code; it is still a call when the character
        # before it is code (not inside a string literal).
        if not text.code[at] and not (
                sql[at] == '"' and (at == 0 or text.code[at - 1])):
            continue
        flat = qualified if "." not in qualified else _flat(qualified.split("."))
        try:
            if stub:
                _register_stub(engine, qualified, flat)
            else:
                _register(engine, plsql, qualified, flat)
        except SqlCallsUnavailable:
            continue
        except Exception:
            continue
        if not stub:
            named = _named_call(sql, match, plsql, engine, qualified, flat)
            if named is not None:
                pieces.append(sql[last:match.start(1)])
                pieces.append(named[0])
                last = named[1]
                changed = True
                continue
        if flat == qualified:
            continue
        pieces.append(sql[last:match.start(1)])
        pieces.append(flat)
        last = match.end(1)
        changed = True
    if not changed:
        return sql
    pieces.append(sql[last:])
    return "".join(pieces)


def _named_arguments(sql, match):
    """(arguments, index of the first named one, close) of a call that uses
    named notation, or None."""
    if "=>" not in sql[match.end():]:
        return None
    from .sql_engine import _balanced, _split_arguments
    inner, close = _balanced(sql, match.end() - 1)
    if inner is None or "=>" not in inner:
        return None
    arguments = _split_arguments(inner)
    named = [_NAMED_ARGUMENT.match(a) for a in arguments]
    first = next((k for k, m in enumerate(named) if m), None)
    if first is None or not all(named[first:]):
        return None                           # positional after named: Oracle refuses it too
    return arguments, named, first, close


def _positional_call(sql, match, plsql, engine, qualified):
    """``f(b => 2, a => 1)`` as ``f(1, 2)``, for a database whose functions take
    arguments by position: a parameter left out before one given takes its
    DEFAULT, written in when it is a constant.  None when the call cannot be
    put that way (or uses no names)."""
    found = _named_arguments(sql, match)
    if found is None:
        return None
    arguments, named, first, close = found
    subprogram = _function(plsql, qualified)
    params = list(getattr(subprogram, "params", None) or [])
    names = [p.name.upper() for p in params]
    given = {m.group(1).upper(): m.group(2).strip() for m in named[first:]}
    if any(name not in names[first:] for name in given):
        return None
    values = [a.strip() for a in arguments[:first]]
    last_given = max(names.index(name) for name in given)
    for index in range(first, last_given + 1):
        name = names[index]
        if name in given:
            values.append(given[name])
            continue
        literal = _default_literal(plsql, params[index])
        if literal is None:
            return None
        values.append(literal)
    values = [rewrite(v, plsql, engine) for v in values]
    return "%s(%s)" % (sql[match.start(1):match.end(1)], ", ".join(values)), close


def _default_literal(plsql, param):
    """A parameter's DEFAULT as SQL text, when it is a constant; else None."""
    from . import ast_nodes as ast
    default = getattr(param, "default", None)
    if default is None or not isinstance(default, ast.Literal):
        return None
    value = default.value
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, Decimal)):
        return str(value)
    if isinstance(value, str):
        return "'%s'" % value.replace("'", "''")
    return None


def _named_call(sql, match, plsql, engine, qualified, flat):
    """``f(1, c => 3)`` -- named notation, which a function registered on the
    connection cannot take: it is registered once more for this shape, its
    parameter names in its name, and called by keyword.  (The whole call, the
    text that replaces it and the index past it), or None for a call with only
    positional arguments."""
    found = _named_arguments(sql, match)
    if found is None:
        return None
    arguments, named, first, close = found
    names = [m.group(1).upper() for m in named[first:]]
    values = [a.strip() for a in arguments[:first]] + [m.group(2).strip() for m in named[first:]]
    values = [rewrite(v, plsql, engine) for v in values]
    base = flat if flat != qualified else qualified.upper()
    shaped = "%s__%d__BY__%s" % (base, first, "__".join(names))

    def call(*args):
        engine.nested += 1
        try:
            return _to_sql(plsql.call(qualified, *args[:first], **dict(zip(names, args[first:]))))
        except errors.PlsqlError as exc:
            return _from_function_error(exc)
        finally:
            engine.nested -= 1

    engine.connection.create_function(shaped, len(values), call)
    return "%s(%s)" % (shaped, ", ".join(values)), close


# ``schema.name`` not followed by a bracket or another dot.
_BARE_QUALIFIED = re.compile(
    r'(?<![\w$#."])((?:"[^"]+"|[A-Za-z_][\w$#]*)\s*\.\s*(?:"[^"]+"|[A-Za-z_][\w$#]*))'
    r'(?![\w$#"]|\s*[.(])')


def _add_empty_parens(sql, plsql, engine):
    """``purch.get_budget_year`` -> ``purch.get_budget_year()``.

    Oracle calls a function with no arguments without brackets, so a view
    can say ``WHERE budget_year <= purch.get_budget_year``; to SQLite that is
    column GET_BUDGET_YEAR of a table PURCH, and the query fails.  Only a
    name whose first part is a schema of this connection and that resolves
    to a function is touched -- ``t.col`` with ``t`` a table alias is the
    common case and is left alone.
    """
    # SQLite only: Postgres and DuckDB see schemas through their own
    # catalogs, and a PRAGMA there would abort the transaction.
    if engine.adapter.name != "sqlite" or "." not in sql \
            or not _BARE_QUALIFIED.search(sql):
        return sql
    try:
        schemas = {row[1].upper() for row in engine.connection.execute(
            "PRAGMA database_list").fetchall()}
    except Exception:
        return sql
    text = None
    pieces, last = [], 0
    for match in _BARE_QUALIFIED.finditer(sql):
        parts = [p.strip().strip('"') for p in re.split(r"\s*\.\s*", match.group(1))]
        if parts[0].upper() not in schemas or _resolve(parts, plsql) is None:
            continue
        if text is None:
            text = _Text(sql)
        if not text.code[match.start()] and sql[match.start()] != '"':
            continue
        pieces.append(sql[last:match.end()])
        pieces.append("()")
        last = match.end()
    if not pieces:
        return sql
    pieces.append(sql[last:])
    return "".join(pieces)


_OBJECT_DEFINITION_HEAD = re.compile(
    r"^\s*(?:CREATE(?:\s+OR\s+REPLACE)?(?:\s+(?:GLOBAL\s+TEMPORARY|TEMPORARY"
    r"|EDITIONABLE|NONEDITIONABLE|FORCE|NOFORCE|UNIQUE|MATERIALIZED"
    r"|PUBLIC|PRIVATE))*\s+(?:TABLE|VIEW|INDEX|SEQUENCE|SYNONYM|TRIGGER)"
    r"|ALTER\s+(?:TABLE|VIEW|INDEX|SEQUENCE|TRIGGER)"
    r"|DROP\s+(?:TABLE|VIEW|INDEX|SEQUENCE|TRIGGER|SYNONYM|MATERIALIZED\s+VIEW)"
    r"|INSERT\s+INTO|UPDATE\s+|DELETE\s+FROM"
    r"|TRUNCATE\s+TABLE|MERGE\s+INTO|RENAME\s+TABLE"
    r"|COMMENT\s+ON)",
    re.IGNORECASE)


def _is_object_definition_head(sql):
    """True when the statement is a DDL / DML that starts with a
    table name -- so ``<schema>.<table>(...)`` is the table's own
    column list, not a function call."""
    return bool(_OBJECT_DEFINITION_HEAD.match(sql or ""))


def _register_stub(engine, qualified, flat):
    """Register a NULL-returning function so a DDL that references an
    undefined package.function still parses.  Idempotent: safe to
    re-register the same flat name across statements."""
    if not engine.adapter.supports_variadic_udfs:
        raise SqlCallsUnavailable(engine.engine)
    connection = engine.connection
    connection.create_function(flat, -1, lambda *args: None)
    return flat
