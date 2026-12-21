"""``sqlingpl --check``: a deployment script checked against a copy of its schema.

A script that fails half-way through a deployment -- a typo, a column renamed
last release, a package body that no longer compiles -- is found here first,
without touching any real database::

    sqlingpl --check deploy.sql --schema schema.sql
    sqlingpl --check deploy.sql -d app.sqlite        # a copy of it, never the file

The schema is built in memory from the ``--schema`` scripts (or copied from a
database file), then the script is walked statement by statement, past every
error, ``@`` / ``@@`` includes followed:

* DDL -- CREATE / ALTER / DROP of tables, views, sequences, synonyms -- runs on
  the copy, so a later statement sees the table an earlier one made.
* CREATE PROCEDURE / FUNCTION / PACKAGE / TRIGGER is stored, then compile-checked
  (check.py): names, and every static SQL statement against the schema.  Oracle
  takes a package body that does not compile ("created with compilation
  errors") without failing the script; this reports it.
* DML, queries and anonymous blocks are compile-checked, not run -- an empty copy
  would give answers the real database would not (NO_DATA_FOUND, 0 rows).
  ``--run`` runs them as well, for errors in data the script inserts itself.
* GRANT / REVOKE are skipped: privileges are not modelled.

Each finding is an **error** (the script is wrong; Oracle fails too), an
**unsupported** (SQLing does not handle that Oracle feature, so no verdict), or a
**skipped** statement.  Exit status: 0 clean, 1 errors found, 2 could not check.
"""
import json
import os
import re
import shutil
import sys
import tempfile
from dataclasses import asdict, dataclass

from . import ast_nodes as ast
from .errors import PlsqlError

# What a run statement may be, by its first word.
_DDL_WORDS = {"CREATE", "ALTER", "DROP", "COMMENT", "RENAME", "TRUNCATE", "PURGE", "ANALYZE"}
_TRANSACTION_WORDS = {"COMMIT", "ROLLBACK", "SAVEPOINT", "SET"}
# Item kinds that change the schema: run on the copy.
_RUN_KINDS = {"DropObject", "CommentOn", "CreateSequence", "AlterSequence", "AddConstraint",
              "DropConstraint", "AlterTrigger", "CreateTemporaryTable", "CreateMaterializedView",
              "CreateType", "CreateDirectory", "CreateSynonym", "DropSynonym", "CreateUser",
              "DropUser", "CreateContext", "DropContext", "CreateRole", "DropRole", "AlterRole",
              "IgnoredStatement"}
# Code units: stored, then compile-checked.
_UNIT_KINDS = {"CreateSubprogram", "CreatePackage", "CreateTrigger"}
_SKIP_KINDS = {"GrantStmt", "RevokeStmt"}
# SQL*Plus commands that change nothing the check needs, or reach outside it.
_IGNORED_COMMANDS = {"SPOOL", "SPO", "HOST", "HO", "!", "$", "EXIT", "QUIT", "DISCONNECT", "DISC",
                     "PAUSE", "CLEAR", "CL", "BREAK", "BRE", "COMPUTE", "COMP", "TTITLE", "TTI",
                     "BTITLE", "BTI", "REPHEADER", "REPFOOTER", "SHOW", "SHO", "DESCRIBE", "DESC",
                     "PRINT", "PRI", "TIMING", "TIMI", "STORE", "SAVE", "GET", "EDIT", "ED",
                     "PASSWORD", "PASSW", "COPY", "CONNECT", "CONN"}
# How SQLing says a feature is beyond it, rather than the script being wrong.
_UNSUPPORTED = re.compile(r"not (?:yet )?supported|not implemented|is not translated|"
                          r"has no [\w ]+ of SQLing|SQLing does not|cannot be translated|"
                          r"no .* in SQLing", re.IGNORECASE)


# Valid Oracle that SQLing does not take: the statement, or the clause the engine
# stopped at.  An error here is about SQLing, not the script -- "unsupported", no verdict.
_ORACLE_ONLY_STATEMENT = [
    (re.compile(r"(?is)^\s*ALTER\s+(SYSTEM|DATABASE)\b"), "ALTER %s"),
    (re.compile(r"(?is)\bMATERIALIZED\s+VIEW\s+LOG\b"), "a materialized view log"),
    (re.compile(r"(?is)^\s*ALTER\s+TABLE\b.*\b(MOVE|SHRINK\s+SPACE|EXCHANGE\s+PARTITION|SPLIT\s+PARTITION"
                r"|MERGE\s+PARTITIONS|TRUNCATE\s+PARTITION|ENABLE\s+ROW\s+MOVEMENT)\b"), "ALTER TABLE ... %s"),
    (re.compile(r"(?is)\bPROPERTY\s+GRAPH\b|\bGRAPH_TABLE\b"), "property graphs"),
    (re.compile(r"(?is)^\s*(?:NO)?AUDIT\b"), "AUDIT"),
    (re.compile(r"(?is)^\s*FLASHBACK\b|\bAS\s+OF\s+(?:TIMESTAMP|SCN)\b"), "flashback"),
    (re.compile(r"(?is)^\s*(?:CREATE|ALTER|DROP)\s+(?:TABLESPACE|PROFILE|RESOURCE\s+MANAGER|OUTLINE"
                r"|CLUSTER|DIMENSION|LIBRARY|JAVA|EDITION|PLUGGABLE\s+DATABASE)\b"), "that object type"),
    (re.compile(r"(?is)\b(?:FROM|JOIN|INTO|UPDATE)\s+[\w$#.\"]+@[\w$#.]+"), "a table over a database link"),
]
_ORACLE_ONLY_WORDS = {"SYSTEM", "MOVE", "TABLESPACE", "STORAGE", "PCTFREE", "PCTUSED", "INITRANS",
                      "MAXTRANS", "LOGGING", "NOLOGGING", "COMPRESS", "NOCOMPRESS", "PARALLEL",
                      "NOPARALLEL", "CACHE", "NOCACHE", "MONITORING", "NOMONITORING", "SUBPARTITION",
                      "PARTITION", "PROPERTY", "GRAPH", "SHRINK", "EXCHANGE", "LOB", "SEGMENT",
                      "ORGANIZATION", "OVERFLOW", "INCLUDING", "FLASHBACK", "ROWDEPENDENCIES",
                      "INMEMORY", "ILM", "COLUMNAR", "SUPPLEMENTAL"}
_NEAR = re.compile(r'near "([^"]+)": syntax error', re.IGNORECASE)


def _oracle_only(text, message):
    """Why ``text`` is beyond SQLing rather than wrong, or None."""
    for pattern, what in _ORACLE_ONLY_STATEMENT:
        m = pattern.search(text or "")
        if m:
            return "SQLing does not support %s" % (what % " ".join(m.group(1).upper().split())
                                                   if "%s" in what else what)
    near = _NEAR.search(message or "")
    if near:
        word = near.group(1).strip('"').upper()
        if word.startswith("@"):
            return "SQLing does not support a table over a database link (%s)" % near.group(1)
        if word in _ORACLE_ONLY_WORDS:
            return "SQLing does not support Oracle's %s clause here" % word
    return None


@dataclass
class Finding:
    file: str
    line: int
    kind: str                   # "error" | "unsupported" | "skipped" | "warning"
    code: str
    message: str
    included_at: str = ""       # "deploy.sql:55" for a finding in an included file

    def where(self):
        here = "%s:%s" % (self.file, self.line or "?")
        return here + (" (included at %s)" % self.included_at if self.included_at else "")


class ScriptCheck:
    """The check of one script, driving an Interpreter whose item runner it takes over."""

    def __init__(self, interpreter, run=False):
        self.interp = interpreter
        self.run = run
        self.findings = []
        self.statements = 0
        self.files = set()
        self._stack = []                 # [(file, include line of the parent)]
        self._item_line = None
        # what failed only for something the script makes later: (item, how, findings,
        # where); tried again as each thing is made, reported if still failing at the end
        self._waiting = []
        self._execute = interpreter.execute_item
        self._run_script_file = interpreter.run_script_file
        self._parse_source = interpreter.parse_source

    # -- wiring ------------------------------------------------------------------------------
    def install(self):
        interp = self.interp
        interp.execute_item = self._item
        interp.run_script_file = self._script_file
        # A statement that does not parse is reported where it is, and the file goes on
        interp.parse_source = lambda source, source_name=None, first_line=1, recover=False: \
            self._parse_source(source, source_name, first_line, True)
        interp.substitutor.prompt_fn = self._undefined
        interp.on_sqlerror = ("CONTINUE",) + tuple(interp.on_sqlerror[1:])

    def check_file(self, path):
        """Check a script; False when it could not be read."""
        try:
            self.interp.run_script_file(path)
        except PlsqlError as exc:
            self._add("error", getattr(exc, "line", None), _code(exc), exc.message, file=path)
            return not _is_unreadable(exc)
        return True

    def finish(self):
        """The end of the scripts: what still waits is reported, where it was written."""
        self._retry(None)
        for item, how, findings, where in self._waiting:
            for kind, line, code, message in findings:
                self._add(kind, line, code, message, where=where)
        self._waiting = []

    # -- what waits for something made later --------------------------------------------------
    def _missing_only(self, findings):
        return bool(findings) and all(code == "ORA-00942" or self.interp._TABLE_MISSING.search(message or "")
                                      for _kind, _line, code, message in findings)

    def _wait(self, item, how, findings):
        where = self._stack[-1] if self._stack else ("", "")
        self._waiting.append((item, how, findings, where))

    def _retry(self, created):
        """Try again what waits and names ``created`` (everything, when None)."""
        names = None if created is None else {created.upper()}
        progress = True
        while progress and self._waiting:
            progress = False
            for entry in list(self._waiting):
                item, how, _findings, where = entry
                text = _text_of(item)
                if names is not None and not any(
                        re.search(r'(?i)(?<![\w$#])"?%s"?(?![\w$#])' % re.escape(n), text) for n in names):
                    continue
                found = self._try(item, how)
                if found and self._missing_only(found):
                    continue                              # still waiting
                self._waiting.remove(entry)
                progress = True
                for kind, line, code, message in found:
                    self._add(kind, line, code, message, where=where)
                made = self.interp._created_name(item) if how == "run" else None
                if names is not None and made:
                    names.add(made)

    def _try(self, item, how):
        """Run or compile ``item`` once; its findings, [] when it went through."""
        if how == "run":
            try:
                self._execute(item)
                return []
            except PlsqlError as exc:
                return [("error", exc.line or item.line, _code(exc), exc.message)]
            except Exception as exc:              # noqa: BLE001
                return [("unsupported", item.line, "--", str(exc).split("\n")[0])]
        return self._compile_findings(item)

    # -- the item runner ---------------------------------------------------------------------
    def _item(self, item):
        kind = type(item).__name__
        self._item_line = item.line
        if kind == "HostCommand":
            name = (item.name or "").upper()
            if name in _IGNORED_COMMANDS or name.startswith("WHENEVER"):
                return
            if name not in ("@", "@@", "START", "STA"):
                self._run(item)          # SET, DEFINE, PROMPT, COLUMN ...: their effect matters
                return
            self._run(item)              # an include: its statements are checked one by one
            return
        self.statements += 1
        if kind == "UnparsedStatement":
            why = _oracle_only(item.text, item.message)
            if why:
                self._add("unsupported", item.line, "--", why)
            else:
                self._add("error", item.line, "PLS-00103", item.message)
        elif kind in _SKIP_KINDS:
            self._add("skipped", item.line, "--", "%s skipped: privileges are not checked"
                      % ("GRANT" if kind == "GrantStmt" else "REVOKE"))
        elif kind in _UNIT_KINDS:
            if self._run(item):
                self._compile(item)
        elif kind in _RUN_KINDS:
            self._run(item)
        elif kind == "Block":
            if self.run:
                self._run(item)
            else:
                self._compile(item)
        elif kind == "SqlPassthrough":
            word = (item.sql.lstrip().split(None, 1) or [""])[0].upper()
            if word in _DDL_WORDS or word in _TRANSACTION_WORDS or self.run:
                self._run(item)
            else:
                self._compile(item)
        else:
            self._run(item)

    def _run(self, item):
        """Run an item on the copy; True when it ran."""
        try:
            self._execute(item)
            created = self.interp._created_name(item)
            if created and self._waiting:
                self._retry(created)
            return True
        except PlsqlError as exc:
            finding = [("error", exc.line or item.line, _code(exc), exc.message)]
            if self.interp._VIEW_HEAD.match(_text_of(item)) and self._missing_only(finding):
                self._wait(item, "run", finding)         # a view over what comes later
                return False
            why = _oracle_only(_text_of(item), exc.message)
            if why:
                self._add("unsupported", exc.line or item.line, "--", why)
            else:
                self._add(_kind_of(exc), exc.line or item.line, _code(exc), exc.message)
        except Exception as exc:          # noqa: BLE001 -- one statement, not the check
            self._add("unsupported", item.line, "--", str(exc).split("\n")[0])
        return False

    def _compile(self, item):
        found = self._compile_findings(item)
        if type(item).__name__ in _UNIT_KINDS and self._missing_only(found):
            # Oracle creates it invalid and it compiles once what it reads exists
            self._wait(item, "compile", found)
            return
        for kind, line, code, message in found:
            self._add(kind, line, code, message)

    def _compile_findings(self, item):
        from .check import check_program
        try:
            found = check_program(self.interp, _Program([item]))
        except Exception as exc:          # noqa: BLE001
            return [("unsupported", item.line, "--", "could not be checked: %s"
                     % str(exc).split("\n")[0])]
        out = []
        for d in found:
            why = _oracle_only(_text_of(item), d.message)
            if why:
                out.append(("unsupported", d.line or item.line, "--", why))
                continue
            kind = "warning" if d.severity == "warning" else _kind_of_text(d.message)
            out.append((kind, d.line or item.line, d.code, d.message))
        return out

    def _script_file(self, path, args=(), relative_to_script=False):
        resolved = self.interp._resolve_script(path, relative_to_script) or path
        parent = self._stack[-1][0] if self._stack else ""
        included_at = "%s:%s" % (parent, self._item_line) if parent else ""
        self._stack.append((_shown(resolved), included_at))
        self.files.add(_shown(resolved))
        try:
            return self._run_script_file(path, args, relative_to_script)
        finally:
            self._stack.pop()

    def _undefined(self, prompt, hide):
        m = re.search(r"Enter value for ([\w$#]+)", prompt or "")
        name = m.group(1) if m else "value"
        # substitution happens as a file is read, before its statements run, so
        # there is no line to give; findings that use it may be about it
        self._add("warning", 0, "SP2-0546", "&%s is not defined: checked as %s, so a finding "
                  "that uses it may be about that (--define %s=value)"
                  % (name, name.upper(), name))
        self.interp.substitutor.define(name, name.upper())
        return name.upper()

    # -- findings ----------------------------------------------------------------------------
    def _add(self, kind, line, code, message, file=None, where=None):
        here, included_at = where or (self._stack[-1] if self._stack else (file or "", ""))
        message = " ".join(str(message or "").split())
        if code and message.upper().startswith(str(code).upper() + ":"):
            message = message[len(code) + 1:].strip()        # PLS-00103: PLS-00103: ...
        finding = Finding(_shown(file) if file else here, line or 0, kind, code or "--",
                          message, included_at)
        key = (finding.file, finding.line, finding.code, finding.message)
        if key not in {(f.file, f.line, f.code, f.message) for f in self.findings}:
            self.findings.append(finding)

    def counts(self):
        out = {"error": 0, "unsupported": 0, "skipped": 0, "warning": 0}
        for f in self.findings:
            out[f.kind] = out.get(f.kind, 0) + 1
        return out

    # -- reports -----------------------------------------------------------------------------
    def text(self, warnings=False):
        shown = [f for f in self.findings
                 if f.kind != "warning" or warnings or f.code == "SP2-0546"]
        shown.sort(key=lambda f: (f.file, f.line))
        lines = []
        for f in shown:
            lines.append("%-28s %-10s %s  [%s]" % (f.where(), f.code, f.message, f.kind))
        c = self.counts()
        lines.append("")
        lines.append("checked %d statement%s in %d file%s: %d error%s, %d unsupported, %d skipped%s"
                     % (self.statements, "" if self.statements == 1 else "s",
                        len(self.files), "" if len(self.files) == 1 else "s",
                        c["error"], "" if c["error"] == 1 else "s", c["unsupported"], c["skipped"],
                        ", %d warning%s" % (c["warning"], "" if c["warning"] == 1 else "s")
                        if c["warning"] else ""))
        return "\n".join(lines) + "\n"

    def json(self):
        return json.dumps({"statements": self.statements, "files": sorted(self.files),
                           "counts": self.counts(),
                           "findings": [asdict(f) for f in self.findings]}, indent=1) + "\n"


def _text_of(item):
    return getattr(item, "sql", None) or getattr(item, "text", None) or getattr(item, "source", "") or ""


class _Program:
    def __init__(self, items):
        self.items = items


def _code(exc):
    if getattr(exc, "code", None) is None:
        return "--"
    code = exc.code
    if isinstance(code, int):
        return "ORA-%05d" % -code if code < 0 else str(code)
    return str(code)


def _kind_of_text(message):
    return "unsupported" if _UNSUPPORTED.search(message or "") else "error"


def _kind_of(exc):
    return _kind_of_text(getattr(exc, "message", "") or str(exc))


def _is_unreadable(exc):
    return getattr(exc, "code", None) == -29283


def _shown(path):
    """A path as the report shows it: relative to where the check runs, if it is under it."""
    if not path:
        return ""
    try:
        rel = os.path.relpath(path)
        return rel if not rel.startswith("..") else path
    except ValueError:
        return path


def _copy_database(path):
    """A throwaway copy of a SQLite database and its _system companion, so the check
    can run DDL on it without changing the original.  Returns (copy, temporary dir)."""
    from .sql_engine import default_system_database
    folder = tempfile.mkdtemp(prefix="sqlingpl-check-")
    copy = os.path.join(folder, os.path.basename(path))
    shutil.copy2(path, copy)
    system = default_system_database(path)
    if system != ":memory:" and os.path.exists(system):
        shutil.copy2(system, default_system_database(copy))
    return copy, folder


def run_check(options, stream=None):
    """The --check command.  Returns the exit status: 0 clean, 1 errors, 2 could not check."""
    from .interpreter import Interpreter
    import io
    stream = stream or sys.stdout
    engine = (options.engine or "sqlite").lower()
    if engine not in ("sqlite", "duckdb"):
        print("sqlingpl --check: runs on an in-memory SQLite or DuckDB copy; %s would run the "
              "script's DDL on a real server" % engine, file=sys.stderr)
        return 2
    scripts = list(options.scripts or [])
    if not scripts:
        print("sqlingpl --check: name the script to check", file=sys.stderr)
        return 2
    folder = None
    database = ":memory:"
    if options.database:
        if "://" in str(options.database) or not os.path.exists(options.database):
            print("sqlingpl --check: -d must name an existing SQLite database file", file=sys.stderr)
            return 2
        database, folder = _copy_database(options.database)
    try:
        quiet = io.StringIO()
        interp = Interpreter(database=database, db_engine=engine, stream=quiet)
        # SQL*Plus starts with DEFINE ON, and deployment scripts are written for it;
        # a script that wants &s left alone says SET DEFINE OFF, as it would there
        interp.settings.define = "&"
        for pair in options.define or []:
            name, _, value = pair.partition("=")
            interp.substitutor.define(name.strip(), value)
        if getattr(options, "args", None):
            interp.substitutor.set_positional(options.args)     # &1, &2 ... after the script
        if getattr(options, "user", None):
            # before the starting schema too: what it makes unqualified is the user's
            interp.set_current_schema(options.user.strip('"').upper(), quiet=True)
        # the starting schema: run as written, its own errors reported apart
        baseline = ScriptCheck(interp)
        baseline._execute = interp.execute_item
        for schema in options.schema or []:
            if not os.path.exists(schema):
                print("sqlingpl --check: no schema script %s" % schema, file=sys.stderr)
                return 2
            interp.on_sqlerror = ("CONTINUE",) + tuple(interp.on_sqlerror[1:])
            try:
                interp.run_script_file(schema)
            except PlsqlError as exc:
                print("sqlingpl --check: the schema script %s failed: %s" % (schema, exc.message),
                      file=sys.stderr)
                return 2
        schema_errors = [l for l in quiet.getvalue().splitlines() if re.match(r"\s*ORA-\d{5}", l)]
        check = ScriptCheck(interp, run=options.run)
        check.install()
        for script in scripts:
            if not os.path.exists(script):
                print("sqlingpl --check: no script %s" % script, file=sys.stderr)
                return 2
            check.check_file(script)
        check.finish()
        report = check.json() if options.format == "json" else check.text(options.warnings)
        if schema_errors and options.format != "json":
            report = ("note: %d statement%s of the schema scripts failed, so some findings may "
                      "be about the schema rather than the script\n\n"
                      % (len(schema_errors), "" if len(schema_errors) == 1 else "s")) + report
        if options.out:
            with open(options.out, "w", encoding="utf-8") as fh:
                fh.write(report)
        else:
            stream.write(report)
        return 1 if check.counts()["error"] else 0
    finally:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
