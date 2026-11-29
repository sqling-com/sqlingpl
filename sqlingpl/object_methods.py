"""Object types' methods: MEMBER and STATIC functions and procedures, and
user-defined constructors, from a CREATE TYPE BODY.

An object value is an ``ObjectValue`` -- a dict of its attributes that knows
its type, so ``p.len`` can find the method.  The type body is compiled like a
package's declarations: each method head is rewritten into a plain
FUNCTION/PROCEDURE whose name says what it is (``M$`` member, ``S$`` static,
``C$`` constructor), and ``RETURN SELF AS RESULT`` returns the type.  While a
member or constructor runs, SELF and the bare attribute names are variables in
the type's scope that read and write the object itself.

Not here: inheritance (UNDER, OVERRIDING dispatch), MAP/ORDER comparisons,
object columns in tables (object_types.py flattens those to plain columns).
"""
from __future__ import annotations

import contextlib
import re

from .scope import Scope, Variable

MEMBER, STATIC, CONSTRUCTOR = "M$", "S$", "C$"

_HEAD = re.compile(
    r"\b(?:(?:NOT\s+)?(?:OVERRIDING|FINAL|INSTANTIABLE)\s+)*"
    r"(MAP\s+MEMBER|ORDER\s+MEMBER|MEMBER|STATIC|CONSTRUCTOR)\s+(FUNCTION|PROCEDURE)\s+"
    r"(\"[^\"]+\"|[A-Za-z_][\w$#]*)", re.IGNORECASE)
_SELF_RESULT = re.compile(r"\bRETURN\s+SELF\s+AS\s+RESULT\b", re.IGNORECASE)
_BODY = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NON)?EDITIONABLE\s+)?TYPE\s+BODY\s+"
    r"(?:\"[^\"]+\"|[\w$#.]+)\s+(?:AS|IS)\b(?P<inner>.*)\bEND\b\s*(?:\"[^\"]+\"|[\w$#]+)?\s*;?\s*/?\s*$",
    re.IGNORECASE | re.DOTALL)


class ObjectValue(dict):
    """An object instance: its attributes, by upper-case name."""

    __slots__ = ("type_name",)

    def __init__(self, type_name, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.type_name = str(type_name).upper()

    def copy(self):
        """An object is a value: assigning one copies it, nested objects too."""
        return ObjectValue(self.type_name, {k: v.copy() if isinstance(v, ObjectValue) else v
                                            for k, v in self.items()})


def object_type(name):
    """The type of a variable of a schema object type: assignment copies."""
    from .types import AnyType

    class ObjectType(AnyType):
        def __init__(self):
            self.name = str(name).upper()

        def coerce(self, value, line=None):
            return value.copy() if isinstance(value, ObjectValue) else value

        def default(self):
            return None

    return ObjectType()


class _AttributeVariable(Variable):
    """An attribute of SELF, named bare inside a method."""

    __slots__ = ("_object", "_key")

    def __init__(self, obj, key, datatype):
        self._object, self._key = obj, key
        self.name, self.type, self.constant, self.not_null = key, datatype, False, False

    @property
    def value(self):
        return self._object.get(self._key)

    @value.setter
    def value(self, value):
        self._object[self._key] = value


class TypeMethods:
    """A compiled type body: its scope, where the methods are declared."""

    def __init__(self, type_name, scope, attributes):
        self.type_name = type_name
        self.scope = scope
        self.attributes = attributes          # [(NAME, PlsqlType)]

    def overloads(self, kind, name):
        return self.scope.subprograms.get(kind + str(name).upper().strip('"'), [])

    @contextlib.contextmanager
    def bound(self, obj):
        """SELF and its attributes visible to the methods, for one call."""
        saved = dict(self.scope.variables)
        if obj is not None:
            self.scope.variables["SELF"] = Variable("SELF", _any(), obj)
            for name, datatype in self.attributes:
                self.scope.variables[name] = _AttributeVariable(obj, name, datatype)
        try:
            yield
        finally:
            self.scope.variables.clear()
            self.scope.variables.update(saved)


def _any():
    from .types import AnyType
    return AnyType()


def plain_declarations(body_source, type_name):
    """The type body's methods as package-style declarations, or None."""
    found = _BODY.match(body_source or "")
    if not found:
        return None
    inner = _SELF_RESULT.sub("RETURN %s" % type_name, found.group("inner"))

    def head(match):
        kind = match.group(1).upper().split()[-1]
        prefix = {"MEMBER": MEMBER, "STATIC": STATIC, "CONSTRUCTOR": CONSTRUCTOR}[kind]
        return "%s %s%s" % (match.group(2).upper(), prefix, match.group(3).strip('"').upper())

    return _HEAD.sub(head, inner)


def compile_methods(interp, type_name, spec_source, body_source):
    """TypeMethods for a type with a body, or None."""
    from . import object_types
    from .ast_nodes import Block
    from .parser import Parser, parse
    text = plain_declarations(body_source, type_name)
    if text is None:
        return None
    program = parse("DECLARE %s BEGIN NULL; END;" % text, "<type body %s>" % type_name)
    block = next((x for x in program.items if isinstance(x, Block)), None)
    if block is None:
        return None
    for declaration in block.declarations:
        params = getattr(declaration, "params", None)
        if params and params[0].name.upper() == "SELF":
            del params[0]                     # SELF IN OUT t, written out: it is bound, not passed
    scope = Scope(parent=interp.globals, kind="package", label=type_name)
    interp.process_declarations(block.declarations, scope)
    attributes = []
    for name, written in object_types.attributes(spec_source) or []:
        try:
            datatype = interp.resolve_type(Parser(written, "<attribute>").parse_datatype(), scope)
        except Exception:
            datatype = _any()
        attributes.append((name.upper(), datatype))
    return TypeMethods(type_name, scope, attributes)


def fitting(overloads, count):
    """The overloads whose parameters take ``count`` arguments."""
    return [s for s in overloads
            if sum(1 for p in s.params if p.default is None) <= count <= len(s.params)]
