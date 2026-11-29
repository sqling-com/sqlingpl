"""SQL*Plus substitution variables: ``&name``, ``&&name``, ``DEFINE``, ``ACCEPT``.

Substitution is *textual* and happens before anything is lexed, which is the
only way it can work: ``&`` is not valid PL/SQL, and a substitution may supply
any fragment at all -- half a WHERE clause, a table name, an entire predicate.

``DEFINE``, ``UNDEFINE`` and ``ACCEPT`` are handled here too, during the same
pass, so a value defined at the top of a script is visible to the references
below it.  Their lines are blanked rather than removed, which keeps every later
line at its original number so error messages still point at the right place.

One consequence worth knowing: because the whole source is processed before any
of it runs, prompting for an undefined variable happens up front rather than
when execution reaches that statement.  For the scripts this feature exists for
-- parameters declared at the top, used below -- the two are indistinguishable.
"""

from __future__ import annotations

import re
import sys

from . import errors

# Characters that may appear in a substitution variable's name.  Oracle allows
# "$" and "#" in identifiers, and positional parameters are plain digits.
_NAME = re.compile(r"[A-Za-z0-9_$#]+")

# "DEFINE x = y", "DEFINE x", "DEFINE"
_DEFINE = re.compile(r"^\s*DEF(?:INE)?\b\s*(.*)$", re.IGNORECASE)
_UNDEFINE = re.compile(r"^\s*UNDEF(?:INE)?\b\s*(.*)$", re.IGNORECASE)
# ACCEPT name [type] [FORMAT f] [DEFAULT d] [PROMPT 'text' | NOPROMPT] [HIDE]
_ACCEPT = re.compile(r"^\s*ACC(?:EPT)?\b\s*(.*)$", re.IGNORECASE)
# SET options that govern substitution itself, and so must take effect during
# this pass rather than when the statement eventually runs.
_SET = re.compile(r"^\s*SET\s+(\w+)\s*(.*)$", re.IGNORECASE)
_SUBSTITUTION_SETTINGS = ("DEFINE", "VERIFY", "ESCAPE")
# A SET argument the lexer can read unaided.  Anything else -- a delimiter of
# "|", "[", ";" -- has to be quoted here or tokenising the line fails outright,
# long before the parser could take the raw text.
_SET_HEAD = re.compile(r"^(\s*SET\s+\w+\s+)(.*)$", re.IGNORECASE)
# LOAD's arguments are a path and option values, both of which routinely hold
# characters the lexer rejects -- "/" in a path, ";" or "|" as a delimiter.
_LOAD_HEAD = re.compile(r"^(\s*LOAD\s+)(.*)$", re.IGNORECASE)
# COLUMN/BREAK/COMPUTE arguments hold formats ("$99,990.00"), headings with
# "|", and other punctuation the lexer would reject outright.
_REPORT_HEAD = re.compile(
    r"^(\s*(?:COLUMN|COL|BREAK|BRE|COMPUTE|COMP|CLEAR|CL"
    r"|TTITLE|TTI|BTITLE|BTI)\s+)(.*)$",
    re.IGNORECASE)
_REPORT_WORDS = ("COLUMN", "COL", "BREAK", "BRE", "COMPUTE", "COMP",
                 "CLEAR", "CL", "TTITLE", "TTI", "BTITLE", "BTI")
_CONTINUED_WORDS = _REPORT_WORDS + ("SET", "PROMPT", "SPOOL", "DEFINE", "DEF")
# REM[ARK]: every abbreviation Oracle documents.
_REMARK_WORDS = ("REM", "REMA", "REMAR", "REMARK")
_SAFE_SET_ARG = re.compile(r"^[A-Za-z0-9_.\-]+$")

# Arguments of a line command: a quoted string is one argument however many
# spaces it contains, so "HEADING 'Employee Name'" survives intact.
_ARGUMENT = re.compile(r"""'[^']*'|"[^"]*"|\S+""")


class Substitutor:
    """Holds the defined variables and rewrites source text that uses them."""

    def __init__(self, interpreter):
        self.interpreter = interpreter
        self.values = {}                 # UPPER name -> string value
        # Overridable so tests can drive prompting without a terminal.
        self.prompt_fn = None
        # Names a COLUMN ... NEW_VALUE / OLD_VALUE in the script being read
        # will set when its query runs: a reference to one that is not yet
        # defined is left for expand_late, at the statement that uses it.
        self.deferred = set()

    # -- the variable table ------------------------------------------------

    def define(self, name, value):
        self.values[name.upper()] = "" if value is None else str(value)

    def undefine(self, name):
        self.values.pop(name.upper(), None)

    def get(self, name):
        return self.values.get(name.upper())

    def set_positional(self, args):
        """Bind ``&1``, ``&2``, ... from a script's or the CLI's arguments."""
        for index, value in enumerate(args, start=1):
            self.define(str(index), value)

    def show(self, name=None):
        if name is not None:
            value = self.get(name)
            if value is None:
                raise errors.PlsqlError(
                    -2000, 'symbol "%s" is undefined' % name.upper())
            self.interpreter.report('DEFINE %s = "%s"' % (name.upper(), value))
            return
        for key in sorted(self.values):
            self.interpreter.report('DEFINE %s = "%s"' % (key, self.values[key]))

    # -- the preprocessing pass -------------------------------------------

    def preprocess(self, source):
        """Run DEFINE/ACCEPT and expand references, returning the new text."""
        self.deferred |= {m.upper() for m in _NEW_VALUE_NAMES.findall(source)}
        source = _strip_sql_hyphen_continuations(source)
        lines = _join_continuations(source.split("\n"))
        out = []
        inside = False                       # a string literal left open
        unit = False                         # inside a PL/SQL unit, up to its "/"
        for k, line in enumerate(lines):
            if unit and not inside:
                # SQL*Plus sends a PL/SQL unit to the database as it is, up to
                # its "/": none of its lines is a command, only & is
                # substituted -- "comp  status.name%type := ..." in a
                # declaration was read as COMPUTE and requoted
                if line.strip() == "/":
                    unit = False
                    out.append(line)
                    continue
                expanded = self.expand(line)
                out.append(expanded)
                inside = ends_open(expanded, False)
                continue
            if unit:
                out.append(self.expand(line))
                inside = ends_open(line, True)
                continue
            if not inside and _starts_unit(lines, k):
                unit = True
                expanded = self.expand(line)
                out.append(expanded)
                inside = ends_open(expanded, False)
                continue
            if inside:
                # A line that begins inside a string literal is text, not a
                # command.  A comment reading "... foreign key to
                # department_id\ncolumn of the departments table" would
                # otherwise have its second line read as COLUMN and requoted,
                # which breaks the literal it belongs to.
                out.append(self.expand(line))
                inside = ends_open(line, True)
                continue
            handled = self._directive(line)
            if handled is not None:
                out.append(handled)          # blank, keeping the line numbering
                continue
            expanded = self.expand(line)
            out.append(self._quote_arguments(expanded))
            inside = ends_open(expanded, False)
        return "\n".join(out)

    def _directive(self, line):
        """Handle REM / DEFINE / UNDEFINE / ACCEPT.  Returns "" if it was one."""
        stripped = line.strip()
        if not stripped:
            return None

        # ``.`` on a line by itself is SQL*Plus's "end the buffer"
        # directive; Oracle sample scripts occasionally emit one as a
        # separator between statements that were already terminated
        # with ``;``.  Dropped here so the parser never sees a bare
        # ``.`` as a statement opener.
        if stripped == ".":
            return ""

        if _is_word(stripped, *_REMARK_WORDS) and not _is_assignment(stripped):
            # REM is prose to the end of the line, and it is dropped here --
            # before expansion -- so an "&" in the commentary is just an "&"
            # rather than a prompt.  A "--" comment is still scanned, since
            # that one can sit on the end of a line of real code.
            return ""

        match = _DEFINE.match(line)
        if match and _is_word(stripped, "DEF", "DEFINE"):
            self._do_define(match.group(1).strip())
            return ""

        match = _UNDEFINE.match(line)
        if match and _is_word(stripped, "UNDEF", "UNDEFINE"):
            for name in match.group(1).split():
                self.undefine(name)
            return ""

        match = _ACCEPT.match(line)
        if match and _is_word(stripped, "ACC", "ACCEPT"):
            self._do_accept(match.group(1).strip())
            return ""

        match = _SET.match(line)
        if match and self._is_set_directive(line):
            canonical = self.interpreter.settings.canonical(match.group(1))
            if canonical in _SUBSTITUTION_SETTINGS:
                # Applied here, and consumed: these three shape this very pass,
                # so waiting for the statement to execute would be too late.
                # A trailing ``;`` is legal on real SQL*Plus scripts (SQL*Plus
                # itself accepts it) and the parser already strips one for
                # non-substitution SETs -- do the same here or ``SET DEFINE
                # OFF;`` rejects ``OFF;`` as an unknown value.
                argument = match.group(2).rstrip("; \t\r\n")
                self.interpreter.settings.apply(canonical, argument.split())
                return ""

        return None

    def _is_set_directive(self, line):
        """True for a "SET <option> ..." command, not a SQL "SET col = val".

        An UPDATE's assignment list often begins a line with SET, so matching
        the keyword alone would rewrite ordinary SQL.  A directive has to name
        a real option, and a directive never assigns with "=".
        """
        match = _SET_HEAD.match(line)
        if match is None or not _is_word(line.strip(), "SET"):
            return False
        if self.interpreter.settings.canonical(match.group(1).split()[-1]) is None:
            return False
        rest = match.group(2).lstrip()
        return not rest.startswith("=")

    def _quote_arguments(self, line):
        """Quote punctuation arguments of the line commands that allow them."""
        if self._is_set_directive(line):
            return _quote_command_arguments(line, _SET_HEAD)
        if _is_word(line.strip(), "LOAD", "IMPORT"):
            return _quote_command_arguments(line, _LOAD_HEAD)
        if _is_word(line.strip(), *_REPORT_WORDS):
            return _quote_command_arguments(line, _REPORT_HEAD)
        return line

    def _do_define(self, rest):
        if not rest:
            self.show()
            return
        if "=" not in rest:
            self.show(rest.split()[0])
            return
        name, _, value = rest.partition("=")
        # The right-hand side is itself substituted, which is what makes
        # "DEFINE dept = &1" turn a positional parameter into a named one.
        self.define(name.strip(), _unquote(self.expand(value.strip())))

    def _do_accept(self, rest):
        """ACCEPT name [type] [PROMPT 'text'] [DEFAULT v] [HIDE]."""
        words = rest.split()
        if not words:
            raise errors.PlsqlError(-2000, "ACCEPT needs a variable name")
        name = words[0]

        prompt = "Enter value for %s: " % name.lower()
        match = re.search(r"\bPROMPT\s+(.*?)(?:\s+(?:HIDE|DEFAULT)\b|$)",
                          rest, re.IGNORECASE)
        if match:
            prompt = _unquote(match.group(1).strip())
        elif re.search(r"\bNOPROMPT\b", rest, re.IGNORECASE):
            prompt = ""

        default = None
        match = re.search(r"\bDEFAULT\s+(.*?)(?:\s+(?:HIDE|PROMPT)\b|$)",
                          rest, re.IGNORECASE)
        if match:
            default = _unquote(match.group(1).strip())

        hide = bool(re.search(r"\bHIDE\b", rest, re.IGNORECASE))
        value = self._ask(self.expand(prompt), hide)
        if not value and default is not None:
            value = self.expand(default)
        self.define(name, value)

    # -- expansion ---------------------------------------------------------

    def expand(self, line):
        """Replace every ``&name`` / ``&&name`` in one line."""
        settings = self.interpreter.settings
        prefix = settings.define
        if not prefix:
            return line                      # SET DEFINE OFF
        escape = settings.escape

        out = []
        index = 0
        length = len(line)
        while index < length:
            char = line[index]

            if escape and char == escape and index + 1 < length \
                    and line[index + 1] == prefix:
                # "\&name" -- emit the & and skip the escape character.
                out.append(prefix)
                index += 2
                continue

            if char != prefix:
                out.append(char)
                index += 1
                continue

            doubled = line.startswith(prefix * 2, index)
            start = index + (2 if doubled else 1)
            match = _NAME.match(line, start)
            if match is None:
                # A bare "&" with no name after it is just an ampersand.
                out.append(char)
                index += 1
                continue

            name = match.group(0)
            after = match.end()
            # A trailing "." ends the name and is consumed, so "&file.txt"
            # substitutes "file" and leaves "txt".
            if after < length and line[after] == ".":
                after += 1

            value = self._resolve(name, remember=doubled)
            out.append(value)
            index = after

        result = "".join(out)
        if settings.verify and result != line:
            self.interpreter.report("old:" + line)
            self.interpreter.report("new:" + result)
        return result

    def expand_late(self, text):
        """At the statement: the references preprocess left for a NEW_VALUE /
        OLD_VALUE variable, now its query has run.  Others are untouched."""
        if not text or not self.deferred or not self.interpreter.settings.define:
            return text
        prefix = re.escape(self.interpreter.settings.define)

        def swap(m):
            value = self.get(m.group(2))
            return m.group(0) if value is None else value
        return re.sub(r"(%s%s?)([A-Za-z_][\w$#]*)\.?" % (prefix, prefix), swap, text)

    def _resolve(self, name, remember):
        value = self.get(name)
        if value is not None:
            return value
        if name.upper() in self.deferred:
            # Set by a COLUMN NEW_VALUE whose query has not run yet: kept as
            # written, and expanded when its statement runs (expand_late).
            return self.interpreter.settings.define * (2 if remember else 1) + name
        # A positional parameter prompts like any other reference; the message
        # from _ask names it when there is no terminal to prompt at.
        value = self._ask("Enter value for %s: " % name.lower(), hide=False,
                          name=name)
        # "&&name" keeps what it asked for; "&name" asks again next time.
        if remember:
            self.define(name, value)
        return value

    def _ask(self, prompt, hide, name=None):
        if self.prompt_fn is not None:
            return self.prompt_fn(prompt, hide)
        if not sys.stdin.isatty():
            raise errors.PlsqlError(
                -2000,
                "cannot prompt for a value%s without a terminal; DEFINE it "
                "first, or pass it as a positional argument"
                % ("" if name is None else " for &" + name))
        try:
            if hide:
                import getpass
                return getpass.getpass(prompt)
            if prompt:
                sys.stdout.write(prompt)
                sys.stdout.flush()
            return input()
        except EOFError:
            return ""


_NEW_VALUE_NAMES = re.compile(r"(?im)^\s*col(?:umn)?\b[^\n]*?\b(?:new_value|new_v|old_value|old_v)\s+([A-Za-z_][\w$#]*)")


def _continues(line, report=False):
    """True when a trailing "-" is a continuation rather than punctuation.

    Whitespace has to precede it.  Otherwise "PROMPT ----------" continues
    onto the next line and swallows whatever statement follows -- and a row
    of hyphens under a heading is far commoner than a hyphen-terminated word.

    A report command (TTITLE, COLUMN, BREAK ...) has no rulers to protect, and
    1992's report scripts write ``skip 1-`` with nothing before the hyphen: there
    one hyphen is enough, as long as it is not a run of them.
    """
    stripped = line.rstrip()
    if len(stripped) < 2 or not stripped.endswith("-"):
        return False
    if stripped[-2].isspace():
        return True
    return report and stripped[-2] != "-"


def ends_open(line, inside=False):
    """True when a string literal is still open at the end of this line.

    Only single quotes: a double-quoted identifier cannot span lines, and
    treating one as if it could would swallow the rest of the script.
    """
    index = 0
    while index < len(line):
        char = line[index]
        if inside:
            if char == "'":
                if line[index + 1:index + 2] == "'":
                    index += 1               # an escaped quote, still inside
                else:
                    inside = False
        elif char == "'":
            inside = True
        elif char == "-" and line[index + 1:index + 2] == "-":
            break                            # a comment to end of line
        index += 1
    return inside


def _strip_sql_hyphen_continuations(source):
    """Fold ``<whitespace>-<newline>`` continuations in Oracle demo SQL.

    Oracle's OE sample has rows like
        INSERT INTO product_information VALUES (1726-
        , 'LCD Monitor 11/PM'-
        , ...
    where each VALUES item ends with ``-`` and the real line follows.
    SQL*Plus feeds the file to the parser as if the hyphen-newline
    weren't there; sqlingpl has to do the same to get the row to parse.
    Confined to the pattern ``<space>-\\n<ws>`` followed by ``,`` / ``)``
    outside a string literal, so dashes inside strings and arithmetic
    subtractions aren't disturbed.  Newlines consumed are replaced with
    blanks so error line numbers stay honest.
    """
    out = []
    i = 0
    n = len(source)
    in_string = False
    while i < n:
        c = source[i]
        if in_string:
            if c == "'":
                if i + 1 < n and source[i + 1] == "'":
                    out.append("''")
                    i += 2
                    continue
                in_string = False
            out.append(c)
            i += 1
            continue
        if c == "'":
            in_string = True
            out.append(c)
            i += 1
            continue
        if (c == "-"
                and i + 1 < n and source[i + 1] == "\n"):
            j = i + 2
            lines_eaten = 1
            while j < n and source[j] in " \t":
                j += 1
            if j < n and source[j] in ",)":
                out.append(" ")
                out.append("\n" * lines_eaten)
                i = j
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _join_continuations(lines):
    """Join a line command split across lines with a trailing "-".

    Only the line commands get this: in SQL a trailing "-" is a subtraction,
    not a continuation, so joining there would silently rewrite the query.
    Blank lines are kept in place of the ones consumed, so error messages
    still point at the right line.
    """
    out = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not _is_word(line.strip(), *_CONTINUED_WORDS):
            out.append(line)
            index += 1
            continue
        joined = line
        eaten = 0
        report = _is_word(line.strip(), *_REPORT_WORDS)
        while _continues(joined, report) and index + eaten + 1 < len(lines):
            eaten += 1
            joined = joined.rstrip()[:-1].rstrip() + " " + lines[index + eaten].strip()
        out.append(joined)
        out.extend([""] * eaten)
        index += eaten + 1
    return out


def _quote_command_arguments(line, head_pattern):
    """Wrap punctuation arguments of a line command in quotes so it can lex."""
    match = head_pattern.match(line)
    if match is None:
        return line
    head, rest = match.group(1), match.group(2).rstrip()

    # A ";" attached to the previous word ends the statement; one standing
    # alone is an argument -- "SET SQLFORMAT DELIMITED ;" sets the delimiter.
    terminator = ""
    if rest.endswith(";") and len(rest) > 1 and not rest[-2].isspace():
        terminator, rest = ";", rest[:-1].rstrip()

    arguments = []
    for argument in _ARGUMENT.findall(rest):
        quoted = (len(argument) >= 2 and argument[0] == argument[-1]
                  and argument[0] in "'\"")
        if quoted or _SAFE_SET_ARG.match(argument):
            arguments.append(argument)
        else:
            arguments.append("'" + argument.replace("'", "''") + "'")
    return head + " ".join(arguments) + terminator


def _is_assignment(stripped):
    """True for ``rem := ...`` -- code, not commentary.

    A variable may legitimately be called "rem", and dropping its assignment
    as a comment would change what the program computes without saying so.
    Only ":=" is checked: "=" would misread "REM ==========", which is how
    half the scripts in the world draw a dividing line.
    """
    rest = stripped.split(None, 1)
    return len(rest) > 1 and rest[1].lstrip().startswith(":=")


def _is_word(stripped, *words):
    """True when the line's first word is exactly one of ``words``.

    Guards against matching a PL/SQL statement that merely starts with the
    same letters -- ``DEFAULT`` is not ``DEF``.
    """
    first = stripped.split(None, 1)[0].upper() if stripped.split() else ""
    return first in words


def _unquote(text):
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return text


_UNIT_HEAD = re.compile(
    r"^\s*(?:DECLARE|BEGIN|CREATE(?:\s+OR\s+REPLACE)?(?:\s+(?:NON)?EDITIONABLE)?"
    r"(?:\s+(?:PROCEDURE|FUNCTION|PACKAGE|TRIGGER|TYPE|LIBRARY)\b|\s*$))", re.IGNORECASE)
_UNIT_KIND = re.compile(r"^\s*(?:(?:NON)?EDITIONABLE\s+)?(?:PROCEDURE|FUNCTION|PACKAGE|TRIGGER|TYPE|LIBRARY)\b",
                        re.IGNORECASE)


def _starts_unit(lines, k):
    """Whether lines[k] opens a PL/SQL unit: DECLARE, BEGIN, or CREATE [OR
    REPLACE] PROCEDURE / PACKAGE / ... -- the kind on the same line or, as an
    old export writes it, on the next one."""
    line = lines[k]
    head = _UNIT_HEAD.match(line)
    if head is None:
        return False
    if not re.match(r"^\s*CREATE\b", line, re.IGNORECASE) or re.search(
            r"\b(?:PROCEDURE|FUNCTION|PACKAGE|TRIGGER|TYPE|LIBRARY)\b", line, re.IGNORECASE):
        return True
    following = next((l for l in lines[k + 1:k + 4] if l.strip()), "")
    return _UNIT_KIND.match(following) is not None

