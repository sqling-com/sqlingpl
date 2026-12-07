"""Built-in PL/SQL functions.

Every entry in ``BUILTINS`` maps an uppercased name to a Python callable taking
the already-evaluated argument list.  Oracle conventions that differ from
Python's and are easy to get wrong:

* String positions are **1-based**, and ``SUBSTR(s, 0, n)`` behaves like
  ``SUBSTR(s, 1, n)``.
* A negative SUBSTR position counts back from the end.
* ``INSTR`` returns 0 -- not -1 -- when the substring is absent.
* The empty string **is NULL**.  ``LENGTH('')`` is NULL, not 0.
* NULL propagates through almost everything; the exceptions (NVL, COALESCE,
  DECODE, CONCAT, ``||``) are handled explicitly.
"""

from __future__ import annotations

import datetime
import hashlib
import math
import re
from decimal import (
    Context, Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN,
    ROUND_HALF_UP,
)

from . import errors, formats
from .types import (
    ORACLE_DIGITS, ORACLE_NUMBER, is_number, normalize_number,
    number_to_string, to_decimal, to_display,
)

BUILTINS = {}


def builtin(*names):
    def register(func):
        for name in names:
            BUILTINS[name.upper()] = func
        return func
    return register


# ---------------------------------------------------------------------------
# Argument coercion helpers
# ---------------------------------------------------------------------------

def _str(value):
    """Coerce to VARCHAR2 the way Oracle's implicit conversion does."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        raise errors.value_error("cannot convert BOOLEAN to a character type")
    if isinstance(value, datetime.datetime):
        return formats.format_date(value, formats.session_date_format())
    if isinstance(value, datetime.date):
        return formats.format_date(
            datetime.datetime.combine(value, datetime.time()),
            formats.session_date_format())
    if is_number(value):
        return number_to_string(value)
    return str(value)


def _num(value):
    return to_decimal(value)


def _int(value, default=None):
    if value is None:
        return default
    decimal_value = to_decimal(value)
    if decimal_value is None:
        return default
    return int(decimal_value.to_integral_value(rounding=ROUND_HALF_UP))


def _date(value):
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, datetime.date):
        return datetime.datetime.combine(value, datetime.time())
    if isinstance(value, str):
        parsed = formats.parse_date(value, None)
        if parsed is None:
            raise errors.value_error("not a valid date: %r" % value)
        return parsed
    raise errors.value_error("cannot convert %s to DATE" % type(value).__name__)


def _empty_is_null(text):
    """Oracle treats the zero-length string as NULL."""
    return None if text == "" else text


def _arg(args, index, default=None):
    return args[index] if len(args) > index else default


# ===========================================================================
# NULL handling
# ===========================================================================

@builtin("NVL")
def _nvl(args):
    value, replacement = args[0], args[1]
    if value is not None:
        return value
    # Oracle converts the replacement to the first argument's type; with the
    # first argument NULL there is nothing to convert to, so pass it through.
    return replacement


@builtin("NVL2")
def _nvl2(args):
    return args[1] if args[0] is not None else args[2]


@builtin("COALESCE")
def _coalesce(args):
    for value in args:
        if value is not None:
            return value
    return None


@builtin("NULLIF")
def _nullif(args):
    return None if _compare_equal(args[0], args[1]) else args[0]


@builtin("DECODE")
def _decode(args):
    """DECODE(expr, s1, r1, s2, r2, ..., default).

    Unlike ``=``, DECODE treats NULL as equal to NULL -- that is the whole
    reason it survives alongside CASE.
    """
    target = args[0]
    i = 1
    while i + 1 < len(args):
        if target is None and args[i] is None:
            return args[i + 1]
        if target is not None and args[i] is not None and _compare_equal(target, args[i]):
            return args[i + 1]
        i += 2
    return args[i] if i < len(args) else None


def _compare_equal(left, right):
    if left is None or right is None:
        return False
    if is_number(left) and is_number(right):
        return to_decimal(left) == to_decimal(right)
    if isinstance(left, str) != isinstance(right, str):
        if is_number(left) or is_number(right):
            try:
                return to_decimal(left) == to_decimal(right)
            except errors.PlsqlError:
                return False
    return left == right


@builtin("GREATEST")
def _greatest(args):
    return _extreme(args, want_max=True)


@builtin("LEAST")
def _least(args):
    return _extreme(args, want_max=False)


def _extreme(args, want_max):
    if any(value is None for value in args):
        return None                                  # NULL poisons both in Oracle
    if all(is_number(value) for value in args):
        values = [to_decimal(value) for value in args]
        return max(values) if want_max else min(values)
    if all(isinstance(value, datetime.datetime) for value in args):
        return max(args) if want_max else min(args)
    texts = [_str(value) for value in args]
    return max(texts) if want_max else min(texts)


# ===========================================================================
# Character functions
# ===========================================================================

@builtin("LENGTH", "LENGTHB", "LENGTHC")
def _length(args):
    text = _str(args[0])
    return None if text in (None, "") else Decimal(len(text))


@builtin("UPPER")
def _upper(args):
    text = _str(args[0])
    return None if text is None else text.upper()


@builtin("LOWER")
def _lower(args):
    text = _str(args[0])
    return None if text is None else text.lower()


@builtin("INITCAP")
def _initcap(args):
    text = _str(args[0])
    if text is None:
        return None
    # Oracle capitalises after any non-alphanumeric, not just whitespace.
    return re.sub(r"[A-Za-z0-9]+",
                  lambda m: m.group(0)[0].upper() + m.group(0)[1:].lower(), text)


@builtin("SUBSTR", "SUBSTRB", "SUBSTRC")
def _substr(args):
    text = _str(args[0])
    if text is None:
        return None
    start = _int(args[1])
    if start is None:
        return None
    length = _int(_arg(args, 2))
    if len(args) > 2 and args[2] is not None and length is not None and length < 1:
        return None                                  # zero/negative length -> NULL
    if start < 0:
        start = max(len(text) + start, 0)
    elif start > 0:
        start -= 1
    # start == 0 means the same as 1 in Oracle
    if start >= len(text):
        return None
    result = text[start:start + length] if length is not None else text[start:]
    return _empty_is_null(result)


@builtin("INSTR")
def _instr(args):
    """INSTR(string, sub [, position [, occurrence]]) -> 1-based index, or 0."""
    text = _str(args[0])
    needle = _str(args[1])
    if text is None or needle is None:
        return None
    position = _int(_arg(args, 2), 1) or 1
    occurrence = _int(_arg(args, 3), 1) or 1
    if occurrence < 1:
        raise errors.value_error("INSTR occurrence must be positive")

    if position > 0:
        index = position - 1
        for _ in range(occurrence):
            found = text.find(needle, index)
            if found == -1:
                return Decimal(0)
            index = found + 1
        return Decimal(found + 1)

    # A negative position searches backwards from that offset.
    index = len(text) + position + 1
    if index < 1:
        return Decimal(0)
    found = -1
    for _ in range(occurrence):
        found = text.rfind(needle, 0, index - 1 + len(needle))
        if found == -1:
            return Decimal(0)
        index = found
        if index < 1:
            if _ + 1 < occurrence:
                return Decimal(0)
            break
    return Decimal(found + 1)


@builtin("REPLACE")
def _replace(args):
    text = _str(args[0])
    if text is None:
        return None
    search = _str(args[1])
    if not search:
        return _empty_is_null(text)
    replacement = _str(_arg(args, 2)) or ""
    return _empty_is_null(text.replace(search, replacement))


@builtin("TRANSLATE")
def _translate(args):
    text, source, target = _str(args[0]), _str(args[1]), _str(args[2])
    if text is None or source is None or target is None:
        return None
    out = []
    for ch in text:
        index = source.find(ch)
        if index == -1:
            out.append(ch)
        elif index < len(target):
            out.append(target[index])
        # A character past the end of the target string is deleted.
    return _empty_is_null("".join(out))


@builtin("CONCAT")
def _concat(args):
    left = _str(args[0]) or ""
    right = _str(args[1]) or ""
    return _empty_is_null(left + right)


@builtin("LPAD")
def _lpad(args):
    return _pad(args, left=True)


@builtin("RPAD")
def _rpad(args):
    return _pad(args, left=False)


def _pad(args, left):
    text = _str(args[0])
    if text is None:
        return None
    width = _int(args[1])
    if width is None or width <= 0:
        return None
    fill = _str(_arg(args, 2)) or " "
    if not fill:
        return None
    if len(text) >= width:
        return text[:width]
    padding = (fill * ((width - len(text)) // len(fill) + 1))[:width - len(text)]
    return padding + text if left else text + padding


@builtin("LTRIM")
def _ltrim(args):
    text = _str(args[0])
    if text is None:
        return None
    chars = _str(_arg(args, 1)) or " "
    return _empty_is_null(text.lstrip(chars))


@builtin("RTRIM")
def _rtrim(args):
    text = _str(args[0])
    if text is None:
        return None
    chars = _str(_arg(args, 1)) or " "
    return _empty_is_null(text.rstrip(chars))


@builtin("TRIM")
def _trim(args):
    text = _str(args[0])
    if text is None:
        return None
    chars = _str(_arg(args, 1)) or " "
    return _empty_is_null(text.strip(chars))


@builtin("TRIM_QUALIFIED")
def _trim_qualified(args):
    """Backs the ``TRIM(LEADING 'x' FROM s)`` syntax form."""
    where, text = args[0], _str(args[1])
    if text is None:
        return None
    char = _str(_arg(args, 2)) or " "
    if len(char) != 1:
        raise errors.value_error("TRIM set should have only one character")
    if where == "LEADING":
        return _empty_is_null(text.lstrip(char))
    if where == "TRAILING":
        return _empty_is_null(text.rstrip(char))
    return _empty_is_null(text.strip(char))


@builtin("ASCII")
def _ascii(args):
    text = _str(args[0])
    return None if not text else Decimal(ord(text[0]))


@builtin("CHR")
def _chr(args):
    code = _int(args[0])
    return None if code is None else chr(code)


@builtin("NCHR")
def _nchr(args):
    """The national character with this code point: NCHR(65279) is U+FEFF."""
    code = _int(args[0])
    return None if code is None else chr(code)


@builtin("UNISTR")
def _unistr(args):
    """``\\XXXX`` (four hex digits, a UTF-16 unit) is that character, ``\\\\`` a
    backslash: UNISTR('caf\\00E9') is 'café'. A surrogate pair makes one
    character, as Oracle's AL16UTF16 does."""
    text = _str(args[0])
    if text is None:
        return None
    units, i, n = [], 0, len(text)
    while i < n:
        if text[i] == "\\":
            if text[i + 1:i + 2] == "\\":
                units.append(ord("\\"))
                i += 2
                continue
            code = text[i + 1:i + 5]
            if len(code) == 4 and all(c in "0123456789abcdefABCDEF" for c in code):
                units.append(int(code, 16))
                i += 5
                continue
            raise errors.PlsqlError(-43, "invalid Unicode escape in UNISTR: %r" % text[i:i + 5])
        units.append(ord(text[i]))
        i += 1
    raw = b"".join(u.to_bytes(2, "little") if u <= 0xFFFF else chr(u).encode("utf-16-le") for u in units)
    return _empty_is_null(raw.decode("utf-16-le", errors="replace"))


@builtin("REVERSE")
def _reverse(args):
    text = _str(args[0])
    return None if text is None else _empty_is_null(text[::-1])


@builtin("SOUNDEX")
def _soundex(args):
    text = _str(args[0])
    if not text:
        return None
    return soundex(text)


def soundex(text):
    """Standard American Soundex.  Shared with the SQLite UDF registration."""
    text = re.sub(r"[^A-Za-z]", "", text).upper()
    if not text:
        return None
    mapping = {}
    for group, code in (("BFPV", "1"), ("CGJKQSXZ", "2"), ("DT", "3"),
                        ("L", "4"), ("MN", "5"), ("R", "6")):
        for ch in group:
            mapping[ch] = code
    result = text[0]
    previous = mapping.get(text[0], "")
    for ch in text[1:]:
        code = mapping.get(ch, "")
        if code and code != previous:
            result += code
            if len(result) == 4:
                break
        if ch not in "HW":
            previous = code
    return (result + "000")[:4]


@builtin("REGEXP_SUBSTR")
def _regexp_substr(args):
    text, pattern = _str(args[0]), _str(args[1])
    if text is None or pattern is None:
        return None
    position = _int(_arg(args, 2), 1) or 1
    occurrence = _int(_arg(args, 3), 1) or 1
    flags = _regex_flags(_str(_arg(args, 4)))
    group = _int(_arg(args, 5), 0) or 0
    matches = list(re.finditer(_oracle_regex(pattern), text[position - 1:], flags))
    if len(matches) < occurrence:
        return None
    match = matches[occurrence - 1]
    try:
        return _empty_is_null(match.group(group))
    except (IndexError, re.error):
        return None


@builtin("REGEXP_INSTR")
def _regexp_instr(args):
    text, pattern = _str(args[0]), _str(args[1])
    if text is None or pattern is None:
        return None
    position = _int(_arg(args, 2), 1) or 1
    occurrence = _int(_arg(args, 3), 1) or 1
    return_end = _int(_arg(args, 4), 0) or 0
    flags = _regex_flags(_str(_arg(args, 5)))
    matches = list(re.finditer(_oracle_regex(pattern), text[position - 1:], flags))
    if len(matches) < occurrence:
        return Decimal(0)
    match = matches[occurrence - 1]
    offset = position - 1
    return Decimal((match.end() if return_end else match.start()) + offset + 1)


@builtin("REGEXP_REPLACE")
def _regexp_replace(args):
    text, pattern = _str(args[0]), _str(args[1])
    if text is None or pattern is None:
        return None
    replacement = _str(_arg(args, 2)) or ""
    # Oracle writes backreferences as \1; Python wants \1 too, so only the
    # escaping of a literal backslash differs.
    replacement = re.sub(r"\\(\d)", r"\\\1", replacement)
    position = _int(_arg(args, 3), 1) or 1
    occurrence = _int(_arg(args, 4), 0) or 0          # 0: every match
    flags = _regex_flags(_str(_arg(args, 5)))
    head, rest = text[:position - 1], text[position - 1:]
    compiled = re.compile(_oracle_regex(pattern), flags)
    if occurrence == 0:
        return _empty_is_null(head + compiled.sub(replacement, rest))
    for k, match in enumerate(compiled.finditer(rest), 1):
        if k == occurrence:
            return _empty_is_null(head + rest[:match.start()] + match.expand(replacement) + rest[match.end():])
    return _empty_is_null(text)


@builtin("REGEXP_LIKE")
def _regexp_like(args):
    text, pattern = _str(args[0]), _str(args[1])
    if text is None or pattern is None:
        return None
    flags = _regex_flags(_str(_arg(args, 2)))
    return re.search(_oracle_regex(pattern), text, flags) is not None


@builtin("REGEXP_COUNT")
def _regexp_count(args):
    text, pattern = _str(args[0]), _str(args[1])
    if text is None or pattern is None:
        return None
    position = _int(_arg(args, 2), 1) or 1
    flags = _regex_flags(_str(_arg(args, 3)))
    return Decimal(len(re.findall(_oracle_regex(pattern), text[position - 1:], flags)))


def _regex_flags(modifiers):
    flags = 0
    for ch in (modifiers or ""):
        if ch == "i":
            flags |= re.IGNORECASE
        elif ch == "m":
            flags |= re.MULTILINE
        elif ch == "n":
            flags |= re.DOTALL
        elif ch == "x":
            flags |= re.VERBOSE
    return flags


_POSIX_CLASSES = {
    "alpha": "a-zA-Z", "digit": "0-9", "alnum": "a-zA-Z0-9", "space": r"\s",
    "upper": "A-Z", "lower": "a-z", "punct": r"!-/:-@\[-`{-~", "xdigit": "0-9A-Fa-f",
    "cntrl": r"\x00-\x1f\x7f", "print": r"\x20-\x7e", "graph": r"\x21-\x7e",
    "blank": r" \t",
}


def _oracle_regex(pattern):
    """An Oracle (POSIX) regular expression in Python's syntax.

    Inside a bracket expression POSIX reads differently from Python: a ``]``
    straight after ``[`` or ``[^`` is a literal, a ``[`` is a literal, and
    ``[:class:]`` names a class. ``[][|<>]`` is Oracle's "any of ] [ | < >";
    ``[[:cntrl:]]`` any control character -- which, left as it was, Python
    read as one of ``[ : c n t r l`` followed by a ``]``.
    """
    out, i, n = [], 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            out.append(pattern[i:i + 2])
            i += 2
            continue
        if ch != "[":
            out.append(ch)
            i += 1
            continue
        out.append("[")
        i += 1
        if i < n and pattern[i] == "^":
            out.append("^")
            i += 1
        if i < n and pattern[i] == "]":
            out.append("\\]")
            i += 1
        while i < n and pattern[i] != "]":
            if pattern.startswith("[:", i):
                end = pattern.find(":]", i + 2)
                name = pattern[i + 2:end] if end > 0 else ""
                if name in _POSIX_CLASSES:
                    out.append(_POSIX_CLASSES[name])
                    i = end + 2
                    continue
            if pattern[i] == "[":
                out.append("\\[")
            elif pattern[i] == "\\" and i + 1 < n:
                out.append(pattern[i:i + 2])
                i += 1
            else:
                out.append(pattern[i])
            i += 1
        if i < n:
            out.append("]")
            i += 1
    return "".join(out)


# ===========================================================================
# Numeric functions
# ===========================================================================

@builtin("ABS")
def _abs(args):
    value = _num(args[0])
    return None if value is None else abs(value)


@builtin("CEIL")
def _ceil(args):
    value = _num(args[0])
    return None if value is None else Decimal(math.ceil(value))


@builtin("FLOOR")
def _floor(args):
    value = _num(args[0])
    return None if value is None else Decimal(math.floor(value))


@builtin("ROUND")
def _round(args):
    if isinstance(args[0], (datetime.datetime, datetime.date)):
        return _round_date(args)
    value = _num(args[0])
    if value is None:
        return None
    digits = _int(_arg(args, 1), 0) or 0
    quantum = Decimal(1).scaleb(-digits)
    try:
        return normalize_number(value.quantize(quantum, rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return value


@builtin("TRUNC", "TRUNCATE")
def _trunc(args):
    if isinstance(args[0], (datetime.datetime, datetime.date)):
        return _trunc_date(args)
    value = _num(args[0])
    if value is None:
        return None
    digits = _int(_arg(args, 1), 0) or 0
    quantum = Decimal(1).scaleb(-digits)
    try:
        return normalize_number(value.quantize(quantum, rounding=ROUND_DOWN))
    except InvalidOperation:
        return value


def _whole_quotient(left, right, rounding):
    """left/right reduced to a whole number, computed wide enough to be exact.

    MOD and REMAINDER both need the *integer* part of a quotient, and at a
    fixed 38 digits that part is not recoverable once the operands are long:
    MOD(12345678901234567890123456789012345678, 7) came back -987654322,
    which is not even in range for a remainder of 7. The quotient is taken at
    whatever width the operands need, and only the final subtraction is done
    in Oracle's own.
    """
    digits = (len(left.as_tuple().digits) + len(right.as_tuple().digits) + 4)
    wide = Context(prec=max(ORACLE_DIGITS, digits), rounding=rounding)
    return wide.divide(left, right).quantize(Decimal(1), rounding=rounding,
                                             context=wide)


@builtin("MOD")
def _mod(args):
    left, right = _num(args[0]), _num(args[1])
    if left is None or right is None:
        return None
    if right == 0:
        return left                       # Oracle's MOD(x, 0) is x, not an error
    # Oracle's MOD takes the sign of the dividend (like C), unlike Python's %:
    # n1 - n2 * TRUNC(n1/n2), so the quotient truncates toward zero.
    quotient = _whole_quotient(left, right, ROUND_DOWN)
    return normalize_number(
        ORACLE_NUMBER.subtract(left, ORACLE_NUMBER.multiply(right, quotient)))


@builtin("REMAINDER")
def _remainder(args):
    left, right = _num(args[0]), _num(args[1])
    if left is None or right is None:
        return None
    if right == 0:
        raise errors.zero_divide()
    # REMAINDER rounds the quotient to nearest instead of truncating.
    quotient = _whole_quotient(left, right, ROUND_HALF_EVEN)
    return normalize_number(
        ORACLE_NUMBER.subtract(left, ORACLE_NUMBER.multiply(right, quotient)))


@builtin("POWER")
def _power(args):
    base, exponent = _num(args[0]), _num(args[1])
    if base is None or exponent is None:
        return None
    try:
        return _to_number(math.pow(float(base), float(exponent)))
    except (ValueError, OverflowError):
        raise errors.value_error("POWER argument out of range") from None


@builtin("SQRT")
def _sqrt(args):
    value = _num(args[0])
    if value is None:
        return None
    if value < 0:
        raise errors.value_error("SQRT of a negative number")
    return _to_number(math.sqrt(float(value)))


@builtin("EXP")
def _exp(args):
    value = _num(args[0])
    return None if value is None else _to_number(math.exp(float(value)))


@builtin("LN")
def _ln(args):
    value = _num(args[0])
    if value is None:
        return None
    if value <= 0:
        raise errors.value_error("LN argument must be positive")
    return _to_number(math.log(float(value)))


@builtin("LOG")
def _log(args):
    base, value = _num(args[0]), _num(args[1])
    if base is None or value is None:
        return None
    if value <= 0 or base <= 0 or base == 1:
        raise errors.value_error("LOG argument out of range")
    return _to_number(math.log(float(value), float(base)))


@builtin("SIGN")
def _sign(args):
    value = _num(args[0])
    if value is None:
        return None
    return Decimal(0) if value == 0 else Decimal(1 if value > 0 else -1)


for _name, _fn in (("SIN", math.sin), ("COS", math.cos), ("TAN", math.tan),
                   ("ASIN", math.asin), ("ACOS", math.acos), ("ATAN", math.atan),
                   ("SINH", math.sinh), ("COSH", math.cosh), ("TANH", math.tanh)):
    def _make_trig(fn=_fn, name=_name):
        def _trig(args):
            value = _num(args[0])
            if value is None:
                return None
            try:
                return _to_number(fn(float(value)))
            except ValueError:
                raise errors.value_error("%s argument out of range" % name) from None
        return _trig
    BUILTINS[_name] = _make_trig()


@builtin("ATAN2")
def _atan2(args):
    y, x = _num(args[0]), _num(args[1])
    if y is None or x is None:
        return None
    return _to_number(math.atan2(float(y), float(x)))


@builtin("BITAND")
def _bitand(args):
    left, right = _int(args[0]), _int(args[1])
    if left is None or right is None:
        return None
    return Decimal(left & right)


@builtin("WIDTH_BUCKET")
def _width_bucket(args):
    value, low, high = _num(args[0]), _num(args[1]), _num(args[2])
    count = _int(args[3])
    if None in (value, low, high, count):
        return None
    if value < low:
        return Decimal(0)
    if value >= high:
        return Decimal(count + 1)
    return Decimal(int((value - low) / (high - low) * count) + 1)


def _to_number(value):
    """Wrap a float result back into the Decimal domain without noise digits."""
    if value != value or value in (float("inf"), float("-inf")):
        raise errors.value_error("numeric overflow")
    return normalize_number(Decimal(repr(value)))


# ===========================================================================
# Date and time
# ===========================================================================

@builtin("SYSDATE")
def _sysdate(args):
    return datetime.datetime.now().replace(microsecond=0)


@builtin("SYSTIMESTAMP", "CURRENT_TIMESTAMP", "LOCALTIMESTAMP")
def _systimestamp(args):
    return datetime.datetime.now()


@builtin("CURRENT_DATE")
def _current_date(args):
    return datetime.datetime.now().replace(microsecond=0)


@builtin("ADD_MONTHS")
def _add_months(args):
    date = _date(args[0])
    months = _int(args[1])
    if date is None or months is None:
        return None
    return add_months(date, months)


# NEW_TIME's zones, hours from GMT (Oracle's fixed list; BST/BDT are Bering).
NEW_TIME_ZONES = {"AST": -4, "ADT": -3, "BST": -11, "BDT": -10, "CST": -6, "CDT": -5,
                  "EST": -5, "EDT": -4, "GMT": 0, "HST": -10, "HDT": -9, "MST": -7,
                  "MDT": -6, "NST": -3.5, "PST": -8, "PDT": -7, "YST": -9, "YDT": -8}


def new_time(date, zone1, zone2):
    """``NEW_TIME(d, z1, z2)``: the date and time in z2 when it is d in z1."""
    if date is None or zone1 is None or zone2 is None:
        return None
    try:
        hours = NEW_TIME_ZONES[str(zone2).strip().upper()] - NEW_TIME_ZONES[str(zone1).strip().upper()]
    except KeyError:
        raise errors.PlsqlError(-1857, "not a valid time zone")
    return date + datetime.timedelta(hours=hours)


@builtin("NEW_TIME")
def _new_time(args):
    return new_time(_date(args[0]), args[1] if len(args) > 1 else None,
                    args[2] if len(args) > 2 else None)


def add_months(date, months):
    """Oracle's ADD_MONTHS: clamps to the last day when the target is shorter,
    and keeps end-of-month anchored to end-of-month."""
    total = date.month - 1 + months
    year = date.year + total // 12
    month = total % 12 + 1
    last_day = _days_in_month(year, month)
    was_last_day = date.day == _days_in_month(date.year, date.month)
    day = last_day if was_last_day else min(date.day, last_day)
    return date.replace(year=year, month=month, day=day)


def _days_in_month(year, month):
    import calendar
    return calendar.monthrange(year, month)[1]


@builtin("MONTHS_BETWEEN")
def _months_between(args):
    later, earlier = _date(args[0]), _date(args[1])
    if later is None or earlier is None:
        return None
    months = (later.year - earlier.year) * 12 + (later.month - earlier.month)
    if later.day == earlier.day or (
            later.day == _days_in_month(later.year, later.month)
            and earlier.day == _days_in_month(earlier.year, earlier.month)):
        return Decimal(months)
    # Oracle uses a fixed 31-day month for the fractional part.
    seconds = ((later.day - earlier.day) * 86400
               + (later.hour - earlier.hour) * 3600
               + (later.minute - earlier.minute) * 60
               + (later.second - earlier.second))
    # Oracle's 38 digits, not Python's 28: the fraction here is where the
    # difference shows, and MONTHS_BETWEEN is compared against literals.
    return normalize_number(ORACLE_NUMBER.add(
        Decimal(months),
        ORACLE_NUMBER.divide(Decimal(seconds), Decimal(31 * 86400))))


@builtin("LAST_DAY")
def _last_day(args):
    date = _date(args[0])
    if date is None:
        return None
    return date.replace(day=_days_in_month(date.year, date.month))


@builtin("NEXT_DAY")
def _next_day(args):
    date = _date(args[0])
    name = _str(args[1])
    if date is None or name is None:
        return None
    target = None
    upper = name.strip().upper()
    for index, full in enumerate(formats.DAY_FULL):
        if full.startswith(upper) or formats.DAY_ABBR[index] == upper[:3]:
            target = index
            break
    if target is None:
        raise errors.value_error("invalid day of the week: %r" % name)
    delta = (target - date.weekday()) % 7 or 7
    return date + datetime.timedelta(days=delta)


@builtin("EXTRACT")
def _extract(args):
    field = _str(args[0]).upper()
    source = args[1]
    if source is None:
        return None
    date = _date(source)
    mapping = {
        "YEAR": date.year, "MONTH": date.month, "DAY": date.day,
        "HOUR": date.hour, "MINUTE": date.minute,
    }
    if field == "SECOND":
        return normalize_number(Decimal(date.second) +
                                Decimal(date.microsecond) / Decimal(1000000))
    if field in mapping:
        return Decimal(mapping[field])
    raise errors.value_error("cannot EXTRACT %s" % field)


def _trunc_date(args):
    date = _date(args[0])
    unit = (_str(_arg(args, 1)) or "DD").upper()
    return truncate_date(date, unit)


# Oracle's date format units for TRUNC and ROUND, as groups.  Checked against
# Oracle 23ai over boundary dates (tests/oracle_diff/date_functions*).
_YEAR_UNITS = {"SYYYY", "YYYY", "YEAR", "SYEAR", "YYY", "YY", "Y"}
_ISO_YEAR_UNITS = {"IYYY", "IYY", "IY", "I"}
_MONTH_UNITS = {"MONTH", "MON", "MM", "RM"}
_DAY_UNITS = {"DDD", "DD", "J"}
_WEEKDAY_UNITS = {"DAY", "DY", "D"}
_HOUR_UNITS = {"HH", "HH12", "HH24"}


def _midnight(date):
    return date.replace(hour=0, minute=0, second=0, microsecond=0)


def _iso_year_start(year):
    """The Monday of the week holding 4 January: where ISO year ``year`` starts."""
    jan4 = datetime.datetime(year, 1, 4)
    return jan4 - datetime.timedelta(days=jan4.weekday())


def truncate_date(date, unit):
    """TRUNC(date, unit), as Oracle does it."""
    unit = unit.upper()
    if unit in ("CC", "SCC"):
        # A century runs from xx01 to (xx+1)00: 1950 is in the one from 1901.
        return datetime.datetime((date.year - 1) // 100 * 100 + 1, 1, 1)
    if unit in _YEAR_UNITS:
        return datetime.datetime(date.year, 1, 1)
    if unit in _ISO_YEAR_UNITS:
        return _iso_year_start(date.isocalendar()[0])
    if unit == "Q":
        return datetime.datetime(date.year, (date.month - 1) // 3 * 3 + 1, 1)
    if unit in _MONTH_UNITS:
        return datetime.datetime(date.year, date.month, 1)
    if unit == "IW":
        # The ISO week starts on Monday.
        return _midnight(date) - datetime.timedelta(days=date.weekday())
    if unit in ("WW", "W"):
        # Weeks counted from the year's (WW) or the month's (W) first day: back to the
        # last day that falls on the same weekday as that first day.
        first = date.replace(month=1, day=1) if unit == "WW" else date.replace(day=1)
        return _midnight(date) - datetime.timedelta(days=(date.weekday() - first.weekday()) % 7)
    if unit in _WEEKDAY_UNITS:
        # The territory's first day of the week: Sunday for AMERICA.
        return _midnight(date) - datetime.timedelta(days=(date.weekday() + 1) % 7)
    if unit in _HOUR_UNITS:
        return date.replace(minute=0, second=0, microsecond=0)
    if unit == "MI":
        return date.replace(second=0, microsecond=0)
    return _midnight(date)            # DD, DDD, J -- and a unit it does not know


def round_date(date, unit, plsql=False):
    """ROUND(date, unit), as Oracle does it.

    ``plsql``: PL/SQL's ROUND (the STANDARD package's) is not SQL's for the
    week units -- it shifts half a week and truncates, which can carry into
    the next month or year; SQL's measures from the date's own week, and its
    IW does not round up into the next calendar year.  Oracle answers the two
    differently, so both are kept.
    """
    unit = unit.upper()
    start = truncate_date(date, unit)
    if unit in ("CC", "SCC"):
        # Up from the 51st year: 1950 is 1901, 1951 is 2001.
        return start.replace(year=start.year + 100) if date.year - start.year >= 50 else start
    if unit in _YEAR_UNITS:
        return start.replace(year=start.year + 1) if date.month >= 7 else start
    if unit in _ISO_YEAR_UNITS:
        # From 1 July, the ISO year of the same day a year on: 1950-12-31 is
        # 1951-12-31, the Monday ISO year 1952 starts on.
        return truncate_date(add_months(date, 12), unit) if date.month >= 7 else start
    if unit == "Q":
        # Up from the 16th of the quarter's second month.
        return add_months(start, 3) if date >= start.replace(month=start.month + 1, day=16) else start
    if unit in _MONTH_UNITS:
        return add_months(start, 1) if date.day >= 16 else start
    if unit in ("WW", "IW", "W") or unit in _WEEKDAY_UNITS:
        half = datetime.timedelta(days=3, hours=12)
        if plsql:
            return truncate_date(date + half, unit)
        up = start + datetime.timedelta(days=7)
        if date - start >= half and not (unit == "IW" and up.year != date.year):
            return up
        return start
    if unit in _HOUR_UNITS:
        return truncate_date(date + datetime.timedelta(minutes=30), unit)
    if unit == "MI":
        return truncate_date(date + datetime.timedelta(seconds=30), unit)
    return truncate_date(date + datetime.timedelta(hours=12), "DD")


def _round_date(args):
    date = _date(args[0])
    unit = (_str(_arg(args, 1)) or "DD").upper()
    return round_date(date, unit, plsql=True)


@builtin("NUMTODSINTERVAL", "NUMTOYMINTERVAL")
def _num_to_interval(args):
    """Returned as a day count so that ``date + NUMTODSINTERVAL(n, 'DAY')`` works."""
    value = _num(args[0])
    unit = (_str(args[1]) or "DAY").upper()
    if value is None:
        return None
    factors = {"DAY": 1, "HOUR": Decimal(1) / 24, "MINUTE": Decimal(1) / 1440,
               "SECOND": Decimal(1) / 86400}
    if unit in factors:
        return normalize_number(value * factors[unit])
    raise errors.value_error("unsupported interval unit %r" % unit)


# ===========================================================================
# Conversion
# ===========================================================================

@builtin("TO_CHAR", "TO_NCHAR")
def _to_char(args):
    value = args[0]
    mask = _str(_arg(args, 1))
    if value is None:
        return None
    if isinstance(value, (datetime.datetime, datetime.date)):
        return formats.format_date(_date(value), mask)
    if is_number(value):
        return formats.format_number(value, mask)
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"        # 23ai
    return _str(value)


@builtin("TO_NUMBER")
def _to_number_builtin(args):
    value = args[0]
    if value is None:
        return None
    if isinstance(value, bool):
        return Decimal(1 if value else 0)         # 23ai
    if is_number(value):
        return to_decimal(value)
    result = formats.parse_number(_str(value), _str(_arg(args, 1)))
    if result is formats._INVALID or result is None:
        # In PL/SQL a failed conversion is VALUE_ERROR (ORA-06502), not SQL's
        # INVALID_NUMBER (ORA-01722): WHEN VALUE_ERROR is what catches it.
        raise errors.value_error("character to number conversion error")
    return normalize_number(result)


@builtin("TO_DATE")
def _to_date(args):
    value = args[0]
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value
    result = formats.parse_date(_str(value), _str(_arg(args, 1)))
    if result is None:
        raise errors.PlsqlError(
            -1861, "literal does not match format string (%r)" % value)
    return result


@builtin("TO_TIMESTAMP")
def _to_timestamp(args):
    return _to_date(args)


@builtin("TO_TIMESTAMP_TZ")
def _to_timestamp_tz(args):
    from .sql_functions import without_zone
    if args and isinstance(args[0], str):
        value, mask = without_zone(args[0], _str(_arg(args, 1)))
        args = [value, mask] + list(args[2:])
    return _to_date(args)


@builtin("CAST")
def _cast(args):
    return args[0]


@builtin("SYS_GUID")
def _sys_guid(args):
    import uuid
    return uuid.uuid4().hex.upper()


@builtin("EMPTY_CLOB")
def _empty_clob(args):
    return ""                         # as DBMS_LOB.EMPTY_CLOB: a LOB of no length


@builtin("EMPTY_BLOB")
def _empty_blob(args):
    return b""


@builtin("ORA_HASH")
def _ora_hash(args):
    value = _str(args[0]) or ""
    buckets = _int(_arg(args, 1), 4294967295) or 4294967295
    digest = hashlib.md5(value.encode("utf-8")).hexdigest()
    return Decimal(int(digest[:8], 16) % (buckets + 1))


@builtin("USER", "SESSION_USER", "CURRENT_USER")
def _user(args):
    # The same answer SQL's USER() gives: ``v := USER`` in PL/SQL and
    # ``WHERE username = USER`` in its SELECT must agree, and only
    # session_user() knows about CONNECT and a host's per-session user.
    from .sql_functions import session_user
    return session_user()


@builtin("USERENV", "SYS_CONTEXT")
def _userenv(args):
    """``USERENV(x)`` is the pre-9i spelling of SYS_CONTEXT('USERENV', x);
    ``SYS_CONTEXT(ns, attr)`` is the full form a VPD policy reads.  Both
    delegate to ``sql_functions._sys_context`` so the answers for USERENV
    attributes, CLIENT_IDENTIFIER, and any application-context namespace
    stay consistent between the PL/SQL path and the SQL path."""
    from . import sql_functions as _sql_functions
    if len(args) == 1:
        return _sql_functions._sys_context(["USERENV", args[0]])
    return _sql_functions._sys_context(args)


@builtin("DUMP")
def _dump(args):
    value = args[0]
    return "Typ=%s Len=%d: %s" % (
        type(value).__name__.upper(), len(to_display(value)), to_display(value))


@builtin("VSIZE")
def _vsize(args):
    return None if args[0] is None else Decimal(len(to_display(args[0])))
