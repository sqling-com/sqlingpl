"""Command-line driver and REPL.

    sqling script.sql                 run a script against an in-memory DB
    sqling -d app.db script.sql       run against a file, persisting procedures
    sqling -d app.db --engine duckdb  use DuckDB instead of SQLite
    sqling                            start the REPL
    cat x.sql | sqling -              read from stdin

The Python package is ``sqlingpl``; the console-script registered on
the user's PATH is ``sqling`` to match the public brand.  Both the
module (``python -m sqlingpl``) and the installed script work the
same way.

In the REPL, statements accumulate until they are terminated:

* a line containing only ``/`` runs the buffer (the SQL*Plus convention);
* a SQL statement ending in ``;`` runs immediately;
* a PL/SQL block always needs the ``/``, because its inner statements end in
  ``;`` too and there is no other way to know the block is finished.
"""

from __future__ import annotations

import argparse
import os
import sys

from . import repl_support
from .errors import ControlSignal, PlsqlError, PlsqlSyntaxError
from .interpreter import Interpreter
from .parser import HOST_COMMANDS

BANNER = "sqling %s -- PL/SQL on SQLite, DuckDB, Postgres and MariaDB"

HELP_TEXT = """\
Statements
  DECLARE ... BEGIN ... EXCEPTION ... END; /   anonymous block
  CREATE OR REPLACE PROCEDURE|FUNCTION ... /   stored program unit (persisted)
  CREATE OR REPLACE PACKAGE [BODY] ... /       package spec / body (persisted)
  <any SQL>;                                   run against the database

REPL commands
  /                 execute the buffered statement
  SHOW CONNECTION   which database and engine this session is using
  SHOW OBJECTS      list stored procedures, functions and packages
  SHOW TABLES       list tables in the current database
  SHOW ALL          every SET option and its current value
  VARIABLE n TYPE   declare a bind variable; EXEC :n := v; PRINT n
  @file.sql         run a script
  HELP              this text
  EXIT | QUIT       leave

Editing
  Up / Down         recall previous lines      Ctrl-R   search history
  Left / Right      move within the line       Ctrl-A   start of line
  TAB               complete a name            Ctrl-E   end of line
  Ctrl-C            abandon the statement      Ctrl-D   quit
  History is kept in ~/.sqling_history between sessions.

SET options
  FEEDBACK ON|OFF|n row-count messages; n reports only results of n rows or more
  HEADING ON|OFF    column headings
  PAGESIZE n        rows between repeated headings; 0 hides headings
  LINESIZE n        maximum result width
  NULL text         what to print for a NULL
  COLSEP text       column separator
  SERVEROUTPUT ON|OFF   whether DBMS_OUTPUT is printed
  TERMOUT ON|OFF    whether query results are printed
  TIMING ON|OFF     report elapsed time
  Unambiguous abbreviations work: SET FEED OFF, SET PAGES 50.

Terminate a PL/SQL block with a line containing only "/".
SQL statements run as soon as you end them with ";".
"""


def build_parser():
    # ``prog`` picks up argv[0] on its own so the ``sqling`` and the
    # legacy ``sqlingpl`` scripts each report their own invocation name
    # in usage lines; the description reads the same for both.
    parser = argparse.ArgumentParser(
        description="A PL/SQL interpreter over SQLite and DuckDB.")
    parser.add_argument("script", nargs="?",
                        help="script to run; '-' reads standard input")
    parser.add_argument("args", nargs="*",
                        help="more scripts to run after it, in the same session (any "
                             "word ending in .sql; one that is not there is skipped with "
                             "a warning), and values for the scripts' &1, &2, ... "
                             "parameters (the other words)")
    parser.add_argument("-u", "--user", metavar="NAME",
                        help="the session's user and current schema, as ALTER SESSION SET "
                             "CURRENT_SCHEMA = NAME before the first script: a name "
                             "written without a schema is NAME's; HR.T stays in HR")
    parser.add_argument("-d", "--database", default=":memory:",
                        help="database file, or a server's connection string "
                             "-- postgresql://, mariadb://, or Oracle's "
                             "user/password@host:port/service (default: in-memory)")
    parser.add_argument("-e", "--engine", default=None,
                        choices=["sqlite", "duckdb", "postgres", "mariadb", "oracle"],
                        help="storage engine (default: sqlite, or what a "
                             "postgresql:// or mariadb:// --database names)")
    parser.add_argument("-c", "--command", help="run this text and exit")
    parser.add_argument("--app", metavar="MANIFEST",
                        help="an application manifest (JSON): its schemas, and the "
                             "instances that hold copies of them.  Opens the "
                             "instance named by --instance, every schema made, in "
                             "the default schema; --database and --engine are "
                             "then the instance's")
    parser.add_argument("--load", action="store_true",
                        help="with --app: build every schema of the instance from "
                             "the manifest's scripts, in load order, then the "
                             "after_load ones; a script given as well runs after")
    parser.add_argument("--fresh", action="store_true",
                        help="with --load: drop the instance's schemas first "
                             "(irreversible -- the data goes)")
    parser.add_argument("--instance", metavar="NAME",
                        help="which of the manifest's instances to open (default: "
                             "its default_instance, or its only one)")
    parser.add_argument("--system", metavar="PATH",
                        help="where the interpreter keeps its own tables"
                             " (default: <database>_system.db)")
    parser.add_argument("--attach", action="append", metavar="NAME=PATH",
                        help="attach another database as a schema; repeatable."
                             " An ATTACH lasts only as long as its connection,"
                             " so naming them here saves replaying them")
    parser.add_argument("--no-output", action="store_true",
                        help="start with SERVEROUTPUT OFF")
    parser.add_argument("--dump-ast", action="store_true",
                        help="print the parsed AST instead of running it")
    parser.add_argument("--rewrite", metavar="BACKEND",
                        choices=["sqlite", "duckdb", "postgres", "mariadb", "oracle"],
                        help="print the SQL sqling would send to the given "
                             "backend (sqlite / duckdb / postgres / mariadb) and exit, "
                             "without running anything.  Oracle in, target "
                             "dialect out -- the translation step a modernization "
                             "project otherwise has to eyeball every statement for.")
    parser.add_argument("--translate", metavar="BACKEND",
                        help="translate the script to the given backend and "
                             "exit: the SQL like --rewrite, and the PL/SQL as "
                             "the backend's own procedural language, with the "
                             "shim functions it needs. --format sql writes one "
                             "runnable script; text, json and html report it "
                             "side by side. A folder translates every .sql in "
                             "it, in name order, as one report.")
    parser.add_argument("--audit", metavar="BACKEND",
                        choices=["sqlite", "duckdb", "postgres", "mariadb", "oracle"],
                        help="side-by-side audit against the given backend. "
                             "Default output is two-column text to stdout; "
                             "use --format and --out to redirect.")
    parser.add_argument("--check", action="store_true",
                        help="check the script against an in-memory copy of its schema "
                             "without running it on any real database: DDL runs on the "
                             "copy, code units are compile-checked, DML and blocks are "
                             "checked unless --run; every error is reported, with its "
                             "file and line. Exit status 0 clean, 1 errors, 2 could not "
                             "check")
    parser.add_argument("--schema", action="append", metavar="FILE",
                        help="--check: a script that builds the starting schema "
                             "(repeatable, run in order). Or -d app.sqlite: a copy of it")
    parser.add_argument("--define", action="append", metavar="NAME=VALUE",
                        help="--check: a substitution variable (&NAME); repeatable")
    parser.add_argument("--run", action="store_true",
                        help="--check: run DML and anonymous blocks on the copy too, "
                             "for errors in data the script inserts itself")
    parser.add_argument("--warnings", action="store_true",
                        help="--check: list warnings (undefined &variables ...) as well")
    parser.add_argument("--format", default="text",
                        choices=["text", "json", "html", "sql"],
                        help="audit/translate/check output format (default: text; "
                             "sql is --translate only; check takes text or json)")
    parser.add_argument("--out", metavar="PATH",
                        help="audit output file (default: stdout)")
    parser.add_argument("--only-changed", action="store_true",
                        help="audit/translate: hide rows where sqling made "
                             "no change")
    return parser


def _engine_of(database):
    """The engine a --database names: postgres for postgresql:// (or postgres://),
    mariadb for mariadb://, else sqlite."""
    scheme = str(database or "").split("://", 1)[0].lower() if "://" in str(database or "") else ""
    return {"postgresql": "postgres", "postgres": "postgres", "mariadb": "mariadb"}.get(scheme, "sqlite")


def main(argv=None):
    options = build_parser().parse_args(argv)
    # "sqlingpl a.sql b.sql c.sql 10": b.sql and c.sql run after a.sql, in the same
    # session; 10 is &1.  A view a.sql leaves waiting is made as soon as a later
    # script makes what it reads.
    options.more_scripts = []
    if options.script and options.script != "-":
        options.more_scripts = [a for a in options.args if a.lower().endswith(".sql")]
        options.args = [a for a in options.args if not a.lower().endswith(".sql")]

    if options.rewrite is not None:
        # Oracle-in, target-dialect-out.  Doesn't open the interpreter --
        # the point is to see what SQL would reach the backend, not run it.
        return run_rewrite(options)

    if options.check:
        # A deployment script against a throwaway copy of its schema; nothing real is touched.
        from .script_check import run_check
        options.scripts = ([options.script] if options.script else []) + options.more_scripts
        if options.database == ":memory:":
            options.database = None
        return run_check(options)
    if options.translate is not None:
        return run_translate(options)
    if options.audit is not None:
        # Side-by-side version of --rewrite: same translation step, both
        # columns in the output.  For reviewing an export before running
        # anything -- the ``which statements changed, and how`` pass.
        return run_audit(options)

    if options.instance and not options.app:
        print("sqling: --instance needs --app", file=sys.stderr)
        return 2
    if options.load and not options.app:
        print("sqling: --load needs --app", file=sys.stderr)
        return 2
    if options.fresh and not options.load:
        print("sqling: --fresh only goes with --load", file=sys.stderr)
        return 2
    try:
        if options.app:
            from . import application
            try:
                instance = application.load(options.app).instance(options.instance)
            except application.ManifestError as exc:
                print("sqling: %s" % exc, file=sys.stderr)
                return 2
            if options.fresh:
                print("sqling: dropping the schemas of instance %s" % instance.name,
                      file=sys.stderr)
                instance.drop()
            interpreter = instance.open(output_enabled=not options.no_output)
            if options.load:
                try:
                    report = instance.load(
                        interpreter, progress=lambda line: print(line, file=sys.stderr))
                except application.ManifestError as exc:
                    print("sqling: %s" % exc, file=sys.stderr)
                    return 2
                print(report.text(), file=sys.stderr)
                if not (options.script or options.command):
                    return 1 if report.errors else 0
        else:
            interpreter = Interpreter(
                database=options.database,
                db_engine=options.engine or _engine_of(options.database),
                output_enabled=not options.no_output,
                attach=options.attach,
                system=options.system,
            )
    except PlsqlError as exc:
        # Opening the database is the first thing that can fail, and it fails
        # before there is an interpreter to report through.
        print("sqling: %s" % exc.sqlerrm, file=sys.stderr)
        return 2

    # A script's positional parameters: "sqlingpl report.sql 10 SALES" makes
    # &1 and &2 available to it.
    interpreter.substitutor.set_positional(options.args)
    if options.user:
        interpreter.set_current_schema(options.user.strip('"').upper(), quiet=True)

    try:
        if options.command is not None:
            return run_text(interpreter, options.command, "<command>",
                            options.dump_ast)

        if options.script == "-":
            return run_text(interpreter, sys.stdin.read(), "<stdin>",
                            options.dump_ast)

        if options.script:
            if not os.path.exists(options.script):
                print("sqling: no such file: %s" % options.script, file=sys.stderr)
                return 2
            code = 0
            for number, script in enumerate([options.script] + options.more_scripts):
                if number and not os.path.exists(script):
                    # a later script -- a resubmit file, often -- that is not there
                    interpreter.output.flush()
                    print("sqling: warning: no such file: %s -- skipped" % script, file=sys.stderr)
                    continue
                code = run_script(interpreter, script, options.dump_ast)
                if code:
                    break           # it stopped itself: WHENEVER SQLERROR EXIT, EXIT n
            # what still waits after every script, and every retry, goes to a file
            write_resubmit(interpreter, options.script)
            return code

        return repl(interpreter)
    finally:
        interpreter.close()


def run_script(interpreter, script, dump_ast=False):
    """Run one script file in the session; its exit code.  A plain EXIT ends the
    script -- most scripts end with one -- and the next one still runs."""
    interpreter.script_dir = os.path.dirname(os.path.abspath(script)) or "."
    interpreter.in_script = True
    # the last script's EXIT ended it, not this one: run_program stops at the flag
    interpreter.should_exit = False
    interpreter.exit_code = 0
    if os.path.getsize(script) > STREAM_ABOVE and not dump_ast:
        return run_streamed(interpreter, script)
    with open_script(script) as handle:
        source = handle.read()
    return run_text(interpreter, source, script, dump_ast)


def write_resubmit(interpreter, script):
    """Views still waiting at the end of the script (see
    Interpreter._defer) go to ``<script>.resubmit.sql`` in the current
    directory, to run again once what they read exists."""
    interpreter.retry_deferred()
    text = interpreter.resubmit_text()
    if not text:
        return None
    base = os.path.splitext(os.path.basename(script))[0]
    path = os.path.abspath(base + ".resubmit.sql")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    interpreter.output.flush()
    print("sqling: %d statement(s) could not be created; written to %s"
          % (len(interpreter.deferred), path), file=sys.stderr)
    return path


def _read_source(options, flag):
    """``(source, where)`` for the flags that read a script rather than run it.

    Same priority as a normal run: -c, then the named script, then stdin.
    Shared by --rewrite, --audit and --translate, which had a copy each.
    """
    if options.command is not None:
        return options.command, "<command>"
    if options.script == "-":
        return sys.stdin.read(), "<stdin>"
    if options.script:
        if not os.path.exists(options.script):
            print("sqling: no such file: %s" % options.script, file=sys.stderr)
            return None, None
        with open_script(options.script) as handle:
            return handle.read(), options.script
    print("sqling: %s needs a script, -c, or stdin" % flag, file=sys.stderr)
    return None, None


def run_rewrite(options):
    """``--rewrite BACKEND``: print the target-dialect SQL and exit.

    Reads from ``-c``, from the named script, or from stdin -- same
    priority as a normal run.  Splits the input into statements on
    top-level ``;`` (same shape the REPL uses), rewrites each through
    SqlEngine.execute(dry_run=True) with the target adapter swapped
    in, and prints one translated statement per block.
    """
    from .sql_engine import rewrite_to_backend, split_sql_statements

    source, where = _read_source(options, "--rewrite")
    if source is None:
        return 2

    # Quote-aware splitter: ``;`` inside a string literal is not a
    # terminator.  See ``split_sql_statements`` in sql_engine.
    statements = split_sql_statements(source)
    out = sys.stdout
    for stmt in statements:
        stripped = stmt.strip()
        if not stripped:
            continue
        try:
            rewritten = rewrite_to_backend(stripped, options.rewrite)
        except PlsqlError as exc:
            print("-- %s: %s" % (where, exc), file=sys.stderr)
            return 1
        except Exception as exc:
            print("-- %s: %s: %s"
                  % (where, type(exc).__name__, exc), file=sys.stderr)
            return 1
        out.write(rewritten.rstrip())
        if not rewritten.rstrip().endswith(";"):
            out.write(";")
        out.write("\n")
    return 0


def _translate_entries(source, backend, label=None):
    """translate_script's dicts as AuditEntry rows, notes kept.

    The notes are where the work shows -- "Postgres lacks to_char, create
    the shims above first", "not translated, and why" -- so they ride into
    the target column as comments above the statement rather than being
    dropped to fit a shape that has no room for them.
    """
    from .audit import AuditEntry
    from .translate_script import translate_script

    rows = []
    if label:
        rows.append(AuditEntry(0, "-- %s" % label, "", False))
    for entry in translate_script(source, backend):
        text = (entry.get("source") or "").strip()
        parts = ["-- " + n for n in entry.get("notes") or []]
        if entry.get("sql"):
            parts.append(entry["sql"].rstrip().rstrip(";") + ";")
        target = "\n".join(parts)
        # The helpers preamble has no Oracle of its own: it is what the
        # target needs before any of this runs.
        if entry.get("kind") == "helpers" and not text:
            text = "-- (nothing in the script: shims the target needs)"
        rows.append(AuditEntry(len(rows) + 1, text, target,
                               target.strip() != text.strip()))
    return rows


def run_translate(options):
    """``--translate BACKEND``: the whole script in the target's dialect.

    --rewrite and --audit stop at SQL; a PL/SQL block comes out of them
    saying it is interpreted and nothing is sent, which is true of how the
    runtime works and useless in a migration report. This runs the same
    translator the Workbench page does, so a function comes back as the
    backend's own procedural language and the shims it needs come with it.
    """
    from . import audit as audit_module
    from .translate_script import render, translate_script

    if options.script and os.path.isdir(options.script):
        files = sorted(f for f in os.listdir(options.script)
                       if f.lower().endswith(".sql"))
        if not files:
            print("sqling: no .sql files in %s" % options.script, file=sys.stderr)
            return 2
        sources = []
        for name in files:
            with open_script(os.path.join(options.script, name)) as handle:
                sources.append((name, handle.read()))
        where = "%s (%d file(s))" % (options.script, len(files))
    else:
        source, where = _read_source(options, "--translate")
        if source is None:
            return 2
        sources = [(None, source)]

    if options.format == "sql":
        out = []
        for name, source in sources:
            if name:
                out.append("-- ===== %s =====" % name)
            out.append(render(translate_script(source, options.translate),
                              options.translate))
        text = "\n".join(out) + "\n"
        count = sum(len(translate_script(src, options.translate))
                    for _n, src in sources)
    else:
        entries = []
        for name, source in sources:
            entries += _translate_entries(source, options.translate,
                                          label=name)
        entries = [e._replace(index=i + 1) for i, e in enumerate(entries)]
        count = len(entries)
        if options.format == "json":
            text = audit_module.format_json(entries, options.only_changed)
        elif options.format == "html":
            text = audit_module.format_html(
                entries, backend=options.translate,
                title="sqlingpl translation — %s to %s" % (where, options.translate),
                only_changed=options.only_changed)
        else:
            text = audit_module.format_text(
                entries, width=_terminal_width(), backend=options.translate,
                only_changed=options.only_changed)

    if options.out:
        with open(options.out, "w", encoding="utf-8") as handle:
            handle.write(text)
        print("sqling: wrote %d statement(s) to %s" % (count, options.out),
              file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def run_audit(options):
    """``--audit BACKEND``: side-by-side Oracle vs target output.

    Reads from -c / script / stdin, same priority as --rewrite.  Writes
    the audit to --out if given, else to stdout.  Format follows
    --format (text default, json for pipelines, html for a shareable
    report).  --only-changed trims rows where sqling made no change.
    """
    from . import audit as audit_module

    if options.format == "sql":
        # --audit has no runnable form: it is two columns by definition.
        # Saying so beats quietly handing back the text one.
        print("sqling: --format sql is for --translate; --audit writes text,"
              " json or html", file=sys.stderr)
        return 2
    source, where = _read_source(options, "--audit")
    if source is None:
        return 2

    entries = audit_module.audit(source, options.audit)
    if options.format == "json":
        text = audit_module.format_json(entries, options.only_changed)
    elif options.format == "html":
        title = "sqlingpl audit — %s vs %s" % (where, options.audit)
        text = audit_module.format_html(
            entries, backend=options.audit, title=title,
            only_changed=options.only_changed)
    else:
        width = _terminal_width()
        text = audit_module.format_text(
            entries, width=width, backend=options.audit,
            only_changed=options.only_changed)

    if options.out:
        with open(options.out, "w", encoding="utf-8") as handle:
            handle.write(text)
        print("sqling: wrote %d statements to %s"
              % (len(entries), options.out), file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def _terminal_width():
    """Width of the TTY, or 160 if we can't tell."""
    try:
        import shutil
        return shutil.get_terminal_size((160, 24)).columns
    except Exception:
        return 160


from .script_stream import STREAM_ABOVE, open_script  # noqa: E402 -- tests patch STREAM_ABOVE here


def run_streamed(interpreter, path):
    """Run a big script in statement-bounded pieces -- see script_stream.

    The pieces run in the one interpreter, so SET, WHENEVER and the rest
    carry from one to the next as they would through a whole script.  The
    difference is the moment a syntax error is found: parsed whole, the
    script is refused before anything runs; here everything before it runs
    and the bad statement fails when reached -- which is what SQL*Plus does,
    a statement at a time.
    """
    from .script_stream import open_script, script_pieces
    with open_script(path, newline="") as handle:
        for first_line, text in script_pieces(handle):
            code = run_text(interpreter, text, path, first_line=first_line,
                            recover=True)
            if code or interpreter.should_exit:
                return code or interpreter.exit_code
    return interpreter.exit_code


def run_text(interpreter, source, name, dump_ast=False, first_line=1,
             recover=False):
    try:
        program = interpreter.parse_source(source, name, first_line, recover)
    except PlsqlSyntaxError as exc:
        print("%s: %s" % (name, exc), file=sys.stderr)
        return 1
    except PlsqlError as exc:
        # A substitution can fail before anything is parsed.
        print(format_error(exc), file=sys.stderr)
        return 1

    if dump_ast:
        import pprint
        pprint.pprint(program, stream=sys.stdout, width=100)
        return 0

    try:
        interpreter.run_program(program)
    except PlsqlError as exc:
        interpreter.output.flush()
        print(format_error(exc), file=sys.stderr)
        return 1
    except PlsqlSyntaxError as exc:
        interpreter.output.flush()
        print(exc, file=sys.stderr)
        return 1
    except ControlSignal as signal:
        interpreter.output.flush()
        print("sqling: %s outside any enclosing structure" % signal,
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    return interpreter.exit_code


def format_error(exc):
    where = "" if exc.line is None else " (line %d)" % exc.line
    return "%s%s" % (exc.sqlerrm, where)


# ---------------------------------------------------------------------------
# REPL
# ---------------------------------------------------------------------------

# Program units whose bodies contain their own semicolons, so only a "/" can
# end them.  Plain DDL -- CREATE TABLE, CREATE INDEX -- is not one of these and
# runs at its semicolon like any other SQL.
_CREATE_PROGRAM_UNITS = ("PROCEDURE", "FUNCTION", "PACKAGE", "TRIGGER", "TYPE")


def _needs_terminator(first_line):
    """True when the buffered statement can only be ended by a "/" line."""
    words = first_line.replace(";", " ").upper().split()
    if not words:
        return False
    if words[0] in ("DECLARE", "BEGIN"):
        return True
    if words[0] != "CREATE":
        return False
    rest = [w for w in words[1:] if w not in ("OR", "REPLACE")]
    # "CREATE" or "CREATE OR REPLACE" alone: the unit name is on a later line,
    # and plain DDL would not have stopped there.
    return not rest or rest[0] in _CREATE_PROGRAM_UNITS


def repl(interpreter):
    editing = repl_support.enable(interpreter)
    print_banner(interpreter, editing)
    buffer = []

    while not interpreter.should_exit:
        prompt = "SQL> " if not buffer else "%3d  " % (len(buffer) + 1)
        try:
            line = input(prompt)
        except EOFError:
            # On Windows the Ctrl-Z newline that produces this EOFError
            # may already have taken stdout with it -- a bare ``print()``
            # here would then surface the shutdown error on the way out
            # instead of exiting cleanly.
            try: print()
            except (BrokenPipeError, OSError, ValueError): pass
            break
        except KeyboardInterrupt:
            try: print("^C")
            except (BrokenPipeError, OSError, ValueError): pass
            buffer = []
            continue

        stripped = line.strip()

        if not buffer:
            command = stripped.upper().rstrip(";")
            if command in ("EXIT", "QUIT"):
                # Not worth recalling: without this, the first up-arrow of the
                # next session offers "EXIT" rather than your last statement.
                repl_support.forget_last_line()
                break
            if command == "HELP":
                print(HELP_TEXT)
                continue
            if not stripped:
                repl_support.forget_last_line()
                continue

        if stripped == "/":
            repl_support.forget_last_line()
            run_buffer(interpreter, buffer)
            buffer = []
            continue

        # SQL*Plus directives (SET, SHOW, @file, PROMPT) carry no terminator,
        # so they would otherwise sit in the buffer forever waiting for one.
        if not buffer and _is_directive(stripped):
            run_buffer(interpreter, [line])
            continue

        buffer.append(line)

        # A plain SQL statement is complete at its semicolon; a block is not.
        # A ";" inside an unclosed string is not a terminator, though: a
        # comment reading 'Phone number of the employee; includes ...' would
        # otherwise be cut in half by the prompt.
        if stripped.endswith(";") and not _needs_terminator(buffer[0]) \
                and not _has_open_literal(buffer):
            run_buffer(interpreter, buffer)
            buffer = []

    return interpreter.exit_code


# EXEC is a one-line statement in SQL*Plus and carries no terminator.  At the
# top level "EXECUTE" can only be that shorthand -- EXECUTE IMMEDIATE is a
# statement, valid solely inside a block.
# REM is a comment the preprocessor strips, so it never reaches the parser and
# is not in HOST_COMMANDS -- but it still ends at its newline, and without it
# here the prompt would sit on "2" waiting for a terminator that never comes.
_ONE_LINE_COMMANDS = ((HOST_COMMANDS | {"EXEC", "EXECUTE"}
                       | {"REM", "REMA", "REMAR", "REMARK"})
                      - {"DESCRIBE", "DESC"})


def print_banner(interpreter, editing=False):
    """Say which database and engine this session is actually using.

    Printed only for the REPL: a script or "-c" run writes to stdout that a
    caller may be parsing, and a banner would corrupt it.  "SHOW CONNECTION"
    gives the same information on demand, at any time.
    """
    from . import __version__
    print(BANNER % __version__)
    for line in interpreter.connection_banner():
        print(line)
    print('Type HELP for commands, EXIT to quit.  End a PL/SQL block with "/".')
    if editing:
        print("Arrow keys edit and recall; TAB completes; Ctrl-R searches history.")


def _has_open_literal(buffer):
    """True when the lines so far leave a string literal unclosed."""
    from .substitution import ends_open
    inside = False
    for line in buffer:
        inside = ends_open(line, inside)
    return inside


def _is_directive(line):
    """True for a SQL*Plus directive, which runs on its own line.

    These carry no ";" and no "/", so without this they would sit in the
    buffer waiting for a terminator that never comes.  DESCRIBE is excluded:
    it goes to the database as SQL and needs its semicolon.
    """
    if line.startswith("@"):
        return True
    word = line.split(None, 1)[0].upper().rstrip(";") if line else ""
    return word in _ONE_LINE_COMMANDS


def run_buffer(interpreter, buffer):
    source = "\n".join(buffer).strip()
    if not source:
        return
    try:
        program = interpreter.parse_source(source, "<repl>")
    except PlsqlSyntaxError as exc:
        print(exc, file=sys.stderr)
        return
    except PlsqlError as exc:
        print(format_error(exc), file=sys.stderr)
        return
    try:
        interpreter.run_program(program)
    except PlsqlError as exc:
        interpreter.output.flush()
        print(format_error(exc), file=sys.stderr)
    except PlsqlSyntaxError as exc:
        interpreter.output.flush()
        print(exc, file=sys.stderr)
    except ControlSignal as signal:
        interpreter.output.flush()
        print("sqling: %s outside any enclosing structure" % signal,
              file=sys.stderr)
    except KeyboardInterrupt:
        interpreter.output.flush()
        print("\ninterrupted", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
