"""What a report has been told to be: COLUMN, BREAK, COMPUTE, TTITLE, BTITLE.

This module holds the declarations and the commands that build them -- the
user's intent, with no opinion about output.  `document` turns these plus a
result set into a report; a renderer turns that into text, or one day into
HTML or PDF.  Nothing here may import a renderer.
"""

from __future__ import annotations

import re
from decimal import Decimal

from .. import errors, formats
from ..types import is_number, to_display

# COLUMN FORMAT: "A20" is a character width; anything else is a number mask.
_CHAR_FORMAT = re.compile(r"^A(\d+)$", re.IGNORECASE)

FUNCTIONS = ("SUM", "AVG", "COUNT", "MIN", "MAX", "NUMBER", "NUM", "STD", "VAR")


class ColumnFormat:
    """One ``COLUMN`` definition."""

    __slots__ = ("name", "heading", "format", "justify", "null_text",
                 "noprint", "wrap", "enabled", "new_value", "old_value")

    def __init__(self, name):
        self.name = name
        self.heading = None
        self.format = None
        self.justify = None
        self.null_text = None
        self.noprint = False
        self.wrap = "WRAPPED"
        self.enabled = True
        # Substitution variables this column's value goes into as a query runs.
        self.new_value = None
        self.old_value = None

    def width(self, natural):
        """Display width: from the format when it gives one, else the data."""
        if self.format:
            match = _CHAR_FORMAT.match(self.format)
            if match:
                return int(match.group(1))
            return len(self.format) + 1        # a number mask reserves a sign
        return natural

    def is_number_format(self):
        return bool(self.format) and not _CHAR_FORMAT.match(self.format)

    def render(self, value, settings):
        """One value as display text under this column's rules."""
        if value is None:
            return self.null_text if self.null_text is not None else settings.null
        if self.format and not _CHAR_FORMAT.match(self.format):
            if is_number(value):
                return formats.format_number(value, self.format) or ""
        return default_text(value, settings)

    def describe(self):
        parts = ["COLUMN %s" % self.name.upper()]
        if not self.enabled:
            parts.append("OFF")
        if self.heading is not None:
            parts.append("HEADING '%s'" % self.heading)
        if self.format:
            parts.append("FORMAT %s" % self.format)
        if self.justify:
            parts.append("JUSTIFY %s" % self.justify)
        if self.null_text is not None:
            parts.append("NULL '%s'" % self.null_text)
        if self.noprint:
            parts.append("NOPRINT")
        if self.wrap != "WRAPPED":
            parts.append(self.wrap)
        return " ".join(parts)


def default_text(value, settings):
    """A value with no COLUMN FORMAT of its own.

    SET NUMFORMAT applies to every number that has not been given a format
    individually, which is how a report sets its house style in one line.
    """
    mask = getattr(settings, "numformat", "")
    if mask and is_number(value):
        return formats.format_number(value, mask) or to_display(value)
    return to_display(value)


class BreakSpec:
    """One ``ON`` clause of a BREAK: a column, or the report as a whole."""

    __slots__ = ("column", "skip", "skip_page", "duplicates")

    def __init__(self, column, skip=0, skip_page=False, duplicates=False):
        self.column = column               # None means ON REPORT
        self.skip = skip
        self.skip_page = skip_page
        self.duplicates = duplicates

    def describe(self):
        target = "REPORT" if self.column is None else self.column.upper()
        text = "ON %s" % target
        if self.skip_page:
            text += " SKIP PAGE"
        elif self.skip:
            text += " SKIP %d" % self.skip
        if self.duplicates:
            text += " DUPLICATES"
        return text


class ComputeSpec:
    """One ``COMPUTE <function> OF <column> ON <break>``."""

    __slots__ = ("function", "of_column", "on_column", "label")

    def __init__(self, function, of_column, on_column, label=None):
        self.function = function
        self.of_column = of_column
        self.on_column = on_column         # None means ON REPORT
        self.label = label or function.lower()

    def describe(self):
        target = "REPORT" if self.on_column is None else self.on_column.upper()
        return "COMPUTE %s OF %s ON %s" % (
            self.function, self.of_column.upper(), target)


class Title:
    """One ``TTITLE`` or ``BTITLE``.

    A SQL*Plus title is a small positioning language rather than a string:
    alignment words move the insertion point, ``SKIP`` ends the line, ``COL``
    jumps to a column, and the text between them is placed wherever the point
    happens to be.  The old form -- ``TTITLE 'Monthly Report'`` -- is just a
    centred single line, which is why it is parsed into the same elements.
    """

    __slots__ = ("kind", "elements", "enabled", "source")

    def __init__(self, kind):
        self.kind = kind                   # "TTITLE" or "BTITLE"
        self.elements = []                 # list of (op, argument)
        self.enabled = False
        self.source = ""

    def defined(self):
        return self.enabled and bool(self.elements)

    def describe(self):
        if not self.elements:
            return "%s is not defined" % self.kind
        return "%s %s: %s" % (self.kind, "ON" if self.enabled else "OFF",
                              self.source)

def title_element_text(word, page, mask, numwidth=10):
    """One text element, resolving the variables a title may reference.  An
    unformatted SQL.PNO is a number like any other: right-justified in NUMWIDTH
    ('PAGE:         1', as Oracle's guide shows it)."""
    if word.upper() == "SQL.PNO":
        if mask:
            return formats.format_number(Decimal(page), mask) or str(page)
        return str(page).rjust(numwidth)
    return word


class ReportState:
    """Everything COLUMN/BREAK/COMPUTE/TTITLE/BTITLE have been told."""

    def __init__(self):
        self.columns = {}                  # UPPER name -> ColumnFormat
        self.breaks = []
        self.computes = []
        self.ttitle = Title("TTITLE")
        self.btitle = Title("BTITLE")
        # REPHEADER and REPFOOTER are titles of the *report* rather than of
        # each page: shown once, at the very top and the very bottom.
        self.repheader = Title("REPHEADER")
        self.repfooter = Title("REPFOOTER")

    def active(self):
        """True when result output should use the report layout."""
        return bool(self.breaks or self.computes
                    or self.ttitle.defined() or self.btitle.defined()
                    or self.repheader.defined() or self.repfooter.defined()
                    or any(c.format or c.heading or c.noprint or c.justify
                           or c.null_text is not None or not c.enabled
                           for c in self.columns.values()))

    def column(self, name, create=False):
        key = name.upper()
        found = self.columns.get(key)
        if found is None and create:
            found = self.columns[key] = ColumnFormat(name)
        return found

    def clear_columns(self):
        self.columns.clear()

    def clear_breaks(self):
        self.breaks = []

    def clear_computes(self):
        self.computes = []


# ---------------------------------------------------------------------------
# Command parsing
# ---------------------------------------------------------------------------

def apply_column(state, words, report):
    """``COLUMN [name [attributes...]]``.  With no name, list the definitions."""
    if not words:
        if not state.columns:
            report("no COLUMN definitions")
        for definition in state.columns.values():
            report(definition.describe())
        return

    name = words[0]
    rest = words[1:]
    if not rest:
        definition = state.column(name)
        report(definition.describe() if definition
               else "COLUMN %s is not defined" % name.upper())
        return

    definition = state.column(name, create=True)
    index = 0
    while index < len(rest):
        word = rest[index].upper()
        index += 1

        def value(option=word):
            nonlocal index
            if index >= len(rest):
                raise errors.PlsqlError(-2000, "COLUMN %s needs a value" % option)
            taken = rest[index]
            index += 1
            return taken

        if word in ("FORMAT", "FOR"):
            definition.format = value()
        elif word in ("HEADING", "HEA"):
            definition.heading = value()
        elif word in ("JUSTIFY", "JUS"):
            justify = value().upper()
            if justify not in ("LEFT", "CENTER", "CENTRE", "RIGHT"):
                raise errors.PlsqlError(
                    -2000, "COLUMN JUSTIFY expects LEFT, CENTER or RIGHT")
            definition.justify = "CENTER" if justify == "CENTRE" else justify
        elif word == "NULL":
            definition.null_text = value()
        elif word in ("NOPRINT", "NOPRI"):
            definition.noprint = True
        elif word in ("PRINT", "PRI"):
            definition.noprint = False
        elif len(word) >= 3 and any(full.startswith(word) for full in
                                    ("WRAPPED", "TRUNCATED", "WORD_WRAPPED")):
            # Any abbreviation of three letters or more: WOR, WORD_WRAP, TRU ...
            definition.wrap = {"WRA": "WRAPPED", "TRU": "TRUNCATED",
                               "WOR": "WORD_WRAPPED"}[word[:3]]
        elif len(word) >= 5 and "NEW_VALUE".startswith(word):
            definition.new_value = value().upper()
        elif len(word) >= 5 and "OLD_VALUE".startswith(word):
            definition.old_value = value().upper()
        elif word == "ON":
            definition.enabled = True
        elif word == "OFF":
            definition.enabled = False
        elif word in ("CLEAR", "CLE"):
            state.columns.pop(name.upper(), None)
            return
        elif word == "LIKE":
            source = state.column(value())
            if source is not None:
                for attribute in ("heading", "format", "justify", "null_text",
                                  "noprint", "wrap"):
                    setattr(definition, attribute, getattr(source, attribute))
        else:
            raise errors.PlsqlError(
                -2000, "unknown COLUMN attribute %r" % rest[index - 1])


def apply_break(state, words, report):
    """``BREAK ON col [SKIP n|SKIP PAGE] [ON ...] [ON REPORT]``."""
    if not words:
        if not state.breaks:
            report("no BREAK defined")
        else:
            report("BREAK " + " ".join(b.describe() for b in state.breaks))
        return

    specs = []
    index = 0
    while index < len(words):
        word = words[index].upper()
        index += 1
        if word != "ON":
            raise errors.PlsqlError(
                -2000, "BREAK expects ON, found %r" % words[index - 1])
        if index >= len(words):
            raise errors.PlsqlError(-2000, "BREAK ON needs a column or REPORT")
        target = words[index]
        index += 1
        spec = BreakSpec(None if target.upper() in ("REPORT", "REP") else target)

        while index < len(words):
            following = words[index].upper()
            if following in ("SKIP", "SKI"):
                index += 1
                if index >= len(words):
                    raise errors.PlsqlError(-2000, "BREAK SKIP needs a value")
                amount = words[index]
                index += 1
                if amount.upper() in ("PAGE", "PAG"):
                    spec.skip_page = True
                else:
                    try:
                        spec.skip = int(amount)
                    except ValueError:
                        raise errors.PlsqlError(
                            -2000, "BREAK SKIP expects a number or PAGE, "
                                   "not %r" % amount) from None
            elif following in ("DUPLICATES", "DUP"):
                spec.duplicates = True
                index += 1
            elif following in ("NODUPLICATES", "NODUP"):
                spec.duplicates = False
                index += 1
            else:
                break
        specs.append(spec)
    state.breaks = specs


def apply_compute(state, words, report):
    """``COMPUTE <function> [LABEL text] OF <column> ON <break>``."""
    if not words:
        if not state.computes:
            report("no COMPUTE defined")
        for spec in state.computes:
            report(spec.describe())
        return

    function = words[0].upper()
    if function not in FUNCTIONS:
        raise errors.PlsqlError(
            -2000, "COMPUTE expects one of %s, not %r"
            % (", ".join(FUNCTIONS), words[0]))

    label = None
    index = 1
    if index < len(words) and words[index].upper() in ("LABEL", "LAB"):
        index += 1
        if index >= len(words):
            raise errors.PlsqlError(-2000, "COMPUTE LABEL needs a value")
        label = words[index]
        index += 1

    if index >= len(words) or words[index].upper() not in ("OF",):
        raise errors.PlsqlError(-2000, "COMPUTE needs OF <column>")
    index += 1
    if index >= len(words):
        raise errors.PlsqlError(-2000, "COMPUTE OF needs a column")
    of_column = words[index]
    index += 1

    if index >= len(words) or words[index].upper() != "ON":
        raise errors.PlsqlError(-2000, "COMPUTE needs ON <column|REPORT>")
    index += 1
    if index >= len(words):
        raise errors.PlsqlError(-2000, "COMPUTE ON needs a column or REPORT")
    target = words[index]
    on_column = None if target.upper() in ("REPORT", "REP") else target

    state.computes.append(ComputeSpec(function, of_column, on_column, label))


_TITLE_ALIGN = {"LEFT": "LEFT", "LE": "LEFT", "CENTER": "CENTER",
                "CENTRE": "CENTER", "CE": "CENTER", "RIGHT": "RIGHT",
                "RI": "RIGHT", "R": "RIGHT"}
_TITLE_COUNTED = {"SKIP": "SKIP", "S": "SKIP", "COL": "COL", "TAB": "TAB"}
_TITLE_WORDS = (set(_TITLE_ALIGN) | set(_TITLE_COUNTED)
                | {"FORMAT", "FOR", "BOLD", "OFF", "ON"})


def apply_title(state, kind, words, source, report):
    """``TTITLE``/``BTITLE`` -- positioned page headers and footers."""
    title = {"TTITLE": state.ttitle, "BTITLE": state.btitle,
             "REPHEADER": state.repheader,
             "REPFOOTER": state.repfooter}[kind]
    if not words:
        report(title.describe())
        return

    first = words[0].upper()
    if first == "OFF" and len(words) == 1:
        title.enabled = False
        return
    if first == "ON" and len(words) == 1:
        title.enabled = True
        return

    elements = []
    if first not in _TITLE_WORDS:
        # The old form: everything after the command is one centred line.
        elements.append(("CENTER", None))
        elements.append(("TEXT", " ".join(words)))
    else:
        index = 0
        while index < len(words):
            word = words[index]
            upper = word.upper()
            index += 1
            if upper in _TITLE_ALIGN:
                elements.append((_TITLE_ALIGN[upper], None))
            elif upper in _TITLE_COUNTED:
                op = _TITLE_COUNTED[upper]
                # SKIP's count is optional and defaults to one line.
                amount = 1
                if index < len(words) and _is_integer(words[index]):
                    amount = int(words[index])
                    index += 1
                elif op != "SKIP":
                    raise errors.PlsqlError(
                        -2000, "%s %s needs a column number" % (kind, op))
                elements.append((op, amount))
            elif upper in ("FORMAT", "FOR"):
                if index >= len(words):
                    raise errors.PlsqlError(
                        -2000, "%s FORMAT needs a format" % kind)
                elements.append(("FORMAT", words[index]))
                index += 1
            elif upper == "BOLD":
                pass                       # no way to embolden plain text
            elif upper in ("OFF", "ON"):
                title.enabled = (upper == "ON")
            else:
                elements.append(("TEXT", word))

    title.elements = elements
    title.source = source.strip()
    title.enabled = True


def _is_integer(word):
    try:
        int(word)
    except ValueError:
        return False
    return True
