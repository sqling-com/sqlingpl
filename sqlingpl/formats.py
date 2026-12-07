"""Oracle format models for TO_CHAR / TO_DATE / TO_NUMBER.

Two independent little engines:

* ``format_number`` / ``parse_number`` implement the numeric format model
  (``'999,999.00'``, ``'FM$9,999.99'``, ``'0999MI'``).
* ``format_date`` / ``parse_date`` implement the datetime format model
  (``'DD-MON-YYYY HH24:MI:SS'``).

Both work by longest-token-first matching against the mask, which is what makes
``MM`` beat ``M`` and ``HH24`` beat ``HH``.  DbBasic's ``Formatter`` had the
same job for BASIC's ``PRINT USING`` masks; the number-padding approach here is
the same idea rebuilt around Oracle's rules.
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime
import functools
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

MONTH_ABBR = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
              "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
MONTH_FULL = ["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY",
              "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"]
DAY_ABBR = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
DAY_FULL = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY",
            "FRIDAY", "SATURDAY", "SUNDAY"]

# What a date becomes as text when nothing names a mask: TO_CHAR(d) and an
# implicit DATE -> VARCHAR2.  ISO order, not Oracle's NLS default DD-MON-RR:
# it reads the same in every locale and sorts as text, and it is the default
# everywhere else in sqling (formsrt's items, reportsrt).  TO_DATE without a
# mask still reads DD-MON-RR, so code written for Oracle's default parses.
DEFAULT_DATE_FORMAT = "YYYY-MM-DD"

# ALTER SESSION SET NLS_DATE_FORMAT: the session's own default, in place of
# DEFAULT_DATE_FORMAT.  A context variable, set while an interpreter runs
# (Interpreter.session_formats), so sessions sharing a process -- the Runner's
# workspaces, owart's requests -- never see one another's.  None: not set.
_NLS_DATE_FORMAT = contextvars.ContextVar("sqlingpl_nls_date_format", default=None)


def nls_date_format():
    """The session's NLS_DATE_FORMAT, or None when it has not set one."""
    return _NLS_DATE_FORMAT.get()


def session_date_format():
    """The mask a date takes when none is named: the session's, else ours."""
    return _NLS_DATE_FORMAT.get() or DEFAULT_DATE_FORMAT


@contextlib.contextmanager
def session_formats(date_format):
    """Run with ``date_format`` as the session's NLS_DATE_FORMAT."""
    token = _NLS_DATE_FORMAT.set(date_format)
    try:
        yield
    finally:
        _NLS_DATE_FORMAT.reset(token)


def set_nls_date_format(date_format):
    """For the rest of the current run (ALTER SESSION mid-script)."""
    _NLS_DATE_FORMAT.set(date_format)


# ===========================================================================
# Numbers
# ===========================================================================

_ROMAN = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"),
          (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"),
          (5, "V"), (4, "IV"), (1, "I")]


def format_number(value, mask=None):
    """Render a number under an Oracle numeric format model.

    With no mask, Oracle converts to "a VARCHAR2 value exactly long enough to
    hold its significant digits" -- no padding, no grouping, and no blank in
    front of a positive number.  The blank belongs to the *masked* form, where
    it is the sign position that TO_CHAR(1234, '9999') reserves and FM
    removes; reserving one here as well put a stray space into every
    'Total: ' || TO_CHAR(n).

    The leading zero of a fraction does go, though: Oracle renders 0.5 as
    ".5" unless a mask says otherwise.
    """
    if value is None:
        return None
    number = _as_decimal(value)
    if number is None:
        return None

    if mask is None:
        from .types import number_to_string
        return number_to_string(number)

    mask_upper = mask.upper()

    # Directives that take over the whole conversion.
    if "RN" in mask_upper:
        fill = not mask_upper.startswith("FM")
        roman = _to_roman(int(number))
        if "rn" in mask:                       # lowercase mask asks for "xiv"
            roman = roman.lower()
        return roman.rjust(15) if fill else roman
    if "X" in mask_upper and set(mask_upper.replace("FM", "").replace("0", "")) <= {"X"}:
        digits = mask_upper.count("X")
        text = format(int(number), "X" if "X" in mask else "x")
        return text.rjust(digits + 1)

    suppress_pad = mask_upper.startswith("FM")
    if suppress_pad:
        mask = mask[2:]
        mask_upper = mask_upper[2:]

    # Trailing / leading sign directives.
    trailing_minus = mask_upper.endswith("MI")
    parens = mask_upper.endswith("PR")
    leading_sign = mask_upper.startswith("S")
    trailing_sign = mask_upper.endswith("S") and not leading_sign
    for suffix, present in (("MI", trailing_minus), ("PR", parens), ("S", trailing_sign)):
        if present:
            mask, mask_upper = mask[:-len(suffix)], mask_upper[:-len(suffix)]
    if leading_sign:
        mask, mask_upper = mask[1:], mask_upper[1:]

    dollar = "$" in mask_upper
    mask_core = mask_upper.replace("$", "")

    if "EEEE" in mask_core:
        return _format_scientific(number, mask_core, suppress_pad)

    # Split the mask at the decimal point.
    if "." in mask_core:
        int_mask, frac_mask = mask_core.split(".", 1)
    elif "D" in mask_core:
        int_mask, frac_mask = mask_core.split("D", 1)
    else:
        int_mask, frac_mask = mask_core, ""

    scale = sum(1 for ch in frac_mask if ch in "90")
    negative = number < 0
    try:
        rounded = abs(number).quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return "#" * max(len(mask_core), 1)

    int_digits_wanted = sum(1 for ch in int_mask if ch in "90")
    integral_text = str(int(rounded))
    if integral_text == "0" and int_mask and "0" not in int_mask:
        integral_text = ""              # bare 9s suppress a lone leading zero

    if len(integral_text) > int_digits_wanted and int_digits_wanted > 0:
        return "#" * (len(mask_core) + 1)

    body = _apply_integer_mask(int_mask, integral_text)
    if scale:
        frac_text = str(rounded).split(".")[1] if "." in str(rounded) else "0" * scale
        frac_text = frac_text.ljust(scale, "0")[:scale]
        if suppress_pad:
            # FM drops trailing zeros in the fraction, but only past the last
            # mandatory "0" position: FM9.99 of 1.10 is "1.1", FM9.00 is "1.10".
            mandatory = frac_mask.rfind("0") + 1
            frac_text = frac_text[:mandatory] + frac_text[mandatory:].rstrip("0")
        if frac_text:
            body = body + "." + frac_text
    elif mask_core.endswith(".") or mask_core.endswith("D"):
        body += "."

    if dollar:
        body = "$" + body.lstrip() if suppress_pad else _insert_dollar(body)

    if suppress_pad:
        # FM suppresses padding *blanks* only.  Leading zeros written by a "0"
        # in the mask are deliberate and must survive: FM0999 of 7 is "0007".
        body = body.strip()

    # Apply the sign.
    if parens:
        return ("<%s>" % body.strip()) if negative else (body + " " if not suppress_pad else body)
    if trailing_minus:
        return body + ("-" if negative else (" " if not suppress_pad else ""))
    if leading_sign or trailing_sign:
        sign = "-" if negative else "+"
        return (sign + body) if leading_sign else (body + sign)
    # Without FM, Oracle reserves one extra leading position for the sign, so
    # the field is one wider than the mask.
    if negative:
        return "-" + body if suppress_pad else _prefix_sign(" " + body, "-")
    return body if suppress_pad else _prefix_sign(" " + body, " ")


def _apply_integer_mask(int_mask, digits):
    """Lay ``digits`` into the integer part of the mask, right-aligned.

    A "0" anywhere in the mask forces zero-fill from that position rightwards,
    so "0999" of 7 is "0007" and not "0  7" -- the zero is not just about its
    own position.  "9" positions with no digit stay blank.
    """
    leftmost_zero = int_mask.find("0")
    out = []
    digit_index = len(digits) - 1
    for position in range(len(int_mask) - 1, -1, -1):
        ch = int_mask[position]
        if ch in "90":
            if digit_index >= 0:
                out.append(digits[digit_index])
                digit_index -= 1
            elif leftmost_zero != -1 and position >= leftmost_zero:
                out.append("0")
            else:
                out.append(" ")
        elif ch in ",G":
            # Grouping separators vanish when there is no digit to their left.
            out.append("," if digit_index >= 0 else " ")
        else:
            out.append(ch)
    return "".join(reversed(out))


def _prefix_sign(body, sign):
    """Put the sign in the blank slot the mask reserved for it, if any.

    A 9-mask leaves a leading blank for the sign, so a negative number fills it
    rather than widening the field.  With no blank to use, the sign is
    prepended.
    """
    lead = len(body) - len(body.lstrip(" "))
    if lead > 0:
        return body[:lead - 1] + sign + body[lead:]
    return sign + body


def _insert_dollar(body):
    stripped = body.lstrip()
    pad = len(body) - len(stripped)
    if pad:
        return " " * (pad - 1) + "$" + stripped
    return "$" + stripped


def _format_scientific(number, mask_core, suppress_pad):
    digits = mask_core.split("EEEE")[0]
    scale = 0
    if "." in digits:
        scale = len(digits.split(".", 1)[1])
    text = "%.*E" % (scale, number)
    mantissa, exponent = text.split("E")
    sign = exponent[0]
    text = "%sE%s%02d" % (mantissa, sign, abs(int(exponent)))
    return text if suppress_pad else " " + text


def _to_roman(number):
    if not 1 <= number <= 3999:
        return "###############"
    out = []
    for value, letters in _ROMAN:
        while number >= value:
            out.append(letters)
            number -= value
    return "".join(out)


def parse_number(text, mask=None):
    """TO_NUMBER: strip the decorations a mask would have added, then convert."""
    if text is None:
        return None
    if isinstance(text, (int, Decimal)):
        return _as_decimal(text)
    cleaned = str(text).strip()
    if mask:
        mask_upper = mask.upper()
        if "," in mask_upper or "G" in mask_upper:
            cleaned = cleaned.replace(",", "")
        if "$" in mask_upper:
            cleaned = cleaned.replace("$", "")
        if mask_upper.rstrip().endswith("MI") and cleaned.endswith("-"):
            cleaned = "-" + cleaned[:-1]
        if cleaned.startswith("<") and cleaned.endswith(">"):
            cleaned = "-" + cleaned[1:-1]
    # Without a mask a group separator is not a number, as in Oracle: TO_NUMBER('1,234')
    # is ORA-01722.  Nor are Python's own spellings (NaN, Infinity, 1_000).
    cleaned = cleaned.replace("+", "", 1) if cleaned.startswith("+") else cleaned
    if not _PLAIN_NUMBER.match(cleaned):
        return _INVALID
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return _INVALID


_PLAIN_NUMBER = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\Z")


_INVALID = object()


def _as_decimal(value):
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return Decimal(repr(value))
        from .types import float_decimal
        return float_decimal(value)              # 27551.444999999996 is 27551.445
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except InvalidOperation:
            return None
    return None


# ===========================================================================
# Dates
# ===========================================================================

# Longest first: "HH24" must win over "HH", "MONTH" over "MON" over "MM".
_DATE_TOKENS = [
    "SSSSS", "MONTH", "RRRR", "YYYY", "SYYYY", "IYYY", "HH24", "HH12",
    "MONT", "DDD", "DAY", "MON", "DY", "AM", "PM", "A.M.", "P.M.",
    "BC", "AD", "B.C.", "A.D.", "FF1", "FF2", "FF3", "FF4", "FF5", "FF6",
    "YYY", "YY", "RR", "MM", "DD", "HH", "MI", "SS", "FF", "WW", "IW",
    "W", "D", "J", "Q", "Y", "TZH", "TZM", "TZR",
    # century, ISO year, Roman month, year in words, short and long date
    "SCC", "CC", "IYY", "IY", "I", "RM", "SYEAR", "YEAR", "DS", "DL",
]
_DATE_TOKENS.sort(key=len, reverse=True)


# Where an FM stood in a mask: (False, FM_TOGGLE).  Never output -- each FM
# turns padding off, or back on, for what follows it.
FM_TOGGLE = "\x00FM"


@functools.lru_cache(maxsize=256)
def _tokenize_mask(mask):
    """Split a mask into (is_token, text) pieces.  Cached: a load runs the
    same few masks once per row."""
    pieces = []
    i = 0
    upper = mask.upper()
    while i < len(mask):
        if upper.startswith("FM", i) or upper.startswith("FX", i):
            pieces.append((False, FM_TOGGLE if upper.startswith("FM", i) else ""))
            i += 2
            continue
        if mask[i] == '"':
            j = mask.find('"', i + 1)
            if j == -1:
                j = len(mask)
            pieces.append((False, mask[i + 1:j]))
            i = j + 1
            continue
        for token in _DATE_TOKENS:
            if upper.startswith(token, i):
                pieces.append((True, mask[i:i + len(token)]))
                i += len(token)
                break
        else:
            pieces.append((False, mask[i]))
            i += 1
    return tuple(pieces)


def _match_case(template, text):
    """Oracle takes the case of the output from the case of the mask token."""
    if template.isupper():
        return text.upper()
    if template.islower():
        return text.lower()
    return text.capitalize()


_NUMERIC_TOKENS = {"YYYY", "SYYYY", "IYYY", "RRRR", "YYY", "YY", "RR", "Y", "MM", "DD", "DDD",
                   "D", "HH", "HH12", "HH24", "MI", "SS", "SSSSS", "Q", "W", "WW", "IW", "J",
                   "CC", "SCC", "IYY", "IY", "I"}
_ROMAN_MONTHS = ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII"]


def _spell_year(year):
    """The year in words, as Oracle's YEAR element says it: two halves
    (NINETEEN FIFTY, TWENTY TEN), unless the last two digits are under 10,
    when it is the whole number (TWO THOUSAND ONE, ONE THOUSAND NINE HUNDRED)."""
    if year % 100 >= 10 and year >= 100:
        return _spell(year // 100) + " " + _spell(year % 100)
    return _spell(year)
_ONES = ["ZERO", "ONE", "TWO", "THREE", "FOUR", "FIVE", "SIX", "SEVEN", "EIGHT", "NINE", "TEN",
         "ELEVEN", "TWELVE", "THIRTEEN", "FOURTEEN", "FIFTEEN", "SIXTEEN", "SEVENTEEN",
         "EIGHTEEN", "NINETEEN"]
_TENS = ["", "", "TWENTY", "THIRTY", "FORTY", "FIFTY", "SIXTY", "SEVENTY", "EIGHTY", "NINETY"]
_ORDINAL_WORDS = {"ONE": "FIRST", "TWO": "SECOND", "THREE": "THIRD", "FIVE": "FIFTH",
                  "EIGHT": "EIGHTH", "NINE": "NINTH", "TWELVE": "TWELFTH"}


def _spell(n):
    """A whole number in Oracle's words: 26 -> TWENTY-SIX, 2026 -> TWO THOUSAND TWENTY-SIX."""
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("-" + _ONES[n % 10] if n % 10 else "")
    for size, word in ((1000000, "MILLION"), (1000, "THOUSAND"), (100, "HUNDRED")):
        if n >= size:
            head, rest = divmod(n, size)
            return _spell(head) + " " + word + (" " + _spell(rest) if rest else "")


def _ordinal_word(n):
    words = _spell(n)
    head, sep, last = words.rpartition(" " if "-" not in words.split(" ")[-1] else "-")
    if last in _ORDINAL_WORDS:
        last = _ORDINAL_WORDS[last]
    elif last.endswith("Y"):
        last = last[:-1] + "IETH"
    else:
        last += "TH"
    return head + sep + last


def _ordinal_suffix(n):
    if 10 <= n % 100 <= 13:
        return "TH"
    return {1: "ST", 2: "ND", 3: "RD"}.get(n % 10, "TH")


def _suffix_case(token, text, spelled=False):
    """Case from the token, as Oracle takes it: DD -> 3RD / THREE; Dd -> 3rd / Three
    (every word capitalised, Twenty-One); dd -> 3rd / three."""
    if token[:2].isupper():
        return text.upper()
    if spelled and token[0].isupper():
        return text.title()
    return text.lower()


def format_date(value, mask=None):
    if value is None:
        return None
    if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
        value = datetime.datetime.combine(value, datetime.time())
    mask = mask or session_date_format()
    suppress_pad = False
    out = []
    pieces = _tokenize_mask(mask)
    i = 0
    while i < len(pieces):
        is_token, text = pieces[i]
        i += 1
        if not is_token:
            if text == FM_TOGGLE:
                # Oracle's FM is a toggle: a second FM turns padding back on
                suppress_pad = not suppress_pad
            else:
                out.append(text)
            continue
        rendered = _format_date_token(value, text, suppress_pad)
        if text.upper() in _NUMERIC_TOKENS:
            # TH, SP, SPTH / THSP after a number: ordinal, spelled, spelled ordinal.
            follow = "".join(t for _, t in pieces[i:i + 4] if not _).upper()
            for suffix in ("SPTH", "THSP", "SP", "TH"):
                if follow.startswith(suffix) and all(not tok for tok, _t in pieces[i:i + len(suffix)]) \
                        and len("".join(t for _, t in pieces[i:i + len(suffix)])) == len(suffix):
                    number = int(rendered)
                    if suffix == "TH":
                        rendered += _suffix_case(text, _ordinal_suffix(number))
                    elif suffix == "SP":
                        rendered = _suffix_case(text, _spell(number), spelled=True)
                    else:
                        rendered = _suffix_case(text, _ordinal_word(number), spelled=True)
                    i += len(suffix)
                    break
        out.append(rendered)
    return "".join(out)


def _format_date_token(value, token, fm):
    upper = token.upper()
    hour12 = value.hour % 12 or 12

    def pad(number, width):
        return str(number) if fm else str(number).zfill(width)

    if upper in ("YYYY", "RRRR"):
        return pad(value.year, 4)
    if upper == "SYYYY":
        # Signed: a space before an AD year, as a minus sign would be before BC.
        return (" " if not fm else "") + pad(value.year, 4)
    if upper in ("CC", "SCC"):
        # The century: 1900 is the 19th, 1950 and 2000 the 20th.
        century = pad((value.year - 1) // 100 + 1, 2)
        return (" " if upper == "SCC" and not fm else "") + century
    if upper in ("IYYY", "IYY", "IY", "I"):
        iso = value.isocalendar()[0]
        width = len(upper) if upper != "I" else 1
        return pad(iso % 10 ** width, width) if width < 4 else pad(iso, 4)
    if upper == "RM":
        roman = _ROMAN_MONTHS[value.month - 1]
        return _match_case(token[:2], roman if fm else roman.ljust(4))
    if upper in ("YEAR", "SYEAR"):
        words = _spell_year(value.year)
        if token[:2].isupper():
            return words
        return words.title() if token[0].isupper() else words.lower()
    if upper == "DS":
        # The short date for the AMERICA territory: 6/15/1950.
        return "%d/%d/%04d" % (value.month, value.day, value.year)
    if upper == "DL":
        # The long date: Thursday, June 15, 1950.
        return "%s, %s %02d, %04d" % (DAY_FULL[value.weekday()].capitalize(),
                                      MONTH_FULL[value.month - 1].capitalize(),
                                      value.day, value.year)
    if upper == "YYY":
        return pad(value.year % 1000, 3)
    if upper in ("YY", "RR"):
        return pad(value.year % 100, 2)
    if upper == "Y":
        return str(value.year % 10)
    if upper == "MM":
        return pad(value.month, 2)
    if upper == "MON":
        return _match_case(token, MONTH_ABBR[value.month - 1])
    if upper in ("MONTH", "MONT"):
        name = MONTH_FULL[value.month - 1]
        return _match_case(token, name if fm else name.ljust(9))
    if upper == "DD":
        return pad(value.day, 2)
    if upper == "DDD":
        return pad(value.timetuple().tm_yday, 3)
    if upper == "DY":
        return _match_case(token, DAY_ABBR[value.weekday()])
    if upper == "DAY":
        name = DAY_FULL[value.weekday()]
        return _match_case(token, name if fm else name.ljust(9))
    if upper == "D":
        # Oracle's week starts on Sunday: Sunday is 1.
        return str((value.weekday() + 1) % 7 + 1)
    if upper == "HH24":
        return pad(value.hour, 2)
    if upper in ("HH", "HH12"):
        return pad(hour12, 2)
    if upper == "MI":
        return pad(value.minute, 2)
    if upper == "SS":
        return pad(value.second, 2)
    if upper == "SSSSS":
        return pad(value.hour * 3600 + value.minute * 60 + value.second, 5)
    if upper.startswith("FF"):
        digits = int(upper[2]) if len(upper) > 2 and upper[2].isdigit() else 6
        return str(value.microsecond).zfill(6)[:digits]
    if upper in ("AM", "PM"):
        return _match_case(token, "AM" if value.hour < 12 else "PM")
    if upper in ("A.M.", "P.M."):
        return _match_case(token, "A.M." if value.hour < 12 else "P.M.")
    if upper in ("BC", "AD"):
        return _match_case(token, "AD")
    if upper in ("B.C.", "A.D."):
        return _match_case(token, "A.D.")
    if upper == "Q":
        return str((value.month - 1) // 3 + 1)
    if upper in ("WW",):
        return pad((value.timetuple().tm_yday - 1) // 7 + 1, 2)
    if upper == "IW":
        return pad(value.isocalendar()[1], 2)
    if upper == "W":
        return str((value.day - 1) // 7 + 1)
    if upper == "J":
        return str(value.toordinal() + 1721425)
    if upper in ("TZH", "TZM"):
        return "00" if not fm else "0"
    if upper == "TZR":
        return "UTC"
    return token


def parse_date(text, mask=None):
    """TO_DATE: read ``text`` under ``mask``.  Returns None on no match."""
    if text is None:
        return None
    if isinstance(text, datetime.datetime):
        return text
    text = str(text).strip()
    if mask is None:
        from .types import parse_date_default
        return parse_date_default(text)
    parsed = parse_masked_date(text, mask)
    if parsed is None:
        # Fall back on the common formats rather than failing outright.
        from .types import parse_date_default
        return parse_date_default(text)
    return parsed


def parse_masked_date(text, mask):
    """``text`` read strictly under ``mask``; None when it does not match."""
    pattern = []
    fields = []
    for is_token, piece in _tokenize_mask(mask):
        if not is_token and piece == FM_TOGGLE:
            continue
        if not is_token:
            pattern.append(re.escape(piece).replace(r"\ ", r"\s*"))
            continue
        upper = piece.upper()
        group, regex = _date_parse_spec(upper)
        if group is None:
            pattern.append(re.escape(piece))
            continue
        fields.append(group)
        pattern.append("(" + regex + ")")

    match = re.fullmatch("".join(pattern), text, re.IGNORECASE)
    if match is None:
        return None

    parts = {"year": 1, "month": 1, "day": 1, "hour": 0, "minute": 0,
             "second": 0, "microsecond": 0}
    meridiem = None
    for name, raw in zip(fields, match.groups()):
        raw = raw.strip()
        if name == "year4":
            parts["year"] = int(raw)
        elif name == "year2" or (name == "rr" and len(raw) <= 2):
            # RR: 00-49 -> 2000s, 50-99 -> 1900s.
            two = int(raw)
            parts["year"] = 2000 + two if two < 50 else 1900 + two
        elif name == "rr":
            parts["year"] = int(raw)
        elif name == "month":
            parts["month"] = int(raw)
        elif name == "mon":
            parts["month"] = MONTH_ABBR.index(raw.upper()[:3]) + 1
        elif name == "monthname":
            parts["month"] = MONTH_FULL.index(raw.upper()) + 1
        elif name == "day":
            parts["day"] = int(raw)
        elif name == "hour24":
            parts["hour"] = int(raw)
        elif name == "hour12":
            parts["hour"] = int(raw)
        elif name == "minute":
            parts["minute"] = int(raw)
        elif name == "second":
            parts["second"] = int(raw)
        elif name == "frac":
            parts["microsecond"] = int(raw.ljust(6, "0")[:6])
        elif name == "meridiem":
            meridiem = raw.upper().replace(".", "")
        elif name == "yday":
            parts["month"] = 1
            parts["day"] = 1
            parts["_yday"] = int(raw)
        elif name == "julian":
            parts["_julian"] = int(raw)

    if meridiem == "PM" and parts["hour"] < 12:
        parts["hour"] += 12
    elif meridiem == "AM" and parts["hour"] == 12:
        parts["hour"] = 0

    yday = parts.pop("_yday", None)
    julian = parts.pop("_julian", None)
    if julian is not None:
        # The day the number names; any time of day the mask also read stays.
        try:
            day = datetime.date.fromordinal(julian - 1721425)
        except (ValueError, OverflowError):
            return None
        parts.update(year=day.year, month=day.month, day=day.day)
    try:
        result = datetime.datetime(**parts)
    except ValueError:
        return None
    if yday is not None:
        result = datetime.datetime(parts["year"], 1, 1) + datetime.timedelta(days=yday - 1)
    return result


def _date_parse_spec(upper):
    if upper in ("YYYY", "SYYYY", "IYYY"):
        return "year4", r"\d{1,4}"
    if upper == "RRRR":
        # Four digits as they are; two by the RR rule ('15-01-49' is 2049).
        return "rr", r"\d{3,4}|\d{1,2}"
    if upper == "J":
        # A Julian day number: days since 1 January 4712 BC.
        return "julian", r"\d{1,7}"
    if upper == "RR":
        # Oracle takes a four-digit year for RR as it is (TO_DATE('1/2002',
        # 'MM/RR') is January 2002) -- but only one standing alone, so
        # RRMMDD still reads 020315 as 2002-03-15.
        return "rr", r"\d{4}(?!\d)|\d{1,2}"
    if upper == "YY":
        return "year2", r"\d{1,2}"
    if upper == "MM":
        return "month", r"\d{1,2}"
    if upper == "MON":
        return "mon", r"[A-Za-z]{3}"
    if upper in ("MONTH", "MONT"):
        return "monthname", r"[A-Za-z]+\s*"
    if upper == "DD":
        return "day", r"\d{1,2}"
    if upper == "DDD":
        return "yday", r"\d{1,3}"
    if upper == "HH24":
        return "hour24", r"\d{1,2}"
    if upper in ("HH", "HH12"):
        return "hour12", r"\d{1,2}"
    if upper == "MI":
        return "minute", r"\d{1,2}"
    if upper == "SS":
        return "second", r"\d{1,2}"
    if upper.startswith("FF"):
        return "frac", r"\d{1,9}"
    if upper in ("AM", "PM", "A.M.", "P.M."):
        return "meridiem", r"[AaPp]\.?[Mm]\.?"
    if upper in ("DY", "DAY"):
        return "ignore_day", r"[A-Za-z]+\s*"
    return None, None
