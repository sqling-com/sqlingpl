"""Conditional compilation: ``$IF ... $THEN ... $ELSIF ... $ELSE ... $END``,
``$ERROR ... $END`` and the ``$$name`` inquiry directives, resolved over the
token list before the parser sees it -- compile time, as in Oracle.

The lexer makes ``$IF`` and the other selection directives ``CC`` tokens and
``$$name`` an ``INQUIRY`` token.  ``preprocess`` drops the tokens of the
branches not taken, turns each inquiry into a literal token, and returns the
same changes as source edits: SQL inside PL/SQL reaches the engine as a slice
of the source (Parser.raw_text), which applies them.  A unit's stored source
keeps its directives, as USER_SOURCE does.

What Oracle 26ai does, checked: an undefined ``$$name`` is NULL; a flag is
BOOLEAN, PLS_INTEGER or NULL (anything else is ORA-39962); a condition that is
not BOOLEAN is PLS-00174; ``$ERROR 'x' $END`` is PLS-00179 "$ERROR: x";
``$$PLSQL_UNIT`` is NULL in an anonymous block; DBMS_DB_VERSION is 23.0.
"""
from __future__ import annotations

import contextlib
import contextvars
import re

from .errors import PlsqlError, PlsqlSyntaxError
from .lexer import Token

DIRECTIVES = {"IF", "THEN", "ELSIF", "ELSE", "END", "ERROR"}

VERSION, RELEASE = 23, 0
_VER_LE = ["9_1", "9_2", "9", "10_1", "10_2", "10", "11_1", "11_2", "11", "12_1", "12_2", "12",
           "18", "19", "20", "21", "23"]
DB_VERSION = {"VERSION": VERSION, "RELEASE": RELEASE}
DB_VERSION.update({"VER_LE_" + v: v == "23" for v in _VER_LE})

# The compiler's own settings, as $$name reads them; a flag of the same name wins.
_SETTINGS = {"PLSQL_OPTIMIZE_LEVEL": 2, "PLSQL_CODE_TYPE": "INTERPRETED", "PLSQL_DEBUG": False,
             "PLSQL_WARNINGS": "DISABLE:ALL", "NLS_LENGTH_SEMANTICS": "BYTE",
             "PLSCOPE_SETTINGS": "IDENTIFIERS:NONE", "PLSQL_CCFLAGS": ""}

_SESSION = contextvars.ContextVar("plsql_ccflags", default=None)


def db_version_spec():
    """DBMS_DB_VERSION as a package spec, for code that reads it at run time."""
    lines = ["CREATE OR REPLACE PACKAGE dbms_db_version IS",
             "  version CONSTANT PLS_INTEGER := %d;" % VERSION,
             "  release CONSTANT PLS_INTEGER := %d;" % RELEASE]
    lines += ["  ver_le_%s CONSTANT BOOLEAN := %s;" % (v, "TRUE" if v == "23" else "FALSE") for v in _VER_LE]
    return "\n".join(lines + ["END dbms_db_version;"])


def parse_ccflags(text):
    """``'debug:TRUE, level:2'`` as {NAME: value}; ORA-39962 for a value that
    is not TRUE, FALSE, NULL or an integer."""
    flags = {}
    for part in (text or "").split(","):
        if not part.strip():
            continue
        name, sep, value = part.partition(":")
        name, value = name.strip().strip('"').upper(), value.strip().upper()
        if not sep or not re.match(r"^[A-Z][\w$#]*$", name):
            raise PlsqlError(-39962, "invalid parameter for PLSQL_CCFLAGS")
        if value in ("TRUE", "FALSE"):
            flags[name] = value == "TRUE"
        elif value == "NULL":
            flags[name] = None
        elif re.match(r"^[+-]?\d+$", value):
            flags[name] = int(value)
        else:
            raise PlsqlError(-39962, "invalid parameter for PLSQL_CCFLAGS")
    return flags


@contextlib.contextmanager
def session(flags, user, package_spec=None):
    """Run with this session's PLSQL_CCFLAGS and user (a callable) in force; ``package_spec``
    (name -> stored spec source or None) finds a package's static constants."""
    token = _SESSION.set((dict(flags or {}), user, package_spec))
    try:
        yield
    finally:
        _SESSION.reset(token)


def set_session(flags, user, package_spec=None):
    """For the rest of the current run (ALTER SESSION mid-script)."""
    _SESSION.set((dict(flags or {}), user, package_spec))


def needed(tokens):
    return any(t.kind in ("CC", "INQUIRY") for t in tokens)


_UNIT_KINDS = ("PROCEDURE", "FUNCTION", "PACKAGE", "TRIGGER", "TYPE", "LIBRARY")
_CCFLAGS_SET = re.compile(r"\bPLSQL_CCFLAGS\s*=\s*'((?:[^']|'')*)'", re.IGNORECASE)


def preprocess(tokens, source, source_name="<source>"):
    """(tokens, edits): the tokens the parser should see, and ``(pos, end,
    text)`` source edits that say the same."""
    flags, user, package_spec = _SESSION.get() or ({}, None, None)
    flags = dict(flags)
    specs = {}                       # package specs earlier in this script: name -> source
    spec_start = None
    out, edits = [], []
    frames = []                      # [active, taken, parent_active]
    unit = None                      # (owner, name, type) of the CREATE being read
    # $$PLSQL_LINE counts from the unit's first line, as USER_SOURCE does: an
    # item starts a script, follows a "/" or a SQL statement's ";", and a PL/SQL
    # one (a block, a CREATE of a unit) runs to its "/"
    first_line, at_start, in_plsql = 1, True, False
    i, n = 0, len(tokens)

    def active():
        return all(f[0] for f in frames)

    def fail(token, code, message):
        error = PlsqlSyntaxError(message, token.line, token.col, source_name, code=code)
        if in_plsql and unit is None:
            error.block_line = first_line                 # an anonymous block's: ORA-06550
        raise error

    def until(start, word):
        """The tokens from ``start`` up to the next ``$word``, and its index."""
        k = start
        while k < n and not (tokens[k].kind == "CC" and tokens[k].value == word):
            if tokens[k].kind == "EOF":
                fail(tokens[start - 1], "PLS-00103", "encountered the end of input looking for $%s" % word)
            k += 1
        return tokens[start:k], k

    def constant(package, name, at):
        """A package's static BOOLEAN or PLS_INTEGER constant."""
        text = specs.get(package)
        if text is None and package_spec is not None:
            try:
                text = package_spec(package)
            except Exception:
                text = None
        if text is None:
            fail(at, "PLS-00201", "identifier '%s.%s' must be declared" % (package, name))
        found = _static_constants(text)
        if name not in found:
            fail(at, "PLS-00174", "a static boolean expression must be used")
        return found[name]

    def condition(at, part):
        value = _Evaluator(part, inquiry, at, fail, constant).run()
        if value is not None and not isinstance(value, bool):
            fail(at, "PLS-00174", "a static boolean expression must be used")
        return value is True

    def inquiry(token):
        name = token.value
        if name in flags:
            return flags[name]
        if name == "PLSQL_LINE":
            return token.line - first_line + 1
        if name == "PLSQL_UNIT":
            return unit[1] if unit else None
        if name == "PLSQL_UNIT_OWNER":
            return (unit[0] or (user() if user else None)) if unit else None
        if name == "PLSQL_UNIT_TYPE":
            return unit[2] if unit else "ANONYMOUS BLOCK"
        return _SETTINGS.get(name)

    while i < n:
        t = tokens[i]
        if at_start and t.kind not in ("TERM", "EOF") and active():
            at_start, first_line = False, t.line
            in_plsql = (t.kind == "IDENT" and t.upper in ("DECLARE", "BEGIN")) or t.is_op("<<") or (
                t.kind == "IDENT" and t.upper == "CREATE" and _unit_at(tokens, i) is not None)
        if t.kind == "TERM":
            if spec_start is not None and unit is not None:
                specs[unit[1]] = source[spec_start:t.pos]
            unit, at_start, in_plsql, spec_start = None, True, False, None
        elif t.is_op(";") and not in_plsql and active():
            at_start = True
        elif t.kind == "IDENT" and t.upper == "CREATE" and active():
            unit = _unit_at(tokens, i) or unit
            spec_start = t.pos if unit and unit[2] == "PACKAGE" else None
        elif t.kind == "IDENT" and t.upper == "ALTER" and active():
            flags = _ccflags_at(tokens, i, source, flags)
        if t.kind == "CC":
            if t.value == "IF":
                cond, k = until(i + 1, "THEN")
                if active():
                    taken = condition(t, cond)
                    frames.append([taken, taken, True])
                else:
                    frames.append([False, True, False])
                edits.append((t.pos, tokens[k].end, ""))
                i = k + 1
                continue
            if not frames and t.value != "ERROR":
                fail(t, "PLS-00103", "encountered the symbol \"$%s\"" % t.value)
            if t.value == "ELSIF":
                cond, k = until(i + 1, "THEN")
                frame = frames[-1]
                frame[0] = False
                if frame[2] and not frame[1]:
                    frame[0] = frame[1] = condition(t, cond)
                edits.append((t.pos, tokens[k].end, ""))
                i = k + 1
                continue
            if t.value == "ELSE":
                frame = frames[-1]
                frame[0] = frame[2] and not frame[1]
                frame[1] = True
            elif t.value == "END":
                frames.pop()
            elif t.value == "ERROR":
                part, k = until(i + 1, "END")
                if active():
                    message = _Evaluator(part, inquiry, t, fail, constant).run()
                    fail(t, "PLS-00179", "$ERROR: %s" % _text(message))
                edits.append((t.pos, tokens[k].end, ""))
                i = k + 1
                continue
            else:                        # a $THEN with no $IF
                fail(t, "PLS-00103", "encountered the symbol \"$%s\"" % t.value)
            edits.append((t.pos, t.end, ""))
            i += 1
            continue
        if t.kind == "EOF":
            if frames:
                fail(t, "PLS-00103", "encountered the end of input looking for $END")
            out.append(t)
        elif not active():
            edits.append((t.pos, t.end, ""))
        elif t.kind == "INQUIRY":
            literal = _literal_token(inquiry(t), t)
            out.append(literal)
            edits.append((t.pos, t.end, literal.text))
        else:
            out.append(t)
        i += 1
    return out, edits


def apply(source, edits, start, end):
    """``source[start:end]`` with the edits that fall inside it made."""
    text = source[start:end]
    for pos, stop, replacement in sorted((e for e in edits if start <= e[0] and e[1] <= end), reverse=True):
        gap = source[pos:stop]
        # what is dropped keeps its line breaks, so line numbers still agree
        replacement = replacement or "\n" * gap.count("\n") or " "
        text = text[:pos - start] + replacement + text[stop - start:]
    return text


def _unit_at(tokens, i):
    k = i + 1

    def word(*words):
        return k < len(tokens) and tokens[k].kind == "IDENT" and tokens[k].upper in words

    if word("OR"):
        k += 2                                       # OR REPLACE
    while word("EDITIONABLE", "NONEDITIONABLE", "EDITIONING"):
        k += 1
    if not word(*_UNIT_KINDS):
        return None
    kind = tokens[k].upper
    k += 1
    if word("BODY") and kind in ("PACKAGE", "TYPE"):
        kind += " BODY"
        k += 1
    if word("IF"):
        k += 3                                       # IF NOT EXISTS
    if k >= len(tokens) or tokens[k].kind not in ("IDENT", "QIDENT"):
        return None
    owner, name = None, _name(tokens[k])
    if k + 2 < len(tokens) and tokens[k + 1].is_op(".") and tokens[k + 2].kind in ("IDENT", "QIDENT"):
        owner, name = name, _name(tokens[k + 2])
    return owner, name, kind


def _name(token):
    return token.value if token.kind == "QIDENT" else token.text.upper()


def _ccflags_at(tokens, i, source, flags):
    """ALTER SESSION SET PLSQL_CCFLAGS = '...' earlier in the same script: the
    script is parsed whole before it runs, and Oracle would have set them by
    the time it compiled what follows."""
    k = i
    while k < len(tokens) and not tokens[k].is_op(";") and tokens[k].kind not in ("TERM", "EOF"):
        k += 1
    if k - i < 4 or tokens[i + 1].upper != "SESSION":
        return flags
    found = _CCFLAGS_SET.search(source[tokens[i].pos:tokens[k - 1].end])
    if not found:
        return flags
    try:
        return parse_ccflags(found.group(1).replace("''", "'"))
    except PlsqlError:
        return flags


_STATIC = re.compile(r"\b([A-Za-z][\w$#]*)\s+CONSTANT\s+(BOOLEAN|PLS_INTEGER|BINARY_INTEGER|SIMPLE_INTEGER|"
                     r"NATURAL|NATURALN|POSITIVE|POSITIVEN|SIGNTYPE)\s*(?::=|\bDEFAULT\b)\s*"
                     r"(TRUE|FALSE|NULL|[+-]?\d+)\s*;", re.IGNORECASE)


def _static_constants(text):
    """{NAME: value} of a package spec's constants that $IF may read."""
    found = {}
    for name, _, value in _STATIC.findall(text or ""):
        value = value.upper()
        found[name.upper()] = (value == "TRUE" if value in ("TRUE", "FALSE")
                               else None if value == "NULL" else int(value))
    return found


def _text(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return str(value)


def _literal_token(value, at):
    if value is None or isinstance(value, bool):
        text = "NULL" if value is None else ("TRUE" if value else "FALSE")
        return Token("IDENT", text, text, at.line, at.col, at.pos, at.end)
    if isinstance(value, int):
        text = str(value)
        return Token("NUMBER", text, text, at.line, at.col, at.pos, at.end)
    text = "'%s'" % str(value).replace("'", "''")
    return Token("STRING", str(value), text, at.line, at.col, at.pos, at.end)


class _Evaluator:
    """A static expression: literals, $$ inquiries, DBMS_DB_VERSION constants,
    packages' static constants,
    NOT AND OR, comparisons, IS [NOT] NULL, || and arithmetic, with SQL's NULLs."""

    def __init__(self, tokens, inquiry, at, fail, constant):
        self.tokens, self.k, self.inquiry, self.at, self.fail = list(tokens), 0, inquiry, at, fail
        self.constant = constant

    def run(self):
        if not self.tokens:
            self.fail(self.at, "PLS-00103", "encountered the symbol \"$THEN\"")
        value = self.disjunction()
        if self.k < len(self.tokens):
            self.fail(self.tokens[self.k], "PLS-00174", "a static boolean expression must be used")
        return value

    def peek(self):
        return self.tokens[self.k] if self.k < len(self.tokens) else None

    def word(self, *words):
        t = self.peek()
        if t is not None and t.kind == "IDENT" and t.upper in words:
            self.k += 1
            return t.upper
        return None

    def op(self, *ops):
        t = self.peek()
        if t is not None and t.kind == "OP" and t.value in ops:
            self.k += 1
            return t.value
        return None

    def disjunction(self):
        value = self.conjunction()
        while self.word("OR"):
            right = self.conjunction()
            value = True if value is True or right is True else (
                None if value is None or right is None else False)
        return value

    def conjunction(self):
        value = self.negation()
        while self.word("AND"):
            right = self.negation()
            value = False if value is False or right is False else (
                None if value is None or right is None else True)
        return value

    def negation(self):
        if self.word("NOT"):
            value = self.negation()
            return None if value is None else not value
        return self.comparison()

    def comparison(self):
        left = self.concatenation()
        if self.word("IS"):
            negated = bool(self.word("NOT"))
            if not self.word("NULL"):
                self.fail(self.peek() or self.at, "PLS-00103", "expected NULL")
            return (left is not None) if negated else (left is None)
        op = self.op("=", "<>", "!=", "~=", "^=", "<", ">", "<=", ">=")
        if op is None:
            return left
        right = self.concatenation()
        if left is None or right is None:
            return None
        if isinstance(left, bool) != isinstance(right, bool) or isinstance(left, str) != isinstance(right, str):
            self.fail(self.at, "PLS-00382", "expression is of wrong type")
        return {"=": left == right, "<": left < right, ">": left > right, "<=": left <= right,
                ">=": left >= right}.get(op, left != right)

    def concatenation(self):
        value = self.additive()
        while self.op("||"):
            right = self.additive()
            value = _text(value) + _text(right)
            value = value or None
        return value

    def additive(self):
        value = self.multiplicative()
        while True:
            op = self.op("+", "-")
            if op is None:
                return value
            right = self.multiplicative()
            value = None if value is None or right is None else (value + right if op == "+" else value - right)

    def multiplicative(self):
        value = self.unary()
        while True:
            op = self.op("*", "/")
            if op is None:
                return value
            right = self.unary()
            if value is None or right is None:
                value = None
            elif op == "*":
                value = value * right
            else:
                value = value / right if value % right else value // right

    def unary(self):
        if self.op("-"):
            value = self.unary()
            return None if value is None else -value
        return self.primary()

    def primary(self):
        t = self.peek()
        if t is None:
            self.fail(self.at, "PLS-00103", "encountered the symbol \"$THEN\"")
        self.k += 1
        if t.kind == "NUMBER":
            return int(t.value) if re.match(r"^\d+$", t.value) else float(t.value)
        if t.kind == "STRING":
            return t.value or None
        if t.kind == "INQUIRY":
            return self.inquiry(t)
        if t.is_op("("):
            value = self.disjunction()
            if not self.op(")"):
                self.fail(self.peek() or self.at, "PLS-00103", "expected ')'")
            return value
        if t.kind == "IDENT":
            if t.upper in ("TRUE", "FALSE"):
                return t.upper == "TRUE"
            if t.upper == "NULL":
                return None
            if t.upper == "DBMS_DB_VERSION" and self.op("."):
                constant = self.peek()
                if constant is not None and constant.kind == "IDENT" and constant.upper in DB_VERSION:
                    self.k += 1
                    return DB_VERSION[constant.upper]
                self.fail(constant or t, "PLS-00302", "component must be declared")
            parts = [t]
            while self.op("."):
                part = self.peek()
                if part is None or part.kind not in ("IDENT", "QIDENT"):
                    self.fail(part or t, "PLS-00103", "expected a name")
                self.k += 1
                parts.append(part)
            if len(parts) in (2, 3):             # package.constant, owner.package.constant
                return self.constant(_name(parts[-2]), _name(parts[-1]), t)
        self.fail(t, "PLS-00174", "a static boolean expression must be used")
