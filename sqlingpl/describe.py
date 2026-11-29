"""``DESCRIBE`` and ``INFO``.

``DESCRIBE`` in Oracle is not only for tables: pointed at a procedure,
function or package it lists the *parameters*, which is the fastest way to
recall how to call something.  That matters more here than in SQL*Plus,
because stored program units live in the database file and a session may be
looking at code it did not write.

``INFO`` is SQLcl's richer form -- the same column list plus the table's
constraints and indexes.
"""

from __future__ import annotations

from . import errors


def describe(interpreter, name, verbose=False):
    """Describe a table, view, or stored program unit."""
    kind = interpreter.engine.object_kind(name)
    if kind is not None:
        _describe_table(interpreter, name, kind, verbose)
        return

    if _describe_program_unit(interpreter, name, verbose):
        return

    raise errors.PlsqlError(
        -4043, "object %s does not exist" % name.upper())


# ---------------------------------------------------------------------------
# Tables and views
# ---------------------------------------------------------------------------

def _describe_table(interpreter, name, kind, verbose):
    columns = interpreter.engine.table_description(name)
    if not columns:
        raise errors.PlsqlError(
            -4043, "object %s does not exist" % name.upper())

    comments = interpreter.catalog.comments_for(name)
    table_comment = comments.get("")
    if table_comment:
        interpreter.report("%s %s -- %s" % (kind, name.upper(), table_comment))
    else:
        interpreter.report("%s %s" % (kind, name.upper()))

    rows = [(column["name"],
             "" if column["nullable"] else "NOT NULL",
             _type_of(column))
            for column in columns]
    headings = ["Name", "Null?", "Type"]
    # The Comments column appears only when something has been said, so a
    # table without comments describes exactly as it always did.
    if any(comments.get(column["name"].upper()) for column in columns):
        headings.append("Comments")
        rows = [row + (comments.get(column["name"].upper()) or "",)
                for row, column in zip(rows, columns)]
    interpreter.print_grid(headings, rows, footer=False, use_format=False)

    if not verbose:
        return

    constraints = interpreter.engine.table_constraints(name)
    if constraints:
        interpreter.report("")
        interpreter.print_grid(["Constraint", "Columns"], constraints,
                               footer=False, use_format=False)

    # An index backing a constraint is already covered above; listing it again
    # is noise, so only the standalone ones are shown.
    covered = {detail for _kind, detail in constraints}
    indexes = [(index, "UNIQUE" if unique else "", columns)
               for index, unique, columns in interpreter.engine.table_indexes(name)
               if columns not in covered]
    if indexes:
        interpreter.report("")
        interpreter.print_grid(["Index", "Unique", "Columns"], indexes,
                               footer=False, use_format=False)


def _type_of(column):
    """The column's type, with its default appended when it has one."""
    declared = column["type"] or "UNKNOWN"
    if column["default"] is not None:
        return "%s DEFAULT %s" % (declared, column["default"])
    return declared


# ---------------------------------------------------------------------------
# Stored program units
# ---------------------------------------------------------------------------

def _describe_program_unit(interpreter, name, verbose):
    """Describe a procedure, function or package.  False if there is none."""
    package = interpreter.get_package(name, required=False)
    if package is not None:
        _describe_package(interpreter, package, verbose)
        return True

    overloads = (interpreter.globals.lookup_subprograms(name)
                 or interpreter.load_stored_subprogram(name))
    if not overloads:
        return False
    for subprogram in overloads:
        _describe_subprogram(interpreter, subprogram)
    return True


def _describe_package(interpreter, package, verbose):
    interpreter.report("PACKAGE %s" % package.name)

    variables = [(v.name.upper(), getattr(v.type, "name", "ANY"))
                 for key, v in package.scope.variables.items()
                 if not key.startswith("\x00")]
    if variables and verbose:
        interpreter.print_grid(["Variable", "Type"], variables,
                               footer=False, use_format=False)
        interpreter.report("")

    members = [s for overloads in package.scope.subprograms.values()
               for s in overloads]
    if not members:
        interpreter.report("(no subprograms)")
        return
    for subprogram in sorted(members, key=lambda s: s.name.upper()):
        _describe_subprogram(interpreter, subprogram, qualifier=package.name)


def _describe_subprogram(interpreter, subprogram, qualifier=None):
    label = subprogram.name.upper()
    if qualifier:
        label = "%s.%s" % (qualifier, label)
    kind = "FUNCTION" if subprogram.is_function else "PROCEDURE"

    heading = "%s %s" % (kind, label)
    if subprogram.is_function:
        heading += " RETURN %s" % _datatype_name(subprogram.decl.return_type)
    interpreter.report(heading)

    if not subprogram.params:
        interpreter.report("  (no arguments)")
        return

    rows = [(param.name.upper(),
             _datatype_name(param.datatype),
             param.mode,
             "DEFAULT" if param.default is not None else "")
            for param in subprogram.params]
    interpreter.print_grid(["Argument", "Type", "In/Out", "Optional?"], rows,
                           footer=False, use_format=False)


def _datatype_name(node):
    """A readable name for a parsed datatype node."""
    if node is None:
        return "ANY"
    kind = type(node).__name__
    if kind == "ScalarType":
        if node.precision is not None and node.scale is not None:
            return "%s(%d,%d)" % (node.name.upper(), node.precision, node.scale)
        if node.precision is not None:
            return "%s(%d)" % (node.name.upper(), node.precision)
        return node.name.upper()
    if kind == "AnchoredType":
        return "%s%%%s" % (".".join(node.parts).upper(), node.kind)
    if kind == "NamedType":
        return ".".join(node.parts).upper()
    return "ANY"
