"""PL/SQL's JSON object types (12.2) -- JSON_ELEMENT_T, JSON_OBJECT_T,
JSON_ARRAY_T, JSON_SCALAR_T, JSON_KEY_LIST -- and 21c's JSON type in PL/SQL.

A value is a ``JsonElement`` holding the parsed document (dict, list or a
scalar).  As in Oracle, a ``get_object`` / ``get_array`` hands back the part
itself, not a copy: changing it changes the document it came from.

Checked against Oracle 26ai (tests/oracle_diff/modern_plsql.sql, 122_json_*):
member output order is insertion order, numbers are written without a
trailing .0, and a getter on a missing key or on the wrong kind returns NULL.
"""
from __future__ import annotations

import datetime
import json
from decimal import Decimal

from . import errors


class JsonElement:
    """A JSON document or a part of one."""

    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value

    @property
    def kind(self):
        v = self.value
        if isinstance(v, dict):
            return "object"
        if isinstance(v, list):
            return "array"
        if v is None:
            return "null"
        if isinstance(v, bool):
            return "boolean"
        if isinstance(v, Decimal):
            return "number"
        return "string"

    def __repr__(self):
        return "JsonElement(%s)" % serialize(self.value)


# -- text <-> value -------------------------------------------------------

def parse(text, want=None):
    """A JsonElement from JSON text; ORA-40587 when it is not the kind wanted."""
    if isinstance(text, JsonElement):
        element = text
    else:
        if text is None:
            return None
        try:
            element = JsonElement(json.loads(str(text), parse_float=Decimal, parse_int=Decimal))
        except ValueError as exc:
            raise errors.PlsqlError(-40441, "JSON syntax error: %s" % exc) from None
    if want is not None and element.kind != want:
        raise errors.PlsqlError(-40587, "invalid JSON type")
    return element


def _number(value):
    text = format(value.normalize(), "f") if value == value.to_integral_value() else format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def serialize(value):
    """Compact JSON text, as Oracle's to_string writes it."""
    if isinstance(value, JsonElement):
        value = value.value
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Decimal):
        return _number(value)
    if isinstance(value, (int, float)):
        return _number(Decimal(str(value)))
    if isinstance(value, dict):
        return "{" + ",".join("%s:%s" % (json.dumps(k, ensure_ascii=False), serialize(v))
                              for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(serialize(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def _from_plsql(value):
    """A PL/SQL value put into a document."""
    if isinstance(value, JsonElement):
        return value.value
    if isinstance(value, bool) or value is None or isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, datetime.datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%S")
    if isinstance(value, datetime.date):
        return value.strftime("%Y-%m-%d")
    return str(value)


def _scalar_text(value):
    if value is None or isinstance(value, (dict, list)):
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Decimal):
        return _number(value)
    return str(value)


def _scalar_number(value):
    if isinstance(value, bool) or value is None or isinstance(value, (dict, list)):
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _key_list(keys):
    from .types import CollectionType, StringType
    return CollectionType("JSON_KEY_LIST", "VARRAY", StringType(4000)).instantiate(list(keys))


# -- methods --------------------------------------------------------------

_PROCEDURES = {"PUT", "PUT_NULL", "APPEND", "APPEND_NULL", "REMOVE", "RENAME_KEY", "ON_ERROR"}


def call_method(element, name, args):
    """(result, True) for a method of a JSON element; (None, False) if it has
    no such method.  ``args`` are evaluated PL/SQL values."""
    name = name.upper()
    v = element.value
    kind = element.kind

    if name in ("IS_OBJECT", "IS_ARRAY", "IS_SCALAR", "IS_STRING", "IS_NUMBER", "IS_BOOLEAN",
                "IS_NULL", "IS_DATE", "IS_TIMESTAMP"):
        if name == "IS_SCALAR":
            return kind not in ("object", "array"), True
        if name in ("IS_DATE", "IS_TIMESTAMP"):
            return False, True
        return kind == name[3:].lower(), True
    if name in ("TO_STRING", "STRINGIFY", "TO_CLOB", "TO_JSON"):
        return serialize(v), True
    if name == "TO_NUMBER":
        return _scalar_number(v), True
    if name == "TO_BOOLEAN":
        return v if isinstance(v, bool) else None, True
    if name == "GET_SIZE":
        return Decimal(len(v)) if isinstance(v, (dict, list)) else Decimal(1), True
    if name == "CLONE":
        return JsonElement(json.loads(serialize(v), parse_float=Decimal, parse_int=Decimal)), True
    if name == "ON_ERROR":
        return None, True

    if kind == "object":
        def key(position=0):
            return None if len(args) <= position or args[position] is None else str(args[position])
        if name == "PUT":
            v[key()] = _from_plsql(args[1] if len(args) > 1 else None)
            return None, True
        if name == "PUT_NULL":
            v[key()] = None
            return None, True
        if name == "REMOVE":
            v.pop(key(), None)
            return None, True
        if name == "RENAME_KEY":
            old, new = key(0), key(1)
            if old in v:
                v[new] = v.pop(old)                       # to the end, as Oracle 26ai puts it
            return None, True
        if name == "HAS":
            return key() in v, True
        if name == "GET_KEYS":
            return _key_list(v.keys()), True
        if name == "GET_TYPE":
            k = key()
            return (_type_name(v[k]) if k in v else None), True
        if name.startswith("GET"):
            k = key()
            return _get(v.get(k) if k in v else _MISSING, name), True
        return None, False

    if kind == "array":
        def index(position=0):
            if len(args) <= position or args[position] is None:
                return None
            return int(Decimal(str(args[position])))
        if name == "APPEND":
            v.append(_from_plsql(args[0] if args else None))
            return None, True
        if name == "APPEND_NULL":
            v.append(None)
            return None, True
        if name == "PUT":
            i, value = index(), _from_plsql(args[1] if len(args) > 1 else None)
            overwrite = bool(args[2]) if len(args) > 2 and args[2] is not None else False
            if i is None:
                return None, True
            if overwrite and 0 <= i < len(v):
                v[i] = value
            else:
                v.insert(min(max(i, 0), len(v)), value)
            return None, True
        if name == "PUT_NULL":
            v.insert(min(max(index() or 0, 0), len(v)), None)
            return None, True
        if name == "REMOVE":
            i = index()
            if i is not None and 0 <= i < len(v):
                del v[i]
            return None, True
        if name == "GET_TYPE":
            i = index()
            return (_type_name(v[i]) if i is not None and 0 <= i < len(v) else None), True
        if name.startswith("GET"):
            i = index()
            return _get(v[i] if i is not None and 0 <= i < len(v) else _MISSING, name), True
        return None, False

    return None, False


_MISSING = object()


def _type_name(value):
    """GET_TYPE's answer: OBJECT, ARRAY, or SCALAR for anything else (null too)."""
    return "OBJECT" if isinstance(value, dict) else "ARRAY" if isinstance(value, list) else "SCALAR"


def _get(found, name):
    if found is _MISSING:
        return None
    if name == "GET":
        return JsonElement(found)
    if name in ("GET_STRING", "GET_CLOB"):
        return _scalar_text(found)
    if name == "GET_NUMBER":
        return _scalar_number(found)
    if name == "GET_BOOLEAN":
        return found if isinstance(found, bool) else None
    if name == "GET_OBJECT":
        return JsonElement(found) if isinstance(found, dict) else None
    if name == "GET_ARRAY":
        return JsonElement(found) if isinstance(found, list) else None
    if name in ("GET_DATE", "GET_TIMESTAMP"):
        if not isinstance(found, str):
            return None
        try:
            return datetime.datetime.fromisoformat(found.replace("Z", ""))
        except ValueError:
            return None
    return None


def is_procedure(name):
    return name.upper() in _PROCEDURES


# -- constructors, statics, builtins ---------------------------------------

_KINDS = {"JSON_OBJECT_T": "object", "JSON_ARRAY_T": "array", "JSON_ELEMENT_T": None,
          "JSON_SCALAR_T": None}


def construct(type_name, args):
    """JSON_OBJECT_T(), JSON_OBJECT_T(text or element), JSON_ARRAY_T(...)."""
    want = _KINDS[type_name]
    if not args:
        return JsonElement({} if want == "object" else [] if want == "array" else None)
    return parse(args[0], want)


def _register():
    from . import builtins as bi
    from . import packages

    for type_name in _KINDS:
        bi.BUILTINS[type_name] = (lambda t: lambda values: construct(t, values))(type_name)

        def static_parse(interp, args, _t=type_name):
            return parse(args[0] if args else None, _KINDS[_t])
        packages.supplied_function(type_name + ".PARSE")(static_parse)

    # 21c: the JSON type in PL/SQL -- JSON('...') and JSON_SERIALIZE(j)
    bi.BUILTINS["JSON"] = lambda values: parse(values[0]) if values else None

    def json_serialize(values):
        value = values[0] if values else None
        if value is None:
            return None
        return serialize(value if isinstance(value, JsonElement) else parse(value))
    bi.BUILTINS.setdefault("JSON_SERIALIZE", json_serialize)


_register()
