"""SQL*Plus ``SET`` options.

One table drives everything: parsing, validation, ``SHOW``, and the defaults.
Adding an option means adding a row, not another branch in the interpreter.

Three kinds of option are distinguished deliberately:

* **implemented** -- listed in ``OPTIONS`` and acted upon.
* **accepted** -- listed in ``IGNORED``; real SQL*Plus options that affect
  things this interpreter does not have (spooling layout, markup, terminal
  paging).  Scripts that use them run instead of stopping, but the option does
  nothing.
* **unknown** -- anything else is reported, so a typo surfaces rather than
  silently doing nothing.  That distinction is the whole point of keeping the
  ignored list explicit.
"""

from __future__ import annotations

from . import errors
from .renderers import FORMATS


class FormatSpec:
    """A SQLFORMAT choice, plus any arguments it carries.

    ``SET SQLFORMAT DELIMITED ; [ ]`` needs the delimiter and quote characters
    kept alongside the name, which a plain string setting could not hold.
    """

    __slots__ = ("name", "args")

    def __init__(self, name, args=()):
        self.name = name
        self.args = tuple(args)

    def __str__(self):
        return " ".join((self.name,) + self.args)

    def __eq__(self, other):
        if isinstance(other, str):
            return self.name == other.lower()
        return (isinstance(other, FormatSpec) and self.name == other.name
                and self.args == other.args)


class Option:
    """One setting: how to parse its value, and what it defaults to."""

    __slots__ = ("name", "kind", "default", "minimum", "maximum", "help",
                 "default_char")

    def __init__(self, name, kind, default, minimum=None, maximum=None,
                 help="", default_char=None):
        self.name = name
        self.kind = kind             # bool | int | onoff_int | onoff_char | text
        self.default = default
        # For onoff_char: what "ON" means when no character is given.
        self.default_char = default_char
        self.minimum = minimum
        self.maximum = maximum
        self.help = help

    def parse(self, words):
        if self.kind == "bool":
            return _parse_bool(self.name, words)
        if self.kind == "int":
            return _parse_int(self, words)
        if self.kind == "onoff_int":
            return _parse_onoff_int(self, words)
        if self.kind == "onoff_char":
            return _parse_onoff_char(self, words)
        if self.kind == "sqlformat":
            return _parse_sqlformat(self, words)
        return " ".join(words).strip("'\"") if words else ""

    def render(self, value):
        if self.kind == "bool":
            return "ON" if value else "OFF"
        if self.kind == "onoff_int":
            return "OFF" if value == 0 else str(value)
        if self.kind == "onoff_char":
            return "OFF" if not value else '"%s"' % value
        if self.kind == "sqlformat":
            return str(value)
        if self.kind == "text":
            return '"%s"' % value
        return str(value)


def _parse_bool(name, words):
    if not words:
        raise errors.PlsqlError(-2000, "SET %s needs ON or OFF" % name)
    word = words[0].upper()
    if word in ("ON", "TRUE", "YES", "1"):
        return True
    if word in ("OFF", "FALSE", "NO", "0"):
        return False
    raise errors.PlsqlError(
        -2000, "SET %s expects ON or OFF, not %r" % (name, words[0]))


def _parse_int(option, words):
    if not words:
        raise errors.PlsqlError(-2000, "SET %s needs a number" % option.name)
    try:
        value = int(words[0])
    except ValueError:
        raise errors.PlsqlError(
            -2000, "SET %s expects a number, not %r"
            % (option.name, words[0])) from None
    return _clamp(option, value)


def _parse_onoff_int(option, words):
    """FEEDBACK-style: ON, OFF, or a row threshold."""
    if not words:
        raise errors.PlsqlError(
            -2000, "SET %s needs ON, OFF or a number" % option.name)
    word = words[0].upper()
    if word in ("OFF", "FALSE", "NO"):
        return 0
    if word in ("ON", "TRUE", "YES"):
        return 1
    try:
        return _clamp(option, int(words[0]))
    except ValueError:
        raise errors.PlsqlError(
            -2000, "SET %s expects ON, OFF or a number, not %r"
            % (option.name, words[0])) from None


def _parse_onoff_char(option, words):
    """DEFINE/ESCAPE-style: ON, OFF, or the character to use."""
    if not words:
        raise errors.PlsqlError(
            -2000, "SET %s needs ON, OFF or a character" % option.name)
    word = words[0]
    upper = word.upper()
    if upper in ("OFF", "FALSE", "NO"):
        return False
    if upper in ("ON", "TRUE", "YES"):
        return option.default_char
    candidate = word.strip("'\"")
    if len(candidate) != 1:
        raise errors.PlsqlError(
            -2000, "SET %s expects ON, OFF or a single character, not %r"
            % (option.name, word))
    return candidate


def _parse_sqlformat(option, words):
    if not words:
        return FormatSpec("default")
    # "json-formatted" arrives as three words when the source was tokenised.
    if len(words) >= 3 and words[1] == "-":
        words = [words[0] + "-" + words[2]] + list(words[3:])
    name = words[0].lower().strip("'\"")
    if name not in FORMATS:
        raise errors.PlsqlError(
            -2000, "SET SQLFORMAT expects one of %s, not %r"
            % (", ".join(FORMATS), words[0]))
    arguments = [w.strip("'\"") for w in words[1:]]
    return FormatSpec(name, arguments)


def _clamp(option, value):
    if option.minimum is not None and value < option.minimum:
        raise errors.PlsqlError(
            -2000, "SET %s must be at least %d" % (option.name, option.minimum))
    if option.maximum is not None and value > option.maximum:
        value = option.maximum
    return value


OPTIONS = {o.name: o for o in [
    Option("FEEDBACK", "onoff_int", 1, minimum=0, maximum=50000,
           help="row-count messages; OFF, or the row count at which to report"),
    Option("HEADING", "bool", True,
           help="column headings on query results"),
    Option("PAGESIZE", "int", 14, minimum=0, maximum=50000,
           help="lines per page; 0 suppresses headings, titles and paging"),
    Option("NEWPAGE", "int", 1, minimum=0, maximum=9999,
           help="blank lines between pages; 0 sends a form feed"),
    Option("LINESIZE", "int", 120, minimum=20, maximum=32767,
           help="maximum width of a result line"),
    Option("NULL", "text", "",
           help="text printed in place of a NULL value"),
    Option("RECSEP", "text", "WRAPPED",
           help="blank line after a record: WRAPPED (one that wrapped), EACH, or OFF"),
    Option("COLSEP", "text", "|",
           help="column separator in result output"),
    Option("SERVEROUTPUT", "bool", True,
           help="whether DBMS_OUTPUT is printed"),
    Option("TERMOUT", "bool", True,
           help="whether query results are printed at all"),
    Option("ECHO", "bool", False,
           help="echo each statement of a script as it runs"),
    Option("TIMING", "bool", False,
           help="report elapsed time after each statement"),
    Option("NUMWIDTH", "int", 10, minimum=1, maximum=80,
           help="default display width for numbers"),
    Option("NUMFORMAT", "text", "",
           help="format model for every number without a COLUMN FORMAT"),
    Option("SQLFORMAT", "sqlformat", FormatSpec("default"),
           help="how result sets are rendered: %s" % ", ".join(FORMATS)),
    Option("AUTOCOMMIT", "onoff_int", 0, minimum=0, maximum=50000,
           help="commit automatically; OFF, ON, or after every n statements"),
    Option("AUTOSCHEMA", "bool", True,
           help="create a schema the first time one is named"),
    Option("AUTOPRINT", "bool", False,
           help="print bind variables after a successful block or DML"),
    Option("DEFINE", "onoff_char", False, default_char="&",
           help="substitution variable prefix, or OFF to disable it"),
    Option("ESCAPE", "onoff_char", False, default_char="\\",
           help="character that prevents substitution, or OFF"),
    Option("VERIFY", "bool", False,
           help="show the before and after of each substitution"),
    Option("TRIGGERS", "bool", True,
           help="whether row and statement triggers fire on DML; set OFF "
                "around a bulk data load so audit triggers don't stamp "
                "MOD_USER / MOD_DATE on every imported row"),
]}

# Real SQL*Plus options that this interpreter has nothing to apply them to.
# Accepted so existing scripts run; they have no effect.
IGNORED = {
    "TRIMSPOOL", "TRIMOUT", "MARKUP",
    "SQLPROMPT", "SQLNUMBER", "SQLTERMINATOR", "SQLBLANKLINES", "CONCAT",
    "HEADSEP", "RECSEPCHAR", "SPACE", "TAB", "WRAP",
    "LONG", "LONGCHUNKSIZE", "ARRAYSIZE", "AUTOTRACE",
    "FLUSH", "PAUSE", "TIME", "SHOWMODE", "BLOCKTERMINATOR", "CMDSEP",
    "COLINVISIBLE", "EXITCOMMIT", "SUFFIX", "UNDERLINE", "APPINFO",
    "ROLE",                     # SET ROLE: there are no roles to set
}

# Names accepted as aliases for an implemented option.
ALIASES = {
    "FEED": "FEEDBACK",
    "HEA": "HEADING",
    "PAGES": "PAGESIZE",
    "LIN": "LINESIZE",
    "TIMI": "TIMING",
    "VER": "VERIFY",
    "ESC": "ESCAPE",
    # SCAN is SQL*Plus's older name for DEFINE: both toggled substitution.
    # Ported scripts (and the Oracle demo ones) still say SET SCAN OFF; a
    # rejection there would look like a substitution bug rather than a
    # setting the interpreter has not implemented.
    "SCAN": "DEFINE",
    "SQLFORMAT": "SQLFORMAT",
    "SQLF": "SQLFORMAT",
    "NUM": "NUMWIDTH",
    "SERVEROUT": "SERVEROUTPUT",
    "AUTOCOMMIT": "AUTOCOMMIT",
    "AUTO": "AUTOCOMMIT",
    "TERM": "TERMOUT",
    "AUTOP": "AUTOPRINT",
}


class Settings:
    """Current values, with SQL*Plus's own defaults."""

    def __init__(self):
        self.values = {name: option.default for name, option in OPTIONS.items()}

    def __getattr__(self, name):
        # Lets the interpreter read settings.feedback, settings.heading, ...
        try:
            return self.values[name.upper()]
        except KeyError:
            raise AttributeError(name) from None

    @staticmethod
    def canonical(name):
        upper = name.upper()
        if upper in OPTIONS:
            return upper
        if upper in ALIASES:
            return ALIASES[upper]
        # SQL*Plus accepts unambiguous abbreviations; honour that.
        matches = [n for n in OPTIONS if n.startswith(upper)]
        return matches[0] if len(matches) == 1 else None

    def apply(self, name, words):
        """Handle ``SET name words``.  Returns True if the option is real."""
        canonical = self.canonical(name)
        if canonical is not None:
            self.values[canonical] = OPTIONS[canonical].parse(words)
            return True
        if name.upper() in IGNORED:
            return True
        raise errors.PlsqlError(
            -2000, 'unknown SET option "%s" (SHOW ALL lists what is supported)'
            % name.upper())

    def describe(self, name):
        canonical = self.canonical(name)
        if canonical is None:
            return None
        option = OPTIONS[canonical]
        return "%s %s" % (canonical.lower(), option.render(self.values[canonical]))

    def describe_all(self):
        return [self.describe(name) for name in sorted(OPTIONS)]

    def feedback_applies(self, rows):
        """True when a result of ``rows`` rows should be reported.

        An empty result always reports when feedback is on at all: Oracle says
        "no rows selected" regardless of the threshold, because the threshold
        exists to hide *small* results, not to hide the absence of any.
        """
        threshold = self.values["FEEDBACK"]
        return threshold > 0 and (rows == 0 or rows >= threshold)
