"""Recursive-descent parser: tokens in, AST out.

Two things are worth knowing before reading this file.

**SQL is captured as raw text, not parsed.**  When the parser meets a SELECT,
INSERT, UPDATE, DELETE or MERGE it scans forward to the statement's end and
slices the *original source* for that span.  The database is a far better SQL
parser than anything written here, and passing text through verbatim preserves
whatever dialect-specific syntax the user wrote.  The parser only has to
understand enough structure to find the PL/SQL parts bolted onto SQL: the
``INTO`` list of a SELECT and the ``RETURNING ... INTO`` of a DML statement.

**Ambiguity is pushed to runtime.**  ``foo(1)`` may be a function call or a
collection subscript; ``a.b`` may be a record field, a package variable, or a
collection method.  PL/SQL cannot resolve these syntactically either -- it uses
the symbol table.  So the parser emits ``Call`` / ``Ident`` nodes and the
interpreter decides once it knows what the name refers to.
"""

from __future__ import annotations

import re
import shlex
from decimal import Decimal

from . import ast_nodes as ast
from .errors import PlsqlSyntaxError
from .lexer import tokenize
from . import conditional

# Words that can begin a SQL statement handed straight to the database.
SQL_STARTERS = {
    "SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "WITH",
    "CREATE", "DROP", "ALTER", "TRUNCATE", "GRANT", "REVOKE",
    "COMMENT", "ANALYZE", "EXPLAIN", "CALL", "PRAGMA", "ATTACH", "DETACH",
    "IMPORT", "EXPORT",
    "VACUUM", "REINDEX", "COPY", "INSTALL", "SUMMARIZE",
}

# Statements whose results should be displayed as a grid.
QUERY_STARTERS = {"SELECT", "WITH", "PRAGMA", "EXPLAIN", "SUMMARIZE", "DESCRIBE", "SHOW"}

# SQL*Plus / script directives, handled by the host rather than the database.
HOST_COMMANDS = {
    "SET", "SHOW", "SHO", "SPOOL", "SPO", "PROMPT", "PRO",
    "CONNECT", "CONN", "DISCONNECT",
    "DISC", "DESCRIBE",
    "DESC", "EXIT", "QUIT", "HOST", "WHENEVER", "COLUMN", "TTITLE", "BTITLE",
    "VARIABLE", "VAR", "PRINT", "INFO", "INFORMATION", "DDL", "LOAD", "IMPORT",
    "START", "STA", "BREAK", "BRE", "COMPUTE", "COMP", "CLEAR", "CL", "COL",
    "TTI", "BTI", "EDIT", "ED",
    "REPHEADER", "REPH", "REPFOOTER", "REPF",
    "DEFINE", "DEF", "UNDEFINE", "UNDEF", "ACCEPT", "ACC", "REMARK", "REM",
}

_COMPARISON_OPS = {"=", "<>", "!=", "~=", "^=", "<", ">", "<=", ">="}

# Type names that may be followed by a parenthesised size/precision.
_SIZED_TYPES = {
    "VARCHAR2", "VARCHAR", "NVARCHAR2", "CHAR", "NCHAR", "NUMBER", "NUMERIC",
    "DEC", "DECIMAL", "FLOAT", "RAW", "TIMESTAMP", "INTERVAL", "STRING",
}


class Parser:
    def __init__(self, source, source_name="<source>", first_line=1):
        # The lexer normalises CRLF -> LF before tokenising, so token
        # positions are offsets into the normalised text.  raw_text()
        # slices ``self.source`` at those offsets to recover the original
        # SQL of a statement; if that slice used the raw CRLF text the
        # offsets would land one byte too early per CRLF passed and the
        # extracted SQL would be silently truncated (the case-study seed
        # ``create table G1_ACCOUNTREQUEST ... Status varchar2(10)``
        # came out at ``... Status varchar2(10`` with the closing paren
        # dropped).  Keep self.source in the same shape the tokens
        # index into.
        self.source = source.replace("\r\n", "\n").replace("\r", "\n")
        self.source_name = source_name
        self.tokens = tokenize(source, source_name, first_line)
        self._cc_edits = None
        if conditional.needed(self.tokens):
            self.tokens, self._cc_edits = conditional.preprocess(self.tokens, self.source, source_name)
        self.i = 0

    # ------------------------------------------------------------------
    # Token helpers
    # ------------------------------------------------------------------

    @property
    def tok(self):
        return self.tokens[self.i]

    def peek(self, offset=1):
        index = min(self.i + offset, len(self.tokens) - 1)
        return self.tokens[index]

    def at_eof(self):
        return self.tok.kind == "EOF"

    def advance(self):
        token = self.tokens[self.i]
        if self.i < len(self.tokens) - 1:
            self.i += 1
        return token

    def error(self, message, token=None):
        token = token or self.tok
        found = token.text if token.kind != "EOF" else "end of input"
        raise PlsqlSyntaxError("%s (found %r)" % (message, found),
                               token.line, token.col, self.source_name)

    def _skip_balanced_parens(self):
        """Advance past a ``(...)`` run, honouring nested parens.

        No semantic parse of the body: used for Oracle modifiers whose
        tails sqlingpl ignores -- ``RESULT_CACHE RELIES_ON (a, b)``,
        ``PARALLEL_ENABLE (PARTITION e BY HASH(c))``.
        """
        if not self.tok.is_op("("):
            return
        depth = 0
        while not self.at_eof():
            if self.tok.is_op("("):
                depth += 1
                self.advance()
                continue
            if self.tok.is_op(")"):
                depth -= 1
                self.advance()
                if depth == 0:
                    return
                continue
            self.advance()

    def expect_op(self, op):
        if not self.tok.is_op(op):
            self.error("expected %r" % op)
        return self.advance()

    def expect_kw(self, *words):
        if not self.tok.is_kw(*words):
            self.error("expected %s" % " or ".join(words))
        return self.advance()

    def accept_op(self, *ops):
        if self.tok.is_op(*ops):
            return self.advance()
        return None

    def accept_kw(self, *words):
        if self.tok.is_kw(*words):
            return self.advance()
        return None

    def expect_name(self):
        """Any identifier, quoted or not.  Keyword-ness is not checked -- PL/SQL
        lets you name a variable ``count`` and this should too."""
        if self.tok.kind not in ("IDENT", "QIDENT"):
            self.error("expected an identifier")
        token = self.advance()
        return token.value if token.kind == "QIDENT" else token.text

    def expect_semi(self):
        # A ``/`` on its own line (TERM token) ends a statement the
        # same way ``;`` does -- SQL*Plus's rule for the SQL buffer.
        # Accept it here so a top-level ``COMMIT`` / ``ROLLBACK`` /
        # ``SELECT`` / etc. that the user terminated with ``/``
        # alone doesn't error on a missing ``;``.
        if self.tok.kind == "TERM":
            return
        if not self.tok.is_op(";"):
            self.error("expected ';'")
        self.advance()

    def raw_text(self, start_index, end_index, as_written=False):
        """The source spanning ``tokens[start_index:end_index]``: as conditional
        compilation left it, or ``as_written`` -- a unit's stored source, which
        keeps its directives as USER_SOURCE does."""
        if end_index <= start_index:
            return ""
        start, end = self.tokens[start_index].pos, self.tokens[end_index - 1].end
        if self._cc_edits and not as_written:
            return conditional.apply(self.source, self._cc_edits, start, end).strip()
        return self.source[start:end].strip()

    # ------------------------------------------------------------------
    # Top level
    # ------------------------------------------------------------------

    def parse_program(self, recover=False):
        """Parse every top-level item.

        Normally the first syntax error rejects the whole script.  With
        ``recover`` a statement that cannot be parsed becomes an
        UnparsedStatement and parsing resumes after it -- for scripts run
        under WHENEVER SQLERROR CONTINUE, where one bad line in an export
        must not cost every table in it.
        """
        program = ast.Program(items=[], line=1)
        while not self.at_eof():
            if self.tok.kind == "TERM" or self.tok.is_op(";"):
                self.advance()
                continue
            if not recover:
                program.items.append(self.parse_top_level_item())
                continue
            start = self.i
            try:
                program.items.append(self.parse_top_level_item())
            except PlsqlSyntaxError as exc:
                self.i = start
                program.items.append(self._skip_unparsed(exc))
        return program

    _UNIT_STARTS = ("PROCEDURE", "FUNCTION", "PACKAGE", "TRIGGER", "TYPE")

    def _skip_unparsed(self, exc):
        """Step past a statement that failed to parse, from its first token.

        A PL/SQL unit (an anonymous block, CREATE PROCEDURE and the like)
        has semicolons inside it, so it runs to the ``/`` line; anything
        else ends at its ``;``.
        """
        first = self.tok
        unit = first.is_kw("DECLARE", "BEGIN")
        if first.is_kw("CREATE"):
            for offset in range(1, 6):
                ahead = self.peek(offset)
                if ahead.is_kw(*self._UNIT_STARTS):
                    unit = True
                    break
                if not ahead.is_kw("OR", "REPLACE", "EDITIONABLE",
                                   "NONEDITIONABLE", "EDITIONING"):
                    break
        start = self.i
        while not self.at_eof():
            if self.tok.kind == "TERM":
                break
            if not unit and self.tok.is_op(";"):
                break
            self.advance()
        end = self.i
        if not self.at_eof():
            self.advance()
        text = ""
        if end > start:
            text = self.source[self.tokens[start].pos:self.tokens[end - 1].end].strip()
        message = str(exc) if getattr(exc, "block_line", None) is not None \
            else "%s: %s" % (getattr(exc, "code", "PLS-00103"), exc.message)
        line = exc.line or first.line
        if first.line and line and line > first.line + text.count("\n"):
            line = first.line        # where it stopped is past the statement (end of input)
        return ast.UnparsedStatement(message=message, text=text, line=line)

    def parse_top_level_item(self):
        token = self.tok

        if token.is_kw("DECLARE", "BEGIN"):
            try:
                block = self.parse_anonymous_block()
            except PlsqlSyntaxError as exc:
                if exc.block_line is None:
                    exc.block_line = token.line
                raise
            self.accept_terminator()
            return block

        if token.is_op("<<") and self.peek(2).is_op(">>") and self.peek(3).is_kw("DECLARE", "BEGIN"):
            # <<label>> DECLARE ... : a labelled anonymous block, its label
            # usable as a qualifier inside it
            statement = self.parse_statement()
            self.accept_terminator()
            return ast.Block(body=[statement], line=token.line)

        if token.is_kw("CREATE"):
            item = self.try_parse_create()
            if item is not None:
                return item

        if token.is_kw("DROP") and self.peek().is_kw(
                "PROCEDURE", "FUNCTION", "PACKAGE", "SEQUENCE", "TRIGGER",
                "TYPE"):
            return self.parse_drop_program_unit()

        if token.is_kw("DROP") and (self.peek().is_kw("SYNONYM") or (
                self.peek().is_kw("PUBLIC") and self.peek(2).is_kw("SYNONYM"))):
            line = self.advance().line                   # DROP
            public = bool(self.accept_kw("PUBLIC"))
            self.advance()                               # SYNONYM
            if_exists = False
            if self.tok.is_kw("IF") and self.peek().is_kw("EXISTS"):
                self.advance()
                self.advance()
                if_exists = True                         # Oracle 23ai
            name = ".".join(self.parse_dotted_name())
            while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
                self.advance()                           # FORCE
            self.accept_op(";")
            return ast.DropSynonym(name=name, public=public, if_exists=if_exists, line=line)

        if token.is_kw("DROP") and self.peek().is_kw("USER"):
            self.advance(); self.advance()
            line = self.tok.line
            name = self.parse_dotted_name()[-1]
            cascade = False
            while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
                if self.tok.is_kw("CASCADE"):
                    cascade = True
                self.advance()
            self.accept_op(";")
            return ast.DropUser(name=name, cascade=cascade, line=line)

        if token.is_kw("DROP") and self.peek().is_kw("CONTEXT"):
            self.advance(); self.advance()
            line = self.tok.line
            name = self.parse_dotted_name()[-1]
            self.accept_op(";")
            return ast.DropContext(name=name, line=line)

        if token.is_kw("DROP") and self.peek().is_kw("ROLE"):
            self.advance(); self.advance()
            line = self.tok.line
            name = self.parse_dotted_name()[-1]
            self.accept_op(";")
            return ast.DropRole(name=name, line=line)

        if token.is_kw("ALTER") and self.peek().is_kw("ROLE"):
            self.advance(); self.advance()
            line = self.tok.line
            name = self.parse_dotted_name()[-1]
            while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
                self.advance()                       # IDENTIFIED clauses
            self.accept_op(";")
            return ast.AlterRole(name=name, line=line)

        if token.is_kw("GRANT", "REVOKE"):
            return self.parse_grant_or_revoke(token.upper)

        if token.is_kw("ALTER") and self.peek().is_kw("TRIGGER"):
            return self.parse_alter_trigger()

        if token.is_kw("ALTER") and self.peek().is_kw("SEQUENCE"):
            self.advance(); self.advance()
            return self.parse_alter_sequence_rest()

        # "EXEC <statement>" -- SQL*Plus shorthand for a one-statement block.
        # The statement may be a call ("EXEC p(1)") or an assignment
        # ("EXEC :x := 5"), so parse it as a statement rather than an
        # expression, wrapping it to supply the terminator SQL*Plus omits.
        if token.is_kw("EXEC", "EXECUTE") and not self.peek().is_kw("IMMEDIATE"):
            self.advance()
            body = self.raw_line_rest().rstrip().rstrip(";")
            if not body:
                self.error("EXEC needs a statement")
            inner = Parser("BEGIN %s; END;" % body, self.source_name)
            block = inner.parse_anonymous_block()
            block.line = token.line
            self.accept_terminator()
            return block

        # Oracle's SQL-dialect ``CALL procname(args)`` -- fire a stored
        # procedure from a SQL script.  No engine underneath here
        # parses it; wrap it in an anonymous block, same shape as
        # EXEC above.
        if token.is_kw("CALL"):
            self.advance()
            body = self.raw_line_rest().rstrip().rstrip(";")
            if not body:
                self.error("CALL needs a procedure name")
            inner = Parser("BEGIN %s; END;" % body, self.source_name)
            block = inner.parse_anonymous_block()
            block.line = token.line
            self.accept_terminator()
            return block

        if token.is_kw("ALTER") and self.peek().is_kw("TABLE"):
            added = self.try_parse_add_constraint()
            if added is not None:
                return added
            dropped = self.try_parse_drop_constraint()
            if dropped is not None:
                return dropped

        ignorable = self.ignorable_statement()
        if ignorable is not None:
            return ignorable

        if token.is_kw("COMMENT") and self.peek().is_kw("ON"):
            return self.parse_comment_on()

        if token.is_kw("VARIABLE", "VAR"):
            return self.parse_variable_declaration()

        if token.is_kw("START", "STA"):
            # SQL*Plus's long form of "@".  Handled before the generic host
            # command dispatch, which would split the path into tokens.
            self.advance()
            return ast.HostCommand(name="@", args=self.raw_line_rest().split(),
                                   line=token.line)

        if token.is_kw("IMPORT") and self.peek().is_kw("DATABASE"):
            # DuckDB's own IMPORT DATABASE; leave it to the engine.
            return self.parse_sql_passthrough()

        if token.kind == "IDENT" and token.upper in HOST_COMMANDS:
            return self.parse_host_command()

        if token.is_op("@"):
            self.advance()
            # "@@" resolves relative to the calling script rather than the
            # working directory; the lexer gives it as two "@" tokens.
            relative = bool(self.accept_op("@"))
            # Raw text: a path tokenises into pieces, and the words after it
            # are the script's positional parameters.
            return ast.HostCommand(name="@@" if relative else "@",
                                   args=self.raw_line_rest().split(),
                                   line=token.line)


        # Transaction control is legal on its own at script level, not only
        # inside a block; wrap it in an implicit one-statement block.
        # The ``;`` may be left off at the end of the input, as for any other
        # statement run on its own (a worksheet runs ``commit`` like this).
        if token.is_kw("COMMIT", "ROLLBACK", "SAVEPOINT"):
            statement = self.parse_transaction_control(script_level=True)
            self.accept_terminator()
            return ast.Block(body=[statement], line=token.line)

        if token.kind == "IDENT" and token.upper in SQL_STARTERS:
            return self.parse_sql_passthrough()

        # A query in brackets: ``(SELECT ...) UNION (SELECT ...);``
        if token.is_op("("):
            ahead = 1
            while self.peek(ahead).is_op("("):
                ahead += 1
            if self.peek(ahead).is_kw("SELECT", "WITH"):
                return self.parse_sql_passthrough()

        # Oracle's RENAME old TO new.  Not a general SQL starter: RENAME is
        # also a fine name for a variable or a procedure, so only the whole
        # shape -- RENAME name TO name -- is taken as the statement.
        if token.kind == "IDENT" and token.upper == "RENAME" \
                and self.peek().kind == "IDENT" and (
                    self.peek(2).upper == "TO"
                    or (self.peek(2).is_op(".") and self.peek(3).kind == "IDENT"
                        and self.peek(4).upper == "TO")):
            return self.parse_sql_passthrough()

        self.error("unexpected token at start of statement")

    def parse_transaction_control(self, script_level=False):
        """COMMIT [WORK] [COMMENT 'text'] [WRITE [WAIT | NOWAIT] [IMMEDIATE |
        BATCH]] [FORCE 'id'], ROLLBACK [WORK] [TO [SAVEPOINT] name],
        SAVEPOINT name.  A COMMIT's clauses say how Oracle writes the redo or
        label an in-doubt distributed transaction: accepted, no effect here.
        At script level the ``;`` may be left off at the end of the input."""
        token, line = self.tok, self.tok.line
        self.advance()
        if token.is_kw("COMMIT"):
            self.accept_kw("WORK")
            while True:
                if self.accept_kw("COMMENT") or self.accept_kw("FORCE"):
                    if self.tok.kind == "STRING":
                        self.advance()
                    if self.accept_op(","):
                        self.advance()               # FORCE 'id', scn
                    continue
                if self.tok.kind == "IDENT" and self.tok.upper == "WRITE":
                    self.advance()
                    while self.tok.kind == "IDENT" and self.tok.upper in ("WAIT", "NOWAIT", "IMMEDIATE", "BATCH"):
                        self.advance()
                    continue
                break
            statement = ast.CommitStmt(line=line)
        elif token.is_kw("ROLLBACK"):
            self.accept_kw("WORK")
            savepoint = None
            if self.accept_kw("TO"):
                self.accept_kw("SAVEPOINT")
                savepoint = self.expect_name()
            elif self.accept_kw("FORCE"):
                if self.tok.kind == "STRING":
                    self.advance()
            statement = ast.RollbackStmt(savepoint=savepoint, line=line)
        else:
            statement = ast.SavepointStmt(name=self.expect_name(), line=line)
        if not (script_level and self.at_eof()):
            self.expect_semi()
        return statement

    def accept_terminator(self):
        """Consume an optional ``/`` and any stray ``;`` that follows a block."""
        while self.tok.kind == "TERM":
            self.advance()

    def raw_line_rest(self):
        """Everything from here to the end of the source line, as raw text."""
        line = self.tok.line
        start = self.i
        while not self.at_eof() and self.tok.line == line and not self.tok.is_op(";"):
            self.advance()
        text = self.raw_text(start, self.i)
        self.accept_op(";")
        return text

    def parse_variable_declaration(self):
        """``VARIABLE name [datatype]`` -- a SQL*Plus host (bind) variable.

        The type is optional; SQL*Plus defaults to VARCHAR2, and so does this.
        """
        line = self.advance().line                       # VARIABLE | VAR
        name = self.expect_name()
        datatype = None
        if self.tok.kind in ("IDENT", "QIDENT") and self.tok.line == line:
            datatype = self.parse_datatype()
        self.accept_op(";")
        return ast.HostCommand(name="VARIABLE", args=[name],
                               datatype=datatype, line=line)

    # Commands whose arguments are file paths or free text.  Their arguments
    # must come from the raw source: a path like /tmp/app.db tokenises into
    # "/", "tmp", ".", "app", ".", "db", and rejoining those loses the path.
    _RAW_ARG_COMMANDS = {"PROMPT", "CONNECT", "CONN", "SPOOL", "HOST"}

    def parse_host_command(self):
        token = self.advance()
        line = token.line

        if token.upper == "SET":
            # An option's value may be punctuation -- "SET SQLFORMAT DELIMITED
            # ; [ ]" -- which the lexer would read as a terminator or reject
            # outright.  Take the words from the source line instead.
            rest = self.take_rest_of_line(token).rstrip(";")
            return ast.HostCommand(name="SET", args=rest.split(), line=line)

        if token.upper in ("COLUMN", "COL", "BREAK", "BRE", "COMPUTE", "COMP",
                           "CLEAR", "CL", "TTITLE", "TTI", "BTITLE", "BTI",
                           "REPHEADER", "REPH", "REPFOOTER", "REPF"):
            # Report commands carry formats like "A20" or "$99,990.00" and
            # headings like 'Dept|No'.  Take the raw line and split it with
            # shell rules, so quoting groups a value and is then removed.
            rest = self.take_rest_of_line(token)
            if rest.endswith(";") and len(rest) > 1 and not rest[-2].isspace():
                rest = rest[:-1]
            try:
                words = shlex.split(rest)
            except ValueError:
                words = rest.split()
            return ast.HostCommand(name=token.upper, args=words,
                                   text=rest.strip(), line=line)

        if token.upper in ("LOAD", "IMPORT"):
            # One line, and its arguments may include a lone ";" as a
            # delimiter, which the usual collection loop would treat as the
            # end of the statement.
            rest = self.take_rest_of_line(token)
            if rest.endswith(";") and len(rest) > 1 and not rest[-2].isspace():
                rest = rest[:-1]
            return ast.HostCommand(name="LOAD", args=rest.split(), line=line)

        if token.upper == "PROMPT":
            # PROMPT echoes the rest of its line exactly, so the text comes
            # from the source itself.  Rejoining tokens would lose anything the
            # lexer discarded -- notably a "--" in the message, which it would
            # otherwise read as the start of a comment.
            return ast.HostCommand(name="PROMPT", args=[self.take_rest_of_line(token)],
                                   line=line)

        start = self.i
        args = []
        while not self.at_eof() and self.tok.line == line and not self.tok.is_op(";"):
            args.append(self.advance().text)
        if token.upper in self._RAW_ARG_COMMANDS:
            # Paths and the like tokenise into pieces; take the raw text.
            args = self.raw_text(start, self.i).split()
        self.accept_op(";")
        return ast.HostCommand(name=token.upper, args=args, line=line)

    def take_rest_of_line(self, token):
        """Source text from just after ``token`` to the end of its line."""
        end = self.source.find("\n", token.end)
        if end == -1:
            end = len(self.source)
        text = self.source[token.end:end]
        # Skip every token the slice covered, comments included.
        while not self.at_eof() and self.tok.pos < end:
            self.advance()
        return text.strip()

    def parse_sql_passthrough(self):
        start = self.i
        first = self.tok.upper
        self.scan_to_statement_end()
        sql = self.raw_text(start, self.i)
        if self.tokens[start].is_op("("):
            # ``(SELECT ...) UNION (SELECT ...)``: no engine starts a
            # statement with a bracket, so it is read as the query it is.
            sql, first = "SELECT * FROM (%s) sqlingpl_q" % sql, "SELECT"
        self.accept_op(";")
        self.accept_terminator()
        return ast.SqlPassthrough(sql=sql,
                                  is_query=first in QUERY_STARTERS,
                                  line=self.tokens[start].line)

    def scan_to_statement_end(self):
        """Advance to just before the ``;`` that closes the current statement.

        A SQL*Plus ``/`` TERM also ends the statement -- and does so even at
        bracket depth > 0.  A Designer-exported script in the wild had a
        CREATE INDEX whose closing ``)`` was missing (``( id_application  /``
        with no ``)`` before the slash); the previous depth-gated TERM check
        kept scanning past the ``/`` looking for a close that was never
        coming, swallowed hundreds of lines of later statements, and
        surfaced the real problem as a confusing error inside a procedure
        body miles downstream.  Treating ``/`` as end-of-statement always
        makes the engine reject the actual malformed CREATE on its own line.
        """
        depth = 0
        while not self.at_eof():
            if self.tok.is_op("("):
                depth += 1
            elif self.tok.is_op(")"):
                depth -= 1
            elif self.tok.is_op(";") and (depth <= 0 or self._ends_its_line()):
                # SQL*Plus counts no brackets: a ; that ends its line ends the
                # statement (a column list missing its ")" swallowed the
                # statements after it, unreported)
                return
            elif self.tok.kind == "TERM":
                return
            self.advance()

    def _ends_its_line(self):
        """Whether the current token is the last on its source line."""
        following = self.peek()
        if following is None or following.kind == "EOF":
            return True
        return getattr(following, "line", None) != getattr(self.tok, "line", None)

    # ------------------------------------------------------------------
    # CREATE ... program units
    # ------------------------------------------------------------------

    _IF_NOT_EXISTS_NOUNS = ("PROCEDURE", "FUNCTION", "PACKAGE", "TRIGGER", "TYPE", "SEQUENCE", "SYNONYM")

    def try_parse_create(self):
        """Parse CREATE for a program unit; return None for plain SQL DDL. 23ai's
        CREATE <unit> IF NOT EXISTS marks the node, for the interpreter to do
        nothing when the object is there already."""
        self._if_not_exists = False
        item = self._try_parse_create()
        if item is not None and self._if_not_exists:
            item.if_not_exists = True
        return item

    def _wrapped_unit(self, start):
        """``CREATE PACKAGE [BODY] name WRAPPED`` (and procedures, functions,
        types): PL/SQL put through Oracle's wrap utility, which only Oracle can
        read back.  Taken whole, to the ``/`` that ends it, and reported --
        the statements after it still run."""
        k = 0
        if not self.peek(k).is_kw("PACKAGE", "PROCEDURE", "FUNCTION", "TYPE"):
            return None
        noun = self.peek(k).upper
        k += 1
        if self.peek(k).is_kw("BODY"):
            noun += " BODY"
            k += 1
        name = []
        while self.peek(k).kind == "IDENT" or self.peek(k).is_op("."):
            if self.peek(k).is_kw("WRAPPED") and name and not name[-1] == ".":
                break
            name.append(self.peek(k).text)
            k += 1
        if not name or not self.peek(k).is_kw("WRAPPED"):
            return None
        line = self.tokens[start].line
        while not self.at_eof() and self.tok.kind != "TERM":
            self.advance()
        self.accept_terminator()
        return ast.IgnoredStatement(
            kind="%s %s (wrapped: only Oracle can read it)" % (noun, "".join(name).upper()),
            text="", line=line)

    def _skip_if_not_exists(self):
        """At the object noun: IF NOT EXISTS after it (and after a BODY) is
        taken out of the token stream and remembered."""
        if not self.tok.is_kw(*self._IF_NOT_EXISTS_NOUNS):
            return
        k = 2 if self.peek().is_kw("BODY") else 1
        if self.peek(k).is_kw("IF") and self.peek(k + 1).is_kw("NOT") and self.peek(k + 2).is_kw("EXISTS"):
            del self.tokens[self.i + k:self.i + k + 3]
            self._if_not_exists = True

    def _try_parse_create(self):
        save = self.i
        start = self.i
        self.advance()                                   # CREATE
        or_replace = False
        if self.tok.is_kw("OR") and self.peek().is_kw("REPLACE"):
            self.advance()
            self.advance()
            or_replace = True

        # Oracle 12c+ optional modifier between OR REPLACE and the object
        # noun.  Applies to PROCEDURE, FUNCTION, PACKAGE, TYPE, VIEW,
        # TRIGGER, SEQUENCE, SYNONYM.  It marks the object as editionable
        # (edition-based redefinition, Oracle-only feature); no engine
        # here honours editions, so the keyword is skipped.
        if self.tok.is_kw("EDITIONABLE", "NONEDITIONABLE"):
            self.advance()
        self._skip_if_not_exists()

        wrapped = self._wrapped_unit(start)
        if wrapped is not None:
            return wrapped

        if self.tok.is_kw("GLOBAL") and self.peek().is_kw("TEMPORARY"):
            self.advance()
            self.advance()
            self.expect_kw("TABLE")
            return self.parse_temporary_table(scope="GLOBAL")

        # Oracle 18c private temporary table: definition is scoped
        # to the session (ON COMMIT PRESERVE DEFINITION) or the
        # transaction (ON COMMIT DROP DEFINITION), not just the
        # rows -- see interpreter.create_temporary_table.
        if self.tok.is_kw("PRIVATE") and self.peek().is_kw("TEMPORARY"):
            self.advance()
            self.advance()
            self.expect_kw("TABLE")
            return self.parse_temporary_table(scope="PRIVATE")

        if self.tok.is_kw("MATERIALIZED") and self.peek().is_kw("VIEW"):
            self.advance()
            self.advance()
            return self.parse_materialized_view(or_replace)

        if self.tok.is_kw("TYPE"):
            self.advance()
            return self.parse_type_rest(start)

        if self.tok.is_kw("DIRECTORY"):
            self.advance()
            return self.parse_directory_rest()

        if self.tok.is_kw("TRIGGER"):
            self.advance()
            return self.parse_trigger_rest(start)

        if self.tok.is_kw("SEQUENCE"):
            self.advance()
            return self.parse_sequence_rest(or_replace)

        public = False
        if self.tok.is_kw("PUBLIC") and self.peek().is_kw("SYNONYM"):
            self.advance()
            public = True
        if self.tok.is_kw("SYNONYM"):
            self.advance()
            node = self.parse_synonym_rest(or_replace)
            node.public = public
            return node

        if self.tok.is_kw("USER"):
            self.advance()
            line = self.tok.line
            name = self.parse_dotted_name()[-1]
            while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
                self.advance()                           # IDENTIFIED BY, quotas
            self.accept_op(";")
            return ast.CreateUser(name=name, line=line)

        if self.tok.is_kw("CONTEXT"):
            self.advance()
            line = self.tok.line
            name = self.parse_dotted_name()[-1]
            package, schema = "", None
            if self.accept_kw("USING"):
                parts = self.parse_dotted_name()
                package = parts[-1]
                schema = parts[-2] if len(parts) > 1 else None
            # ACCESSED GLOBALLY, INITIALIZED EXTERNALLY, INITIALIZED GLOBALLY:
            # Oracle's sharing and initialisation clauses. Recorded as the
            # type the dictionary reports, and otherwise nothing here acts on
            # them -- every namespace is this session's.
            words = []
            while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
                words.append(str(self.tok.value).upper())
                self.advance()
            self.accept_op(";")
            ctype = " ".join(words) if words else "ACCESSED LOCALLY"
            return ast.CreateContext(name=name, package=package, schema=schema,
                                     context_type=ctype, or_replace=or_replace,
                                     line=line)

        if self.tok.is_kw("ROLE"):
            self.advance()
            line = self.tok.line
            name = self.parse_dotted_name()[-1]
            # NOT IDENTIFIED, IDENTIFIED BY password, IDENTIFIED EXTERNALLY,
            # IDENTIFIED GLOBALLY, IDENTIFIED USING pkg -- all skipped.
            while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
                self.advance()
            self.accept_op(";")
            return ast.CreateRole(name=name, line=line)

        if self.tok.is_kw("PROCEDURE", "FUNCTION"):
            is_function = self.tok.is_kw("FUNCTION")
            self.advance()
            decl = self.parse_subprogram_rest(is_function, require_body=True)
            source = self.raw_text(start, self.i, as_written=True)
            self.accept_op(";")
            self.accept_terminator()
            return ast.CreateSubprogram(subprogram=decl, or_replace=or_replace,
                                        source=source, line=self.tokens[start].line)

        if self.tok.is_kw("PACKAGE"):
            self.advance()
            is_body = bool(self.accept_kw("BODY"))
            node = self.parse_package_rest(is_body, or_replace)
            node.source = self.raw_text(start, self.i, as_written=True)
            node.line = self.tokens[start].line
            self.accept_op(";")
            self.accept_terminator()
            return node

        if self.tok.is_kw("TRIGGER", "TYPE") and not or_replace:
            pass  # fall through to SQL passthrough

        self.i = save
        return None

    def parse_accessible_by(self):
        """``ACCESSIBLE BY ([kind] [schema.]name, ...)`` once ACCESSIBLE is read."""
        self.expect_kw("BY")
        self.expect_op("(")
        entries = []
        while True:
            kind = None
            if self.tok.is_kw("PROCEDURE", "FUNCTION", "PACKAGE", "TRIGGER", "TYPE") \
                    and self.peek().kind in ("IDENT", "QIDENT"):
                kind = self.advance().upper
            entries.append((kind, self.parse_dotted_name()[-1].upper()))
            if not self.accept_op(","):
                break
        self.expect_op(")")
        return entries

    def parse_package_rest(self, is_body, or_replace):
        name = ".".join(self.parse_dotted_name())
        accessible_by = None
        while self.tok.is_kw("AUTHID", "ACCESSIBLE", "DEFAULT", "SHARING"):
            word = self.advance().upper
            if word == "ACCESSIBLE":
                accessible_by = self.parse_accessible_by()
            elif word == "DEFAULT":                       # DEFAULT COLLATION USING_NLS_COMP
                self.advance()
                self.advance()
            elif word == "SHARING":                       # SHARING = METADATA | NONE
                self.advance()
                self.advance()
            else:
                self.advance()                           # DEFINER | CURRENT_USER
        if not (self.accept_kw("IS") or self.accept_kw("AS")):
            self.error("expected IS or AS in package declaration")

        declarations = self.parse_declarations(in_package_spec=not is_body)
        init_body = None
        init_handlers = []
        if self.accept_kw("BEGIN"):
            init_body = self.parse_statement_list(("END", "EXCEPTION"))
            if self.accept_kw("EXCEPTION"):
                init_handlers = self.parse_handlers()
        self.expect_kw("END")
        if self.tok.kind in ("IDENT", "QIDENT") and not self.tok.is_op(";"):
            self.advance()                               # optional repeated name
        return ast.CreatePackage(name=name, is_body=is_body,
                                 declarations=declarations,
                                 init_body=init_body, init_handlers=init_handlers,
                                 or_replace=or_replace, accessible_by=accessible_by)

    # Oracle DDL with no counterpart here.  None of it changes what later
    # statements mean -- there is no tablespace to place a table in, and
    # statistics are an optimiser hint -- so a script full of it should run
    # rather than stop on its first line.
    #
    # GRANT / REVOKE and CREATE ROLE used to sit here; they now parse into
    # real nodes so the dictionary can answer USER_ROLE_PRIVS et al.
    _IGNORABLE_HEADS = ("AUDIT", "NOAUDIT", "ANALYZE")
    _IGNORABLE_OBJECTS = ("TABLESPACE", "PROFILE", "USER",
                          "CLUSTER", "CONTEXT", "DIMENSION", "DISKGROUP",
                          "DATABASE", "ROLLBACK")

    _CONSTRAINT_KINDS = {"PRIMARY": "P", "UNIQUE": "U", "FOREIGN": "R",
                         "CHECK": "C"}

    def _is_database_link(self):
        """DATABASE LINK, which is not ignorable like the rest of DATABASE.

        The engine records these -- name, user, service -- so that a reference
        through one can be read as the local table and still be traceable, and
        so USER_DB_LINKS can answer. Ignoring the statement here would drop the
        link on the floor before any of that: a DROP would leave the link on
        record for ever, which is how it behaved until this looked at DROP as
        well as CREATE.
        """
        return self.peek().is_kw("DATABASE") and self.peek(2).is_kw("LINK")

    def try_parse_add_constraint(self):
        """``ALTER TABLE t ADD [CONSTRAINT n] ...``, or None if it is not one.

        Oracle exports declare tables first and their keys afterwards, so a
        schema script is mostly these.  Neither engine can add a constraint
        to a table that already exists, which is why they are parsed rather
        than passed through: what cannot be enforced can at least be recorded.
        """
        save = self.i
        line = self.tok.line
        start = self.i
        self.advance()                                   # ALTER
        self.advance()                                   # TABLE
        table = ".".join(self.parse_dotted_name())
        if not self.tok.is_kw("ADD"):
            self.i = save
            return None
        self.advance()
        if self.tok.is_op("(") and (self.peek().is_kw("CONSTRAINT")
                                    or self.peek().upper in self._CONSTRAINT_KINDS):
            return self._parse_add_constraint_list(save, table, line)
        one = self._parse_one_constraint(table, line, in_list=False)
        if one is None:
            self.i = save
            return None
        # Stop at ``;`` OR at a ``/`` on its own line (TERM) -- the storage
        # clauses that trail ``USING INDEX`` (PCTFREE / INITRANS / MAXTRANS)
        # have no inner ``;`` and in Designer-exported scripts the whole
        # ALTER TABLE is closed by a bare ``/`` on its own line.  Without
        # the TERM guard the loop walked past that terminator and swallowed
        # the next statement.
        while not self.at_eof() \
                and not self.tok.is_op(";") \
                and self.tok.kind != "TERM":
            self.advance()
        one.sql = self.raw_text(start, self.i).strip()
        self.accept_op(";")
        return one

    def _parse_one_constraint(self, table, line, in_list):
        """``[CONSTRAINT n] PRIMARY KEY (..) | UNIQUE (..) | FOREIGN KEY (..)
        REFERENCES t (..) | CHECK (..)`` at the cursor, or None.

        In a list (``ADD ( c1, c2 )``) whatever trails it -- USING INDEX,
        ENABLE, DISABLE -- is skipped up to the ``,`` or ``)`` that ends it,
        and its ``sql`` is the one-constraint ALTER an engine would take.
        """
        begin = self.i
        name = ""
        if self.tok.is_kw("CONSTRAINT"):
            self.advance()
            name = self.parse_dotted_name()[-1]
        kind = self._CONSTRAINT_KINDS.get(self.tok.upper)
        if kind is None:
            return None
        columns, references = "", ""
        self.advance()                                   # PRIMARY/FOREIGN/...
        if self.tok.is_kw("KEY"):
            self.advance()
        if self.tok.is_op("("):
            columns = self.balanced_text()
        if self.tok.is_kw("REFERENCES"):
            self.advance()
            references = ".".join(self.parse_dotted_name())
            if self.tok.is_op("("):
                references += "(%s)" % self.balanced_text()
        node = ast.AddConstraint(table=table, name=name, constraint_type=kind,
                                 columns=columns, references=references, line=line)
        if in_list:
            while not self.at_eof() and not self.tok.is_op(",") \
                    and not self.tok.is_op(")") and not self.tok.is_op(";"):
                if self.tok.is_op("("):
                    self.balanced_text()
                else:
                    self.advance()
            node.sql = "ALTER TABLE %s ADD %s" % (table, self.raw_text(begin, self.i))
        return node

    def _parse_add_constraint_list(self, save, table, line):
        """``ALTER TABLE t ADD ( CONSTRAINT a PRIMARY KEY (..), CONSTRAINT b ... )``
        -- the parenthesised form TOAD and SQL Developer export.  The first
        constraint comes back with the rest in ``more``."""
        self.advance()                                   # (
        found = []
        while True:
            one = self._parse_one_constraint(table, line, in_list=True)
            if one is None:
                self.i = save
                return None
            found.append(one)
            if self.tok.is_op(","):
                self.advance()
                continue
            break
        if not self.tok.is_op(")"):
            self.i = save
            return None
        self.advance()
        while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
            self.advance()
        self.accept_op(";")
        found[0].more = found[1:]
        return found[0]

    def try_parse_drop_constraint(self):
        """``ALTER TABLE t DROP CONSTRAINT n``, or None if it is not one.

        The counterpart of adding one: neither engine has the statement, and
        a key added here is a unique index, which only this knows to drop.
        """
        save = self.i
        line = self.tok.line
        self.advance()                                   # ALTER
        self.advance()                                   # TABLE
        table = ".".join(self.parse_dotted_name())
        if not (self.tok.is_kw("DROP") and self.peek().is_kw("CONSTRAINT")):
            self.i = save
            return None
        self.advance()
        self.advance()
        if_exists = False
        if self.tok.is_kw("IF") and self.peek().is_kw("EXISTS"):
            self.advance()
            self.advance()
            if_exists = True
        name = self.parse_dotted_name()[-1]
        while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
            self.advance()                               # CASCADE, and friends
        self.accept_op(";")
        return ast.DropConstraint(table=table, name=name,
                                  if_exists=if_exists, line=line)

    def balanced_text(self):
        """The text inside the parentheses at the cursor, brackets removed."""
        depth = 0
        start = self.i
        while not self.at_eof():
            if self.tok.is_op("("):
                depth += 1
            elif self.tok.is_op(")"):
                depth -= 1
                if depth == 0:
                    self.advance()
                    break
            self.advance()
        text = self.raw_text(start, self.i).strip()
        # Exactly one pair, not every bracket at each end: stripping
        # characters would eat the ")" of a trailing "number(10,2)".
        if text.startswith("(") and text.endswith(")"):
            text = text[1:-1]
        return text.strip()

    # Oracle system privileges sqlingpl recognises by name. When a grant's
    # first identifier is in here (or is a multi-word phrase whose first
    # token is CREATE/ALTER/DROP/EXECUTE/SELECT/ANY/READ), the grant is
    # tagged SYSTEM. Anything else that isn't ON-qualified is treated as
    # a ROLE grant -- the interpreter cross-checks against the role table
    # and downgrades to SYSTEM if the name isn't a role.
    _OBJECT_PRIVS = frozenset((
        "SELECT", "INSERT", "UPDATE", "DELETE", "REFERENCES",
        "ALTER", "INDEX", "EXECUTE", "READ", "WRITE", "DEBUG",
        "FLASHBACK", "ON COMMIT REFRESH", "QUERY REWRITE",
        "USE",  # sequence USE-privileges rare but seen
    ))

    def parse_grant_or_revoke(self, verb):
        """Parse a GRANT or REVOKE into GrantStmt/RevokeStmt.

        Three shapes are honoured (Oracle's own grammar):

            GRANT priv[, priv]  ON [schema.]object TO grantee[, grantee]
                                                      [WITH GRANT OPTION]
            GRANT sys_priv[, sys_priv]                TO grantee[, grantee]
                                                      [WITH ADMIN OPTION]
            GRANT role[, role]                        TO grantee[, grantee]
                                                      [WITH ADMIN OPTION]

        REVOKE mirrors the same shapes with FROM in place of TO and no
        WITH clause. The role-vs-system split for the non-ON path is made
        at execution time (the parser doesn't know the role registry);
        both roll up as ``kind='PRIVILEGE'`` here.
        """
        assert verb in ("GRANT", "REVOKE")
        line = self.tok.line
        self.advance()                                   # GRANT / REVOKE
        privileges = [self._parse_grant_name()]
        while self.accept_op(","):
            privileges.append(self._parse_grant_name())
        # Object privileges: an ON clause names schema.object.
        owner = object_name = None
        if self.tok.is_kw("ON"):
            self.advance()
            parts = self.parse_dotted_name()
            if len(parts) == 2:
                owner, object_name = parts[0].upper(), parts[1]
            else:
                object_name = parts[-1]
            kind = "OBJECT"
        else:
            kind = "PRIVILEGE"
        # TO / FROM grantees
        if verb == "GRANT" and not self.tok.is_kw("TO"):
            self.error("expected TO in GRANT")
        if verb == "REVOKE" and not self.tok.is_kw("FROM"):
            self.error("expected FROM in REVOKE")
        self.advance()
        grantees = [self._parse_grantee()]
        while self.accept_op(","):
            grantees.append(self._parse_grantee())
        admin_option = grant_option = False
        # Stop at ``;`` OR at a ``/`` on its own line (TERM) -- without
        # the TERM guard the trailing-options loop keeps consuming into
        # the next statement when GRANT is terminated with ``/`` alone.
        while (not self.at_eof()
                and not self.tok.is_op(";")
                and self.tok.kind != "TERM"):
            if self.tok.is_kw("WITH"):
                self.advance()
                if self.tok.is_kw("ADMIN"):
                    admin_option = True
                    self.advance()
                    if self.tok.is_kw("OPTION"):
                        self.advance()
                elif self.tok.is_kw("GRANT"):
                    grant_option = True
                    self.advance()
                    if self.tok.is_kw("OPTION"):
                        self.advance()
                elif self.tok.is_kw("HIERARCHY"):
                    while (not self.at_eof() and not self.tok.is_op(";")
                            and self.tok.kind != "TERM"
                            and not self.tok.is_kw("WITH")):
                        self.advance()
                else:
                    while (not self.at_eof() and not self.tok.is_op(";")
                            and self.tok.kind != "TERM"
                            and not self.tok.is_kw("WITH")):
                        self.advance()
            else:
                self.advance()
        self.accept_op(";")
        if verb == "GRANT":
            return ast.GrantStmt(
                kind=kind, privileges=privileges, grantees=grantees,
                owner=owner, object_name=object_name,
                admin_option=admin_option, grant_option=grant_option,
                line=line)
        return ast.RevokeStmt(
            kind=kind, privileges=privileges, grantees=grantees,
            owner=owner, object_name=object_name, line=line)

    def _parse_grant_name(self):
        """A privilege or role name -- one or more identifiers joined by
        spaces. Oracle system privileges like ``CREATE TABLE`` and ``SELECT
        ANY TABLE`` are multiple identifiers with no operator between them,
        so gather while the next token stays IDENT and isn't a comma / ON /
        TO / FROM / WITH."""
        parts = [self.expect_name().upper()]
        while (self.tok.kind == "IDENT"
                and not self.tok.is_kw("ON", "TO", "FROM", "WITH")):
            parts.append(self.expect_name().upper())
        # Column-level grants -- ``GRANT UPDATE ("CLEAR_DATE") ON t TO r``.
        # Privileges here are per table, so the column list widens to the
        # table privilege rather than being refused.
        if self.tok.is_op("("):
            depth = 0
            while not self.at_eof():
                if self.tok.is_op("("):
                    depth += 1
                elif self.tok.is_op(")"):
                    depth -= 1
                    if depth == 0:
                        self.advance()
                        break
                self.advance()
        return " ".join(parts)

    def _parse_grantee(self):
        """A grantee name -- a bare identifier, or PUBLIC. PUBLIC is
        Oracle's grant-to-everyone pseudo-role; store the literal name."""
        if self.tok.is_kw("PUBLIC"):
            self.advance()
            return "PUBLIC"
        return self.expect_name().upper()

    def ignorable_statement(self):
        """An Oracle statement to accept and do nothing about, or None."""
        token = self.tok
        kind = None
        if token.is_kw(*self._IGNORABLE_HEADS):
            kind = token.upper
        elif token.is_kw("ALTER") and self.peek().is_kw("SESSION"):
            kind = "ALTER SESSION"
        elif token.is_kw("ALTER", "DROP") and \
                self.peek().is_kw(*self._IGNORABLE_OBJECTS) and \
                not self._is_database_link():
            kind = "%s %s" % (token.upper, self.peek().upper)
        elif token.is_kw("CREATE") and \
                self.peek().is_kw(*self._IGNORABLE_OBJECTS) and \
                not self.peek().is_kw("USER") and \
                not self._is_database_link():
            kind = "CREATE %s" % self.peek().upper
        if kind is None:
            return None

        line = token.line
        start = self.i
        while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
            self.advance()
        text = self.raw_text(start, self.i).strip()
        self.accept_op(";")
        return ast.IgnoredStatement(kind=kind, text=text, line=line)

    def parse_sequence_rest(self, or_replace):
        """The part of CREATE SEQUENCE after the keyword.

        Oracle's option list, which no engine here spells the same way: SQLite
        has no sequences at all and DuckDB writes NOCYCLE as "NO CYCLE".
        Parsing it into a node lets each engine be given what it understands.
        """
        line = self.tok.line
        # Qualified names are kept whole, as they are for program units: a
        # sequence is a row in the catalog, so HR.EMP_SEQ is just its name.
        name = ".".join(self.parse_dotted_name())
        node = ast.CreateSequence(name=name, or_replace=or_replace, line=line)

        while True:
            if self.tok.is_kw("START") and self.peek().is_kw("WITH"):
                self.advance(); self.advance()
                node.start_with = self.parse_signed_integer("START WITH")
            elif self.tok.is_kw("INCREMENT") and self.peek().is_kw("BY"):
                self.advance(); self.advance()
                node.increment_by = self.parse_signed_integer("INCREMENT BY")
            elif self.tok.is_kw("MAXVALUE"):
                self.advance()
                node.max_value = self.parse_signed_integer("MAXVALUE")
            elif self.tok.is_kw("MINVALUE"):
                self.advance()
                node.min_value = self.parse_signed_integer("MINVALUE")
            elif self.tok.is_kw("NOMAXVALUE", "NOMINVALUE", "NOORDER", "ORDER"):
                self.advance()                   # no meaning here
            elif self.tok.is_kw("CACHE"):
                self.advance()
                node.cache = self.parse_signed_integer("CACHE")
            elif self.tok.is_kw("NOCACHE"):
                self.advance()
                node.cache = 0                   # USER_SEQUENCES.CACHE_SIZE 0
            elif self.tok.is_kw("CYCLE"):
                self.advance()
                node.cycle = True
            elif self.tok.is_kw("NOCYCLE"):
                self.advance()
                node.cycle = False
            elif self.tok.is_kw("NO") and self.peek().is_kw(
                    "CYCLE", "CACHE", "MAXVALUE", "MINVALUE", "ORDER",
                    "KEEP", "SCALE", "PARTITION"):
                self.advance()
                node.cycle = False if self.tok.is_kw("CYCLE") else node.cycle
                self.advance()
            # Oracle 12c / 19c options.  All of them are physical /
            # deployment hints (whether the sequence value survives a
            # flashback, whether ordering is scalable across RAC
            # instances, whether the object is shared across a sharded
            # environment).  No engine here has an equivalent, so they
            # are accepted and discarded.
            elif self.tok.is_kw("KEEP", "NOKEEP",
                                 "SCALE", "NOSCALE",
                                 "SESSION", "GLOBAL",
                                 "PARTITION", "NOPARTITION",
                                 "EXTEND", "NOEXTEND"):
                self.advance()
            elif self.tok.is_kw("SHARING"):
                # SHARING=NONE|METADATA|DATA.  Skip the ``=`` and the
                # value word.
                self.advance()
                if self.tok.is_op("="):
                    self.advance()
                if self.tok.kind in ("IDENT", "QIDENT"):
                    self.advance()
            else:
                break
        self.accept_op(";")
        return node

    def parse_alter_sequence_rest(self):
        """``ALTER SEQUENCE name <options>`` -- the Oracle resync shape.

        Most options match CREATE SEQUENCE verbatim; RESTART is the
        12.2+ addition that resets the counter to the START WITH value
        (or to a new ``START WITH n`` if supplied).  Each field is
        None when the statement didn't mention it, so the interpreter
        can apply only the changes the author actually wrote.
        """
        line = self.tok.line
        name = ".".join(self.parse_dotted_name())
        node = ast.AlterSequence(name=name, line=line)
        while True:
            if self.tok.is_kw("RESTART"):
                self.advance()
                node.restart = True
                if self.tok.is_kw("START") and self.peek().is_kw("WITH"):
                    self.advance(); self.advance()
                    node.start_with = self.parse_signed_integer(
                        "RESTART START WITH")
            elif self.tok.is_kw("START") and self.peek().is_kw("WITH"):
                self.advance(); self.advance()
                node.start_with = self.parse_signed_integer("START WITH")
            elif self.tok.is_kw("INCREMENT") and self.peek().is_kw("BY"):
                self.advance(); self.advance()
                node.increment_by = self.parse_signed_integer("INCREMENT BY")
            elif self.tok.is_kw("MAXVALUE"):
                self.advance()
                node.max_value = self.parse_signed_integer("MAXVALUE")
            elif self.tok.is_kw("MINVALUE"):
                self.advance()
                node.min_value = self.parse_signed_integer("MINVALUE")
            elif self.tok.is_kw("CACHE"):
                self.advance()
                node.cache = self.parse_signed_integer("CACHE")
            elif self.tok.is_kw("NOCACHE"):
                self.advance()
                node.cache = 0
            elif self.tok.is_kw("CYCLE"):
                self.advance()
                node.cycle = True
            elif self.tok.is_kw("NOCYCLE"):
                self.advance()
                node.cycle = False
            # Oracle 12c/19c & deployment hints the engine does not act
            # on: accept and discard, same as CREATE SEQUENCE does.
            elif self.tok.is_kw("NOMAXVALUE", "NOMINVALUE",
                                 "NOORDER", "ORDER",
                                 "KEEP", "NOKEEP",
                                 "SCALE", "NOSCALE",
                                 "SESSION", "GLOBAL",
                                 "PARTITION", "NOPARTITION",
                                 "EXTEND", "NOEXTEND"):
                self.advance()
            else:
                break
        self.accept_op(";")
        return node

    def parse_signed_integer(self, option):
        negative = False
        if self.tok.is_op("-"):
            self.advance()
            negative = True
        elif self.tok.is_op("+"):
            self.advance()
        token = self.advance()
        try:
            value = int(str(token.value))
        except (TypeError, ValueError):
            # 1.0E28, 1e27: a whole number in E notation, as an export writes
            # MAXVALUE -- Oracle takes it
            try:
                exact = Decimal(str(token.value))
            except Exception:
                exact = None
            if exact is None or exact != exact.to_integral_value():
                self.error("%s expects a whole number" % option, token)
            value = int(exact)
        return -value if negative else value

    def parse_temporary_table(self, scope="GLOBAL"):
        """``CREATE {GLOBAL|PRIVATE} TEMPORARY TABLE name (...)
        [ON COMMIT ...]``.

        GLOBAL (Oracle 8i): definition permanent, rows per
        session/transaction; cleared on commit via DELETE / PRESERVE
        ROWS.

        PRIVATE (Oracle 18c): definition itself is session-scoped;
        ``ON COMMIT DROP DEFINITION`` drops the whole table at commit
        (transaction-scoped), ``ON COMMIT PRESERVE DEFINITION`` keeps
        it for the session's lifetime.  Name must begin with the
        ``PRIVATE_TEMP_TABLE_PREFIX`` init parameter -- default
        ``ORA$PTT_``.
        """
        line = self.tok.line
        name = ".".join(self.parse_dotted_name())
        body = self.balanced_text() if self.tok.is_op("(") else ""
        # Default commit policy: Oracle's own default for GLOBAL is
        # DELETE ROWS; for PRIVATE it is DROP DEFINITION.
        on_commit = "DROP" if scope == "PRIVATE" else "DELETE"
        while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
            if self.tok.is_kw("PRESERVE"):
                on_commit = "PRESERVE"
            elif self.tok.is_kw("DELETE"):
                on_commit = "DELETE"
            elif self.tok.is_kw("DROP"):
                on_commit = "DROP"
            self.advance()
        self.accept_op(";")
        return ast.CreateTemporaryTable(name=name, body=body,
                                        on_commit=on_commit,
                                        scope=scope, line=line)

    def parse_materialized_view(self, or_replace):
        """``CREATE MATERIALIZED VIEW name ... AS <query>``.

        Made as a plain view.  A materialized view is a stored answer, and
        the refresh clauses describe when to store it again -- neither engine
        has the machinery, and a view gives the same rows without ever being
        stale.
        """
        line = self.tok.line
        name = ".".join(self.parse_dotted_name())
        while not self.at_eof() and not self.tok.is_kw("AS"):
            self.advance()                       # REFRESH, BUILD, storage
        self.expect_kw("AS")
        start = self.i
        while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
            self.advance()
        query = self.raw_text(start, self.i).strip()
        self.accept_op(";")
        return ast.CreateMaterializedView(name=name, query=query,
                                          or_replace=or_replace, line=line)

    def parse_type_rest(self, start):
        """``CREATE [OR REPLACE] TYPE`` -- kept as source, like a trigger.

        Two shapes to recognise.  A plain ``CREATE TYPE t AS OBJECT
        (...)`` ends at the ``;``.  A ``CREATE TYPE BODY t AS MEMBER
        FUNCTION ... BEGIN ... END; END;`` has semicolons *inside*
        the body (one per declaration, several per statement in the
        procedural block), so scanning to the first ``;`` truncates
        it and the trailing ``end;`` falls out at the top level as a
        PLS-00103.  The author ends TYPE BODY with ``/`` because of
        exactly this, so for BODY scan to that TERM; for the plain
        spec keep the ``;`` stop.
        """
        line = self.tok.line
        is_body = self.tok.is_kw("BODY")
        if is_body:
            self.advance()
        name = ".".join(self.parse_dotted_name())
        while not self.at_eof() and self.tok.kind != "TERM" \
                and (is_body or not self.tok.is_op(";")):
            self.advance()
        source = self.raw_text(start, self.i, as_written=True).strip()
        self.accept_op(";")
        self.accept_terminator()
        return ast.CreateType(name=name, source=source,
                              is_body=is_body, line=line)

    def parse_directory_rest(self):
        """``CREATE DIRECTORY name AS 'path'`` -- what UTL_FILE opens."""
        line = self.tok.line
        name = ".".join(self.parse_dotted_name())
        self.expect_kw("AS")
        path = self.advance().value if self.tok.kind == "STRING" else ""
        self.accept_op(";")
        return ast.CreateDirectory(name=name, path=str(path), line=line)

    def parse_trigger_rest(self, start):
        """``CREATE [OR REPLACE] TRIGGER`` -- taken whole, as raw source.

        The body is not parsed: nothing here fires a trigger, so there is no
        use for the tree.  It is kept as text instead, which lets the
        dictionary show the trigger exists -- an application reading
        USER_TRIGGERS finds it, and a migration does not lose the code.
        """
        line = self.tok.line
        name = ".".join(self.parse_dotted_name())
        while not self.at_eof() and not self.tok.kind == "TERM":
            self.advance()
        source = self.raw_text(start, self.i, as_written=True).strip()
        self.accept_terminator()
        return ast.CreateTrigger(name=name, source=source, line=line)

    def parse_synonym_rest(self, or_replace):
        """``CREATE SYNONYM [IF NOT EXISTS] name FOR target`` -- a second name
        for a table."""
        line = self.tok.line
        if_not_exists = False
        if self.tok.is_kw("IF") and self.peek().is_kw("NOT") and self.peek(2).is_kw("EXISTS"):
            for _ in range(3):
                self.advance()
            if_not_exists = True                         # Oracle 23ai
        name = ".".join(self.parse_dotted_name())
        self.expect_kw("FOR")
        target = ".".join(self.parse_dotted_name())
        db_link = None
        if self.tok.is_op("@"):
            self.advance()
            db_link = ".".join(self.parse_dotted_name())     # USER_SYNONYMS.DB_LINK
        while not self.at_eof() and not self.tok.is_op(";") and self.tok.kind != "TERM":
            self.advance()
        self.accept_op(";")
        return ast.CreateSynonym(name=name, target=target, or_replace=or_replace,
                                 if_not_exists=if_not_exists, db_link=db_link, line=line)

    def parse_comment_on(self):
        """``COMMENT ON TABLE|VIEW|COLUMN <name> IS <text>``.

        Parsed here rather than passed through: SQLite has no COMMENT
        statement at all, and DuckDB keeps comments somewhere Oracle's
        dictionary views cannot see.  Emulating it on both engines is what
        makes the two behave alike.
        """
        line = self.tok.line
        self.advance()                                   # COMMENT
        self.expect_kw("ON")

        if self.tok.is_kw("MATERIALIZED"):
            self.advance()                               # MATERIALIZED VIEW
        kind_token = self.tok
        object_type = self.advance().upper
        if object_type not in ("TABLE", "VIEW", "COLUMN"):
            self.error("COMMENT ON expects TABLE, VIEW or COLUMN", kind_token)

        parts = self.parse_dotted_name()
        column = None
        if object_type == "COLUMN":
            if len(parts) < 2:
                self.error("COMMENT ON COLUMN needs <table>.<column>")
            column = parts[-1]
            name = ".".join(parts[:-1])     # schema and table together
        else:
            name = ".".join(parts)

        self.expect_kw("IS")
        if self.tok.is_kw("NULL"):
            self.advance()
            text = None                                  # Oracle: removes it
        elif self.tok.kind == "STRING":
            text = self.advance().value
        else:
            self.error("COMMENT ... IS expects a quoted string or NULL")
        self.accept_op(";")
        return ast.CommentOn(object_type=object_type, name=name, column=column,
                             text=text, line=line)

    def parse_alter_trigger(self):
        """``ALTER TRIGGER name {ENABLE|DISABLE|COMPILE|RENAME TO ...}``.

        Parsed rather than passed through, because neither engine has a
        trigger to alter: the statement would reach SQLite as a syntax error
        in the middle of a load script that was only turning its triggers off.
        """
        line = self.tok.line
        self.advance()                                   # ALTER
        self.advance()                                   # TRIGGER
        name = ".".join(self.parse_dotted_name())
        words = []
        while not self.at_eof() and not self.tok.is_op(";") \
                and self.tok.kind != "TERM":
            words.append(self.advance().upper)
        self.accept_op(";")
        self.accept_terminator()
        return ast.AlterTrigger(name=name, action=" ".join(words), line=line)

    def parse_drop_program_unit(self):
        line = self.tok.line
        self.advance()                                   # DROP
        object_type = self.advance().upper               # PROCEDURE|FUNCTION|PACKAGE
        if object_type == "PACKAGE" and self.tok.is_kw("BODY"):
            self.advance()
            object_type = "PACKAGE BODY"
        if_exists = False
        if self.tok.is_kw("IF") and self.peek().is_kw("EXISTS"):
            self.advance()
            self.advance()
            if_exists = True
        name = ".".join(self.parse_dotted_name())
        # Oracle's DROP TYPE tail: ``FORCE`` (drop even if dependents
        # exist) / ``VALIDATE`` (abort if dependents).  Nothing here
        # tracks type dependents, so both are accepted and ignored.
        if self.tok.is_kw("FORCE", "VALIDATE"):
            self.advance()
        self.accept_op(";")
        self.accept_terminator()
        return ast.DropObject(object_type=object_type, name=name,
                              if_exists=if_exists, line=line)

    # ------------------------------------------------------------------
    # Blocks
    # ------------------------------------------------------------------

    def parse_anonymous_block(self):
        line = self.tok.line
        declarations = []
        if self.accept_kw("DECLARE"):
            declarations = self.parse_declarations()
        self.expect_kw("BEGIN")
        body = self.parse_statement_list(("END", "EXCEPTION"))
        handlers = []
        if self.accept_kw("EXCEPTION"):
            handlers = self.parse_handlers()
        self.expect_kw("END")
        self.accept_op(";")
        return ast.Block(declarations=declarations, body=body,
                         handlers=handlers, line=line)

    def parse_nested_block(self, label=None):
        """A DECLARE/BEGIN block appearing among statements."""
        line = self.tok.line
        declarations = []
        if self.accept_kw("DECLARE"):
            declarations = self.parse_declarations()
        self.expect_kw("BEGIN")
        body = self.parse_statement_list(("END", "EXCEPTION"))
        handlers = []
        if self.accept_kw("EXCEPTION"):
            handlers = self.parse_handlers()
        self.expect_kw("END")
        if self.tok.kind in ("IDENT", "QIDENT") and not self.tok.is_op(";"):
            self.advance()                               # optional block label
        self.expect_semi()
        return ast.Block(declarations=declarations, body=body,
                         handlers=handlers, label=label, line=line)

    def parse_handlers(self):
        handlers = []
        while self.tok.is_kw("WHEN"):
            line = self.tok.line
            self.advance()
            names = [self.parse_dotted_name()]
            while self.accept_kw("OR"):
                names.append(self.parse_dotted_name())
            self.expect_kw("THEN")
            body = self.parse_statement_list(("END", "WHEN"))
            handlers.append(ast.ExceptionHandler(names=names, body=body, line=line))
        return handlers

    # ------------------------------------------------------------------
    # Declarations
    # ------------------------------------------------------------------

    def parse_declarations(self, in_package_spec=False):
        declarations = []
        while True:
            if self.tok.is_kw("BEGIN", "END") or self.at_eof():
                break
            declarations.append(self.parse_declaration(in_package_spec))
        return declarations

    def parse_declaration(self, in_package_spec=False):
        token = self.tok
        line = token.line

        if token.is_kw("PRAGMA"):
            return self.parse_pragma()

        if token.is_kw("TYPE"):
            return self.parse_type_declaration()

        if token.is_kw("SUBTYPE"):
            self.advance()
            name = self.expect_name()
            self.expect_kw("IS")
            base = self.parse_datatype()
            not_null = bool(self.tok.is_kw("NOT") and self.peek().is_kw("NULL"))
            if not_null:
                self.advance()
                self.advance()
            self.expect_semi()
            return ast.SubtypeDecl(name=name, base=base, not_null=not_null, line=line)

        if token.is_kw("CURSOR"):
            return self.parse_cursor_declaration()

        if token.is_kw("PROCEDURE", "FUNCTION"):
            is_function = token.is_kw("FUNCTION")
            self.advance()
            # Forward declarations are legal wherever a subprogram may be
            # declared -- not just in a package spec.  A private helper
            # inside a package body routinely appears twice: the signature
            # up front, the body later on so mutually-recursive helpers can
            # see each other's names.  scope.declare_subprogram already
            # replaces a body-less earlier decl when the body arrives, so
            # accepting the shape here needs no runtime work.
            decl = self.parse_subprogram_rest(is_function,
                                              require_body=False)
            self.expect_semi()
            return decl

        # Anything else is a variable / exception declaration.
        name = self.expect_name()

        if self.tok.is_kw("EXCEPTION"):
            self.advance()
            self.expect_semi()
            return ast.ExceptionDecl(name=name, line=line)

        constant = bool(self.accept_kw("CONSTANT"))
        datatype = self.parse_datatype()

        not_null = False
        if self.tok.is_kw("NOT") and self.peek().is_kw("NULL"):
            self.advance()
            self.advance()
            not_null = True

        default = None
        if self.accept_op(":=") or self.accept_kw("DEFAULT"):
            default = self.parse_expression()

        self.expect_semi()
        return ast.VarDecl(name=name, datatype=datatype, constant=constant,
                           not_null=not_null, default=default, line=line)

    def parse_pragma(self):
        line = self.tok.line
        self.advance()                                   # PRAGMA
        name = self.expect_name().upper()
        if name == "EXCEPTION_INIT":
            self.expect_op("(")
            exception_name = self.expect_name()
            self.expect_op(",")
            negative = bool(self.accept_op("-"))
            self.accept_op("+")
            if self.tok.kind != "NUMBER":
                self.error("expected an error number")
            code = int(self.advance().text)
            self.expect_op(")")
            self.expect_semi()
            return ast.PragmaExceptionInit(exception_name=exception_name,
                                           error_code=-code if negative else code,
                                           line=line)
        # Every other pragma (AUTONOMOUS_TRANSACTION, SERIALLY_REUSABLE, ...)
        # is accepted and ignored rather than rejected.
        while not self.at_eof() and not self.tok.is_op(";"):
            self.advance()
        self.expect_semi()
        return ast.NullStmt(line=line, pragma=name)

    def parse_type_declaration(self):
        line = self.tok.line
        self.advance()                                   # TYPE
        name = self.expect_name()
        self.expect_kw("IS")

        if self.tok.is_kw("RECORD"):
            self.advance()
            self.expect_op("(")
            fields = []
            while True:
                field_line = self.tok.line
                field_name = self.expect_name()
                field_type = self.parse_datatype()
                field_not_null = False
                if self.tok.is_kw("NOT") and self.peek().is_kw("NULL"):
                    self.advance()
                    self.advance()
                    field_not_null = True
                field_default = None
                if self.accept_op(":=") or self.accept_kw("DEFAULT"):
                    field_default = self.parse_expression()
                fields.append(ast.RecordField(name=field_name, datatype=field_type,
                                              not_null=field_not_null,
                                              default=field_default, line=field_line))
                if not self.accept_op(","):
                    break
            self.expect_op(")")
            self.expect_semi()
            return ast.RecordTypeDecl(name=name, fields=fields, line=line)

        if self.tok.is_kw("TABLE"):
            self.advance()
            self.expect_kw("OF")
            element_type = self.parse_datatype()
            if self.tok.is_kw("NOT") and self.peek().is_kw("NULL"):
                self.advance()
                self.advance()
            index_type = None
            kind = "TABLE"
            if self.accept_kw("INDEX"):
                self.expect_kw("BY")
                index_type = self.parse_datatype()
                kind = "ASSOC"
            self.expect_semi()
            return ast.CollectionTypeDecl(name=name, kind=kind,
                                          element_type=element_type,
                                          index_type=index_type, line=line)

        if self.tok.is_kw("VARRAY", "VARYING"):
            if self.tok.is_kw("VARYING"):
                self.advance()
                self.expect_kw("ARRAY")
            else:
                self.advance()
            self.expect_op("(")
            limit = int(self.advance().text)
            self.expect_op(")")
            self.expect_kw("OF")
            element_type = self.parse_datatype()
            self.expect_semi()
            return ast.CollectionTypeDecl(name=name, kind="VARRAY",
                                          element_type=element_type,
                                          limit=limit, line=line)

        if self.tok.is_kw("REF"):
            self.advance()
            self.expect_kw("CURSOR")
            return_type = None
            if self.accept_kw("RETURN"):
                return_type = self.parse_datatype()
            self.expect_semi()
            return ast.RefCursorTypeDecl(name=name, return_type=return_type, line=line)

        self.error("unsupported TYPE declaration")

    def parse_cursor_declaration(self):
        line = self.tok.line
        self.advance()                                   # CURSOR
        name = self.expect_name()
        params = []
        if self.tok.is_op("("):
            params = self.parse_parameter_list(cursor_params=True)
        return_type = None
        if self.accept_kw("RETURN"):
            return_type = self.parse_datatype()
        if not self.accept_kw("IS"):
            # A cursor with no IS clause is a forward declaration.
            self.expect_semi()
            return ast.CursorDecl(name=name, params=params, query=None,
                                  return_type=return_type, line=line)
        start = self.i
        self.scan_to_statement_end()
        query = self.raw_text(start, self.i)
        self.expect_semi()
        return ast.CursorDecl(name=name, params=params, query=query,
                              return_type=return_type, line=line)

    # ------------------------------------------------------------------
    # Subprograms
    # ------------------------------------------------------------------

    def parse_subprogram_rest(self, is_function, require_body):
        """Parse from just after the PROCEDURE / FUNCTION keyword."""
        line = self.tokens[self.i - 1].line
        # The schema prefix is kept: a stored unit is a row in a catalog
        # table, so "hr.greet" is just a longer name.  Dropping it silently
        # compiled the unit under a name the script had not written.
        name = ".".join(self.parse_dotted_name())
        params = []
        if self.tok.is_op("("):
            params = self.parse_parameter_list()
        return_type = None
        if is_function:
            self.expect_kw("RETURN")
            return_type = self.parse_datatype()

        # Modifiers that affect the database but not this interpreter.
        # Several carry an optional tail that has to be swallowed too:
        #   RESULT_CACHE  [RELIES_ON (table[, table...])]
        #   PARALLEL_ENABLE  [(PARTITION arg BY ...)]
        #   PIPELINED  [USING impl_type]
        #   AUTHID {CURRENT_USER | DEFINER}
        pipelined = False
        accessible_by = None
        while self.tok.is_kw("DETERMINISTIC", "PARALLEL_ENABLE", "PIPELINED",
                             "RESULT_CACHE", "AUTHID", "ACCESSIBLE"):
            modifier = self.tok.upper
            self.advance()
            pipelined = pipelined or modifier == "PIPELINED"
            if modifier == "ACCESSIBLE":
                accessible_by = self.parse_accessible_by()
            elif modifier == "AUTHID":
                self.advance()                        # CURRENT_USER | DEFINER
            elif modifier == "RESULT_CACHE" and self.accept_kw("RELIES_ON"):
                self._skip_balanced_parens()
            elif modifier == "PARALLEL_ENABLE" and self.tok.is_op("("):
                self._skip_balanced_parens()
            elif modifier == "PIPELINED" and self.accept_kw("USING"):
                # Implementation type is a dotted identifier
                # (``my_schema.my_type``) -- consume the first word plus
                # any ``.name`` continuations.
                if self.tok.kind in ("IDENT", "QIDENT"):
                    self.advance()
                while self.tok.is_op("."):
                    self.advance()
                    if self.tok.kind in ("IDENT", "QIDENT"):
                        self.advance()

        if not (self.tok.is_kw("IS") or self.tok.is_kw("AS")):
            if require_body:
                self.error("expected IS or AS in subprogram body")
            return ast.SubprogramDecl(name=name, is_function=is_function,
                                      params=params, return_type=return_type,
                                      body=None, line=line, pipelined=pipelined,
                                      accessible_by=accessible_by)
        self.advance()                                   # IS | AS
        language = self.call_spec_language()
        if language is not None:
            return ast.SubprogramDecl(name=name, is_function=is_function, params=params,
                                      return_type=return_type, declarations=[], body=[],
                                      handlers=[], line=line, call_spec=language)

        declarations = self.parse_declarations()
        self.expect_kw("BEGIN")
        body = self.parse_statement_list(("END", "EXCEPTION"))
        handlers = []
        if self.accept_kw("EXCEPTION"):
            handlers = self.parse_handlers()
        self.expect_kw("END")
        if self.tok.kind in ("IDENT", "QIDENT") and not self.tok.is_op(";"):
            self.advance()                               # optional repeated name
        return ast.SubprogramDecl(name=name, is_function=is_function, params=params,
                                  return_type=return_type, declarations=declarations,
                                  body=body, handlers=handlers, line=line, pipelined=pipelined,
                                  accessible_by=accessible_by)

    def call_spec_language(self):
        """The language of a call specification -- a body written in another
        language -- or None for an ordinary PL/SQL body:

            AS LANGUAGE JAVA NAME 'Class.method(...)'
            AS LANGUAGE C NAME "fn" LIBRARY lib ...      (EXTERNAL, its older spelling)
            AS MLE LANGUAGE JAVASCRIPT '...'             (23ai, inline)
            AS MLE MODULE m SIGNATURE '...'              (23ai)

        The specification runs to the unit's ``;``; it is skipped, and the unit is
        kept with its language so it can be stored and reported."""
        if self.tok.is_kw("LANGUAGE") and self.peek().kind == "IDENT":
            language = self.peek().upper
        elif self.tok.is_kw("EXTERNAL"):
            language = "C"
        elif self.tok.is_kw("MLE") and self.peek().is_kw("LANGUAGE", "MODULE"):
            language = "JAVASCRIPT"
        else:
            return None
        depth = 0                    # brackets, and 23ai's {{ ... }} around inline JavaScript
        while not self.at_eof() and self.tok.kind != "TERM":
            if self.tok.is_op("(", "{"):
                depth += 1
            elif self.tok.is_op(")", "}"):
                depth -= 1
            elif self.tok.is_op(";") and depth <= 0:
                break
            self.advance()
        return language

    def parse_parameter_list(self, cursor_params=False):
        self.expect_op("(")
        params = []
        if self.tok.is_op(")"):
            self.advance()
            return params
        while True:
            line = self.tok.line
            name = self.expect_name()
            mode = "IN"
            nocopy = False
            if not cursor_params:
                if self.tok.is_kw("IN") and self.peek().is_kw("OUT"):
                    self.advance()
                    self.advance()
                    mode = "IN OUT"
                elif self.accept_kw("OUT"):
                    mode = "OUT"
                elif self.accept_kw("IN"):
                    mode = "IN"
                nocopy = bool(self.accept_kw("NOCOPY"))
            else:
                self.accept_kw("IN")
            datatype = self.parse_datatype()
            default = None
            if self.accept_op(":=") or self.accept_kw("DEFAULT"):
                default = self.parse_expression()
            params.append(ast.Param(name=name, mode=mode, datatype=datatype,
                                    default=default, nocopy=nocopy, line=line))
            if not self.accept_op(","):
                break
        self.expect_op(")")
        return params

    # ------------------------------------------------------------------
    # Datatypes
    # ------------------------------------------------------------------

    def parse_datatype(self):
        line = self.tok.line

        if self.tok.is_kw("REF") and self.peek().is_kw("CURSOR"):
            self.advance()
            self.advance()
            if self.accept_kw("RETURN"):
                self.parse_datatype()
            return ast.ScalarType(name="SYS_REFCURSOR", line=line)

        parts = self.parse_dotted_name()
        self.skip_db_link()                    # hr.emp.ename@hq%TYPE: the local column

        # %TYPE / %ROWTYPE anchoring
        if self.tok.is_op("%"):
            self.advance()
            attribute = self.expect_name().upper()
            if attribute not in ("TYPE", "ROWTYPE"):
                self.error("expected %TYPE or %ROWTYPE")
            self.skip_db_link()                # and the form written emp.ename%TYPE@hq
            return ast.AnchoredType(parts=parts, kind=attribute, line=line)

        name = " ".join(parts) if len(parts) > 1 else parts[0]
        upper = name.upper()

        # Multi-word built-in type names.
        if upper == "LONG" and self.tok.is_kw("RAW"):
            self.advance()
            upper = name = "LONG RAW"
        elif upper == "DOUBLE" and self.tok.is_kw("PRECISION"):
            self.advance()
            upper = name = "DOUBLE PRECISION"

        precision = scale = None
        if self.tok.is_op("(") and (upper in _SIZED_TYPES or len(parts) == 1):
            save = self.i
            self.advance()
            if self.tok.kind == "NUMBER":
                precision = int(float(self.advance().text))
                if self.accept_op(","):
                    negative = bool(self.accept_op("-"))
                    scale = int(float(self.advance().text))
                    if negative:
                        scale = -scale
                self.accept_kw("CHAR", "BYTE")
                if self.tok.is_op(")"):
                    self.advance()
                else:
                    self.i = save
                    precision = scale = None
            elif upper in _SIZED_TYPES and self.tok.kind in ("IDENT", "QIDENT"):
                # a static expression (12.2): VARCHAR2(pkg.c_len), NUMBER(c_p, c_s)
                precision_expr = self.parse_additive()
                scale_expr = self.parse_additive() if self.accept_op(",") else None
                self.accept_kw("CHAR", "BYTE")
                self.expect_op(")")
                if len(parts) == 1:
                    return ast.ScalarType(name=name, line=line, precision_expr=precision_expr,
                                          scale_expr=scale_expr)
            else:
                self.i = save

        if upper == "TIMESTAMP" and self.tok.is_kw("WITH"):
            self.advance()
            self.accept_kw("LOCAL")
            self.expect_kw("TIME")
            self.expect_kw("ZONE")
            upper = name = "TIMESTAMP WITH TIME ZONE"

        if len(parts) > 1:
            return ast.NamedType(parts=parts, line=line)
        return ast.ScalarType(name=name, precision=precision, scale=scale, line=line)

    def skip_db_link(self):
        """``@link``, ``@link.domain`` or ``@link@qualifier`` after a name in PL/SQL --
        ``emp.ename@hq%TYPE``, ``v := pkg.f@hq@payroll(1)`` -- consumed and given back
        as text (None when there is none).  There is no remote database here: the
        name is the local one, as a link in SQL is (see db_links)."""
        if not (self.tok.is_op("@") and self.peek().kind in ("IDENT", "QIDENT")):
            return None
        self.advance()
        link = ".".join(self.parse_dotted_name())
        if self.tok.is_op("@") and self.peek().kind in ("IDENT", "QIDENT"):
            self.advance()
            link += "@" + self.expect_name()
        return link.upper()

    def parse_dotted_name(self):
        parts = [self.expect_name()]
        while self.tok.is_op(".") and self.peek().kind in ("IDENT", "QIDENT"):
            self.advance()
            parts.append(self.expect_name())
        return parts

    # ------------------------------------------------------------------
    # Statements
    # ------------------------------------------------------------------

    def parse_statement_list(self, stop_words):
        statements = []
        while True:
            if self.at_eof():
                break
            if self.tok.kind == "IDENT" and self.tok.upper in stop_words:
                break
            if self.tok.is_op(";"):
                self.advance()
                continue
            statements.append(self.parse_statement())
        return statements

    def parse_statement(self):
        token = self.tok
        line = token.line

        # A leading <<label>> attaches to the statement that follows when that
        # statement is a loop or block; otherwise it is a bare GOTO target.
        label = None
        if token.is_op("<<"):
            self.advance()
            label = self.expect_name()
            self.expect_op(">>")
            token = self.tok
            if not (token.is_kw("LOOP", "WHILE", "FOR", "BEGIN", "DECLARE")):
                return ast.LabelStmt(name=label, line=line)

        if token.is_kw("NULL") and self.peek().is_op(";"):
            self.advance()
            self.advance()
            return ast.NullStmt(line=line)

        if token.is_kw("IF"):
            return self.parse_if()
        if token.is_kw("CASE"):
            return self.parse_case_statement()
        if token.is_kw("LOOP"):
            return self.parse_basic_loop(label)
        if token.is_kw("WHILE"):
            return self.parse_while_loop(label)
        if token.is_kw("FOR"):
            return self.parse_for_loop(label)
        if token.is_kw("FORALL"):
            return self.parse_forall()
        if token.is_kw("BEGIN", "DECLARE"):
            return self.parse_nested_block(label)
        if token.is_kw("EXIT"):
            return self.parse_exit()
        if token.is_kw("CONTINUE") and not self.peek().is_op(":=", "."):
            return self.parse_continue()
        if token.is_kw("PIPE") and self.peek().is_kw("ROW"):
            line = self.advance().line
            self.advance()                               # ROW
            self.expect_op("(")
            expr = self.parse_expression()
            self.expect_op(")")
            self.expect_semi()
            return ast.PipeRow(expr=expr, line=line)
        if token.is_kw("RETURN"):
            self.advance()
            expr = None
            if not self.tok.is_op(";"):
                expr = self.parse_expression()
            self.expect_semi()
            return ast.ReturnStmt(expr=expr, line=line)
        if token.is_kw("RAISE"):
            self.advance()
            name = None
            if not self.tok.is_op(";"):
                name = self.parse_dotted_name()
            self.expect_semi()
            return ast.RaiseStmt(name=name, line=line)
        if token.is_kw("GOTO"):
            self.advance()
            target = self.expect_name()
            self.expect_semi()
            return ast.GotoStmt(label=target, line=line)
        if token.is_kw("OPEN"):
            return self.parse_open()
        if token.is_kw("FETCH"):
            return self.parse_fetch()
        if token.is_kw("CLOSE"):
            self.advance()
            name = self.parse_dotted_name()
            self.expect_semi()
            return ast.CloseStmt(name=name, line=line)
        if token.is_kw("COMMIT", "ROLLBACK", "SAVEPOINT"):
            return self.parse_transaction_control()
        if token.is_kw("EXECUTE") and self.peek().is_kw("IMMEDIATE"):
            return self.parse_execute_immediate()

        if token.is_kw("SELECT", "WITH"):
            return self.parse_select_statement()
        if token.is_kw("INSERT", "UPDATE", "DELETE", "MERGE"):
            return self.parse_dml()

        # Everything left is an assignment or a procedure call.
        return self.parse_assignment_or_call()

    # -- control flow ---------------------------------------------------

    def parse_if(self):
        line = self.tok.line
        self.expect_kw("IF")
        branches = []
        condition = self.parse_expression()
        self.expect_kw("THEN")
        body = self.parse_statement_list(("ELSIF", "ELSE", "END"))
        branches.append((condition, body))
        while self.tok.is_kw("ELSIF", "ELSEIF"):
            self.advance()
            condition = self.parse_expression()
            self.expect_kw("THEN")
            body = self.parse_statement_list(("ELSIF", "ELSEIF", "ELSE", "END"))
            branches.append((condition, body))
        else_body = None
        if self.accept_kw("ELSE"):
            else_body = self.parse_statement_list(("END",))
        self.expect_kw("END")
        self.expect_kw("IF")
        self.expect_semi()
        return ast.If(branches=branches, else_body=else_body, line=line)

    def parse_case_choices(self):
        """A simple CASE's WHEN: one value as before, or (23ai) a list of values
        and dangling predicates -- ``WHEN < 5``, ``WHEN IN (6, 7), 9``."""
        choices, predicates = [], []
        while True:
            token = self.tok
            dangling = (token.kind == "OP" and token.value in _COMPARISON_OPS) or token.is_kw(
                "IS", "IN", "BETWEEN", "LIKE", "MEMBER", "SUBMULTISET") or (
                token.is_kw("NOT") and self.peek().is_kw("IN", "BETWEEN", "LIKE", "MEMBER", "SUBMULTISET"))
            if dangling:
                selector = ast.CaseSelector(line=token.line)
                predicate = self.parse_comparison(left=selector)
                if predicate is selector:
                    self.error("expected a predicate after WHEN")
                choices.append(predicate)
            else:
                choices.append(self.parse_expression())
            predicates.append(dangling)
            if not self.accept_op(","):
                break
        if len(choices) == 1 and not predicates[0]:
            return choices[0]
        return ast.CaseChoices(choices=choices, predicates=predicates, line=self.tok.line)

    def parse_case_statement(self):
        line = self.tok.line
        self.expect_kw("CASE")
        selector = None
        if not self.tok.is_kw("WHEN"):
            selector = self.parse_expression()
        whens = []
        while self.accept_kw("WHEN"):
            test = self.parse_case_choices() if selector is not None else self.parse_expression()
            self.expect_kw("THEN")
            body = self.parse_statement_list(("WHEN", "ELSE", "END"))
            whens.append((test, body))
        else_body = None
        if self.accept_kw("ELSE"):
            else_body = self.parse_statement_list(("END",))
        self.expect_kw("END")
        self.accept_kw("CASE")
        self.expect_semi()
        return ast.CaseStmt(selector=selector, whens=whens,
                            else_body=else_body, line=line)

    def parse_basic_loop(self, label):
        line = self.tok.line
        self.expect_kw("LOOP")
        body = self.parse_statement_list(("END",))
        self.expect_kw("END")
        self.expect_kw("LOOP")
        self.accept_loop_label()
        self.expect_semi()
        return ast.LoopStmt(body=body, label=label, line=line)

    def parse_while_loop(self, label):
        line = self.tok.line
        self.expect_kw("WHILE")
        condition = self.parse_expression()
        self.expect_kw("LOOP")
        body = self.parse_statement_list(("END",))
        self.expect_kw("END")
        self.expect_kw("LOOP")
        self.accept_loop_label()
        self.expect_semi()
        return ast.WhileLoop(condition=condition, body=body, label=label, line=line)

    def accept_loop_label(self):
        if self.tok.kind in ("IDENT", "QIDENT") and not self.tok.is_op(";"):
            self.advance()

    def parse_for_loop(self, label):
        line = self.tok.line
        if self._is_21c_for():
            return self.parse_for_iteration(label)
        self.expect_kw("FOR")
        var = self.expect_name()
        self.expect_kw("IN")

        # FOR r IN (SELECT ...) LOOP
        if self.tok.is_op("(") and self.peek().is_kw("SELECT", "WITH"):
            self.advance()
            start = self.i
            depth = 1
            while not self.at_eof():
                if self.tok.is_op("("):
                    depth += 1
                elif self.tok.is_op(")"):
                    depth -= 1
                    if depth == 0:
                        break
                self.advance()
            query = self.raw_text(start, self.i)
            self.expect_op(")")
            self.expect_kw("LOOP")
            body = self.parse_statement_list(("END",))
            self.expect_kw("END")
            self.expect_kw("LOOP")
            self.accept_loop_label()
            self.expect_semi()
            return ast.ForCursorLoop(var=var, query=query, body=body,
                                     label=label, line=line)

        reverse = bool(self.accept_kw("REVERSE"))

        # Distinguish a numeric range from a cursor name by looking for "..".
        save = self.i
        is_range = False
        depth = 0
        probe = self.i
        while probe < len(self.tokens):
            token = self.tokens[probe]
            if token.is_op("("):
                depth += 1
            elif token.is_op(")"):
                depth -= 1
            elif token.is_op("..") and depth == 0:
                is_range = True
                break
            elif token.kind == "IDENT" and token.upper == "LOOP" and depth == 0:
                break
            elif token.is_op(";") or token.kind == "EOF":
                break
            probe += 1

        if is_range:
            low = self.parse_expression()
            self.expect_op("..")
            high = self.parse_expression()
            self.expect_kw("LOOP")
            body = self.parse_statement_list(("END",))
            self.expect_kw("END")
            self.expect_kw("LOOP")
            self.accept_loop_label()
            self.expect_semi()
            return ast.ForLoop(var=var, reverse=reverse, low=low, high=high,
                               body=body, label=label, line=line)

        self.i = save
        cursor_name = self.parse_dotted_name()
        args = []
        if self.tok.is_op("("):
            args = self.parse_call_arguments()
        self.expect_kw("LOOP")
        body = self.parse_statement_list(("END",))
        self.expect_kw("END")
        self.expect_kw("LOOP")
        self.accept_loop_label()
        self.expect_semi()
        return ast.ForCursorLoop(var=var, cursor_name=cursor_name, cursor_args=args,
                                 body=body, label=label, line=line)

    def _is_21c_for(self):
        """Whether the FOR at hand uses what 21c added -- two iterands, MUTABLE,
        a typed iterand, several controls, BY / WHILE / WHEN, REPEAT, VALUES OF,
        INDICES OF, PAIRS OF -- rather than a classic range or cursor loop."""
        k = self.i + 2                                    # past FOR and the name
        first = self.tokens[k] if k < len(self.tokens) else None
        if first is None or not first.is_kw("IN"):
            return True                                   # FOR k, v / FOR i MUTABLE / FOR i NUMBER
        k += 1
        if k < len(self.tokens) and self.tokens[k].is_kw("REVERSE"):
            k += 1
        head = self.tokens[k] if k < len(self.tokens) else None
        if head is not None and head.is_kw("VALUES", "INDICES", "PAIRS") \
                and k + 1 < len(self.tokens) and self.tokens[k + 1].is_kw("OF"):
            return True
        if head is not None and head.is_kw("REPEAT"):
            return True
        depth, ranges = 0, 0
        while k < len(self.tokens):
            token = self.tokens[k]
            if token.is_op("("):
                depth += 1
            elif token.is_op(")"):
                depth -= 1
            elif depth == 0:
                if token.kind == "IDENT" and token.upper == "LOOP" or token.is_op(";") or token.kind == "EOF":
                    break
                if token.is_op(","):
                    return True
                if token.is_kw("BY", "WHILE", "WHEN"):
                    return True
                if token.is_op(".."):
                    ranges += 1
            k += 1
        return False

    def parse_for_iteration(self, label, choice=False):
        """``FOR iterand[, iterand] [MUTABLE|IMMUTABLE] [type] IN controls`` --
        then ``LOOP ... END LOOP`` for a loop; for an iterator choice in a
        qualified expression, the caller reads what follows the controls."""
        line = self.tok.line
        self.expect_kw("FOR")
        var = self.expect_name()
        var2 = None
        if self.accept_op(","):
            var2 = self.expect_name()
        mutable = False
        if self.tok.is_kw("MUTABLE", "IMMUTABLE"):
            mutable = self.advance().upper == "MUTABLE"
        datatype = None
        if not self.tok.is_kw("IN"):
            datatype = self.parse_datatype()
        self.expect_kw("IN")
        controls = [self.parse_iteration_control(choice)]
        while self.accept_op(","):
            controls.append(self.parse_iteration_control(choice))
        node = ast.ForIteration(var=var, var2=var2, mutable=mutable, datatype=datatype,
                                controls=controls, label=label, line=line)
        if choice:
            return node
        self.expect_kw("LOOP")
        node.body = self.parse_statement_list(("END",))
        self.expect_kw("END")
        self.expect_kw("LOOP")
        self.accept_loop_label()
        self.expect_semi()
        return node

    def _query_in_parens(self):
        self.expect_op("(")
        start, depth = self.i, 1
        while not self.at_eof():
            if self.tok.is_op("("):
                depth += 1
            elif self.tok.is_op(")"):
                depth -= 1
                if depth == 0:
                    break
            self.advance()
        query = self.raw_text(start, self.i)
        self.expect_op(")")
        return query

    def parse_iteration_control(self, choice=False):
        line = self.tok.line
        reverse = bool(self.accept_kw("REVERSE"))
        if self.tok.is_kw("VALUES", "INDICES", "PAIRS") and self.peek().is_kw("OF"):
            kind = self.advance().upper
            self.advance()                                # OF
            if kind == "VALUES" and self.tok.is_op("(") and self.peek().is_kw("SELECT", "WITH"):
                control = ast.IterationControl(kind="QUERY", query=self._query_in_parens(), line=line)
            else:
                control = ast.IterationControl(kind=kind, expr=self.parse_postfix_chain(), line=line)
        elif self.tok.is_kw("REPEAT"):
            self.advance()
            control = ast.IterationControl(kind="REPEAT", expr=self.parse_additive(), line=line)
        elif self.tok.is_op("(") and self.peek().is_kw("SELECT", "WITH"):
            control = ast.IterationControl(kind="QUERY", query=self._query_in_parens(), line=line)
        else:
            low = self.parse_additive()
            if self.accept_op(".."):
                high = self.parse_additive()
                step = self.parse_additive() if self.accept_kw("BY") else None
                control = ast.IterationControl(kind="RANGE", low=low, high=high, step=step, line=line)
            else:
                control = ast.IterationControl(kind="SINGLE", expr=low, line=line)
        control.reverse = reverse
        while self.tok.is_kw("WHILE", "WHEN"):
            word = self.advance().upper
            condition = self.parse_expression()
            if word == "WHILE":
                control.while_cond = condition
            else:
                control.when_cond = condition
        return control

    def parse_forall(self):
        line = self.tok.line
        self.expect_kw("FORALL")
        var = self.expect_name()
        self.expect_kw("IN")
        low = high = bound = mode = None
        # INDICES OF / VALUES OF drive the loop from a collection rather than
        # from a range. INDICES OF is the only form that works on a sparse
        # array, which is the normal shape of an associative one: a hole in
        # 1..COUNT is a subscript that does not exist.
        if self.tok.is_kw("INDICES") or self.tok.is_kw("VALUES"):
            mode = "INDICES" if self.tok.is_kw("INDICES") else "VALUES"
            self.advance()
            self.expect_kw("OF")
            # parse_postfix_chain, not parse_expression: the latter reads
            # "x BETWEEN 2 AND 8" as one BETWEEN comparison and swallows the
            # bounds, leaving the collection itself to be evaluated as a
            # number. Only a name (with any subscript or field) can appear
            # here anyway.
            bound = self.parse_postfix_chain()
            # INDICES OF may be narrowed: BETWEEN takes the subscripts the
            # collection has *and* that fall in the range, not one or other.
            if self.accept_kw("BETWEEN"):
                # parse_additive on both sides, the same level an ordinary
                # BETWEEN uses: parse_expression reads "2 AND 8" as a boolean
                # AND and then there is no AND left to expect.
                low = self.parse_additive()
                self.expect_kw("AND")
                high = self.parse_additive()
        else:
            low = self.parse_expression()
            self.expect_op("..")
            high = self.parse_expression()
        save_exceptions = False
        if self.tok.is_kw("SAVE"):
            self.advance()
            self.expect_kw("EXCEPTIONS")
            save_exceptions = True
        statement = self.parse_statement()
        return ast.ForallStmt(var=var, low=low, high=high, statement=statement,
                              save_exceptions=save_exceptions, bound=bound,
                              mode=mode, line=line)

    def parse_exit(self):
        line = self.tok.line
        self.expect_kw("EXIT")
        label = None
        if self.tok.kind in ("IDENT", "QIDENT") and not self.tok.is_kw("WHEN"):
            label = self.expect_name()
        when = None
        if self.accept_kw("WHEN"):
            when = self.parse_expression()
        self.expect_semi()
        return ast.ExitStmt(label=label, when=when, line=line)

    def parse_continue(self):
        line = self.tok.line
        self.expect_kw("CONTINUE")
        label = None
        if self.tok.kind in ("IDENT", "QIDENT") and not self.tok.is_kw("WHEN"):
            label = self.expect_name()
        when = None
        if self.accept_kw("WHEN"):
            when = self.parse_expression()
        self.expect_semi()
        return ast.ContinueStmt(label=label, when=when, line=line)

    # -- cursors --------------------------------------------------------

    def parse_open(self):
        line = self.tok.line
        self.expect_kw("OPEN")
        name = self.parse_dotted_name()
        if self.accept_kw("FOR"):
            if self.tok.is_kw("SELECT", "WITH"):
                start = self.i
                self.scan_to_statement_end()
                sql = self.raw_text(start, self.i)
                using = []
                self.expect_semi()
                return ast.OpenForStmt(name=name, sql=sql, using=using, line=line)
            expr = self.parse_expression()
            using = []
            if self.accept_kw("USING"):
                using = self.parse_using_list()
            self.expect_semi()
            return ast.OpenForStmt(name=name, expr=expr, using=using, line=line)
        args = []
        if self.tok.is_op("("):
            args = self.parse_call_arguments()
        self.expect_semi()
        return ast.OpenStmt(name=name, args=args, line=line)

    def parse_fetch(self):
        line = self.tok.line
        self.expect_kw("FETCH")
        name = self.parse_dotted_name()
        bulk = False
        if self.tok.is_kw("BULK"):
            self.advance()
            self.expect_kw("COLLECT")
            bulk = True
        self.expect_kw("INTO")
        targets = [self.parse_expression()]
        while self.accept_op(","):
            targets.append(self.parse_expression())
        limit = None
        if self.accept_kw("LIMIT"):
            limit = self.parse_expression()
        self.expect_semi()
        return ast.FetchStmt(name=name, targets=targets, bulk_collect=bulk,
                             limit=limit, line=line)

    def parse_execute_immediate(self):
        line = self.tok.line
        self.expect_kw("EXECUTE")
        self.expect_kw("IMMEDIATE")
        sql_expr = self.parse_expression()
        into, into_bulk, using, returning = [], False, [], []
        while True:
            if self.tok.is_kw("BULK") and self.peek().is_kw("COLLECT"):
                self.advance()
                self.advance()
                self.expect_kw("INTO")
                into_bulk = True
                into = self.parse_target_list()
            elif self.accept_kw("INTO"):
                into = self.parse_target_list()
            elif self.accept_kw("USING"):
                using = self.parse_using_list()
            elif self.tok.is_kw("RETURNING", "RETURN"):
                self.advance()
                self.expect_kw("INTO")
                returning = self.parse_target_list()
            else:
                break
        self.expect_semi()
        return ast.ExecuteImmediate(sql_expr=sql_expr, into=into, into_bulk=into_bulk,
                                    using=using, returning=returning, line=line)

    def parse_target_list(self):
        targets = [self.parse_expression()]
        while self.accept_op(","):
            targets.append(self.parse_expression())
        return targets

    def parse_using_list(self):
        args = []
        while True:
            line = self.tok.line
            mode = "IN"
            if self.tok.is_kw("IN") and self.peek().is_kw("OUT"):
                self.advance()
                self.advance()
                mode = "IN OUT"
            elif self.accept_kw("OUT"):
                mode = "OUT"
            elif self.accept_kw("IN"):
                mode = "IN"
            args.append(ast.UsingArg(expr=self.parse_expression(), mode=mode, line=line))
            if not self.accept_op(","):
                break
        return args

    # -- embedded SQL ---------------------------------------------------

    def find_statement_span(self):
        """Index range and paren-depth map for the SQL statement starting here.

        Returns ``(end_index, tops)`` where ``tops`` lists (index, token) for
        every token at paren depth zero -- the only ones that can be the
        statement's own INTO / FROM / RETURNING keywords rather than a
        subquery's.
        """
        depth = 0
        tops = []
        index = self.i
        while index < len(self.tokens):
            token = self.tokens[index]
            if token.kind == "EOF":
                break
            if token.is_op("("):
                depth += 1
            elif token.is_op(")"):
                depth -= 1
            elif depth == 0:
                if token.is_op(";") or token.kind == "TERM":
                    break
                tops.append((index, token))
            index += 1
        return index, tops

    def parse_select_statement(self):
        line = self.tok.line
        start = self.i
        end_index, tops = self.find_statement_span()

        into_index = None
        bulk = False
        for position, (index, token) in enumerate(tops):
            if token.kind == "IDENT" and token.upper == "INTO":
                into_index = index
                # "BULK COLLECT INTO" -- back up over the two preceding words.
                if position >= 2 and tops[position - 1][1].is_kw("COLLECT") \
                        and tops[position - 2][1].is_kw("BULK"):
                    bulk = True
                    into_index = tops[position - 2][0]
                break

        if into_index is None:
            # A query with no INTO is not legal PL/SQL, but is useful in a
            # script: run it and display the grid.
            self.i = end_index
            sql = self.raw_text(start, end_index)
            self.expect_semi()
            return ast.SqlPassthrough(sql=sql, is_query=True, line=line)

        from_index = None
        for index, token in tops:
            if index > into_index and token.kind == "IDENT" and token.upper == "FROM":
                from_index = index
                break

        head = self.raw_text(start, into_index)
        tail = self.raw_text(from_index, end_index) if from_index is not None else ""

        # Re-read the target list with the normal expression parser.
        self.i = into_index + (3 if bulk else 1)
        targets = [self.parse_expression()]
        while self.accept_op(","):
            targets.append(self.parse_expression())

        self.i = end_index
        self.expect_semi()
        sql = ("%s %s" % (head, tail)).strip()
        return ast.SelectInto(sql=sql, targets=targets, bulk_collect=bulk, line=line)

    def parse_dml(self):
        line = self.tok.line
        start = self.i
        end_index, tops = self.find_statement_span()

        returning_index = None
        into_index = None
        for index, token in tops:
            if token.kind == "IDENT" and token.upper in ("RETURNING", "RETURN") \
                    and returning_index is None:
                returning_index = index
            elif returning_index is not None and token.kind == "IDENT" \
                    and token.upper == "INTO":
                into_index = index
                break

        if returning_index is None or into_index is None:
            self.i = end_index
            sql = self.raw_text(start, end_index)
            self.expect_semi()
            return ast.DmlStmt(sql=sql, line=line)

        sql = self.raw_text(start, returning_index)
        returning_columns = self.raw_text(returning_index + 1, into_index)
        # ``RETURNING cols BULK COLLECT INTO v`` -- the BULK COLLECT
        # keywords sit between the column list and INTO, so they land
        # in ``returning_columns``.  Strip them before the SQL text
        # reaches the engine (which only knows ``RETURNING cols``).
        bulk_from_cols = re.search(
            r"\s+BULK(\s+COLLECT)?\s*$", returning_columns, re.IGNORECASE)
        if bulk_from_cols:
            returning_columns = returning_columns[:bulk_from_cols.start()]
        self.i = into_index + 1
        bulk = bulk_from_cols is not None
        if self.tok.is_kw("BULK"):
            self.advance()
            self.expect_kw("COLLECT")
            bulk = True
        targets = self.parse_target_list()
        self.i = end_index
        self.expect_semi()
        return ast.DmlStmt(sql=sql + " RETURNING " + returning_columns,
                           returning_targets=targets, returning_bulk=bulk, line=line)

    # -- assignment / call ----------------------------------------------

    def parse_assignment_or_call(self):
        line = self.tok.line
        target = self.parse_postfix_chain()
        if self.accept_op(":="):
            value = self.parse_expression()
            self.expect_semi()
            return ast.Assign(target=target, expr=value, line=line)
        self.expect_semi()
        if isinstance(target, ast.Ident):
            target = ast.Call(parts=target.parts, args=[], line=target.line)
        return ast.CallStmt(call=target, line=line)

    # ------------------------------------------------------------------
    # Expressions
    #
    # Precedence, loosest first:
    #   OR / AND / NOT / comparison / || + - / * / / unary / ** / primary
    # ------------------------------------------------------------------

    def parse_expression(self):
        return self.parse_or()

    def parse_or(self):
        left = self.parse_and()
        while self.tok.is_kw("OR"):
            line = self.advance().line
            left = ast.Binary(op="OR", left=left, right=self.parse_and(), line=line)
        return left

    def parse_and(self):
        left = self.parse_not()
        while self.tok.is_kw("AND"):
            line = self.advance().line
            left = ast.Binary(op="AND", left=left, right=self.parse_not(), line=line)
        return left

    def parse_not(self):
        if self.tok.is_kw("NOT"):
            line = self.advance().line
            return ast.Unary(op="NOT", operand=self.parse_not(), line=line)
        return self.parse_comparison()

    def parse_multiset(self):
        """``coll1 MULTISET UNION|INTERSECT|EXCEPT [ALL|DISTINCT] coll2``.

        Oracle's collection operator sits between additive and
        comparison in precedence: ``a MULTISET UNION b = c`` reads as
        ``(a MULTISET UNION b) = c``.  Modelled with a plain Binary
        node whose op string carries the full operator spelling
        (``MULTISET UNION`` / ``MULTISET UNION DISTINCT`` / ...) so
        the evaluator can dispatch on it directly.
        """
        left = self.parse_additive()
        while self.tok.is_kw("MULTISET") and self.peek().is_kw(
                "UNION", "INTERSECT", "EXCEPT"):
            line = self.advance().line                     # MULTISET
            op_word = self.advance().upper                  # UNION/INTERSECT/EXCEPT
            qualifier = ""
            if self.tok.is_kw("ALL", "DISTINCT"):
                qualifier = " " + self.advance().upper
            op = "MULTISET " + op_word + qualifier
            right = self.parse_additive()
            left = ast.Binary(op=op, left=left, right=right, line=line)
        return left

    def parse_comparison(self, left=None):
        if left is None:
            left = self.parse_multiset()

        if self.tok.kind == "OP" and self.tok.value in _COMPARISON_OPS:
            token = self.advance()
            op = "<>" if token.value in ("!=", "~=", "^=") else token.value
            right = self.parse_additive()
            return ast.Binary(op=op, left=left, right=right, line=token.line)

        negated = False
        save = self.i
        if self.tok.is_kw("NOT"):
            self.advance()
            negated = True
            if not self.tok.is_kw("BETWEEN", "IN", "LIKE", "NULL",
                                   "SUBMULTISET", "MEMBER"):
                self.i = save
                return left

        if self.tok.is_kw("IS"):
            line = self.advance().line
            is_negated = bool(self.accept_kw("NOT"))
            if self.accept_kw("NULL"):
                return ast.IsNull(expr=left, negated=is_negated, line=line)
            # IS TRUE / IS FALSE on BOOLEAN expressions.
            if self.tok.is_kw("TRUE", "FALSE"):
                wanted = self.advance().upper == "TRUE"
                node = ast.Binary(op="=", left=left,
                                  right=ast.Literal(value=wanted, type_hint="BOOLEAN",
                                                    line=line), line=line)
                return ast.Unary(op="NOT", operand=node, line=line) if is_negated else node
            # IS [NOT] A SET -- collection predicate; true when the
            # collection has no duplicate elements.
            if self.tok.is_kw("A") and self.peek().is_kw("SET"):
                self.advance(); self.advance()
                node = ast.Unary(op="IS A SET", operand=left, line=line)
                return ast.Unary(op="NOT", operand=node, line=line) if is_negated else node
            # IS [NOT] EMPTY -- 10g collection predicate; the collection
            # has no elements.
            if self.accept_kw("EMPTY"):
                node = ast.Unary(op="IS EMPTY", operand=left, line=line)
                return ast.Unary(op="NOT", operand=node, line=line) if is_negated else node
            self.error("expected NULL after IS")

        if self.tok.is_kw("SUBMULTISET"):
            line = self.advance().line
            self.accept_kw("OF")
            right = self.parse_additive()
            node = ast.Binary(op="SUBMULTISET OF", left=left, right=right, line=line)
            return ast.Unary(op="NOT", operand=node, line=line) if negated else node

        # ``MEMBER [OF]`` -- element-in-collection test.
        if self.tok.is_kw("MEMBER"):
            line = self.advance().line
            self.accept_kw("OF")
            right = self.parse_additive()
            node = ast.Binary(op="MEMBER OF", left=left, right=right, line=line)
            return ast.Unary(op="NOT", operand=node, line=line) if negated else node

        if self.tok.is_kw("BETWEEN"):
            line = self.advance().line
            low = self.parse_additive()
            self.expect_kw("AND")
            high = self.parse_additive()
            return ast.Between(expr=left, low=low, high=high,
                               negated=negated, line=line)

        if self.tok.is_kw("IN"):
            line = self.advance().line
            self.expect_op("(")
            items = []
            if not self.tok.is_op(")"):
                items.append(self.parse_expression())
                while self.accept_op(","):
                    items.append(self.parse_expression())
            self.expect_op(")")
            return ast.InExpr(expr=left, items=items, negated=negated, line=line)

        if self.tok.is_kw("LIKE"):
            line = self.advance().line
            pattern = self.parse_additive()
            escape = None
            if self.accept_kw("ESCAPE"):
                escape = self.parse_additive()
            return ast.LikeExpr(expr=left, pattern=pattern, escape=escape,
                                negated=negated, line=line)

        if negated:
            self.i = save
        return left

    def parse_additive(self):
        left = self.parse_multiplicative()
        while self.tok.is_op("+", "-", "||"):
            token = self.advance()
            right = self.parse_multiplicative()
            left = ast.Binary(op=token.value, left=left, right=right, line=token.line)
        return left

    def parse_multiplicative(self):
        left = self.parse_unary()
        # PL/SQL also takes MOD as an operator -- ``IF n MOD 50 = 0`` (LEDGER's
        # FISP080_UPDATE_VENDOR) -- at the same precedence as * and /.
        while self.tok.is_op("*", "/") or self.tok.is_kw("MOD"):
            token = self.advance()
            right = self.parse_unary()
            op = "MOD" if token.kind == "IDENT" else token.value
            left = ast.Binary(op=op, left=left, right=right, line=token.line)
        return left

    def parse_unary(self):
        if self.tok.is_op("-", "+"):
            token = self.advance()
            return ast.Unary(op=token.value, operand=self.parse_unary(), line=token.line)
        return self.parse_power()

    def parse_power(self):
        base = self.parse_postfix_chain()
        if self.tok.is_op("**"):
            token = self.advance()
            # Right-associative: 2 ** 3 ** 2 is 2 ** (3 ** 2).
            return ast.Binary(op="**", left=base, right=self.parse_unary(),
                              line=token.line)
        return base

    def parse_postfix_chain(self):
        node = self.parse_primary()
        while True:
            if self.tok.is_op("."):
                # A trailing "." that is not followed by a name belongs to
                # something else (a range, a number); leave it alone.
                if self.peek().kind not in ("IDENT", "QIDENT"):
                    break
                self.advance()
                name = self.expect_name()
                if isinstance(node, ast.Ident):
                    node = ast.Ident(parts=node.parts + [name], line=node.line)
                else:
                    node = ast.Field(base=node, name=name, line=self.tok.line)
            elif self.tok.is_op("("):
                if isinstance(node, ast.Ident) and len(node.parts) == 1 \
                        and node.parts[0].upper() in _CONVERSION_FUNCTIONS:
                    node = self.parse_conversion_call(node)
                    continue
                args = self.parse_call_arguments()
                if isinstance(node, ast.Ident):
                    node = ast.Call(parts=node.parts, args=args, line=node.line)
                else:
                    node = ast.MethodCall(base=node, name="", args=args,
                                          line=self.tok.line)
            elif self.tok.is_op("@") and isinstance(node, ast.Ident) \
                    and self.peek().kind in ("IDENT", "QIDENT"):
                # pkg.f@hq(1), p@hq@payroll(x): a call through a link is the local one
                self.skip_db_link()
            elif self.tok.is_op("%"):
                if self.peek().kind != "IDENT":
                    break
                self.advance()
                attribute = self.expect_name().upper()
                parts = node.parts if isinstance(node, ast.Ident) else []
                node = ast.Attribute(parts=parts, attr=attribute, line=self.tok.line)
            else:
                break
        return node

    def parse_on_conversion_error(self):
        """``DEFAULT d ON CONVERSION ERROR`` after a conversion's value, or None."""
        if not self.accept_kw("DEFAULT"):
            return None
        default = self.parse_expression()
        self.expect_kw("ON")
        self.expect_kw("CONVERSION")
        self.expect_kw("ERROR")
        return default

    def parse_conversion_call(self, node):
        """TO_NUMBER(...), TO_DATE(...), VALIDATE_CONVERSION(...): a plain call unless it has
        Oracle 12.2's DEFAULT ... ON CONVERSION ERROR, or is VALIDATE_CONVERSION."""
        name = node.parts[0].upper()
        line = node.line
        self.expect_op("(")
        expr = self.parse_expression()
        datatype = default = None
        if name == "VALIDATE_CONVERSION":
            self.expect_kw("AS")
            datatype = self.parse_datatype()
        else:
            default = self.parse_on_conversion_error()
        args = []
        while self.accept_op(","):
            args.append(self.parse_expression())
        self.expect_op(")")
        if datatype is None and default is None:
            return ast.Call(parts=node.parts, args=[expr] + args, line=line)
        if datatype is not None:
            kind = _conversion_kind(datatype)
            if kind is None:
                self.error("VALIDATE_CONVERSION takes a number, date or timestamp type")
        else:
            kind = "date" if name in ("TO_DATE", "TO_TIMESTAMP") else "number"
        return ast.Conversion(function=name, kind=kind, expr=expr, default=default,
                              args=args, datatype=datatype, line=line)

    def parse_call_arguments(self):
        self.expect_op("(")
        args = []
        if self.tok.is_op(")"):
            self.advance()
            return args
        while True:
            if self.tok.kind in ("IDENT", "QIDENT") and self.peek().is_op("=>"):
                line = self.tok.line
                name = self.expect_name()
                self.advance()                           # =>
                args.append(ast.NamedArg(name=name, expr=self.parse_expression(),
                                         line=line))
            elif self.tok.is_kw("FOR") and self.peek().kind in ("IDENT", "QIDENT"):
                # a qualified expression's iterator choice (21c)
                line = self.tok.line
                loop = self.parse_for_iteration(None, choice=True)
                index, sequence = None, False
                if self.accept_kw("INDEX"):
                    index = self.parse_expression()
                elif self.accept_kw("SEQUENCE"):
                    sequence = True
                self.expect_op("=>")
                args.append(ast.IteratorChoice(loop=loop, index=index, sequence=sequence,
                                               expr=self.parse_expression(), line=line))
            else:
                value = self.parse_expression()
                if self.tok.is_op("=>"):
                    # a qualified expression's indexed choice: aa(1 => 'a', 'k' => 2)
                    self.advance()
                    value = ast.IndexedArg(key=value, expr=self.parse_expression(),
                                           line=getattr(value, "line", None))
                args.append(value)
            if not self.accept_op(","):
                break
        self.expect_op(")")
        return args

    def parse_primary(self):
        token = self.tok
        line = token.line

        if token.kind == "NUMBER":
            self.advance()
            return ast.Literal(value=Decimal(token.text), type_hint="NUMBER", line=line)

        if token.kind == "STRING":
            self.advance()
            # Oracle has no empty string: '' is NULL, and comparing against it
            # therefore never matches.  Folding it here keeps the rule in one
            # place instead of at every use site.
            if token.value == "":
                return ast.Literal(value=None, type_hint="NULL", line=line)
            return ast.Literal(value=token.value, type_hint="STRING", line=line)

        if token.kind == "BIND":
            self.advance()
            return ast.Ident(parts=[":" + token.value], line=line)

        if token.is_op("("):
            # A parenthesised SELECT is a scalar subquery.
            if self.peek().is_kw("SELECT", "WITH"):
                self.advance()
                start = self.i
                depth = 1
                while not self.at_eof():
                    if self.tok.is_op("("):
                        depth += 1
                    elif self.tok.is_op(")"):
                        depth -= 1
                        if depth == 0:
                            break
                    self.advance()
                sql = self.raw_text(start, self.i)
                self.expect_op(")")
                return ast.ScalarSubquery(sql=sql, line=line)
            self.advance()
            inner = self.parse_expression()
            self.expect_op(")")
            return inner

        if token.is_kw("NULL"):
            self.advance()
            return ast.Literal(value=None, type_hint="NULL", line=line)

        if token.is_kw("TRUE", "FALSE"):
            self.advance()
            return ast.Literal(value=token.upper == "TRUE",
                               type_hint="BOOLEAN", line=line)

        if token.is_kw("CASE"):
            return self.parse_case_expression()

        if token.is_kw("TREAT") and self.peek().is_op("("):
            # TREAT(e AS JSON_ARRAY_T): the value as a subtype -- the same value here
            self.advance()
            self.advance()
            expr = self.parse_expression()
            self.expect_kw("AS")
            datatype = self.parse_datatype()
            self.expect_op(")")
            return ast.Cast(expr=expr, datatype=datatype, line=line)

        if token.is_kw("CAST") and self.peek().is_op("("):
            self.advance()
            self.advance()
            expr = self.parse_expression()
            self.expect_kw("AS")
            datatype = self.parse_datatype()
            default = self.parse_on_conversion_error()
            if default is not None:
                kind = _conversion_kind(datatype)
                if kind is None:
                    self.error("DEFAULT ... ON CONVERSION ERROR needs a number, date or timestamp type")
                args = []
                while self.accept_op(","):
                    args.append(self.parse_expression())
                self.expect_op(")")
                return ast.Conversion(function="CAST", kind=kind, expr=expr, default=default,
                                      args=args, datatype=datatype, line=line)
            self.expect_op(")")
            return ast.Cast(expr=expr, datatype=datatype, line=line)

        # DATE / TIMESTAMP literals: DATE '2024-01-01'
        if token.is_kw("DATE", "TIMESTAMP") and self.peek().kind == "STRING":
            self.advance()
            text = self.advance().value
            return ast.Call(parts=["TO_DATE"],
                            args=[ast.Literal(value=text, type_hint="STRING", line=line)],
                            line=line)

        # INTERVAL literals are accepted as opaque strings.
        if token.is_kw("INTERVAL") and self.peek().kind == "STRING":
            self.advance()
            text = self.advance().value
            while self.tok.kind == "IDENT" and self.tok.upper in (
                    "YEAR", "MONTH", "DAY", "HOUR", "MINUTE", "SECOND", "TO"):
                self.advance()
                if self.tok.is_op("("):
                    self.parse_call_arguments()
            return ast.Literal(value=text, type_hint="STRING", line=line)

        # EXTRACT(field FROM expr) -- "field" is a bare word, not an expression.
        if token.is_kw("EXTRACT") and self.peek().is_op("("):
            self.advance()
            self.advance()
            field = self.expect_name().upper()
            self.expect_kw("FROM")
            source = self.parse_expression()
            self.expect_op(")")
            return ast.Call(
                parts=["EXTRACT"],
                args=[ast.Literal(value=field, type_hint="STRING", line=line), source],
                line=line)

        # TRIM(LEADING|TRAILING|BOTH x FROM y)
        if token.is_kw("TRIM") and self.peek().is_op("("):
            save = self.i
            self.advance()
            self.advance()
            if self.tok.is_kw("LEADING", "TRAILING", "BOTH"):
                where = self.advance().upper
                trim_char = None
                if not self.tok.is_kw("FROM"):
                    trim_char = self.parse_expression()
                self.expect_kw("FROM")
                source = self.parse_expression()
                self.expect_op(")")
                args = [ast.Literal(value=where, type_hint="STRING", line=line), source]
                if trim_char is not None:
                    args.append(trim_char)
                return ast.Call(parts=["TRIM_QUALIFIED"], args=args, line=line)
            # TRIM(x FROM y): no qualifier is BOTH.
            try:
                trim_char = self.parse_expression()
                if self.tok.is_kw("FROM"):
                    self.advance()
                    source = self.parse_expression()
                    self.expect_op(")")
                    return ast.Call(parts=["TRIM_QUALIFIED"], line=line, args=[
                        ast.Literal(value="BOTH", type_hint="STRING", line=line), source, trim_char])
            except Exception:
                pass
            self.i = save

        if token.kind in ("IDENT", "QIDENT"):
            name = self.expect_name()
            return ast.Ident(parts=[name], line=line)

        if token.is_op("*"):
            # "*" survives here only inside captured SQL; in PL/SQL it is an error.
            self.error("unexpected '*' in expression")

        self.error("unexpected token in expression")

    def parse_case_expression(self):
        line = self.tok.line
        self.expect_kw("CASE")
        selector = None
        if not self.tok.is_kw("WHEN"):
            selector = self.parse_expression()
        whens = []
        while self.accept_kw("WHEN"):
            test = self.parse_case_choices() if selector is not None else self.parse_expression()
            self.expect_kw("THEN")
            whens.append((test, self.parse_expression()))
        else_expr = None
        if self.accept_kw("ELSE"):
            else_expr = self.parse_expression()
        self.expect_kw("END")
        self.accept_kw("CASE")
        return ast.CaseExpr(selector=selector, whens=whens,
                            else_expr=else_expr, line=line)


def parse(source, source_name="<source>", first_line=1):
    return Parser(source, source_name, first_line).parse_program()


_CONVERSION_FUNCTIONS = {"TO_NUMBER", "TO_DATE", "TO_TIMESTAMP", "TO_BINARY_DOUBLE",
                         "TO_BINARY_FLOAT", "VALIDATE_CONVERSION"}
_NUMBER_TYPE_NAMES = {"NUMBER", "NUMERIC", "DECIMAL", "DEC", "INTEGER", "INT", "SMALLINT",
                      "FLOAT", "REAL", "DOUBLE PRECISION", "BINARY_DOUBLE", "BINARY_FLOAT",
                      "PLS_INTEGER", "BINARY_INTEGER"}


def _conversion_kind(datatype):
    name = (getattr(datatype, "name", "") or "").upper()
    if name in _NUMBER_TYPE_NAMES:
        return "number"
    if name == "DATE" or name.startswith("TIMESTAMP"):
        return "date"
    return None
