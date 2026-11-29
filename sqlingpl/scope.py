"""Lexical scoping.

Every PL/SQL block, subprogram body, and package instance gets a ``Scope``.
Lookups walk the parent chain; declarations always land in the innermost scope,
which is what gives PL/SQL its inner-declaration-hides-outer behaviour.

Five separate namespaces are kept because PL/SQL genuinely separates them: a
cursor, an exception, a type, a subprogram, and a variable may all be called
``x`` in the same block without conflict.
"""

from __future__ import annotations

from . import errors


class Variable:
    """A declared variable slot.

    ``constant`` blocks assignment.  ``not_null`` rejects NULL on assignment,
    matching ``v NUMBER NOT NULL := 0``.
    """

    __slots__ = ("name", "type", "value", "constant", "not_null")

    def __init__(self, name, datatype, value=None, constant=False, not_null=False):
        self.name = name
        self.type = datatype
        self.value = value
        self.constant = constant
        self.not_null = not_null

    def assign(self, value, line=None):
        if self.constant:
            raise errors.PlsqlError(
                -6550, "PLS-00363: expression '%s' cannot be used as an assignment target"
                % self.name, line=line)
        coerced = self.type.coerce(value, line)
        if coerced is None and self.not_null:
            raise errors.value_error(
                "cannot assign NULL to NOT NULL variable '%s'" % self.name, line)
        self.value = coerced

    def __repr__(self):
        return "Variable(%s=%r)" % (self.name, self.value)


class ExceptionDef:
    """A user-declared exception.

    Handlers match on object identity, not name, so two blocks each declaring
    ``e_bad`` raise and catch genuinely distinct conditions.  ``error_code``
    is set by ``PRAGMA EXCEPTION_INIT`` and lets a database error map onto it.
    """

    __slots__ = ("name", "error_code")

    def __init__(self, name, error_code=None):
        self.name = name
        self.error_code = error_code

    def raise_it(self, line=None):
        return errors.UserDefinedError(
            id(self), self.name, self.error_code,
            None if self.error_code is None else "User-Defined Exception")

    def __repr__(self):
        return "ExceptionDef(%s)" % self.name


class CursorDef:
    """A declared cursor: its query text plus its formal parameters."""

    __slots__ = ("name", "params", "query", "return_type")

    def __init__(self, name, params, query, return_type=None):
        self.name = name
        self.params = params
        self.query = query
        self.return_type = return_type


class Scope:
    def __init__(self, parent=None, label=None, kind="block"):
        self.parent = parent
        self.label = label.upper() if label else None
        self.kind = kind                  # block | subprogram | package | global
        self.variables = {}
        self.types = {}
        self.exceptions = {}
        self.cursors = {}
        self.subprograms = {}             # UPPER -> [SubprogramDecl, ...] (overloads)

    # -- declaration -------------------------------------------------------

    def declare_variable(self, name, datatype, value=None, constant=False, not_null=False):
        variable = Variable(name, datatype, value, constant, not_null)
        self.variables[name.upper()] = variable
        return variable

    def declare_type(self, name, datatype):
        self.types[name.upper()] = datatype
        return datatype

    def declare_exception(self, name):
        definition = ExceptionDef(name)
        self.exceptions[name.upper()] = definition
        return definition

    def declare_cursor(self, name, params, query, return_type=None):
        definition = CursorDef(name, params, query, return_type)
        self.cursors[name.upper()] = definition
        return definition

    def declare_subprogram(self, decl):
        key = decl.name.upper()
        overloads = self.subprograms.setdefault(key, [])
        # A body replaces its own earlier forward declaration rather than
        # registering as a second overload with the same signature.
        for i, existing in enumerate(overloads):
            if len(existing.params) == len(decl.params) and existing.body is None:
                # the spec's ACCESSIBLE BY binds the body's version too
                spec = getattr(existing, "decl", existing)
                body = getattr(decl, "decl", decl)
                if getattr(spec, "accessible_by", None) and not getattr(body, "accessible_by", None):
                    try:
                        body.accessible_by = spec.accessible_by
                    except AttributeError:
                        pass
                overloads[i] = decl
                return decl
        overloads.append(decl)
        return decl

    # -- lookup ------------------------------------------------------------

    def _walk(self, attribute, name):
        key = name.upper()
        scope = self
        while scope is not None:
            found = getattr(scope, attribute).get(key)
            if found is not None:
                return found
            scope = scope.parent
        return None

    def lookup_variable(self, name):
        return self._walk("variables", name)

    def lookup_type(self, name):
        return self._walk("types", name)

    def lookup_exception(self, name):
        return self._walk("exceptions", name)

    def lookup_cursor(self, name):
        return self._walk("cursors", name)

    def lookup_subprograms(self, name):
        """Collect overloads, innermost first, so inner declarations win."""
        key = name.upper()
        result = []
        scope = self
        while scope is not None:
            result.extend(scope.subprograms.get(key, ()))
            scope = scope.parent
        return result

    def find_loop_label(self, label):
        key = label.upper()
        scope = self
        while scope is not None:
            if scope.label == key:
                return scope
            scope = scope.parent
        return None

    def root(self):
        scope = self
        while scope.parent is not None:
            scope = scope.parent
        return scope

    def __repr__(self):
        return "Scope(%s, vars=%s)" % (self.kind, list(self.variables))
