"""Oracle-compatible SQL functions, installed into SQLite and DuckDB.

Neither engine has NVL, DECODE, TO_CHAR with an Oracle format model, SYSDATE,
or DUAL.  Without them, ordinary PL/SQL like
``SELECT TO_CHAR(SYSDATE,'MM/DD/YYYY') FROM dual`` fails in the SQL layer even
though the PL/SQL layer understands it perfectly.

The implementations below are shared; only registration differs, because the
two engines expose very different extension APIs:

**SQLite** takes one Python callable per (name, arity).  Optional parameters are
handled by registering the same function once per arity.

**DuckDB** is fussier.  A name can be registered only once -- no overloading --
but ``parameters=None`` with ``*args`` yields a genuinely variadic function,
which covers the optional-argument cases.  Against its *own* functions it does
overload, by argument type, which is how ROUND and TRUNC learn about dates
without losing their numbers.  Its return type is fixed at
registration, so a type-polymorphic function like NVL (which must return
whatever it was given) cannot be a UDF at all; those are installed as SQL
macros instead, which also means they work with no Python dependency.  DuckDB's
Python UDF machinery requires numpy, so when numpy is absent the macros still
install and the UDFs are skipped -- see ``register_duckdb_functions``.

Everything here works on the *engine's* value domain (None / int / float / str /
Decimal / datetime), not the PL/SQL domain: these run inside the database,
before values are converted back.
"""

from __future__ import annotations

import datetime
import math
import re
import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, ROUND_DOWN

from . import formats
from .builtins import soundex as _soundex_impl

# SQLite has no notion of an "any number of arguments" UDF, so functions with
# optional parameters are registered once per arity.
# Variadic functions register at arity -1: any number of arguments.  A fixed
# range (1..6, as these were) failed the moment a statement passed more --
# LEDGER's CTH_DISB_SUM_CLEAR_V joins ten columns with ||, which the rewrite
# makes CONCAT(a, ..., j), and on SQLite 3.39 (Pyodide, the Workbench) that
# was "wrong number of arguments to function concat".
ANY = (-1,)


# SQLite only allows deterministic functions in a generated column, an index
# expression, or a partial index WHERE clause.  Everything here is a pure
# function of its arguments except these, which read the clock or the session.
_NON_DETERMINISTIC = frozenset(
    ("SYSDATE", "SYSTIMESTAMP", "CURRENT_DATE", "SYS_GUID", "USER", "SYS_CONTEXT")
)


from .types import date_text

def register_sqlite_functions(connection):
    # Oracle's LIKE is case-sensitive; SQLite's ignores the case of ASCII
    # letters unless told otherwise.  A Forms query for Bev% found BEVERLY.
    # Postgres and DuckDB already match Oracle.  (Case-insensitive search is
    # asked for with UPPER() on both sides, as it is on Oracle.)
    try:
        connection.execute("PRAGMA case_sensitive_like = ON")
    except sqlite3.Error:
        pass
    for name, arities, func in _FUNCTIONS:
        for arity in arities:
            wrapped = _wrap(func, arity)
            if name in _NON_DETERMINISTIC:
                connection.create_function(name, arity, wrapped)
                continue
            try:
                connection.create_function(name, arity, wrapped, deterministic=True)
            except sqlite3.NotSupportedError:
                # Older SQLite builds have no deterministic flag.  The function
                # still works; it just cannot be used in a generated column.
                connection.create_function(name, arity, wrapped)
    # SUM in decimal: SQLite's adds doubles, and a column of prices summed to
    # 27551.444999999996 where Oracle has 27551.445 -- a cent off once
    # rounded.  As a window function too (SUM(x) OVER (...)).
    try:
        connection.create_window_function("SUM", 1, _DecimalSum)
    except (AttributeError, sqlite3.NotSupportedError):
        connection.create_aggregate("SUM", 1, _DecimalSum)
    # XMLAGG is a single-arg aggregate on SQLite; the ORDER BY clause
    # Oracle allows is stripped by the rewriter before the SQL reaches
    # the engine (SQLite aggregates don't honour per-row ordering).
    connection.create_aggregate("XMLAGG", 1, _XmlAggregate)
    # MAX(x) KEEP (DENSE_RANK FIRST ORDER BY y), as rewrite_keep spells it
    connection.create_aggregate("sqlingpl_keep", 5, _KeepAggregate)
    # Oracle's statistical and bitwise aggregates, which SQLite has none of --
    # window functions, so each also takes OVER (...)
    connection.create_function("sqlingpl_standard_hash", 2, _standard_hash, deterministic=True)
    connection.create_function("RAWTOHEX", 1, _rawtohex, deterministic=True)
    connection.create_function("HEXTORAW", 1, _hextoraw, deterministic=True)
    connection.create_function("sqlingpl_uuid", 0, lambda: __import__("uuid").uuid4().bytes)
    for name, arity, klass in _STATISTICS:
        try:
            connection.create_window_function(name, arity, klass)
        except (AttributeError, sqlite3.NotSupportedError):     # SQLite before 3.25
            connection.create_aggregate(name, arity, klass)


class _DecimalSum:
    """SUM as Oracle adds: in decimal, each double read as the decimal it
    stands for.  Whole numbers alone sum to a whole number; NULLs are passed
    over, and a sum of none is NULL."""

    def __init__(self):
        self.total, self.whole, self.count = Decimal(0), True, 0

    @staticmethod
    def _value(v):
        if v is None or isinstance(v, bool):
            return None
        if isinstance(v, int):
            return Decimal(v)
        if isinstance(v, float):
            if v != v or v in (float("inf"), float("-inf")):
                return v
            from .types import float_decimal
            return float_decimal(v)
        if isinstance(v, (bytes, bytearray)):
            return None
        try:
            return Decimal(str(v).strip())
        except (InvalidOperation, ValueError):
            return Decimal(0)           # as SQLite: text that is not a number adds nothing

    def step(self, v):
        d = self._value(v)
        if d is None:
            return
        self.count += 1
        if isinstance(d, float):        # NaN / infinity: no decimal for it
            self.total = d if not isinstance(self.total, float) else self.total + d
            self.whole = False
            return
        if not isinstance(v, int):
            self.whole = False
        if isinstance(self.total, float):
            self.total += float(d)
        else:
            self.total += d

    def inverse(self, v):
        d = self._value(v)
        if d is None:
            return
        self.count -= 1
        if isinstance(d, float) or isinstance(self.total, float):
            self.total = float(self.total) - float(d)
        else:
            self.total -= d

    def value(self):
        if not self.count:
            return None
        if isinstance(self.total, float):
            return self.total
        if self.whole and abs(self.total) < 2 ** 63:
            return int(self.total)
        return float(self.total)

    def finalize(self):
        return self.value()


class OracleSqlError(Exception):
    """An Oracle error a SQL function raises on purpose -- TO_NUMBER('abc') is ORA-01722.
    SQLite reports any function failure as "user-defined function raised exception", so
    the error is kept here for SqlEngine.translate_error to put back."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


#: The OracleSqlError behind the last "user-defined function raised exception".
last_error = None


def _wrap(func, arity):
    def call(*args):
        global last_error
        try:
            return func(list(args))
        except OracleSqlError as exc:
            last_error = exc
            raise
        except Exception:
            # Anything else returns NULL rather than aborting the statement with
            # SQLite's opaque message.
            return None
    return call


def _create_dual(connection):
    """Oracle's one-row DUAL table, which countless PL/SQL snippets select from."""
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS dual (dummy TEXT)")
        row = connection.execute("SELECT COUNT(*) FROM dual").fetchone()
        if row and row[0] == 0:
            connection.execute("INSERT INTO dual (dummy) VALUES ('X')")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Helpers working in SQLite's value domain
# ---------------------------------------------------------------------------

def _s(value):
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, float) and value == int(value):
        return str(int(value))
    if isinstance(value, Decimal):
        return _number_text(value)
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat(" " if isinstance(value, datetime.datetime) else "")
    return str(value)


def _n(value):
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _i(value, default=None):
    number = _n(value)
    return default if number is None else int(number)


def _d(value):
    """Coerce an engine value into a datetime, accepting the usual text forms.

    DuckDB hands back real date/datetime objects; SQLite hands back text.
    """
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, datetime.date):
        return datetime.datetime.combine(value, datetime.time())
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.datetime.fromtimestamp(value)
    return formats.parse_date(_s(value), None)


def _arg(args, index, default=None):
    return args[index] if len(args) > index and args[index] is not None else default


def _number_text(value):
    """Render a Decimal without exponent notation or trailing zeros."""
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _tidy(value):
    """Return a plain int when a float is integral, so results look like Oracle's."""
    if isinstance(value, float) and value == int(value) and abs(value) < 1e15:
        return int(value)
    return value


# ---------------------------------------------------------------------------
# Implementations
# ---------------------------------------------------------------------------

def _nvl(args):
    return args[1] if args[0] is None else args[0]


def _nvl2(args):
    return args[1] if args[0] is not None else args[2]


def _decode(args):
    target = args[0]
    i = 1
    while i + 1 < len(args):
        if target == args[i] or (target is None and args[i] is None):
            return args[i + 1]
        i += 2
    return args[i] if i < len(args) else None


def _substr(args):
    text = _s(args[0])
    if text is None:
        return None
    start = _i(args[1], 1)
    length = _i(_arg(args, 2))
    if len(args) > 2 and args[2] is not None and (length is None or length < 1):
        return None
    if start < 0:
        start = max(len(text) + start, 0)
    elif start > 0:
        start -= 1
    if start >= len(text):
        return None
    result = text[start:start + length] if length is not None else text[start:]
    return result or None


def _instr(args):
    text, needle = _s(args[0]), _s(args[1])
    if text is None or needle is None:
        return None
    position = _i(_arg(args, 2), 1)
    occurrence = _i(_arg(args, 3), 1)
    if position > 0:
        index = position - 1
        found = -1
        for _ in range(occurrence):
            found = text.find(needle, index)
            if found == -1:
                return 0
            index = found + 1
        return found + 1
    index = len(text) + position + 1
    found = -1
    for _ in range(occurrence):
        found = text.rfind(needle, 0, index - 1 + len(needle))
        if found == -1:
            return 0
        index = found
    return found + 1


def _pad(args, left):
    text = _s(args[0])
    if text is None:
        return None
    width = _i(args[1], 0)
    fill = _s(_arg(args, 2, " ")) or " "
    if width <= 0:
        return None
    if len(text) >= width:
        return text[:width]
    padding = (fill * ((width - len(text)) // len(fill) + 1))[:width - len(text)]
    return padding + text if left else text + padding


def _ltrim(args):
    text = _s(args[0])
    return None if text is None else (text.lstrip(_s(_arg(args, 1, " "))) or None)


def _rtrim(args):
    text = _s(args[0])
    return None if text is None else (text.rstrip(_s(_arg(args, 1, " "))) or None)


def _initcap(args):
    text = _s(args[0])
    if text is None:
        return None
    return re.sub(r"[A-Za-z0-9]+",
                  lambda m: m.group(0)[0].upper() + m.group(0)[1:].lower(), text)


def _translate(args):
    text, source, target = _s(args[0]), _s(args[1]), _s(args[2])
    if text is None or source is None or target is None:
        return None
    out = []
    for ch in text:
        index = source.find(ch)
        if index == -1:
            out.append(ch)
        elif index < len(target):
            out.append(target[index])
    return "".join(out) or None


_STORED_DATE = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")


def _to_char(args):
    value = args[0]
    mask = _s(_arg(args, 1))
    if value is None:
        return None
    if isinstance(value, (datetime.datetime, datetime.date)):
        return formats.format_date(_d(value), mask)
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return formats.format_number(value, mask)
    # TO_CHAR(d) with no mask: a DATE column comes back from SQLite as text in
    # its storage shape, and is shown in the session's date format
    # (NLS_DATE_FORMAT, else YYYY-MM-DD) -- as TO_CHAR(d) is in PL/SQL.
    if mask is None and isinstance(value, str) and _STORED_DATE.fullmatch(value):
        date = formats.parse_date(value, None)
        if date is not None:
            return formats.format_date(date, formats.session_date_format())
    # Text that parses as a date is formatted as one, unless the mask is
    # plainly numeric.
    date = formats.parse_date(_s(value), None)
    if date is not None and mask and not mask[0].isdigit():
        return formats.format_date(date, mask)
    return _s(value)


def _to_number(args):
    text = _s(args[0])
    if text is None or text == "":
        return None                       # NULL (and '', which is NULL) converts to NULL
    result = formats.parse_number(text, _s(_arg(args, 1)))
    if result is None or result is formats._INVALID:
        # Oracle: ORA-01722 in SQL -- a SELECT ... INTO in PL/SQL included.  A PL/SQL
        # expression's TO_NUMBER raises VALUE_ERROR (ORA-06502) instead (builtins).
        raise OracleSqlError(-1722, "invalid number: unable to convert string value %r to a number" % text)
    return _tidy(float(result))


# BAR_CHART's partial blocks, one to seven eighths of a full one.
_BAR_EIGHTHS = "\u258f\u258e\u258d\u258c\u258b\u258a\u2589"
_BAR_FULL = "\u2588"


def _bar_chart(args):
    """BAR_CHART(value [, maximum [, minimum [, width [, symbol]]]]) -- Oracle 26ai
    (23.26.4).  A bar of ``width`` characters for where value falls between
    minimum and maximum (100 and 0; 1 and 0 for a BOOLEAN): whole blocks, then
    the rest to the nearest eighth -- none under one eighth -- or, with a
    symbol, that many symbols rounded half up.  Padded to the width's whole
    part; a fractional width scales the bar and can run one character past it.
    Checked against Oracle over boundary values (tests/oracle_diff/bar_chart)."""
    def given(index, default):
        return args[index] if len(args) > index else default

    value = args[0]
    boolean = isinstance(value, bool)
    width = given(3, 1 if boolean else 10)
    if width is None:
        raise OracleSqlError(-60712, "WIDTH value in BAR_CHART cannot be NULL.")
    width = Decimal(str(width))
    if not 1 <= width <= 1000:
        raise OracleSqlError(-60714, "WIDTH value in BAR_CHART function not between 1 and 1000.")
    symbol = None
    if len(args) > 4:
        symbol = args[4]
        if symbol is None or symbol == "":
            raise OracleSqlError(-60711, "SYMBOL parameter in BAR_CHART function cannot be NULL")
        symbol = str(symbol)
        if not symbol.strip():
            raise OracleSqlError(-60713, "SYMBOL parameter in BAR_CHART function cannot be an empty string")
        if len(symbol) != 1:
            raise OracleSqlError(-60708, "SYMBOL parameter in BAR_CHART not a single character")
    maximum, minimum = given(1, 1 if boolean else 100), given(2, 0)
    if value is None or maximum is None or minimum is None:
        return None
    value, maximum, minimum = (Decimal(int(v)) if isinstance(v, bool) else Decimal(str(v).strip())
                               for v in (value, maximum, minimum))
    if maximum <= minimum:
        return None
    units = min(max((value - minimum) / (maximum - minimum), Decimal(0)), Decimal(1)) * width
    if symbol is not None:
        bar = symbol * int((units + Decimal("0.5")).to_integral_value(rounding="ROUND_FLOOR"))
    else:
        full = int(units.to_integral_value(rounding="ROUND_FLOOR"))
        eighths = (units - full) * 8
        part = int((eighths + Decimal("0.5")).to_integral_value(rounding="ROUND_FLOOR")) if eighths >= 1 else 0
        if part == 8:
            full, part = full + 1, 0
        bar = _BAR_FULL * full + (_BAR_EIGHTHS[part - 1] if part else "")
    return bar.ljust(int(width))


def _valid_number(args):
    """VALIDATE_CONVERSION(x AS NUMBER [, fmt]): 1 when TO_NUMBER would take it (NULL too)."""
    text = _s(args[0])
    if text is None or text == "":
        return 1
    result = formats.parse_number(text, _s(_arg(args, 1)))
    return 0 if result is None or result is formats._INVALID else 1


def _valid_date(args):
    """VALIDATE_CONVERSION(x AS DATE / TIMESTAMP [, fmt]): 1 when TO_DATE would take it."""
    text = _s(args[0])
    if text is None or text == "":
        return 1
    return 0 if formats.parse_date(text, _s(_arg(args, 1))) is None else 1


def _to_date(args):
    date = formats.parse_date(_s(args[0]), _s(_arg(args, 1)))
    return None if date is None else date_text(date)


_ZONE_MASK = re.compile(r"\s*(?:TZH(?:\s*:\s*TZM)?|TZR(?:\s+TZD)?)\s*$", re.I)
_ZONE_VALUE = re.compile(r"\s*(?:[+-]\d{1,2}(?::\d{2})?|[A-Za-z][\w/+-]*(?:\s+[A-Z]{3,5})?)\s*$")


def without_zone(value, mask):
    """A TIMESTAMP WITH TIME ZONE value and mask with the zone left off: the
    zone is not kept (a timestamp is stored as its local date and time)."""
    if value is None or mask is None or not _ZONE_MASK.search(mask):
        return value, mask
    return _ZONE_VALUE.sub("", value), _ZONE_MASK.sub("", mask)


def _to_timestamp(args):
    """TO_TIMESTAMP: as TO_DATE, with the fraction of a second kept (to the
    microsecond; as a TIMESTAMP literal is written, without trailing zeros)."""
    date = formats.parse_date(_s(args[0]), _s(_arg(args, 1)))
    if date is None:
        return None
    text = date.strftime("%Y-%m-%d %H:%M:%S")   # a timestamp keeps its time
    if date.microsecond:
        text += ("." + "%06d" % date.microsecond).rstrip("0")
    return text


def _to_timestamp_tz(args):
    value, mask = without_zone(_s(args[0]), _s(_arg(args, 1)))
    return _to_timestamp([value, mask] + list(args[2:]))


def _sysdate(args):
    return date_text(datetime.datetime.now())


def _add_months(args):
    from .builtins import add_months
    date = _d(args[0])
    months = _i(args[1])
    if date is None or months is None:
        return None
    return date_text(add_months(date, months))


def _new_time(args):
    from .builtins import new_time
    from .errors import PlsqlError
    try:
        moved = new_time(_d(args[0]), args[1], args[2])
    except PlsqlError as exc:
        raise OracleSqlError(exc.code, exc.message) from None
    return date_text(moved) if moved is not None else None


def _months_between(args):
    """Oracle's rule, as builtins' MONTHS_BETWEEN (PL/SQL) has it: a whole
    number when the two days of the month are the same or both are the last
    day of their month (28-FEB-07 and 30-NOV-06 are 3, not 2.935...);
    otherwise the remainder over a 31-day month, time of day included."""
    import calendar
    later, earlier = _d(args[0]), _d(args[1])
    if later is None or earlier is None:
        return None
    months = (later.year - earlier.year) * 12 + (later.month - earlier.month)
    if later.day == earlier.day or (
            later.day == calendar.monthrange(later.year, later.month)[1]
            and earlier.day == calendar.monthrange(earlier.year, earlier.month)[1]):
        return _tidy(float(months))
    seconds = ((later.day - earlier.day) * 86400
               + (getattr(later, "hour", 0) - getattr(earlier, "hour", 0)) * 3600
               + (getattr(later, "minute", 0) - getattr(earlier, "minute", 0)) * 60
               + (getattr(later, "second", 0) - getattr(earlier, "second", 0)))
    return _tidy(months + seconds / (31.0 * 86400))


def _last_day(args):
    import calendar
    date = _d(args[0])
    if date is None:
        return None
    day = calendar.monthrange(date.year, date.month)[1]
    return date_text(date.replace(day=day))


def _decimal(value):
    """A number as a Decimal, a float as the decimal it stands for."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        from .types import float_decimal
        return float_decimal(value)
    return Decimal(value)


def _trunc(args):
    value = args[0]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        digits = _i(_arg(args, 1), 0)
        try:
            # in decimal: TRUNC(1.15, 2) is 1.15 (1.15 * 100 is 114.99999999999999)
            return _tidy(float(_decimal(value).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_DOWN)))
        except (InvalidOperation, ValueError, ArithmeticError):
            factor = 10.0 ** digits
            return _tidy(math.trunc(value * factor) / factor)
    from .builtins import truncate_date
    date = _d(value)
    if date is None:
        return None
    return date_text(truncate_date(date, _s(_arg(args, 1, "DD"))))


def _round(args):
    """ROUND(number[, digits]) and ROUND(date[, fmt]) under the one name.

    SQLite's own ROUND is numeric, and handed a date -- which reaches it as
    text -- it returns the leading digits as a number, so TO_CHAR of the
    result came out as nonsense rather than as an error.  Registering ours in
    its place is what TRUNC already does, and for the same reason: one Oracle
    name covers both, and only the value can say which was meant.

    The number comes first.  A date is text that no longer reads as a number,
    so nothing numeric can be mistaken for one -- and "20240115" stays the
    number Oracle would also make of it.
    """
    value = args[0]
    if value is None:
        return None
    number = _n(value)
    if number is None:
        return _round_date(args)
    return _tidy(_round_half_up(number, _i(_arg(args, 1), 0)))


def _round_half_up(number, digits):
    """Oracle rounds a half away from zero, where Python rounds to even.

    Left to round(), ROUND(2.5) would be 2 and ROUND(-2.5) would be -2 --
    which is not what any Oracle report footing up to a total expects.
    """
    try:
        return float(_decimal(number).quantize(
            Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _mod(args):
    left, right = _n(args[0]), _n(args[1])
    if left is None or right is None:
        return None
    if right == 0:
        return _tidy(left)
    return _tidy(left - right * int(left / right))


def _power(args):
    base, exponent = _n(args[0]), _n(args[1])
    if base is None or exponent is None:
        return None
    return _tidy(math.pow(base, exponent))


def _greatest(args):
    values = [v for v in args]
    if any(v is None for v in values):
        return None
    return max(values, key=_sort_key)


def _least(args):
    values = [v for v in args]
    if any(v is None for v in values):
        return None
    return min(values, key=_sort_key)


def _sort_key(value):
    return (0, value, "") if isinstance(value, (int, float)) else (1, 0, _s(value))


def _soundex(args):
    text = _s(args[0])
    return _soundex_impl(text) if text else None


def _reverse(args):
    text = _s(args[0])
    return text[::-1] if text else None


def _sign(args):
    value = _n(args[0])
    if value is None:
        return None
    return 0 if value == 0 else (1 if value > 0 else -1)


# A date as SQLite holds it: CEIL / FLOOR of one is a date (23ai), not a number.
_DATE_TEXT = re.compile(r"^\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2}(?:\.\d+)?)?$")


def _is_date_value(value):
    return isinstance(value, datetime.date) or (isinstance(value, str) and _DATE_TEXT.match(value) is not None)


def _ceil_date(args):
    """CEIL(date): the next midnight, or the date itself when it is one (23ai)."""
    when = _d(args[0])
    if when is None:
        return None
    day = when.replace(hour=0, minute=0, second=0, microsecond=0)
    return date_text(day if when == day else day + datetime.timedelta(days=1))


def _floor_date(args):
    """FLOOR(date): its midnight, as TRUNC(date) (23ai)."""
    when = _d(args[0])
    return None if when is None else date_text(when.replace(hour=0, minute=0, second=0, microsecond=0))


def _ceil(args):
    if _is_date_value(args[0]):
        return _ceil_date(args)
    value = _n(args[0])
    return None if value is None else int(math.ceil(value))


def _floor(args):
    if _is_date_value(args[0]):
        return _floor_date(args)
    value = _n(args[0])
    return None if value is None else int(math.floor(value))


# DATEDIFF / DATEADD (Oracle 26ai, 23.26.1): the units Oracle takes, full names only.
_DATE_PARTS = ("YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND",
               "MILLISECOND", "MICROSECOND", "NANOSECOND")
_MICROS = {"HOUR": 3600000000, "MINUTE": 60000000, "SECOND": 1000000, "MILLISECOND": 1000,
           "MICROSECOND": 1}


def _date_part(unit):
    part = str(unit).strip().upper()
    if part not in _DATE_PARTS:
        raise OracleSqlError(-3410, "The time unit for DATEDIFF/TIMESTAMPDIFF or DATEADD is invalid.")
    return part


def _micros(when):
    return ((when - datetime.datetime(1, 1, 1)).days * 86400000000 + when.hour * 3600000000
            + when.minute * 60000000 + when.second * 1000000 + when.microsecond)


def _datediff(args):
    """DATEDIFF(unit, start, end): the unit's boundaries crossed between them -- one
    YEAR from 31 Dec 23:59:59 to 1 Jan 00:00:01 -- negative when end comes first.
    Weeks start on Sunday.  Checked against Oracle 23.26.4."""
    unit, start, end = args[0], _d(args[1]), _d(args[2])
    if unit is None or start is None or end is None:
        return None
    part = _date_part(unit)
    if part == "YEAR":
        return end.year - start.year
    if part == "QUARTER":
        return (end.year * 4 + (end.month - 1) // 3) - (start.year * 4 + (start.month - 1) // 3)
    if part == "MONTH":
        return (end.year * 12 + end.month) - (start.year * 12 + start.month)
    if part == "WEEK":
        def sunday(when):
            return when.date() - datetime.timedelta(days=(when.weekday() + 1) % 7)
        return (sunday(end) - sunday(start)).days // 7
    if part == "DAY":
        return (end.date() - start.date()).days
    if part == "NANOSECOND":
        return (_micros(end) - _micros(start)) * 1000
    size = _MICROS[part]
    return _micros(end) // size - _micros(start) // size


def _dateadd(args):
    """DATEADD(unit, n, date): n rounded half away from zero, then added; months,
    quarters and years end on the month's last day when it is shorter (31 Jan + 1
    MONTH is 28 Feb), without ADD_MONTHS's last-day rule (28 Feb + 1 MONTH is 28
    Mar).  Checked against Oracle 23.26.4."""
    unit, number, when = args[0], args[1], _d(args[2])
    if unit is None or number is None or when is None:
        return None
    part = _date_part(unit)
    count = int(Decimal(str(number)).to_integral_value(rounding=ROUND_HALF_UP))
    if part in ("YEAR", "QUARTER", "MONTH"):
        import calendar
        months = when.year * 12 + when.month - 1 + count * {"YEAR": 12, "QUARTER": 3, "MONTH": 1}[part]
        year, month = divmod(months, 12)
        day = min(when.day, calendar.monthrange(year, month + 1)[1])
        return date_text(when.replace(year=year, month=month + 1, day=day))
    if part == "WEEK":
        step = datetime.timedelta(weeks=count)
    elif part == "DAY":
        step = datetime.timedelta(days=count)
    elif part == "NANOSECOND":
        step = datetime.timedelta(microseconds=int(count / 1000))
    else:
        step = datetime.timedelta(microseconds=count * _MICROS[part])
    return _stamp_text(when + step)


def _stamp_text(when):
    """date_text, keeping a fraction of a second: TIMESTAMP + 1500 MILLISECOND."""
    if not when.microsecond:
        return date_text(when)
    return when.strftime("%Y-%m-%d %H:%M:%S") + (".%06d" % when.microsecond).rstrip("0")


# IS_UUID / RAW_TO_UUID / UUID_TO_RAW (Oracle 23.9): 8-4-4-4-12 or 32 hex digits, in
# braces or not; valid when nil, max, or version 4, 5 or 7 with the RFC variant.
_UUID_FORM = re.compile(r"^(?:\{(?:%s)\}|(?:%s))$" % ((r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                                                         r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{32}",) * 2))


def _uuid_digits(text):
    """The 32 hex digits of a valid UUID text, lower case; None if it is not one."""
    if _UUID_FORM.match(text) is None:
        return None
    digits = text.strip("{}").replace("-", "").lower()
    if digits in ("0" * 32, "f" * 32) or (digits[12] in "457" and digits[16] in "89ab"):
        return digits
    return None


def _is_uuid(args):
    value = args[0]
    if value is None:
        return None
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        raise OracleSqlError(-22849, "Type NUMBER is not supported for this function or operator.")
    return _uuid_digits(str(value)) is not None


def _uuid_to_raw(args):
    value = args[0]
    if value is None:
        return None
    digits = _uuid_digits(str(value))
    if digits is None:
        raise OracleSqlError(-62432, "%s is not a valid UUID value." % value)
    return bytes.fromhex(digits)


def _raw_to_uuid(args):
    value = args[0]
    if value is None:
        return None
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise OracleSqlError(-22849, "Type CHAR is not supported for this function or operator.")
    digits = bytes(value).hex()
    if len(digits) != 32 or _uuid_digits(digits) is None:
        raise OracleSqlError(-62432, "%s is not a valid UUID value." % digits.upper())
    return "%s-%s-%s-%s-%s" % (digits[:8], digits[8:12], digits[12:16], digits[16:20], digits[20:])


def _nullif(args):
    return None if args[0] == args[1] else args[0]


def _extract_sql(args):
    field = (_s(args[0]) or "").upper()
    date = _d(args[1])
    if date is None:
        return None
    return {"YEAR": date.year, "MONTH": date.month, "DAY": date.day,
            "HOUR": date.hour, "MINUTE": date.minute,
            "SECOND": date.second}.get(field)


_USER_OVERRIDE = [None]
# A host that serves several sessions from one process (formsrt: one
# workspace per visitor) cannot use the process-wide override above, so it
# can register a callable that answers "who is this session?" instead.
# Returning a falsy value falls through to the override and the OS user.
_USER_RESOLVER = [None]
_CLIENT_IDENTIFIER = [None]
# Keyed by (namespace_upper, attribute_upper) -> value.
_APPLICATION_CONTEXT = {}
# Stable per-interpreter session ID.
_SESSION_ID = [None]


def set_client_identifier(value):
    """What SYS_CONTEXT('USERENV', 'CLIENT_IDENTIFIER') will return.
    Set by ``DBMS_SESSION.SET_IDENTIFIER``; cleared on NULL."""
    _CLIENT_IDENTIFIER[0] = None if value is None else str(value)


def client_identifier():
    return _CLIENT_IDENTIFIER[0]


def set_application_context(namespace, attribute, value):
    """Write to an application context -- a (namespace, attribute, value)
    triple that ``SYS_CONTEXT(ns, attr)`` will read back.  Set by
    ``DBMS_SESSION.SET_CONTEXT``; the companion ``clear_*`` calls
    remove by namespace, by (namespace, attribute), or wholesale."""
    key = (str(namespace).upper(), str(attribute).upper())
    if value is None:
        _APPLICATION_CONTEXT.pop(key, None)
    else:
        _APPLICATION_CONTEXT[key] = str(value)


def clear_application_context(namespace, attribute=None):
    ns = str(namespace).upper()
    if attribute is None:
        for key in list(_APPLICATION_CONTEXT):
            if key[0] == ns:
                del _APPLICATION_CONTEXT[key]
    else:
        _APPLICATION_CONTEXT.pop((ns, str(attribute).upper()), None)


def get_application_context(namespace, attribute):
    return _APPLICATION_CONTEXT.get(
        (str(namespace).upper(), str(attribute).upper()))


def unique_session_id():
    """Short string unique per interpreter process.  Hex-encoded so it
    is safe inside a VARCHAR2 that gets concatenated into log output."""
    if _SESSION_ID[0] is None:
        import os
        import time
        _SESSION_ID[0] = ("%06X%06X" % (os.getpid() & 0xFFFFFF,
                                        int(time.monotonic() * 1000) & 0xFFFFFF))
    return _SESSION_ID[0]


def set_session_user(name):
    """Set the name ``session_user()`` will return, or clear (``None``).

    Set from CONNECT and from ALTER SESSION SET CURRENT_SCHEMA -- both
    are how a real Oracle script tells the runtime who its DDL and its
    dictionary queries are meant to answer to.  A ``None`` clears the
    override and falls back to the OS user.
    """
    _USER_OVERRIDE[0] = name.upper() if name else None


def set_session_user_resolver(fn):
    """Register ``fn() -> name`` as the per-session answer to USER.

    Consulted before the process-wide override, so a host serving several
    sessions can give each its own identity.  ``None`` unregisters it.
    """
    _USER_RESOLVER[0] = fn


def session_user():
    """The name this session answers to, for USER and for OWNER.

    One definition, because the two have to agree: ``WHERE owner = USER`` is
    how half of Oracle's dictionary queries are written, and if the two
    disagree it returns nothing at all rather than complaining.

    An explicit ``set_session_user`` (from CONNECT / ALTER SESSION SET
    CURRENT_SCHEMA) wins over the OS user -- browser environments where
    getpass reads "web_user" would otherwise show that as the owner.
    """
    resolver = _USER_RESOLVER[0]
    if resolver is not None:
        try:
            name = resolver()
        except Exception:
            name = None
        if name:
            return str(name).upper()
    if _USER_OVERRIDE[0]:
        return _USER_OVERRIDE[0]
    try:
        import getpass
        return getpass.getuser().upper()
    except Exception:
        return "SQLINGPL"


def _user(args):
    return session_user()


def _sys_guid(args):
    import uuid
    return uuid.uuid4().hex.upper()


# name, arities, implementation
def _chr(args):
    try:
        return chr(int(args[0]))
    except (TypeError, ValueError, OverflowError):
        return None


def _ascii(args):
    text = _s(args[0])
    return ord(text[0]) if text else None


def _bitand(args):
    left, right = _n(args[0]), _n(args[1])
    if left is None or right is None:
        return None
    return int(left) & int(right)


def _next_day(args):
    """The first named weekday strictly after a date -- Oracle's NEXT_DAY."""
    when = _d(args[0])
    if when is None:
        return None
    wanted = _s(args[1]).strip().upper()
    names = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY",
             "SATURDAY", "SUNDAY")
    target = None
    for index, name in enumerate(names):
        if name.startswith(wanted) or wanted.startswith(name[:3]):
            target = index
            break
    if target is None:
        return None
    ahead = (target - when.weekday()) % 7 or 7      # strictly after, as Oracle
    return date_text(when + datetime.timedelta(days=ahead))


def _round_date(args):
    """ROUND(date, fmt) -- to the nearest unit, where TRUNC goes down."""
    when = _d(args[0])
    if when is None:
        return None
    from .builtins import round_date
    mask = (_s(args[1]).strip().upper() if len(args) > 1 else "DD")
    rounded = round_date(when, mask)
    return None if rounded is None \
        else date_text(rounded)


def _trunc_date(args):
    """TRUNC(date[, fmt]) -- down to the unit, where ROUND goes to the nearest.

    Separate from _trunc, which decides between a number and a date by
    looking at its argument.  Here the date is already known, which is what
    lets DuckDB keep its own numeric TRUNC and take this one by type.
    """
    from .builtins import truncate_date
    when = _d(args[0])
    if when is None:
        return None
    mask = (_s(args[1]).strip().upper() if len(args) > 1 else "DD")
    truncated = truncate_date(when, mask)
    return None if truncated is None \
        else date_text(truncated)


def _from_plsql(name):
    """A REGEXP_* function as SQL calls it: the PL/SQL builtin -- Oracle's full
    argument list, POSIX classes, backreferences -- with its result in a type
    SQLite takes (an int for a position or a count, 1/0 for REGEXP_LIKE)."""
    from . import builtins as _b
    func = getattr(_b, name)

    def call(args):
        value = func(list(args))
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, Decimal):
            return int(value)
        return value
    return call


_regexp_like = _from_plsql("_regexp_like")
_regexp_replace = _from_plsql("_regexp_replace")
_regexp_substr = _from_plsql("_regexp_substr")
_regexp_instr = _from_plsql("_regexp_instr")
_regexp_count = _from_plsql("_regexp_count")


def _nanvl(args):
    """Oracle substitutes when the first argument is NaN, not when it is null."""
    value = args[0]
    try:
        if value is None or value != value:      # NaN is not equal to itself
            return args[1]
    except TypeError:
        return args[1]
    return value


def _remainder(args):
    """Oracle's REMAINDER rounds the quotient half-to-even; MOD truncates."""
    left, right = _n(args[0]), _n(args[1])
    if left is None or right in (None, 0):
        return None
    # Half-to-even, where MOD truncates: REMAINDER(10,3) is 1, (11,3) is -1.
    quotient = left / right
    nearest = math.floor(quotient + 0.5)
    if abs(quotient - math.floor(quotient) - 0.5) < 1e-12 and nearest % 2:
        nearest -= 1
    return _tidy(left - nearest * right)


def _width_bucket(args):
    value, low, high = (_n(a) for a in args[:3])
    count = _i(args[3], 0)
    if None in (value, low, high) or count <= 0 or low == high:
        return None
    if low < high:
        if value < low:
            return 0
        if value >= high:
            return count + 1
        return int((value - low) * count / (high - low)) + 1
    if value > low:
        return 0
    if value <= high:
        return count + 1
    return int((low - value) * count / (low - high)) + 1


def _ora_hash(args):
    """A stable hash of a value.  Oracle's exact numbers are not reproducible;
    what callers rely on is that the same input always gives the same bucket."""
    import zlib
    limit = _i(_arg(args, 1), 4294967295)
    if limit <= 0:
        return 0
    text = "" if args[0] is None else _s(args[0])
    return zlib.crc32(text.encode("utf-8")) % (limit + 1)


def _lengthb(args):
    return None if args[0] is None else len(_s(args[0]).encode("utf-8"))


def _substrb(args):
    """SUBSTR counting bytes.  A cut landing mid-character keeps what is
    whole, which is what Oracle does rather than returning broken text."""
    if args[0] is None:
        return None
    raw = _s(args[0]).encode("utf-8")
    start = _i(args[1], 0)
    if start == 0:
        start = 1
    begin = (len(raw) + start) if start < 0 else start - 1
    if begin < 0:
        return None
    end = len(raw)
    if _arg(args, 2) is not None:
        end = begin + _i(args[2], 0)
    return raw[begin:end].decode("utf-8", "ignore")


def _vsize(args):
    return _lengthb(args)


def _utl_raw_cast_to_raw(args):
    """``UTL_RAW.CAST_TO_RAW(text)`` -- Oracle's string-to-RAW cast.

    Called by the dot-stripped alias ``utl_raw_cast_to_raw(x)`` the
    SQL rewrite emits; returns the UTF-8 bytes of ``x`` so the value
    lands in a BLOB column the way Oracle's RAW would land in one.
    None in, None out.
    """
    s = args[0] if args else None
    if s is None:
        return None
    if isinstance(s, (bytes, bytearray)):
        return bytes(s)
    return str(s).encode("utf-8")


# ---------------------------------------------------------------------------
# Oracle XML surface
# ---------------------------------------------------------------------------
# Backing every XML function by Python's stdlib xml.etree so the UDFs
# can register unconditionally.  Values flow as strings -- XMLTYPE here
# is a VARCHAR2 that happens to contain XML, which matches how the
# backends store it when they lack a native xml type.  XPath 1.0 is
# what xml.etree supports; the Forms code that reaches for EXTRACT /
# EXTRACTVALUE / EXISTSNODE uses that subset in practice.

import xml.etree.ElementTree as _etree
import xml.sax.saxutils as _xml_saxutils


def _xml_escape(value):
    if value is None:
        return ""
    return _xml_saxutils.escape(str(value), {'"': "&quot;", "'": "&apos;"})


def _xmlelement(args):
    """XMLELEMENT(name [, XMLATTRIBUTES(...)] [, content ...]).

    Oracle writes this with ``NAME tag`` as the first argument; we
    accept either shape and treat the first string as the tag name.
    Attribute lists come in as a pre-rendered ``attr="x" attr="y"``
    string from XMLATTRIBUTES; content pieces concat into the body.
    """
    if not args:
        return None
    name = _s(args[0]).strip() if args[0] else "element"
    attr_text = ""
    body_pieces = []
    for piece in args[1:]:
        s = "" if piece is None else str(piece)
        if s.startswith("__sqlingpl_xmlattrs__") and s.endswith("__end__"):
            attr_text = s[len("__sqlingpl_xmlattrs__"):-len("__end__")]
            if attr_text:
                attr_text = " " + attr_text
        elif s.lstrip().startswith("<") and s.rstrip().endswith(">"):
            # A pre-serialized XML fragment -- what XMLFOREST,
            # XMLCONCAT, a nested XMLELEMENT, XMLCDATA or XMLCOMMENT
            # return.  Pass through verbatim; HTML-escaping it would
            # turn <name> into &lt;name&gt;.
            body_pieces.append(s)
        else:
            body_pieces.append(_xml_escape(piece))
    body = "".join(body_pieces)
    if not body:
        return "<%s%s/>" % (name, attr_text)
    return "<%s%s>%s</%s>" % (name, attr_text, body, name)


def _xmlattributes(args):
    """XMLATTRIBUTES(expr AS "name", ...).  Returns a sentinel-wrapped
    attribute string that _xmlelement picks up."""
    if len(args) % 2 != 0:
        return "__sqlingpl_xmlattrs____end__"
    pieces = []
    i = 0
    while i < len(args):
        value, name = args[i], args[i + 1]
        if name is None:
            name = "attr"
        if value is not None:
            pieces.append('%s="%s"' % (str(name), _xml_escape(value)))
        i += 2
    return "__sqlingpl_xmlattrs__" + " ".join(pieces) + "__end__"


def _xmlforest(args):
    """XMLFOREST(expr AS "name", expr AS "name", ...)
    Returns a concatenation of per-name <name>value</name> elements.
    Odd-length argument lists mean a trailing bare expression uses the
    column name Oracle derived -- we don't know that here, so a bare
    expression without a name is dropped."""
    pieces = []
    i = 0
    while i + 1 < len(args):
        value, name = args[i], args[i + 1]
        if value is not None and name is not None:
            pieces.append("<%s>%s</%s>" % (name, _xml_escape(value), name))
        i += 2
    return "".join(pieces)


def _xmlconcat(args):
    return "".join("" if a is None else str(a) for a in args)


def _xmlcdata(args):
    text = "" if not args or args[0] is None else str(args[0])
    return "<![CDATA[" + text.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def _xmlcomment(args):
    text = "" if not args or args[0] is None else str(args[0])
    return "<!--" + text.replace("--", "- -") + "-->"


def _xmlserialize(args):
    """XMLSERIALIZE([CONTENT|DOCUMENT] xml [AS type] [INDENT|NO INDENT]).
    The dialect dropped from our rewriters: by the time we see args
    here they are the serialised value already, so return it as a
    string."""
    return "" if not args or args[0] is None else str(args[0])


def _bfilename(args):
    """BFILENAME(directory, file): a BFILE here is the text DIRECTORY/file."""
    if not args or args[0] is None or _arg(args, 1) is None:
        return None
    return "%s/%s" % (args[0], args[1])


def json_plain(text):
    """Oracle's extended JSON as the plain JSON it serializes to: a date,
    timestamp or interval its text, binary its hex, a binary number a number."""
    import base64
    import json as _json
    if text is None:
        return None

    def plain(v):
        if isinstance(v, dict):
            if len(v) == 1:
                key, inner = next(iter(v.items()))
                if key in ("$oracleDate", "$oracleTimestamp", "$oracleTimestampTZ",
                           "$intervalYearMonth", "$intervalDaySecond", "$numberDouble", "$numberFloat"):
                    return inner
                if key == "$binary":
                    return base64.b64decode(inner).hex().upper()
            return {k: plain(x) for k, x in v.items()}
        if isinstance(v, list):
            return [plain(x) for x in v]
        return v
    return _json.dumps(plain(_json.loads(str(text))), ensure_ascii=False, separators=(",", ":"))


def _json_plain(args):
    return json_plain(_arg(args, 0))


def _xmltype_cast(args):
    """XMLTYPE(str) wraps a string as an XML value.  We store XML as
    the same string so XMLTYPE is identity."""
    return "" if not args or args[0] is None else str(args[0])


def _xmlpi(args):
    """XMLPI(NAME <target> [, content]).  By the time our UDF is
    reached the NAME keyword has been stripped by the alias rewriter
    (same path as XMLELEMENT's name), so args[0] is the PI target
    and args[1] (if present) is the body.
    """
    target = "" if not args or args[0] is None else str(args[0])
    body = "" if len(args) < 2 or args[1] is None else str(args[1])
    inner = (target + " " + body) if body else target
    return "<?" + inner + "?>"


def _xmlroot(args):
    """XMLROOT(xml, VERSION '1.0' [, STANDALONE YES|NO|NO VALUE]).
    The VERSION and STANDALONE tails are stripped by the rewrite
    layer; args[0] is the XML fragment, args[1] (optional) the
    version string, args[2] (optional) the standalone value.  Oracle
    prepends an XML prolog to the fragment."""
    if not args or args[0] is None:
        return None
    body = str(args[0])
    version = "1.0" if len(args) < 2 or args[1] is None else str(args[1])
    standalone = None if len(args) < 3 or args[2] is None else str(args[2])
    prolog = '<?xml version="%s"' % version
    if standalone:
        prolog += ' standalone="%s"' % standalone
    prolog += "?>"
    return prolog + body


def _xpath_parse(xml_text):
    if xml_text is None:
        return None
    text = str(xml_text).strip()
    # DuckDB's json_each hands back values still JSON-encoded (SQLite
    # strips the outer quotes).  Unwrap a leading " ... " envelope so
    # the XMLTABLE rewrite feeds the inner XML to the parser.
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        try:
            import json as _json
            text = _json.loads(text)
        except Exception:
            pass
    # Wrap in a root so a forest-of-elements payload (``<a/><b/>``) parses.
    try:
        return _etree.fromstring("<_sqlingpl_root>" + text + "</_sqlingpl_root>")
    except _etree.ParseError:
        return None


def _xpath_find(xml_text, xpath):
    """Return a list of matching Element / attribute-value / text nodes
    for the given XPath against ``xml_text``."""
    root = _xpath_parse(xml_text)
    if root is None:
        return []
    # xml.etree supports a subset of XPath 1.0.  Normalise a leading
    # absolute path by stripping to the element name under our wrapper
    # root.
    xp = xpath.lstrip("/")
    # Attribute selectors (``@name`` on the whole XML, or trailing
    # ``/@name`` at the end of a path) aren't supported by iterfind;
    # resolve them against the one row element we wrapped under
    # ``_sqlingpl_root``.
    if xp.startswith("@"):
        attr = xp[1:]
        values = []
        for el in root:
            v = el.get(attr)
            if v is not None:
                values.append(v)
        return values
    if "/@" in xp:
        head, _, attr = xp.rpartition("/@")
        try:
            targets = list(root.iterfind(".//" + head)) if head else [root]
        except (SyntaxError, Exception):
            targets = []
        values = []
        for el in targets:
            if hasattr(el, "get"):
                v = el.get(attr)
                if v is not None:
                    values.append(v)
        return values
    try:
        return list(root.iterfind(".//" + xp)) if xp else [root]
    except SyntaxError:
        try:
            return list(root.iterfind(xp))
        except Exception:
            return []


def _xml_node_text(node):
    if node is None:
        return None
    if isinstance(node, str):
        return node
    if hasattr(node, "text"):
        pieces = []
        if node.text:
            pieces.append(node.text)
        for child in node:
            pieces.append(_etree.tostring(child, encoding="unicode"))
            if child.tail:
                pieces.append(child.tail)
        return "".join(pieces)
    return str(node)


def _extractvalue(args):
    """EXTRACTVALUE(xml, '/path') -- scalar text of the first match.
    A path of ``.`` or empty returns the text content of the whole
    fragment -- the common XMLTABLE idiom ``col VARCHAR2 PATH '.'``
    where ``col`` is the row element's own text."""
    xml_text = _s(args[0]) if args and args[0] is not None else None
    xpath = _s(args[1]) if len(args) > 1 and args[1] is not None else "/"
    if xpath in ("", "."):
        root = _xpath_parse(xml_text)
        if root is None:
            return None
        # The parser wrapped the fragment under _sqlingpl_root; the
        # single child is the row element.
        child = next(iter(root), None)
        if child is None:
            return "".join(root.itertext())
        return "".join(child.itertext())
    matches = _xpath_find(xml_text, xpath)
    if not matches:
        return None
    node = matches[0]
    if hasattr(node, "text"):
        # Include trailing text from nested elements, so <a>x<b/>y</a>
        # reads as "xy".
        return "".join(node.itertext())
    return str(node)


def _extract(args):
    """EXTRACT(xml, '/path') -- returns the matched node(s) as XML
    fragment.  Multiple matches are concatenated."""
    xml_text = _s(args[0]) if args and args[0] is not None else None
    xpath = _s(args[1]) if len(args) > 1 and args[1] is not None else "/"
    matches = _xpath_find(xml_text, xpath)
    pieces = []
    for node in matches:
        if hasattr(node, "tag"):
            pieces.append(_etree.tostring(node, encoding="unicode"))
        else:
            pieces.append(str(node))
    return "".join(pieces) if pieces else None


def _xmltable_rows(args):
    """``_xmltable_rows(xml, xpath)`` returns a JSON array of the XML
    fragments matching the row-XPath -- a scalar return that json_each
    can iterate, giving JSON_TABLE-style row semantics for XML.  Each
    element in the array is the serialised XML of one matched node."""
    import json as _json
    xml_text = _s(args[0]) if args and args[0] is not None else None
    xpath = _s(args[1]) if len(args) > 1 and args[1] is not None else "/"
    matches = _xpath_find(xml_text, xpath)
    pieces = []
    for node in matches:
        if hasattr(node, "tag"):
            pieces.append(_etree.tostring(node, encoding="unicode"))
        else:
            pieces.append(str(node))
    return _json.dumps(pieces)


# XMLAGG: SQLite / DuckDB aggregates each need an aggregate class with
# step + finalize.  Register below via create_aggregate.
class _XmlAggregate:
    def __init__(self):
        self._parts = []

    def step(self, value):
        if value is not None:
            self._parts.append(str(value))

    def finalize(self):
        return "".join(self._parts) or None


class _KeepAggregate:
    """``agg(x) KEEP (DENSE_RANK FIRST|LAST ORDER BY key)``: the aggregate over
    the rows that rank first (or last) by ``key`` -- every row tied there.

    step(function, value, key, last, descending). Oracle orders NULL keys last
    ascending and first descending by default: a NULL key is the largest.
    """

    def __init__(self):
        self._best = None
        self._has = False
        self._values = []
        self._function = "MAX"

    @staticmethod
    def _rank(key):
        # (is_null, key): NULL sorts after every value, as in Oracle's default
        if key is None:
            return (1, 0)
        if isinstance(key, (int, float)):
            return (0, (0, key))
        try:
            return (0, (0, float(key)))
        except (TypeError, ValueError):
            return (0, (1, str(key)))

    def step(self, function, value, key, last, descending):
        self._function = str(function or "MAX").upper()
        rank = self._rank(key)
        want_high = bool(last) != bool(descending)
        if not self._has or rank == self._best:
            if not self._has:
                self._best, self._has = rank, True
            self._values.append(value)
        elif (rank > self._best) == want_high:
            self._best, self._values = rank, [value]

    def finalize(self):
        values = [v for v in self._values if v is not None]
        f = self._function
        if f == "COUNT":
            return len(values)
        if not values:
            return None
        if f == "MIN":
            return min(values)
        if f == "SUM":
            return sum(values)
        if f == "AVG":
            return sum(values) / len(values)
        return max(values)


def _existsnode(args):
    """EXISTSNODE(xml, '/path') -- 1 when the XPath matches at least one
    node, 0 otherwise.  Returns a plain int so SQLite accepts it as a
    UDF result (Decimal rejects at the sqlite3 boundary)."""
    xml_text = _s(args[0]) if args and args[0] is not None else None
    xpath = _s(args[1]) if len(args) > 1 and args[1] is not None else "/"
    return 1 if _xpath_find(xml_text, xpath) else 0


def _sys_context(args):
    """SYS_CONTEXT('USERENV', ...) and any application context the
    session has set via DBMS_SESSION.SET_CONTEXT.  The USERENV
    namespace carries the fixed Oracle attributes; everything else
    reads from ``_APPLICATION_CONTEXT``."""
    namespace = _s(args[0]).strip().upper()
    attribute = _s(args[1]).strip().upper()
    if namespace == "USERENV":
        if attribute in ("SESSION_USER", "CURRENT_USER", "CURRENT_SCHEMA",
                         "SESSION_SCHEMA"):
            return session_user()
        if attribute in ("DB_NAME", "INSTANCE_NAME"):
            return "SQLINGPL"
        if attribute == "LANG":
            return "EN"
        if attribute == "NLS_DATE_FORMAT":
            from . import formats
            return formats.session_date_format()
        if attribute == "CLIENT_IDENTIFIER":
            return client_identifier()
        if attribute == "SESSIONID":
            return unique_session_id()
        if attribute in ("HOST", "IP_ADDRESS", "TERMINAL"):
            try:
                import socket
                return socket.gethostname() if attribute != "IP_ADDRESS" \
                    else socket.gethostbyname(socket.gethostname())
            except Exception:
                return None
        if attribute == "OS_USER":
            try:
                import getpass
                return getpass.getuser()
            except Exception:
                return None
        return None
    # Non-USERENV namespaces: application context set via
    # DBMS_SESSION.SET_CONTEXT.  Returns NULL for a context that
    # was never set, which is what VPD policy functions expect.
    return get_application_context(namespace, attribute)


def _sqlingpl_contains(args):
    from . import oracle_text
    return oracle_text.contains(args[0], args[1])


_FUNCTIONS = [
    ("SQLINGPL_CONTAINS", (2,), _sqlingpl_contains),
    ("CHR", (1,), _chr),
    ("NCHR", (1,), _from_plsql("_nchr")),
    ("UNISTR", (1,), _from_plsql("_unistr")),
    ("ASCII", (1,), _ascii),
    ("BITAND", (2,), _bitand),
    ("NEXT_DAY", (2,), _next_day),
    ("ROUND_DATE", (1, 2), _round_date),
    ("TRUNC_DATE", (1, 2), _trunc_date),
    ("REGEXP_INSTR", (2, 3, 4, 5, 6, 7), _regexp_instr),
    ("REGEXP_COUNT", (2, 3, 4), _regexp_count),
    ("NANVL", (2,), _nanvl),
    ("REMAINDER", (2,), _remainder),
    ("WIDTH_BUCKET", (4,), _width_bucket),
    ("ORA_HASH", (1, 2), _ora_hash),
    ("LENGTHB", (1,), _lengthb),
    ("SUBSTRB", (2, 3), _substrb),
    ("VSIZE", (1,), _vsize),
    ("UTL_RAW_CAST_TO_RAW", (1,), _utl_raw_cast_to_raw),
    ("SYS_CONTEXT", (2,), _sys_context),
    ("NVL", (2,), _nvl),
    ("NVL2", (3,), _nvl2),
    ("DECODE", tuple(range(3, 12)), _decode),
    ("SUBSTR", (2, 3), _substr),
    ("INSTR", (2, 3, 4), _instr),
    ("LPAD", (2, 3), lambda a: _pad(a, True)),
    ("RPAD", (2, 3), lambda a: _pad(a, False)),
    ("LTRIM", (1, 2), _ltrim),
    ("RTRIM", (1, 2), _rtrim),
    ("INITCAP", (1,), _initcap),
    ("TRANSLATE", (3,), _translate),
    ("TO_CHAR", (1, 2), _to_char),
    # A CLOB is text here; TO_CLOB / TO_NCLOB only say so.  Export scripts
    # build long values from TO_CLOB('...') || TO_CLOB('...') pieces, since a
    # VARCHAR2 literal stops at 4000 bytes.
    ("TO_CLOB", (1,), lambda a: None if a[0] is None else str(a[0])),
    ("TO_NCLOB", (1,), lambda a: None if a[0] is None else str(a[0])),
    ("TO_NUMBER", (1, 2), _to_number),
    # USERENV('TERMINAL' | 'SESSIONID' ...): SYS_CONTEXT('USERENV', ...)'s older name.
    ("USERENV", (1,), lambda a: _sys_context(["USERENV", a[0]])),
    # VALIDATE_CONVERSION and DEFAULT ... ON CONVERSION ERROR, as sql_engine rewrites them.
    ("SQLINGPL_VALID_NUMBER", (2,), _valid_number),
    ("SQLINGPL_VALID_DATE", (2,), _valid_date),
    ("TO_DATE", (1, 2, 3), _to_date),
    # TO_TIMESTAMP shares Oracle's DATE-with-time semantics; sqlingpl
    # loses sub-second precision but round-trips as DATE's text form.
    # The 3-arg form takes an NLS parameter (``'NLS_DATE_LANGUAGE=
    # AMERICAN'``) which sqlingpl ignores -- there's no NLS to honour
    # here -- but the arity has to be accepted so corpus INSERTs
    # don't blow up.
    ("TO_TIMESTAMP", (1, 2, 3), _to_timestamp),
    ("TO_TIMESTAMP_TZ", (1, 2, 3), _to_timestamp_tz),
    # Oracle interval constructors.  sqlingpl stores intervals as text --
    # the engine coerces ``INTERVAL YEAR TO MONTH`` and
    # ``INTERVAL DAY TO SECOND`` columns to CLOB (see
    # sql_engine._OBJECT_COLUMN_TYPE) so the ingested value just has to
    # round-trip verbatim.  Returning the raw literal keeps the value
    # readable without a dedicated interval type.
    ("TO_YMINTERVAL", (1,), lambda a: a[0]),
    ("TO_DSINTERVAL", (1,), lambda a: a[0]),
    ("NUMTOYMINTERVAL", (2,), lambda a: str(a[0])),
    ("NUMTODSINTERVAL", (2,), lambda a: str(a[0])),
    ("SYSDATE", (0,), _sysdate),
    ("SYSTIMESTAMP", (0,), _sysdate),
    ("CURRENT_DATE", (0,), _sysdate),
    ("ADD_MONTHS", (2,), _add_months),
    ("NEW_TIME", (3,), _new_time),
    ("MONTHS_BETWEEN", (2,), _months_between),
    ("BAR_CHART", (1, 2, 3, 4, 5), _bar_chart),
    ("SQLINGPL_DATEDIFF", (3,), _datediff),
    ("SQLINGPL_DATEADD", (3,), _dateadd),
    ("IS_UUID", (1,), _is_uuid),
    ("UUID_TO_RAW", (1,), _uuid_to_raw),
    ("RAW_TO_UUID", (1,), _raw_to_uuid),
    ("LAST_DAY", (1,), _last_day),
    ("TRUNC", (1, 2), _trunc),
    ("ROUND", (1, 2), _round),
    ("MOD", (2,), _mod),
    ("POWER", (2,), _power),
    ("GREATEST", ANY, _greatest),
    ("LEAST", ANY, _least),
    ("REGEXP_LIKE", (2, 3), _regexp_like),
    ("REGEXP_REPLACE", (2, 3, 4, 5, 6), _regexp_replace),
    ("REGEXP_SUBSTR", (2, 3, 4, 5, 6), _regexp_substr),
    ("SOUNDEX", (1,), _soundex),
    ("REVERSE", (1,), _reverse),
    ("SIGN", (1,), _sign),
    ("CEIL", (1,), _ceil),
    ("FLOOR", (1,), _floor),
    ("NULLIF", (2,), _nullif),
    ("EXTRACT_FIELD", (2,), _extract_sql),
    ("USER", (0,), _user),
    ("SYS_GUID", (0,), _sys_guid),
    ("SQRT", (1,), lambda a: None if _n(a[0]) is None or _n(a[0]) < 0
                             else _tidy(math.sqrt(_n(a[0])))),
    ("LN", (1,), lambda a: None if not _n(a[0]) or _n(a[0]) <= 0
                           else math.log(_n(a[0]))),
    ("LOG", (2,), lambda a: None if not _n(a[0]) or not _n(a[1])
                            else math.log(_n(a[1]), _n(a[0]))),
    ("EXP", (1,), lambda a: None if _n(a[0]) is None else _tidy(math.exp(_n(a[0])))),
    # CONCAT: variadic string concat that ignores NULL and coerces to text,
    # matching Postgres CONCAT.  SQLite grew a built-in in 3.44; Pyodide
    # still bundles 3.39, so sqlingpl registers its own -- the ``||``-to-CONCAT
    # rewrite (rewrite_string_concat) depends on it being there, for a chain
    # of any length.
    ("CONCAT", ANY,
     lambda a: "".join("" if v is None else _s(v) for v in a)),
    # Oracle XML surface.  Variadic for XMLELEMENT / XMLATTRIBUTES /
    # XMLFOREST / XMLCONCAT; the fixed-arity shapes just register at
    # the arities Oracle allows.
    ("XMLELEMENT", ANY, _xmlelement),
    ("XMLATTRIBUTES", ANY, _xmlattributes),
    ("XMLFOREST", ANY, _xmlforest),
    ("XMLCONCAT", ANY, _xmlconcat),
    ("XMLCDATA", (1,), _xmlcdata),
    ("XMLCOMMENT", (1,), _xmlcomment),
    ("XMLSERIALIZE", (1, 2, 3, 4), _xmlserialize),
    ("XMLTYPE", (1,), _xmltype_cast),
    ("BFILENAME", (2,), _bfilename),
    ("SQLINGPL_JSON_PLAIN", (1,), _json_plain),
    ("XMLPI", (1, 2), _xmlpi),
    ("XMLROOT", (1, 2, 3), _xmlroot),
    ("EXTRACTVALUE", (2, 3), _extractvalue),
    ("EXTRACT_XML", (2, 3), _extract),              # EXTRACT is reserved
    ("EXISTSNODE", (2, 3), _existsnode),
    ("XMLEXISTS", (2, 3), _existsnode),             # standard-SQL name
    # Scalar helper backing the XMLTABLE rewrite: returns a JSON
    # array of per-row XML fragments; json_each then iterates them.
    ("_XMLTABLE_ROWS", (2,), _xmltable_rows),
]


# ===========================================================================
# DuckDB registration
# ===========================================================================

# Type-polymorphic helpers, installed as SQL macros.  A macro has no fixed
# return type, so NVL(sal, 0) stays numeric while NVL(name, 'x') stays text --
# something a UDF, whose return type is fixed at registration, cannot do.
# These need no Python extension machinery, so they work without numpy.
_DUCKDB_MACROS = [
    ("nvl",          "(a, b)",    "coalesce(a, b)"),
    ("nvl2",         "(a, b, c)", "CASE WHEN a IS NOT NULL THEN b ELSE c END"),
    ("sysdate",      "()",        "current_localtimestamp()"),
    ("systimestamp", "()",        "current_localtimestamp()"),
    # ADD_MONTHS: DuckDB's interval arithmetic clamps Jan 31 + 1 month to
    # Feb 29, but Oracle also takes a month's last day to the last day of the
    # target month (Feb 29 + 1 month is Mar 31), keeping the time of day.
    ("add_months",   "(d, n)",
     "CASE WHEN date_trunc('day', CAST(d AS TIMESTAMP)) = date_trunc('month', CAST(d AS TIMESTAMP))"
     " + INTERVAL 1 MONTH - INTERVAL 1 DAY"
     " THEN date_trunc('month', CAST(d AS TIMESTAMP) + to_months(CAST(n AS INTEGER)))"
     " + INTERVAL 1 MONTH - INTERVAL 1 DAY"
     " + (CAST(d AS TIMESTAMP) - date_trunc('day', CAST(d AS TIMESTAMP)))"
     " ELSE CAST(d AS TIMESTAMP) + to_months(CAST(n AS INTEGER)) END"),
    # LAST_DAY keeps the time of day, as Oracle's does; DuckDB's own returns
    # a day-only DATE.
    ("last_day",     "(d)",
     "date_trunc('month', CAST(d AS TIMESTAMP)) + INTERVAL 1 MONTH - INTERVAL 1 DAY"
     " + (CAST(d AS TIMESTAMP) - date_trunc('day', CAST(d AS TIMESTAMP)))"),
    ("bitand",       "(a, b)",    "CAST(a AS BIGINT) & CAST(b AS BIGINT)"),
    # BFILENAME: a BFILE is the text DIRECTORY/file, as on the other engines
    ("bfilename",    "(d, f)",    "CAST(d AS VARCHAR) || '/' || CAST(f AS VARCHAR)"),
    ("nanvl",        "(a, b)",    "CASE WHEN isnan(CAST(a AS DOUBLE)) "
                                  "THEN b ELSE a END"),
    # current_timestamp and localtimestamp pull in pytz through DuckDB's
    # timezone-aware types; the local variant is what Oracle means anyway.
    ("localtimestamp", "()",      "current_localtimestamp()"),
    # REPLACE is handled by rewriting REPLACE(x,y) into REPLACE(x,y,'') before
    # the statement reaches the engine -- a DuckDB user macro of that name
    # would shadow the built-in three-argument REPLACE entirely, which is
    # worse than the problem it would solve. See rewrite_replace_two_arg.
]

# Variadic Python UDFs.  DuckDB fixes the return type per function and does not
# overload by arity, so each entry registers once with parameters=None (which
# makes it variadic) and a single declared return type.
#   (name, return type, implementation, needs_nulls)
# needs_nulls asks DuckDB to call the function even when an argument is NULL;
# without it DuckDB short-circuits to NULL, which would break DECODE and NVL-ish
# semantics that must see a NULL to act on it.
_DUCKDB_UDFS = [
    ("sqlingpl_contains", "INTEGER", _sqlingpl_contains, True),
    # Oracle's REGEXP_REPLACE with a position, occurrence or match parameter --
    # DuckDB's own takes only an options string (rewrite_regexp_replace)
    ("sqlingpl_regexp_replace", "VARCHAR", _regexp_replace, True),
    ("to_char",        "VARCHAR",   _to_char,        True),
    ("to_number",      "DOUBLE",    _to_number,      True),
    ("sqlingpl_valid_number", "INTEGER", _valid_number, True),
    ("sqlingpl_valid_date",   "INTEGER", _valid_date,   True),
    ("to_date",        "TIMESTAMP", None,            True),   # wrapped below
    ("decode",         "VARCHAR",   _decode,         True),
    ("instr",          "BIGINT",    _instr,          False),
    ("initcap",        "VARCHAR",   _initcap,        False),
    ("soundex",        "VARCHAR",   _soundex,        False),
    ("months_between", "DOUBLE",    _months_between, False),
    ("bar_chart",      "VARCHAR",   _bar_chart,      True),
    ("sqlingpl_datediff", "BIGINT", _datediff,       True),
    ("sqlingpl_dateadd", "TIMESTAMP", _dateadd,      True),
    ("is_uuid",        "BOOLEAN",   _is_uuid,        True),
    ("uuid_to_raw",    "BLOB",      _uuid_to_raw,    True),
    ("raw_to_uuid",    "VARCHAR",   _raw_to_uuid,    True),
    ("rawtohex",       "VARCHAR",   lambda args: _rawtohex(args[0]), True),
    ("hextoraw",       "BLOB",      lambda args: _hextoraw(args[0]), True),
    ("regexp_substr",  "VARCHAR",   _regexp_substr,  False),
    ("regexp_like",    "BOOLEAN",   None,            False),   # wrapped below
    ("next_day",       "TIMESTAMP", _next_day,       False),
    ("round_date",     "TIMESTAMP", _round_date,     False),
    ("trunc_date",     "TIMESTAMP", _trunc_date,     False),
    ("regexp_instr",   "BIGINT",    _regexp_instr,   False),
    ("regexp_count",   "BIGINT",    _regexp_count,   False),
    ("remainder",      "DOUBLE",    _remainder,      False),
    ("width_bucket",   "BIGINT",    _width_bucket,   False),
    ("ora_hash",       "BIGINT",    _ora_hash,       False),
    ("lengthb",        "BIGINT",    _lengthb,        False),
    ("substrb",        "VARCHAR",   _substrb,        False),
    ("vsize",          "BIGINT",    _vsize,          False),
    ("utl_raw_cast_to_raw", "BLOB", _utl_raw_cast_to_raw, False),
    ("sys_context",    "VARCHAR",   _sys_context,    False),
    # Oracle SQL/XML surface -- same Python backing as SQLite, with
    # DuckDB-friendly return types.  XMLELEMENT / XMLATTRIBUTES /
    # XMLFOREST / XMLCONCAT / XMLSERIALIZE are reserved keywords in
    # DuckDB's parser (part of the SQL/XML standard grammar it
    # pre-reserves but does not implement), so they cannot be
    # registered under their Oracle names -- the parser refuses
    # ``XMLELEMENT(`` before any catalog lookup.  Register the
    # Python backing under an ``_ora_`` prefix instead, and the SQL
    # rewrite layer renames the call site on DuckDB (see
    # rewrite_xml_names_for_duckdb).  XMLAGG is a user aggregate on
    # SQLite; DuckDB has no UDAF, so it is rewritten to string_agg.
    ("_ora_xmlelement",   "VARCHAR",   _xmlelement,     True),
    ("_ora_xmlattributes","VARCHAR",   _xmlattributes,  True),
    ("_ora_xmlforest",    "VARCHAR",   _xmlforest,      True),
    ("_ora_xmlconcat",    "VARCHAR",   _xmlconcat,      True),
    ("_ora_xmlserialize", "VARCHAR",   _xmlserialize,   True),
    ("xmlcdata",       "VARCHAR",   _xmlcdata,       True),
    ("xmlcomment",     "VARCHAR",   _xmlcomment,     True),
    ("xmltype",        "VARCHAR",   _xmltype_cast,   True),
    ("_ora_xmlpi",     "VARCHAR",   _xmlpi,          True),
    ("_ora_xmlroot",   "VARCHAR",   _xmlroot,        True),
    ("extractvalue",   "VARCHAR",   _extractvalue,   True),
    ("extract_xml",    "VARCHAR",   _extract,        True),
    ("existsnode",     "BIGINT",    _existsnode,     True),
    ("_ora_xmlexists", "BIGINT",    _existsnode,     True),
    ("_xmltable_rows", "VARCHAR",   _xmltable_rows,  True),
]


# DuckDB resolves a function by the types it is called with, so ROUND and
# TRUNC can be taught about dates without taking their numbers away: these
# are registered *beside* the built-in numeric versions, and only a timestamp
# argument reaches them.  Oracle's one-argument form means "to the nearest
# day" and "down to midnight" respectively.
#
# The arity is deliberately exact.  A variadic wrapper would let DuckDB bind
# TRUNC(d, 'MM') here too, where the mask would be dropped and a month
# truncation would quietly come back as a day -- the two-argument form is the
# text rewrite's job, and a binder error is the right answer if it ever gets
# past it.
_DUCKDB_DATE_OVERLOADS = [
    ("trunc", _trunc_date),
    ("round", _round_date),
    ("ceil", _ceil_date),
    ("floor", _floor_date),
]


def _duck_wrap_one(func):
    """One argument exactly, so DuckDB will not bind a longer call here."""
    def call(value):
        try:
            return func([value])
        except Exception:
            return None
    return call


def _duck_to_date(args):
    """TO_DATE for DuckDB, which wants a real datetime rather than text."""
    return formats.parse_date(_s(args[0]), _s(_arg(args, 1)))


def _duck_regexp_like(args):
    result = _regexp_like(args)
    return None if result is None else bool(result)


_DUCKDB_WRAPPED = {"to_date": _duck_to_date, "regexp_like": _duck_regexp_like}


# Oracle type names DuckDB does not know.  Installed as type aliases so that
# "sal NUMBER" in DDL works; the parameterised spellings ("VARCHAR2(30)") need
# a text rewrite as well, because an alias cannot take type parameters.
_DUCKDB_TYPE_ALIASES = [
    ("NUMBER", "DECIMAL(38,10)"),
    ("VARCHAR2", "VARCHAR"),
    ("NVARCHAR2", "VARCHAR"),
    ("CLOB", "VARCHAR"),
    ("NCLOB", "VARCHAR"),
    ("LONG", "VARCHAR"),
    ("RAW", "BLOB"),
    ("PLS_INTEGER", "INTEGER"),
    ("BINARY_INTEGER", "INTEGER"),
    ("BINARY_DOUBLE", "DOUBLE"),
    ("BINARY_FLOAT", "FLOAT"),
]


def _duck_session_user():
    return session_user()


def register_duckdb_functions(connection):
    """Install the Oracle function set into a DuckDB connection.

    Returns True if the Python UDFs were registered.  False means numpy was
    unavailable, so only the macros are present -- the caller uses this to turn
    a bare "function does not exist" catalog error into a message that says why.
    """
    _create_duckdb_type_aliases(connection)
    _create_duckdb_macros(connection)
    registered = _create_duckdb_udfs(connection)
    _create_duckdb_date_overloads(connection)
    # sqlingpl_session_user() is a zero-arg lookup used in the owner
    # column of every ALL_* dictionary view; without it those views
    # fail to install on DuckDB (SQLite registers it in the sequence
    # path, which this engine doesn't use).
    try:
        connection.create_function("sqlingpl_session_user",
                                   _duck_session_user, [], "VARCHAR")
    except Exception:
        pass
    return registered


def _create_duckdb_type_aliases(connection):
    for name, target in _DUCKDB_TYPE_ALIASES:
        try:
            connection.execute("CREATE TYPE %s AS %s" % (name, target))
        except Exception:
            # Already defined (a reconnect to the same file), or shadowed by a
            # native type of that name.  Either way, nothing to do.
            pass


def _create_duckdb_macros(connection):
    for name, params, body in _DUCKDB_MACROS:
        try:
            connection.execute(
                "CREATE OR REPLACE MACRO %s%s AS %s" % (name, params, body))
        except Exception:
            # A macro that will not install is not worth failing a connection
            # over; the function simply stays unavailable.
            pass


def _create_duckdb_dual(connection):
    """Oracle's one-row DUAL table, which PL/SQL selects from constantly."""
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS dual (dummy VARCHAR)")
        if connection.execute("SELECT COUNT(*) FROM dual").fetchone()[0] == 0:
            connection.execute("INSERT INTO dual VALUES ('X')")
    except Exception:
        pass


def _create_duckdb_date_overloads(connection):
    for name, func in _DUCKDB_DATE_OVERLOADS:
        try:
            connection.create_function(name, _duck_wrap_one(func),
                                       ["TIMESTAMP"], "TIMESTAMP")
        except Exception:
            # The engine already has one of that name and signature, or numpy
            # is missing.  Costs the date form of that function, nothing else.
            continue


def _create_duckdb_udfs(connection):
    registered = False
    for name, return_type, func, needs_nulls in _DUCKDB_UDFS:
        implementation = _DUCKDB_WRAPPED.get(name, func)
        try:
            connection.create_function(
                name,
                _duck_wrap(implementation),
                None,                       # inferred == variadic
                return_type,
                null_handling="special" if needs_nulls else "default",
            )
            registered = True
        except Exception:
            # Most likely numpy is missing, which fails every registration.
            # Keep going so a partial set still installs if only one name
            # conflicts with something the engine already defines.
            continue
    try:
        # SYS_GUID(): a variadic registration does not bind a call with no
        # arguments, so SYS_GUID() failed where bare SYS_GUID worked.  A fresh
        # value each row (side_effects), not one folded into the plan.
        connection.create_function("sys_guid", lambda: _sys_guid([]), [], "VARCHAR",
                                   side_effects=True)
    except Exception:
        pass
    return registered


def _duck_wrap(func):
    def call(*args):
        global last_error
        try:
            return func(list(args))
        except OracleSqlError as exc:
            # an error Oracle raises too (TO_NUMBER('abc'), BAR_CHART's width):
            # kept for SqlEngine.translate_error, as the SQLite wrapper does
            last_error = exc
            raise
        except Exception:
            # Match the SQLite wrapper: a bad argument yields NULL rather than
            # aborting the whole statement, and the PL/SQL layer does the
            # strict checking.
            return None
    return call


def _rawtohex(value):
    """RAWTOHEX: a RAW's bytes as upper-case hex; a text is taken as its bytes."""
    if value is None:
        return None
    data = bytes(value) if isinstance(value, (bytes, bytearray, memoryview)) else str(value).encode("utf-8")
    return data.hex().upper() or None


def _hextoraw(value):
    if value is None:
        return None
    text = str(value).strip()
    try:
        return bytes.fromhex(text if len(text) % 2 == 0 else "0" + text) or None
    except ValueError:
        raise OracleSqlError(-1465, "invalid hex number")


def _standard_hash(value, method):
    """STANDARD_HASH(expr, 'SHA1' | 'SHA256' | 'SHA384' | 'SHA512' | 'MD5'): the RAW
    digest of the value's text (its bytes, for a RAW)."""
    import hashlib
    if value is None:
        return None
    data = bytes(value) if isinstance(value, (bytes, bytearray, memoryview)) else str(value).encode("utf-8")
    return hashlib.new({"SHA1": "sha1", "SHA256": "sha256", "SHA384": "sha384", "SHA512": "sha512",
                        "MD5": "md5"}.get(str(method).upper(), "sha1"), data).digest()


# -- statistical and bitwise aggregates ------------------------------------------------
# Each keeps the group's (or the window's) values: step adds one, inverse takes one
# back as a moving window passes it, value answers for the rows so far. Values are
# taken as floats -- Oracle carries 38 digits here; a float carries 17.

def _number(value):
    """A value as an exact Decimal -- so a correlation of 1 comes out 1, not
    0.9999999999999998 -- or None."""
    from decimal import Decimal, InvalidOperation
    if value is None or isinstance(value, bool):
        return None if value is None else Decimal(int(value))
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _answer(value):
    """What SQLite takes back from a function: an int when whole, else a float."""
    from decimal import Decimal
    if value is None:
        return None
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    return value


class _Values:
    """The non-null values of a group, for an aggregate over them."""

    def __init__(self):
        self.values = []

    def step(self, value):
        value = _number(value)
        if value is not None:
            self.values.append(value)

    def inverse(self, value):
        value = _number(value)
        if value is not None and value in self.values:
            self.values.remove(value)

    def finalize(self):
        return self.value()

    def value(self):
        from decimal import localcontext
        with localcontext() as context:
            context.prec = 40
            return _answer(self.compute(self.values))

    @staticmethod
    def _moments(values):
        n = len(values)
        mean = sum(values) / n
        return n, mean, [v - mean for v in values]


def _statistic(compute):
    return type("_Statistic", (_Values,), {"compute": staticmethod(compute)})


def _variance(values, sample, zero_for_one=False):
    n = len(values)
    if n == 0 or (sample and n == 1 and not zero_for_one):
        return None
    if n == 1:
        return 0.0
    mean = sum(values) / n
    total = sum((v - mean) ** 2 for v in values)
    return total / (n - 1 if sample else n)


def _stddev(values, sample, zero_for_one=False):
    variance = _variance(values, sample, zero_for_one)
    return None if variance is None else _sqrt(variance)


def _sqrt(value):
    from decimal import Decimal
    return Decimal(value).sqrt() if value >= 0 else None


def _median(values):
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _mode(values):
    if not values:
        return None
    counts = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    top = max(counts.values())
    return min(v for v, c in counts.items() if c == top)


def _skewness(values, sample):
    n = len(values)
    if n < (3 if sample else 1):
        return None
    _n, _mean, deviations = _Values._moments(values)
    m2 = sum(d * d for d in deviations) / n
    if m2 == 0:
        return None
    skew = (sum(d ** 3 for d in deviations) / n) / (m2 * _sqrt(m2))
    return skew * _sqrt(n * (n - 1)) / (n - 2) if sample else skew


def _kurtosis(values, sample):
    n = len(values)
    if n < (4 if sample else 1):
        return None
    _n, _mean, deviations = _Values._moments(values)
    m2 = sum(d * d for d in deviations) / n
    if m2 == 0:
        return None
    excess = (sum(d ** 4 for d in deviations) / n) / (m2 * m2) - 3
    if not sample:
        return excess
    return ((n + 1) * excess + 6) * (n - 1) / ((n - 2) * (n - 3))


def _bits(values, operation):
    if not values:
        return None
    result = int(values[0])
    for v in values[1:]:
        result = operation(result, int(v))
    return result


class _AnyValue(_Values):
    def compute(self, values):
        return values[0] if values else None

    def value(self):
        return self.compute(self.values)

    def step(self, value):
        if value is not None:
            self.values.append(value)

    def inverse(self, value):
        if value in self.values:
            self.values.remove(value)


class _CountDistinct(_AnyValue):
    def compute(self, values):
        return len(set(values))


class _Pairs:
    """CORR / COVAR_POP / COVAR_SAMP over the rows where both values are known."""

    def __init__(self):
        self.pairs = []

    def step(self, y, x):
        y, x = _number(y), _number(x)
        if y is not None and x is not None:
            self.pairs.append((y, x))

    def inverse(self, y, x):
        y, x = _number(y), _number(x)
        if (y, x) in self.pairs:
            self.pairs.remove((y, x))

    def finalize(self):
        return self.value()

    def value(self):
        from decimal import localcontext
        with localcontext() as context:
            context.prec = 40
            return _answer(self.compute(self.pairs))


def _covariance(pairs, sample):
    n = len(pairs)
    if n == 0 or (sample and n < 2):
        return None
    my = sum(p[0] for p in pairs) / n
    mx = sum(p[1] for p in pairs) / n
    return sum((y - my) * (x - mx) for y, x in pairs) / (n - 1 if sample else n)


def _correlation(pairs):
    n = len(pairs)
    if n < 2:
        return None
    sy = _stddev([p[0] for p in pairs], False)
    sx = _stddev([p[1] for p in pairs], False)
    if not sy or not sx:
        return None
    return _covariance(pairs, False) / (sy * sx)


class _Percentile:
    """PERCENTILE_CONT / PERCENTILE_DISC (p) WITHIN GROUP (ORDER BY x [DESC]), as
    rewrite_percentiles spells them: step(p, x, descending)."""

    continuous = True

    def __init__(self):
        self.values, self.fraction, self.descending = [], None, False

    def step(self, fraction, value, descending):
        self.fraction, self.descending = _number(fraction), bool(descending)
        value = _number(value)
        if value is not None:
            self.values.append(value)

    def inverse(self, fraction, value, descending):
        value = _number(value)
        if value in self.values:
            self.values.remove(value)

    def finalize(self):
        return self.value()

    def value(self):
        if not self.values or self.fraction is None:
            return None
        ordered = sorted(self.values, reverse=self.descending)
        if not self.continuous:
            # the first value whose cumulative share reaches p
            n = len(ordered)
            for i, v in enumerate(ordered, 1):
                if i / n >= self.fraction:
                    return _answer(v)
            return _answer(ordered[-1])
        position = self.fraction * (len(ordered) - 1)
        low = int(position)
        high = min(low + 1, len(ordered) - 1)
        return _answer(ordered[low] + (ordered[high] - ordered[low]) * (position - low))


class _PercentileDisc(_Percentile):
    continuous = False


class _ListaggDistinct:
    """LISTAGG (DISTINCT x, sep) WITHIN GROUP (ORDER BY x [DESC]): the different
    values, in order, joined."""

    def __init__(self):
        self.values, self.separator, self.descending = [], "", False

    def step(self, value, separator, descending):
        self.separator, self.descending = separator or "", bool(descending)
        if value is not None:
            self.values.append(value)

    def inverse(self, value, separator, descending):
        if value in self.values:
            self.values.remove(value)

    def finalize(self):
        return self.value()

    def value(self):
        if not self.values:
            return None
        distinct = sorted(set(self.values), key=lambda v: (isinstance(v, str), v), reverse=self.descending)
        return self.separator.join(str(v) for v in distinct)


_STATISTICS = [
    ("STDDEV", 1, _statistic(lambda v: _stddev(v, True, zero_for_one=True))),
    ("STDDEV_SAMP", 1, _statistic(lambda v: _stddev(v, True))),
    ("STDDEV_POP", 1, _statistic(lambda v: _stddev(v, False))),
    ("VARIANCE", 1, _statistic(lambda v: _variance(v, True, zero_for_one=True))),
    ("VAR_SAMP", 1, _statistic(lambda v: _variance(v, True))),
    ("VAR_POP", 1, _statistic(lambda v: _variance(v, False))),
    ("MEDIAN", 1, _statistic(_median)),
    ("APPROX_MEDIAN", 1, _statistic(_median)),
    ("STATS_MODE", 1, _statistic(_mode)),
    ("SKEWNESS_POP", 1, _statistic(lambda v: _skewness(v, False))),
    ("SKEWNESS_SAMP", 1, _statistic(lambda v: _skewness(v, True))),
    ("KURTOSIS_POP", 1, _statistic(lambda v: _kurtosis(v, False))),
    ("KURTOSIS_SAMP", 1, _statistic(lambda v: _kurtosis(v, True))),
    ("BIT_AND_AGG", 1, _statistic(lambda v: _bits(v, lambda a, b: a & b))),
    ("BIT_OR_AGG", 1, _statistic(lambda v: _bits(v, lambda a, b: a | b))),
    ("BIT_XOR_AGG", 1, _statistic(lambda v: _bits(v, lambda a, b: a ^ b))),
    ("BOOLEAN_AND_AGG", 1, _statistic(lambda v: None if not v else int(all(v)))),
    ("BOOLEAN_OR_AGG", 1, _statistic(lambda v: None if not v else int(any(v)))),
    ("ANY_VALUE", 1, _AnyValue),
    ("APPROX_COUNT_DISTINCT", 1, _CountDistinct),
    ("CORR", 2, type("_Corr", (_Pairs,), {"compute": staticmethod(_correlation)})),
    ("COVAR_POP", 2, type("_CovarPop", (_Pairs,), {"compute": staticmethod(lambda p: _covariance(p, False))})),
    ("COVAR_SAMP", 2, type("_CovarSamp", (_Pairs,), {"compute": staticmethod(lambda p: _covariance(p, True))})),
    ("sqlingpl_listagg_distinct", 3, _ListaggDistinct),
    ("sqlingpl_percentile_cont", 3, _Percentile),
    ("sqlingpl_percentile_disc", 3, _PercentileDisc),
]
