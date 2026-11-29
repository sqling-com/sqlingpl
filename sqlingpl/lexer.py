"""Tokenizer for PL/SQL source.

Design note -- why a hand-written scanner instead of DbBasic's one-big-regex
approach: in DbBasic every keyword is its own token kind, which forces
negative-lookahead hacks (``\\bSIZE\\b(?!\\$)``) so that user identifiers named
``SIZE`` still work.  PL/SQL has far more keywords and almost all of them are
*non-reserved* -- ``COUNT``, ``VALUE``, ``TYPE``, ``NAME``, ``LEVEL`` are all
legal variable names.  So keywords are not a token kind here.  Words come out as
``IDENT`` and the parser asks ``tok.is_kw('LOOP')`` when it wants one.  The
parser decides what is a keyword, by position; the lexer stays out of it.
"""

from __future__ import annotations

from .errors import PlsqlSyntaxError

# Multi-character operators, longest first so that ``:=`` never lexes as ``:``
# followed by ``=``, and ``**`` never as two multiplications.
_OPERATORS = [
    ":=", "||", "**", "<>", "!=", "~=", "^=", "<=", ">=", "=>", "..", "<<", ">>",
    "+", "-", "*", "/", "=", "<", ">", "(", ")", ",", ";", ".", "%", ":", "@",
    # PL/SQL itself has no use for these, but SQL reaches the engine as raw
    # source text and has to lex on the way past.  DuckDB's list literals and
    # subscripts ([1,2,3], x[1]) and its struct literals ({'a': 1}) would
    # otherwise stop at the lexer, before the engine ever saw them.
    "[", "]", "{", "}", "#",
]

# Delimiters usable with Oracle's alternative quoting mechanism, q'<x>...<y>'.
_Q_PAIRS = {"[": "]", "{": "}", "(": ")", "<": ">"}


class Token:
    __slots__ = ("kind", "value", "text", "line", "col", "pos", "end", "_upper")

    def __init__(self, kind, value, text, line, col, pos=0, end=0):
        self.kind = kind        # NUMBER STRING IDENT QIDENT OP BIND TERM EOF CC INQUIRY
        self.value = value      # decoded value (str) or operator text
        self.text = text        # raw source text
        self.line = line
        self.col = col
        # Absolute source offsets.  The parser slices the original text between
        # two tokens to recover SQL statements verbatim -- reassembling SQL from
        # tokens would lose whitespace, casing and comments the database may care
        # about.
        self.pos = pos
        self.end = end
        self._upper = None

    @property
    def upper(self):
        """Uppercased identifier text.  Empty for non-identifier tokens."""
        if self._upper is None:
            self._upper = self.text.upper() if self.kind == "IDENT" else ""
        return self._upper

    def is_kw(self, *words):
        """True when this is an unquoted word matching any of ``words``.

        Quoted identifiers (``"loop"``) deliberately never match a keyword --
        that is the whole point of quoting them.
        """
        if self.kind != "IDENT":
            return False
        return self.upper in words

    def is_op(self, *ops):
        return self.kind == "OP" and self.value in ops

    def __repr__(self):
        return "Token(%s, %r, line=%d)" % (self.kind, self.text, self.line)


class Lexer:
    """Scans PL/SQL source into a flat token list.

    ``tokens`` always ends with a single EOF token, so the parser can look ahead
    one or two places without bounds checks.
    """

    def __init__(self, source, source_name="<source>", first_line=1):
        self.source = source.replace("\r\n", "\n").replace("\r", "\n")
        self.source_name = source_name
        self.pos = 0
        # A script run in pieces (the CLI streams a big file) numbers each
        # piece from where it sits in the file.
        self.line = first_line
        self.col = 1
        self.tokens = []
        self._scan()

    # -- position bookkeeping ------------------------------------------------

    def _advance(self, n=1):
        for _ in range(n):
            if self.pos >= len(self.source):
                return
            if self.source[self.pos] == "\n":
                self.line += 1
                self.col = 1
            else:
                self.col += 1
            self.pos += 1

    def _error(self, message):
        raise PlsqlSyntaxError(message, self.line, self.col, self.source_name)

    def _peek(self, offset=0):
        i = self.pos + offset
        return self.source[i] if i < len(self.source) else ""

    def _emit(self, kind, value, text, line, col, start):
        self.tokens.append(Token(kind, value, text, line, col, start, self.pos))

    # -- main loop -----------------------------------------------------------

    def _scan(self):
        src = self.source
        n = len(src)
        # The very first line can itself be a lone "/"; there is no preceding
        # newline to trigger the check, so do it once up front.
        self._try_slash_terminator()
        while self.pos < n:
            ch = src[self.pos]

            if ch in " \t\f\v ":
                self._advance()
                continue

            if ch == "\n":
                # A line whose only content is "/" is the SQL*Plus terminator
                # that ends a block or CREATE statement.  It must be recognised
                # here, before "/" can be read as a division operator.
                self._advance()
                if self._try_slash_terminator():
                    continue
                continue

            if ch == "-" and self._peek(1) == "-":
                self._skip_line_comment()
                continue

            if ch == "/" and self._peek(1) == "*":
                self._skip_block_comment()
                continue

            if ch == "{" and self._peek(1) == "{" and self.tokens \
                    and self.tokens[-1].upper == "JAVASCRIPT":
                self._read_inline_javascript()
                continue

            if ch == "'":
                self._read_string()
                continue

            if ch in ("q", "Q", "n", "N") and self._peek(1) == "'":
                if ch in ("q", "Q"):
                    self._read_q_string()
                else:
                    self._advance()          # the N of an N'...' literal
                    self._read_string()
                continue

            if ch == '"':
                self._read_quoted_ident()
                continue

            if ch.isdigit() or (ch == "." and self._peek(1).isdigit()):
                self._read_number()
                continue

            if ch.isalpha() or ch == "_":
                self._read_ident()
                continue

            if ch == ":" and (self._peek(1).isalnum() or self._peek(1) == "_"):
                self._read_bind()
                continue

            if ch == "$" and self._read_directive():
                continue

            if self._read_operator():
                continue

            self._error("unexpected character %r" % ch)

        # The terminator may be the very last line with no trailing newline.
        self._emit("EOF", None, "", self.line, self.col, self.pos)

    # -- the SQL*Plus "/" terminator ----------------------------------------

    def _try_slash_terminator(self):
        """At the start of a line: consume it if it holds only ``/``.

        Returns True when a TERM token was emitted.  Leaves position untouched
        otherwise, so ``/ 2`` at the start of a continued expression still lexes
        as division.
        """
        save_pos, save_line, save_col = self.pos, self.line, self.col
        # NOTE: membership must be against a tuple. `"" in " \t"` is True, and at
        # end of input _peek() returns "", which would spin these loops forever.
        while self._peek() in (" ", "\t"):
            self._advance()
        if self._peek() != "/":
            self.pos, self.line, self.col = save_pos, save_line, save_col
            return False
        line, col, slash_pos = self.line, self.col, self.pos
        self._advance()
        while self._peek() in (" ", "\t"):
            self._advance()
        if self._peek() not in ("\n", ""):
            self.pos, self.line, self.col = save_pos, save_line, save_col
            return False
        self._emit("TERM", "/", "/", line, col, slash_pos)
        return True

    # -- comments ------------------------------------------------------------

    def _skip_line_comment(self):
        while self.pos < len(self.source) and self.source[self.pos] != "\n":
            self._advance()

    def _skip_block_comment(self):
        line, col = self.line, self.col
        self._advance(2)
        while True:
            if self.pos >= len(self.source):
                raise PlsqlSyntaxError("unterminated block comment", line, col, self.source_name)
            if self.source[self.pos] == "*" and self._peek(1) == "/":
                self._advance(2)
                return
            self._advance()

    # -- literals ------------------------------------------------------------

    def _read_inline_javascript(self):
        """23ai's ``MLE LANGUAGE JAVASCRIPT {{ ... }}``: the code between the braces
        is JavaScript, whose quotes and comments are not PL/SQL's, so it is taken
        whole, as one literal."""
        line, col = self.line, self.col
        start = self.pos
        end = self.source.find("}}", start + 2)
        if end < 0:
            raise PlsqlSyntaxError("unterminated {{ ... }} JavaScript body", line, col, self.source_name)
        self._advance(end + 2 - start)
        self._emit("STRING", self.source[start + 2:end], self.source[start:self.pos], line, col, start)

    def _read_string(self):
        """A standard ``'...'`` literal; a doubled quote is one literal quote."""
        line, col = self.line, self.col
        start = self.pos
        self._advance()                       # opening quote
        parts = []
        while True:
            if self.pos >= len(self.source):
                raise PlsqlSyntaxError("unterminated string literal", line, col, self.source_name)
            ch = self.source[self.pos]
            if ch == "'":
                if self._peek(1) == "'":
                    parts.append("'")
                    self._advance(2)
                    continue
                self._advance()
                break
            parts.append(ch)
            self._advance()
        self._emit("STRING", "".join(parts), self.source[start:self.pos], line, col, start)

    def _read_q_string(self):
        """Oracle's alternative quoting: ``q'[ ... ]'`` and friends.

        Any character may be the delimiter; the bracket-like ones have a
        distinct closing partner, everything else closes with itself.
        """
        line, col = self.line, self.col
        start = self.pos
        self._advance(2)                      # q and opening quote
        if self.pos >= len(self.source):
            raise PlsqlSyntaxError("unterminated quoted literal", line, col, self.source_name)
        opener = self.source[self.pos]
        closer = _Q_PAIRS.get(opener, opener)
        self._advance()
        parts = []
        while True:
            if self.pos >= len(self.source):
                raise PlsqlSyntaxError("unterminated quoted literal", line, col, self.source_name)
            if self.source[self.pos] == closer and self._peek(1) == "'":
                self._advance(2)
                break
            parts.append(self.source[self.pos])
            self._advance()
        self._emit("STRING", "".join(parts), self.source[start:self.pos], line, col, start)

    def _read_quoted_ident(self):
        """``"Mixed Case"`` -- case is preserved and keywords do not apply."""
        line, col = self.line, self.col
        start = self.pos
        self._advance()
        parts = []
        while True:
            if self.pos >= len(self.source) or self.source[self.pos] == "\n":
                raise PlsqlSyntaxError("unterminated quoted identifier", line, col, self.source_name)
            ch = self.source[self.pos]
            if ch == '"':
                if self._peek(1) == '"':
                    parts.append('"')
                    self._advance(2)
                    continue
                self._advance()
                break
            parts.append(ch)
            self._advance()
        self._emit("QIDENT", "".join(parts), self.source[start:self.pos], line, col, start)

    def _read_number(self):
        line, col = self.line, self.col
        start = self.pos
        seen_dot = False
        while self.pos < len(self.source):
            ch = self.source[self.pos]
            if ch.isdigit():
                self._advance()
            elif ch == "." and not seen_dot:
                # ".." is the range operator, not a decimal point.
                if self._peek(1) == ".":
                    break
                seen_dot = True
                self._advance()
            else:
                break
        # Exponent, but only when it is actually followed by digits -- otherwise
        # ``2e`` is the number 2 next to the identifier ``e``.
        if self._peek() in ("e", "E"):
            look = 1
            if self._peek(1) in ("+", "-"):
                look = 2
            if self._peek(look).isdigit():
                self._advance(look)
                while self._peek().isdigit():
                    self._advance()
        text = self.source[start:self.pos]
        # ``1.5d`` / ``2f``: a BINARY_DOUBLE / BINARY_FLOAT literal.  The
        # value is the number; the suffix only names its type.
        after = self._peek(1)
        if self._peek() in ("f", "F", "d", "D") and not (after.isalnum() or after and after in "_$#"):
            self._advance()
        self._emit("NUMBER", text, text, line, col, start)

    def _read_ident(self):
        line, col = self.line, self.col
        start = self.pos
        while self.pos < len(self.source):
            ch = self.source[self.pos]
            # Oracle allows $ and # inside identifiers (SYS$, UTL_FILE#).
            if ch.isalnum() or ch in ("_", "$", "#"):
                self._advance()
            else:
                break
        text = self.source[start:self.pos]
        self._emit("IDENT", text, text, line, col, start)
        if text.upper() in ("PRO", "PROM", "PROMP", "PROMPT"):
            self._skip_prompt_text(start)

    def _skip_prompt_text(self, start):
        """SQL*Plus's PROMPT echoes the rest of its line as it is -- "the toolkit's
        regular expressions" included -- and the parser takes that text from the
        source (take_rest_of_line). An apostrophe there would open a string here,
        so a PROMPT that starts a line and has an odd number of them is passed
        over to the end of the line; any other (a variable named prompt, say) is
        lexed as usual."""
        line_start = self.source.rfind("\n", 0, start) + 1
        if self.source[line_start:start].strip():
            return
        end = self.source.find("\n", self.pos)
        end = len(self.source) if end == -1 else end
        rest = self.source[self.pos:end]
        if rest.count("'") % 2 == 0 or rest.lstrip()[:2] == ":=" or rest.lstrip()[:1] in "(.,;":
            return
        while self.pos < end:
            self._advance()

    def _read_bind(self):
        """``:name`` or ``:1`` -- a host/bind variable placeholder."""
        line, col = self.line, self.col
        start = self.pos
        self._advance()
        while self.pos < len(self.source):
            ch = self.source[self.pos]
            # $ and # as in any identifier: Designer's :CG$CTRL.CGU$SYSDATE.
            if ch.isalnum() or ch in ("_", "$", "#"):
                self._advance()
            else:
                break
        text = self.source[start:self.pos]
        self._emit("BIND", text[1:], text, line, col, start)

    def _read_directive(self):
        """Conditional compilation: ``$IF`` and the other selection directives
        (kind CC, value the word) and ``$$name`` inquiries (kind INQUIRY, value
        the name), which conditional.preprocess resolves before parsing."""
        line, col, start = self.line, self.col, self.pos
        inquiry = self._peek(1) == "$"
        k = start + (2 if inquiry else 1)
        if not (k < len(self.source) and (self.source[k].isalpha() or (inquiry and self.source[k] == "_"))):
            return False
        while k < len(self.source) and (self.source[k].isalnum() or self.source[k] in "_$#"):
            k += 1
        word = self.source[start:k].lstrip("$").upper()
        if not inquiry and word not in ("IF", "THEN", "ELSIF", "ELSE", "END", "ERROR"):
            return False
        self._advance(k - start)
        self._emit("INQUIRY" if inquiry else "CC", word, self.source[start:k], line, col, start)
        return True

    def _read_operator(self):
        for op in _OPERATORS_BY_CHAR.get(self.source[self.pos], ()):
            if self.source.startswith(op, self.pos):
                line, col, start = self.line, self.col, self.pos
                self._advance(len(op))
                self._emit("OP", op, op, line, col, start)
                return True
        return False


# The operators that can start at a given character, longest first as in
# _OPERATORS -- trying all of them at every position was the lexer's cost.
_OPERATORS_BY_CHAR = {}
for _op in _OPERATORS:
    _OPERATORS_BY_CHAR.setdefault(_op[0], []).append(_op)


def tokenize(source, source_name="<source>", first_line=1):
    return Lexer(source, source_name, first_line).tokens
