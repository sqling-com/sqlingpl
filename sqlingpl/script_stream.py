"""Read a big script in pieces, each ending where a statement ends.

An INSERT dump of a few hundred MB cannot be parsed whole: every token
becomes an object and the parse tree holds all of them at once.  Cut at
statement ends and run piece by piece, it needs only one piece in memory.

Only the cut points matter here, not the statements: a piece is handed to
the interpreter, which parses it as it would any script.  So the one rule
is never to cut *inside* a statement -- in a string, a comment, or a PL/SQL
unit, which has semicolons of its own and ends at a line holding only
``/``.  Running two statements together in one piece is always safe.
"""

import re

# Scripts bigger than this run a piece at a time -- from the command line
# and through @ alike.  Parsed whole, an 822 MB INSERT dump held every
# token and node at once and grew past 25 GB.
STREAM_ABOVE = 50 * 1000 * 1000


def script_encoding(path):
    """UTF-8, or -- for a script whose bytes are not UTF-8 -- Windows-1252,
    the Latin-1 superset scripts of the Oracle 8/9i years were written in (a
    degree sign in a comment stopped the whole script with a traceback)."""
    with open(path, "rb") as raw:
        tail = b""
        while True:
            chunk = raw.read(1 << 20)
            if not chunk:
                break
            data = tail + chunk
            try:
                data.decode("utf-8")
                tail = b""
            except UnicodeDecodeError as exc:
                if exc.start >= len(data) - 3 and exc.reason == "unexpected end of data":
                    tail = data[exc.start:]          # a character cut by the chunk
                    continue
                return "cp1252"
    return "utf-8"


def open_script(path, newline=None):
    """A script opened for reading in the encoding it is written in."""
    encoding = script_encoding(path)
    return open(path, "r", encoding=encoding, newline=newline,
                errors="replace" if encoding != "utf-8" else "strict")

# A statement that runs to the '/' line, not to its first ';'.
_UNIT_START = re.compile(
    r"\s*(?:DECLARE|BEGIN|CREATE\s+(?:OR\s+REPLACE\s+)?"
    r"(?:(?:NON)?EDITIONABLE\s+)?(?:PROCEDURE|FUNCTION|PACKAGE|TRIGGER|TYPE)\b)",
    re.IGNORECASE)


class _Scanner:
    """Quote and comment state, carried from line to line."""

    def __init__(self):
        self.quote = None        # "'" or '"' while inside one
        self.comment = False     # inside /* ... */

    def scan(self, line):
        """Advance over ``line``; return its last code character outside any
        string or comment, or '' if it has none."""
        last = ""
        i, n = 0, len(line)
        while i < n:
            ch = line[i]
            if self.comment:
                if ch == "*" and line.startswith("*/", i):
                    self.comment = False
                    i += 2
                    continue
            elif self.quote:
                if ch == self.quote:
                    self.quote = None
            elif ch == "-" and line.startswith("--", i):
                break
            elif ch == "/" and line.startswith("/*", i):
                self.comment = True
                i += 2
                continue
            elif ch in ("'", '"'):
                self.quote = ch
                # q'[...]' -- the quote character inside is not the end.
                if ch == "'" and i and line[i - 1] in "qQ" and i + 1 < n:
                    closer = {"[": "]", "{": "}", "(": ")", "<": ">"}.get(
                        line[i + 1], line[i + 1])
                    end = line.find(closer + "'", i + 2)
                    if end >= 0:
                        self.quote = None
                        i = end + 2
                        last = "'"
                        continue
                last = ch
            elif not ch.isspace():
                last = ch
            i += 1
        return last

    @property
    def clear(self):
        return not self.quote and not self.comment


def script_pieces(handle, statements_per_piece=2000):
    """Yield ``(first_line, text)`` pieces of the script open in ``handle``,
    each about ``statements_per_piece`` statements long and ending where a
    statement ends."""
    scanner = _Scanner()
    piece, first_line, count = [], 1, 0
    statement_open = False       # inside a statement (seen code since its end)
    unit = False                 # that statement is a PL/SQL unit
    head = ""                    # its opening text, to tell which
    for number, raw in enumerate(handle, 1):
        line = raw.rstrip("\r\n")
        if not piece:
            first_line = number
        piece.append(line)
        was_clear = scanner.clear
        if was_clear and line.strip() == "/":
            statement_open = unit = False
            count += 1
        else:
            if was_clear and not statement_open and line.strip() \
                    and not line.lstrip().startswith("--"):
                statement_open = True
                head = ""
            if statement_open and len(head) < 300:
                # ``CREATE OR REPLACE`` alone on a line: what it creates
                # is on the next, so decide on the opening text so far.
                head += " " + line
                unit = bool(_UNIT_START.match(head))
            last = scanner.scan(line)
            if scanner.clear and statement_open and not unit and last == ";":
                statement_open = False
                count += 1
        if count >= statements_per_piece and not statement_open and scanner.clear:
            yield first_line, "\n".join(piece) + "\n"
            piece, count = [], 0
    if piece:
        yield first_line, "\n".join(piece) + "\n"
