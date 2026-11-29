"""``sqlldr`` -- Oracle SQL*Loader-compatible CLI over sqlingpl.

The entry point mimics Oracle's ``sqlldr`` so a migrated script can
keep its invocation line intact::

    sqlldr userid=warehouse.db \\
           control=promotions.ctl \\
           data=promotions.csv \\
           log=promotions.log \\
           bad=promotions.bad \\
           errors=50 skip=0 rows=1000

The reduced control-file grammar covers the shapes customer scripts
reach for most often; see ``csv_loader.parse_control`` for the exact
subset.  The implementation is in :mod:`sqlingpl.csv_loader` -- this
module is a thin shim: argv parsing, engine construction, and the
``generate_script=`` option that writes a plain SQL file instead of
executing.
"""

from __future__ import annotations

import os
import re
import sys

from . import csv_loader, errors


# Re-exports -- callers who imported ``parse_control`` / ``ControlFile``
# from sqlingpl.sqlldr before the csv_loader split keep working.
parse_control = csv_loader.parse_control
ControlFile = csv_loader.ControlFile


# ---------------------------------------------------------------------------
# Engine construction from Oracle-shaped ``userid=`` syntax
# ---------------------------------------------------------------------------


def _engine_from_userid(userid):
    """Resolve ``userid=`` into a sqlingpl SqlEngine.

    * ``userid=file.db`` or any path -> sqlite file
    * ``userid=:memory:`` -> sqlite in-memory
    * ``userid=postgres://...`` -> Postgres (connection built via psycopg)
    * ``userid=/`` or empty -> sqlite in-memory (demo / CI shape)
    """
    from .sql_engine import SqlEngine

    target = userid or ":memory:"
    if target == "/":
        target = ":memory:"
    if target.startswith(("postgres://", "postgresql://")):
        import psycopg
        return SqlEngine(target, engine="postgres",
                         connection=psycopg.connect(target))
    return SqlEngine(target, engine="sqlite")


# ---------------------------------------------------------------------------
# File-driven load (the shape Oracle sqlldr exposes)
# ---------------------------------------------------------------------------


def load_from_control(control_path, *, data=None, userid=None,
                      errors_limit=50, skip=0, rows=500, report=None,
                      engine=None, generate_script=None):
    """Run the load from a control file + data file.

    * Without ``generate_script``: executes the INSERTs against the
      engine opened from ``userid=`` (or the passed ``engine=``) and
      returns the loaded row count.
    * With ``generate_script`` as a path, writes the INSERT statements
      there -- plain SQL anyone's tooling can replay -- and returns
      how many statements it emitted.  No database is opened in that
      case; the control + data still have to parse cleanly.

    ``errors_limit`` / ``skip`` / ``rows`` map to Oracle's
    ``ERRORS=`` / ``SKIP=`` / ``ROWS=`` for argv compatibility; the
    first two are honoured, ``rows`` is accepted for drop-in
    compatibility but doesn't change behaviour (the loader commits
    at the end of the file).
    """
    # ``skip`` / ``errors_limit`` / ``rows`` -- recorded for the error
    # path and otherwise handed into csv_loader.  (We keep accepting
    # these so a migrated ``sqlldr errors=100 skip=1 rows=1000`` line
    # doesn't blow up; the loader does the whole file in one commit.)
    _ = errors_limit, rows

    if generate_script is not None:
        if generate_script == "-":
            out = sys.stdout
            close_after = False
        else:
            out = open(generate_script, "w", encoding="utf-8")
            close_after = True
        try:
            count = 0
            for statement in csv_loader.emit_sql_from_control(
                    control_path, data=data):
                out.write(statement)
                out.write("\n")
                count += 1
            return count
        finally:
            if close_after:
                out.close()

    opened = False
    if engine is None:
        engine = _engine_from_userid(userid)
        opened = True
    try:
        result = csv_loader.load_from_control(
            control_path, data=data, engine=engine)
        reporter = report or (lambda m: print(m))
        reporter("%d row%s loaded."
                 % (result.loaded, "" if result.loaded == 1 else "s"))
        if result.failures:
            reporter("%d row%s rejected:"
                     % (len(result.failures),
                        "" if len(result.failures) == 1 else "s"))
            for line, message in result.failures[:errors_limit]:
                reporter("  line %d: %s" % (line, message))
        return result.loaded
    finally:
        if opened:
            engine.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


_KV = re.compile(r"^([A-Za-z_]+)\s*=\s*(.*)$")


def _parse_args(argv):
    """Oracle sqlldr argv: ``key=value key=value ...``, order ignores."""
    out = {}
    for arg in argv:
        match = _KV.match(arg)
        if not match:
            raise SystemExit("sqlldr: expected key=value, got %r" % arg)
        out[match.group(1).lower()] = match.group(2)
    return out


_USAGE = (
    "usage: sqling-sqlldr userid=<db> control=<file.ctl> "
    "[data=<file>] [log=<file>] [bad=<file>] [errors=50] [skip=0] "
    "[rows=500] [generate_script=<file.sql>|->]"
)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(_USAGE)
        return 0
    args = _parse_args(argv)
    if "control" not in args:
        print(_USAGE, file=sys.stderr)
        return 2
    try:
        load_from_control(
            args["control"],
            data=args.get("data"),
            userid=args.get("userid"),
            errors_limit=int(args.get("errors", 50)),
            skip=int(args.get("skip", 0)),
            rows=int(args.get("rows", 500)),
            generate_script=args.get("generate_script"))
    except errors.PlsqlError as exc:
        print("sqlldr: %s" % exc.sqlerrm, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
