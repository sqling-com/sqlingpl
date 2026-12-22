"""The PL/SQL type system: datatypes, coercion, and composite values.

Runtime representation of each PL/SQL type:

    NULL                    Python ``None`` (for every type)
    NUMBER / FLOAT / REAL   ``decimal.Decimal`` -- Oracle's NUMBER is decimal,
                            not binary, so 0.1 + 0.2 must equal 0.3 exactly
    PLS_INTEGER / INTEGER   Python ``int``
    VARCHAR2 / CHAR / CLOB  ``str``
    DATE / TIMESTAMP        ``datetime.datetime``
    BOOLEAN                 ``bool``
    RECORD                  ``RecordValue``
    collections             ``AssocArray`` / ``NestedTable`` / ``VarrayValue``
    REF CURSOR              ``CursorValue`` (defined in cursors.py)

NULL is ``None`` everywhere, which is what makes three-valued logic fall out
naturally: any operation given ``None`` returns ``None`` unless it is one of
the handful that explicitly says otherwise (IS NULL, NVL, concatenation).
"""

from __future__ import annotations

import datetime
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_UP

from . import errors

# Oracle's NUMBER carries 38 significant digits. Python's default decimal
# context carries 28, and every arithmetic result was quietly rounded to it:
# MONTHS_BETWEEN came back 1.483870967741935483870967742 where Oracle says
# 1.48387096774193548387096774193548387097, and a multiplication of two long
# numbers lost its tail the same way.
#
# A context of our own rather than decimal.getcontext().prec = 38, because
# this runs inside other people's processes -- formsrt, the browser sandbox --
# and mutating the global context would silently change the arithmetic of the
# program that embedded us. Context methods take their precision from the
# context they are called on, so the width applies exactly where we do the sum
# and nowhere else.
ORACLE_DIGITS = 38
ORACLE_NUMBER = Context(prec=ORACLE_DIGITS, rounding=ROUND_HALF_UP)

# Ranges enforced on the integer subtypes.
_INT_RANGES = {
    "PLS_INTEGER": (-2147483648, 2147483647),
    "BINARY_INTEGER": (-2147483648, 2147483647),
    "SIMPLE_INTEGER": (-2147483648, 2147483647),
    "NATURAL": (0, 2147483647),
    "NATURALN": (0, 2147483647),
    "POSITIVE": (1, 2147483647),
    "POSITIVEN": (1, 2147483647),
    "SIGNTYPE": (-1, 1),
}

_STRING_TYPES = {
    "VARCHAR2", "VARCHAR", "NVARCHAR2", "CHAR", "NCHAR", "STRING",
    "CLOB", "NCLOB", "LONG", "ROWID", "UROWID", "RAW", "BLOB", "BFILE",
}

# The binary members of _STRING_TYPES: their values are bytes, not text.
_BINARY_TYPES = {"RAW", "BLOB", "BFILE", "LONG RAW"}

_NUMBER_TYPES = {
    "NUMBER", "NUMERIC", "DEC", "DECIMAL", "FLOAT", "REAL",
    "DOUBLE PRECISION", "BINARY_FLOAT", "BINARY_DOUBLE",
}

_INTEGER_TYPES = set(_INT_RANGES) | {"INTEGER", "INT", "SMALLINT"}

_DATE_TYPES = {"DATE", "TIMESTAMP", "TIMESTAMP WITH TIME ZONE",
               "TIMESTAMP WITH LOCAL TIME ZONE"}


# ===========================================================================
# Numeric helpers
# ===========================================================================

def to_decimal(value, line=None):
    """Coerce to Decimal, raising the condition Oracle would raise.

    A non-numeric string gives INVALID_NUMBER; everything else that cannot be
    converted gives VALUE_ERROR.
    """
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        # BOOLEAN is not implicitly numeric in PL/SQL.
        raise errors.value_error("cannot convert BOOLEAN to NUMBER", line)
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(repr(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return Decimal(text)
        except InvalidOperation:
            raise errors.invalid_number(repr(value), line) from None
    if isinstance(value, datetime.datetime):
        raise errors.value_error("cannot convert DATE to NUMBER", line)
    raise errors.value_error("cannot convert %s to NUMBER" % type(value).__name__, line)


def normalize_number(value):
    """Strip meaningless trailing zeros without switching to E notation.

    ``Decimal.normalize()`` turns 100 into 1E+2, which is not how Oracle
    displays numbers, so the exponent is folded back in afterwards.

    Both steps are done in ORACLE_NUMBER. Called with no context they use the
    global one, 28 digits wide, which rounded every result back down again --
    so the arithmetic was computed to Oracle's 38 digits and then quietly
    trimmed here, which looked exactly like the arithmetic being wrong.
    """
    if not isinstance(value, Decimal):
        return value
    if value == 0:
        return Decimal(0)
    if not value.is_finite():
        return value
    normalized = value.normalize(ORACLE_NUMBER)
    sign, digits, exponent = normalized.as_tuple()
    if exponent > 0:
        # Folded by re-reading the plain rendering rather than by quantize:
        # 38 significant digits with a positive exponent needs more than 38
        # to write out in full, so quantize refuses the one case it exists
        # for. Decimal() takes no context, so this neither rounds nor traps.
        normalized = Decimal(format(normalized, "f"))
    return normalized


def date_text(value):
    """A DATE as SQLite stores it: ``YYYY-MM-DD`` at midnight, else with its
    time (``YYYY-MM-DD HH:MM:SS``).

    One spelling for one date, so DATE '2025-01-01', TO_DATE('2025-01-01',
    'YYYY-MM-DD') and TRUNC(SYSDATE) compare equal as text, and text order
    is date order: 2025-01-01 < 2025-01-01 10:30:00 < 2025-01-02.  A DATE
    literal has always been stored date-only, so bundles keep their values.
    """
    if value.hour or value.minute or value.second:
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return value.strftime("%Y-%m-%d")


def float_decimal(value):
    """A float as the decimal it stands for: its first 15 significant digits.

    SQLite keeps a NUMBER that is not whole as a binary double, so 27551.445
    (a sum of prices) comes back as 27551.444999999996, and every rounding to
    the cent after that -- ROUND(x, 2), TO_CHAR(x, '999G990D99'), a report's
    total -- took .44 where Oracle, whose NUMBER is decimal, takes .45.  A
    double holds 15 significant decimal digits faithfully; what lies past them
    is the binary representation's noise, and is dropped.
    """
    text = format(value, ".15g")
    if "e" not in text and "." in text:
        text = text.rstrip("0").rstrip(".")
    return Decimal(text)


def number_to_string(value):
    """Render a number the way Oracle's default TO_CHAR does."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        value = normalize_number(value)
        text = format(value, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        # The leading zero is kept: "0.5", not Oracle's own ".5". This is a
        # deliberate departure -- SQL*Plus drops it and so did this, but a
        # bare ".33333" reads as punctuation in the middle of a line of
        # output, and every other tool a reader has in front of them writes
        # the zero. Nothing else about the number changes.
        return text or "0"
    return str(value)


def is_number(value):
    return isinstance(value, (int, Decimal)) and not isinstance(value, bool)


# ===========================================================================
# Datatypes
# ===========================================================================

class PlsqlType:
    """Base class.  ``coerce`` is the single place assignment rules are applied."""

    name = "ANY"
    is_composite = False

    def coerce(self, value, line=None):
        return value

    def default(self):
        return None

    def __repr__(self):
        return "<%s %s>" % (type(self).__name__, self.name)


class AnyType(PlsqlType):
    """An unconstrained slot: cursor-loop record fields, dynamic results."""
    name = "ANY"


class HostConstant(str):
    """A named constant a host application defines, by name rather than value.

    Oracle Forms' property constants -- ENABLED, NAVIGABLE, PROPERTY_TRUE --
    are NUMBERs in Forms, and modules store them in NUMBER variables and
    tables (``prop_tab(1) := navigable;`` then
    ``SET_ITEM_PROPERTY(item, prop_tab(i), v)``).  A host that identifies
    its constants by name passes this instead: it is the name as text, and
    a NUMBER or integer slot keeps it as it is rather than parsing it
    (ORA-01722).  Nothing does arithmetic on one; it is stored, compared and
    handed back to the host.
    """
    __slots__ = ()


class NumberType(PlsqlType):
    def __init__(self, precision=None, scale=None, name="NUMBER"):
        self.precision = precision
        self.scale = scale
        self.name = name

    def coerce(self, value, line=None):
        if value is None:
            return None
        if isinstance(value, HostConstant):
            return value
        result = to_decimal(value, line)
        if self.scale is not None:
            try:
                result = result.quantize(Decimal(1).scaleb(-self.scale),
                                         rounding=ROUND_HALF_UP)
            except InvalidOperation:
                raise errors.value_error("number precision too large", line) from None
        if self.precision is not None:
            digits = len(result.as_tuple().digits)
            exponent = result.as_tuple().exponent
            # Integral digit count must fit in precision - scale.
            integral = digits + exponent
            allowed = self.precision - (self.scale or 0)
            if integral > allowed:
                raise errors.value_error("number precision too large", line)
        return normalize_number(result)


class IntegerType(PlsqlType):
    def __init__(self, name="PLS_INTEGER"):
        self.name = name
        self.low, self.high = _INT_RANGES.get(name, (None, None))

    def coerce(self, value, line=None):
        if value is None:
            return None
        if isinstance(value, HostConstant):
            return value
        decimal_value = to_decimal(value, line)
        result = int(decimal_value.quantize(Decimal(1), rounding=ROUND_HALF_UP))
        if self.low is not None and not (self.low <= result <= self.high):
            # SIMPLE_INTEGER is PLS_INTEGER without the overflow checking --
            # that is the whole reason to reach for it -- so it wraps where
            # the others raise. One past the maximum is the minimum.
            if self.name == "SIMPLE_INTEGER":
                span = self.high - self.low + 1
                return (result - self.low) % span + self.low
            raise errors.value_error("%s value out of range" % self.name, line)
        return result


class StringType(PlsqlType):
    """VARCHAR2/CHAR and friends.

    ``blank_pad`` distinguishes CHAR (fixed width, space-padded) from VARCHAR2.
    Assigning past ``length`` raises VALUE_ERROR, as it does in PL/SQL -- note
    this differs from SQL, which raises a different error on INSERT.
    """

    def __init__(self, length=None, name="VARCHAR2", blank_pad=False):
        self.length = length
        self.name = name
        self.blank_pad = blank_pad

    def coerce(self, value, line=None):
        if value is None:
            return None
        if self.name.upper() == "BFILE" and isinstance(value, str):
            # the file BFILENAME named, or the DIRECTORY/file text a column holds
            from .bfile import as_bfile
            return as_bfile(value)
        if isinstance(value, (bytes, bytearray, memoryview)):
            # Binary data.  A BLOB / RAW / BFILE keeps the bytes -- str() of
            # them made the text "b'...'" and every uploaded file a string;
            # a character type takes them as Oracle's implicit RAW-to-VARCHAR2
            # does, in hex.
            if self.name.upper() in _BINARY_TYPES:
                return bytes(value) or None
            value = bytes(value).hex().upper()
        if isinstance(value, str):
            if value == "":
                return None          # a zero-length VARCHAR2 is NULL in Oracle
            text = value
        elif isinstance(value, bool):
            raise errors.value_error("cannot convert BOOLEAN to %s" % self.name, line)
        elif isinstance(value, datetime.datetime):
            text = format_date_default(value)
        elif isinstance(value, datetime.date):
            text = format_date_default(datetime.datetime.combine(value, datetime.time()))
        elif is_number(value):
            text = number_to_string(value)
        else:
            text = str(value)
        if self.length is not None:
            if len(text) > self.length:
                raise errors.value_error(
                    "character string buffer too small (%d > %d)" % (len(text), self.length),
                    line,
                )
            if self.blank_pad:
                text = text.ljust(self.length)
        return text


class BooleanType(PlsqlType):
    name = "BOOLEAN"

    def coerce(self, value, line=None):
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        # A BOOLEAN column (23ai) read back from SQLite or MariaDB, which store
        # TRUE and FALSE as 1 and 0. Only those two: any other number is still
        # an error. (It also lets b := 1 through, which Oracle refuses when it
        # compiles -- the price of not knowing here where a value came from.)
        if isinstance(value, (int, Decimal)) and value in (0, 1):
            return value == 1
        raise errors.value_error("cannot convert %s to BOOLEAN" % type(value).__name__, line)


class DateType(PlsqlType):
    def __init__(self, name="DATE", precision=None):
        self.name = name
        self.precision = precision
        self.truncate_time = (name == "DATE" and False)   # Oracle DATE keeps time

    def coerce(self, value, line=None):
        if value is None:
            return None
        if isinstance(value, datetime.datetime):
            return value
        if isinstance(value, datetime.date):
            return datetime.datetime.combine(value, datetime.time())
        if isinstance(value, str):
            parsed = parse_date_default(value)
            if parsed is None:
                raise errors.value_error("not a valid date: %r" % value, line)
            return parsed
        raise errors.value_error("cannot convert %s to DATE" % type(value).__name__, line)


class RecordType(PlsqlType):
    """A ``TYPE ... IS RECORD`` declaration, or a %ROWTYPE."""

    is_composite = True

    def __init__(self, name, fields):
        self.name = name
        # Ordered: FETCH binds columns to fields positionally.
        self.fields = list(fields)                       # [(name, PlsqlType, default)]
        self.index = {f[0].upper(): i for i, f in enumerate(self.fields)}

    def field_names(self):
        return [f[0] for f in self.fields]

    def coerce(self, value, line=None):
        if value is None:
            return None
        if isinstance(value, RecordValue):
            # Composites assign by value in PL/SQL: after "a := b", writing to
            # a field of "a" must not disturb "b".
            return value.copy()
        raise errors.predefined("ROWTYPE_MISMATCH", line=line)

    def default(self):
        return RecordValue(self)

    def instantiate(self):
        return RecordValue(self)


class CollectionType(PlsqlType):
    """Associative array, nested table, or VARRAY.

    ``kind`` is 'ASSOC', 'TABLE', or 'VARRAY'.  The distinction matters for
    initialization: an associative array starts usable and empty, while a
    nested table or VARRAY starts atomically NULL until a constructor runs.
    """

    is_composite = True

    def __init__(self, name, kind, element_type, index_type=None, limit=None):
        self.name = name
        self.kind = kind
        self.element_type = element_type or AnyType()
        self.index_type = index_type
        self.limit = limit

    def coerce(self, value, line=None):
        if value is None:
            return None
        if isinstance(value, CollectionValue):
            return value.copy()          # assigned by value, like records
        raise errors.value_error("cannot assign %s to collection" % type(value).__name__, line)

    def default(self):
        # Only associative arrays are usable without an explicit constructor.
        return AssocArray(self) if self.kind == "ASSOC" else None

    def instantiate(self, items=()):
        if self.kind == "ASSOC":
            collection = AssocArray(self)
            for i, item in enumerate(items, start=1):
                collection.set(i, item)
            return collection
        if self.kind == "VARRAY":
            return VarrayValue(self, items)
        return NestedTable(self, items)


class RefCursorType(PlsqlType):
    def __init__(self, name="SYS_REFCURSOR", return_type=None):
        self.name = name
        self.return_type = return_type

    def coerce(self, value, line=None):
        return value


# ---------------------------------------------------------------------------
# Building a type from a parsed name
# ---------------------------------------------------------------------------

def scalar_type(name, precision=None, scale=None):
    """Map a scalar type name from source onto a PlsqlType instance."""
    upper = name.upper()
    if upper in _INTEGER_TYPES:
        if upper in _INT_RANGES:
            return IntegerType(upper)
        return IntegerType("INTEGER") if upper != "INTEGER" else IntegerType("INTEGER")
    if upper in _NUMBER_TYPES:
        if upper in ("FLOAT", "REAL", "BINARY_FLOAT", "BINARY_DOUBLE", "DOUBLE PRECISION"):
            return NumberType(name=upper)
        return NumberType(precision, scale, name=upper)
    if upper in _STRING_TYPES:
        blank_pad = upper in ("CHAR", "NCHAR")
        length = precision
        if length is None and blank_pad:
            length = 1                      # bare CHAR means CHAR(1)
        return StringType(length, name=upper, blank_pad=blank_pad)
    if upper == "BOOLEAN":
        return BooleanType()
    if upper in _DATE_TYPES:
        return DateType(upper, precision)
    if upper in ("SYS_REFCURSOR", "REF CURSOR"):
        return RefCursorType()
    # Unknown scalar name: stay permissive rather than reject valid Oracle types
    # this implementation has not modelled yet.
    return AnyType()


# ===========================================================================
# Composite values
# ===========================================================================

class RecordValue:
    """An instance of a RECORD or %ROWTYPE.

    Field access is case-insensitive, matching identifier rules.
    """

    __slots__ = ("type", "values")

    def __init__(self, record_type, values=None):
        self.type = record_type
        if values is None:
            self.values = [t.default() if hasattr(t, "default") else None
                           for _, t, _ in record_type.fields]
            for i, (_, _, default) in enumerate(record_type.fields):
                if default is not None:
                    self.values[i] = default
        else:
            self.values = list(values)

    def _slot(self, name, line=None):
        index = self.type.index.get(name.upper())
        if index is None:
            raise errors.PlsqlError(
                -302, "component '%s' must be declared" % name.upper(), line=line)
        return index

    def get(self, name, line=None):
        return self.values[self._slot(name, line)]

    def set(self, name, value, line=None):
        index = self._slot(name, line)
        field_type = self.type.fields[index][1]
        self.values[index] = field_type.coerce(value, line)

    def as_dict(self):
        return {name: value for (name, _, _), value in zip(self.type.fields, self.values)}

    def copy(self):
        return RecordValue(self.type, list(self.values))

    def __eq__(self, other):
        return (isinstance(other, RecordValue)
                and self.type is other.type
                and self.values == other.values)

    def __repr__(self):
        return "RecordValue(%s)" % self.as_dict()


class CollectionValue:
    """Shared behaviour for the three collection flavours.

    Subclasses differ only in how subscripts are validated and ordered, so all
    the method semantics (COUNT/FIRST/NEXT/DELETE/...) live here.
    """

    def __init__(self, collection_type):
        self.type = collection_type
        self.data = {}

    # -- element access --

    def _check_key(self, key, line=None):
        return key

    def get(self, key, line=None):
        key = self._check_key(key, line)
        if key not in self.data:
            raise errors.predefined("NO_DATA_FOUND", line=line)
        return self.data[key]

    def set(self, key, value, line=None):
        key = self._check_key(key, line)
        self.data[key] = self.type.element_type.coerce(value, line)

    # -- collection methods --

    def count(self):
        return len(self.data)

    def first(self):
        return min(self.keys()) if self.data else None

    def last(self):
        return max(self.keys()) if self.data else None

    def keys(self):
        return sorted(self.data.keys(), key=_sort_key)

    def next_key(self, key):
        for candidate in self.keys():
            if _sort_key(candidate) > _sort_key(key):
                return candidate
        return None

    def prior_key(self, key):
        previous = None
        for candidate in self.keys():
            if _sort_key(candidate) >= _sort_key(key):
                break
            previous = candidate
        return previous

    def exists(self, key):
        try:
            key = self._check_key(key)
        except errors.PlsqlError:
            return False
        return key in self.data

    def delete(self, key=None, upto=None):
        if key is None:
            self.data.clear()
            return
        if upto is None:
            self.data.pop(self._check_key(key), None)
            return
        low, high = _sort_key(key), _sort_key(upto)
        for candidate in list(self.data):
            if low <= _sort_key(candidate) <= high:
                del self.data[candidate]

    def extend(self, count=1, copy_from=None, line=None):
        raise errors.PlsqlError(
            -6550, "EXTEND applies only to nested tables and varrays", line=line)

    def trim(self, count=1, line=None):
        raise errors.PlsqlError(
            -6550, "TRIM applies only to nested tables and varrays", line=line)

    def limit(self):
        return None

    def copy(self):
        """A deep-enough copy: elements that are themselves composites are
        copied too, so nested structures stay independent."""
        clone = type(self).__new__(type(self))
        clone.type = self.type
        clone.data = {k: (v.copy() if isinstance(v, (RecordValue, CollectionValue))
                          else v)
                      for k, v in self.data.items()}
        if hasattr(self, "_high"):
            clone._high = self._high
        return clone

    def __repr__(self):
        return "%s(%d items)" % (type(self).__name__, len(self.data))


def _sort_key(key):
    """Order mixed int/str subscripts without TypeError."""
    return (0, key, "") if isinstance(key, int) else (1, 0, str(key))


class AssocArray(CollectionValue):
    """``TABLE OF t INDEX BY pls_integer | varchar2(n)``.

    Sparse, usable immediately, subscripts may be negative or string.
    """

    def _check_key(self, key, line=None):
        if isinstance(key, str) and self.type.index_type is not None \
                and isinstance(self.type.index_type, StringType):
            return key
        if isinstance(key, str):
            # An integer-indexed array given a string subscript: convert if it
            # looks numeric, otherwise it is a genuine type error.
            try:
                return int(to_decimal(key, line))
            except errors.PlsqlError:
                return key
        if key is None:
            raise errors.value_error("NULL collection subscript", line)
        if isinstance(key, Decimal):
            return int(key)
        return key


class _DenseCollection(CollectionValue):
    """Nested tables and VARRAYs: dense 1..COUNT, grown only via EXTEND."""

    __slots__ = ("_high",)

    def __init__(self, collection_type, items=()):
        super().__init__(collection_type)
        self._high = 0
        for item in items:
            self._high += 1
            self.data[self._high] = collection_type.element_type.coerce(item)

    def _check_key(self, key, line=None):
        if key is None:
            raise errors.value_error("NULL collection subscript", line)
        if isinstance(key, str):
            key = int(to_decimal(key, line))
        elif isinstance(key, Decimal):
            key = int(key)
        if key < 1:
            raise errors.predefined("SUBSCRIPT_OUTSIDE_LIMIT", line=line)
        if key > self._high:
            raise errors.predefined("SUBSCRIPT_BEYOND_COUNT", line=line)
        return key

    def extend(self, count=1, copy_from=None, line=None):
        # A new element of a RECORD collection is a record with null fields,
        # not a null: Oracle lets v.EXTEND be followed by v(v.LAST).id := 1.
        # Each element is its own value, a copy when EXTEND(n, i) names one.
        element = self.type.element_type
        source = None
        if copy_from is not None:
            source = self.data.get(self._check_key(copy_from, line))
        for _ in range(int(count)):
            if self.type.limit is not None and self._high >= self.type.limit:
                raise errors.predefined("SUBSCRIPT_OUTSIDE_LIMIT", line=line)
            self._high += 1
            if copy_from is not None:
                value = source.copy() if isinstance(source, (RecordValue, CollectionValue)) else source
            elif isinstance(element, RecordType):
                value = element.default()
            else:
                value = None
            self.data[self._high] = value

    def trim(self, count=1, line=None):
        for _ in range(int(count)):
            if self._high < 1:
                raise errors.predefined("SUBSCRIPT_BEYOND_COUNT", line=line)
            self.data.pop(self._high, None)
            self._high -= 1

    def limit(self):
        return self.type.limit


class NestedTable(_DenseCollection):
    pass


class VarrayValue(_DenseCollection):
    def delete(self, key=None, upto=None):
        if key is None:
            super().delete()
            self._high = 0
            return
        raise errors.PlsqlError(-6550, "cannot DELETE individual VARRAY elements")


# ===========================================================================
# Default date conversions
#
# Oracle's real default comes from NLS_DATE_FORMAT.  Here a date is written
# YYYY-MM-DD (formats.DEFAULT_DATE_FORMAT) and read back in any of the shapes
# below, Oracle's DD-MON-RR included.
# ===========================================================================

_MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
           "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

_DEFAULT_PARSE_FORMATS = [
    "%d-%b-%y", "%d-%b-%Y", "%d-%B-%y", "%d-%B-%Y",
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d",
    "%d/%m/%Y", "%m/%d/%Y", "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
]


def format_date_default(value):
    """Render a datetime for the grid and for VARCHAR2 coercion.

    ISO ``YYYY-MM-DD`` reads unambiguously across locales and sorts
    lexicographically; TO_CHAR without a mask gives the same shape
    (``formats.DEFAULT_DATE_FORMAT``).  A session that set NLS_DATE_FORMAT
    gets that instead, as in Oracle.
    """
    from . import formats
    nls = formats.nls_date_format()
    if nls:
        return formats.format_date(value, nls)
    return "%04d-%02d-%02d" % (value.year, value.month, value.day)


def parse_date_default(text):
    text = text.strip()
    from . import formats
    nls = formats.nls_date_format()
    if nls:
        # TO_DATE(text) and text -> DATE read the session's format first.
        parsed = formats.parse_masked_date(text, nls)
        if parsed is not None:
            return parsed
    for fmt in _DEFAULT_PARSE_FORMATS:
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


# ===========================================================================
# Display
# ===========================================================================

def to_display(value):
    """Render any runtime value for DBMS_OUTPUT or a result grid."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (Decimal, int)):
        return number_to_string(value)
    if isinstance(value, datetime.datetime):
        from . import formats
        if formats.nls_date_format():
            return format_date_default(value)       # exactly the session's format
        if (value.hour, value.minute, value.second) == (0, 0, 0):
            return format_date_default(value)
        return "%s %02d:%02d:%02d" % (format_date_default(value),
                                      value.hour, value.minute, value.second)
    if isinstance(value, datetime.date):
        return format_date_default(datetime.datetime.combine(value, datetime.time()))
    if isinstance(value, bytes):
        return value.hex().upper()
    if isinstance(value, dict) and hasattr(value, "type_name"):
        # An object, as SQL*Plus shows one: ADDR_T('Elm', 'Miami').
        return "%s(%s)" % (value.type_name, ", ".join(_object_part(v) for v in value.values()))
    return str(value)


def _object_part(value):
    if value is None:
        return "NULL"
    if isinstance(value, str):
        return "'%s'" % value.replace("'", "''")
    return to_display(value)


# ===========================================================================
# The Python boundary
#
# Used by the embedding API so a host application can pass ordinary Python
# values in and get predictable ones back, without knowing that NUMBER is a
# Decimal internally.
# ===========================================================================

def to_plsql(value):
    """Convert a Python value into its PL/SQL runtime representation.

    ``float`` becomes Decimal via ``repr`` rather than the binary value, so
    ``0.1`` arrives as exactly ``0.1`` -- passing it through ``Decimal(float)``
    would import the floating-point error the Decimal model exists to avoid.
    """
    if value is None or isinstance(value, (str, bool, Decimal,
                                           datetime.datetime)):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(repr(value))
    if isinstance(value, datetime.date):
        return datetime.datetime.combine(value, datetime.time())
    if isinstance(value, (list, tuple)):
        raise errors.value_error(
            "pass a collection by building it in PL/SQL; a Python %s has no "
            "declared element type" % type(value).__name__)
    if isinstance(value, dict):
        raise errors.value_error(
            "pass a record by building it in PL/SQL; a Python dict has no "
            "declared field types")
    return str(value)


def infer_type(value):
    """Pick a PL/SQL type for a value that was never declared."""
    if isinstance(value, bool):
        return BooleanType()
    if isinstance(value, Decimal):
        return NumberType()
    if isinstance(value, int):
        return IntegerType("PLS_INTEGER")
    if isinstance(value, str):
        return StringType(None, name="VARCHAR2")
    if isinstance(value, datetime.datetime):
        return DateType("DATE")
    return AnyType()
