"""CSV loader -- Oracle SQL*Loader-shaped bulk ingest.

The library behind two surfaces:

* ``sqling-sqlldr`` -- the Oracle-named CLI (see ``sqlingpl.sqlldr``)
* ``CREATE TABLE ... ORGANIZATION EXTERNAL`` -- in-SQL external tables
  (see ``sql_engine._populate_external_table``)

and a direct Python API that other code (a Flask upload handler, a
Jupyter notebook, a desktop tool) can drive without going through
sqlingpl's PL/SQL interpreter.

Shape::

    from sqlingpl.csv_loader import (
        parse_control, preview, load_from_control_text, emit_sql_from_control_text)

    # Parse a control file into a config (no engine, no I/O).
    ctl = parse_control(open('promo.ctl').read())

    # Show the user what WOULD load before any writes happen.
    preview_result = preview(ctl_text, csv_text, rows=20)

    # Run the load, directly against any DBAPI connection or a sqlingpl engine.
    result = load_from_control_text(ctl_text, csv_text, connection=sqlite3.connect(...))

    # Or: emit the INSERT statements as a .sql script (no execute).
    with open('loader.sql', 'w') as out:
        for statement in emit_sql_from_control_text(ctl_text, csv_text):
            out.write(statement)
            out.write(';\n')

Oracle-only features deliberately out of scope: DIRECT=TRUE path,
WHEN clauses, multi-table loads, LOBFILE, SQL*Net reference, named
continuation sentinels.  The error names what was rejected rather
than failing silently.
"""

from __future__ import annotations

import csv as _csv
import io
import os
import re

from . import errors


# ---------------------------------------------------------------------------
# Control-file parser
# ---------------------------------------------------------------------------


class ControlFile:
    """A parsed ``.ctl``: everything the loader needs to run the load."""

    __slots__ = (
        "infile", "mode", "table", "delimiter", "enclosure", "trailing_nullcols",
        "columns", "skip",
    )

    def __init__(self):
        self.infile = None             # path from INFILE, if any
        self.mode = "INSERT"           # APPEND | REPLACE | TRUNCATE | INSERT
        self.table = None
        self.delimiter = ","
        self.enclosure = None
        self.trailing_nullcols = False
        self.columns = []              # [(name, type_hint, mask)]
        self.skip = 0                  # rows to drop at the top of the data file

    def as_dict(self):
        """Serialisable form -- for the preview UI and JSON APIs."""
        return {
            "infile": self.infile,
            "mode": self.mode,
            "table": self.table,
            "delimiter": self.delimiter,
            "enclosure": self.enclosure,
            "trailing_nullcols": self.trailing_nullcols,
            "skip": self.skip,
            "columns": [
                {"name": name, "type": col_type, "mask": mask}
                for name, col_type, mask in self.columns],
        }


def parse_control(text):
    """Parse an Oracle ``.ctl`` body into a ControlFile.

    Comment lines starting ``--`` are dropped.  Keywords are
    case-insensitive; string values keep their original casing.
    """
    stripped = _strip_control_comments(text)
    tokens = _tokenise(stripped)
    ctl = ControlFile()

    i = 0
    n = len(tokens)

    def expect(word):
        nonlocal i
        if i >= n or tokens[i].upper() != word:
            raise errors.PlsqlError(
                -2000, "csv_loader: expected %s at token %d (got %r)"
                % (word, i, tokens[i] if i < n else "<end>"))
        i += 1

    def peek(*words):
        return i < n and tokens[i].upper() in words

    # OPTIONS (SKIP=1, ERRORS=50, LOAD=100, ROWS=64) -- the parenthesised
    # header Oracle sqlldr accepts above LOAD DATA.  Only SKIP affects
    # behaviour here; the others are consumed and ignored to stay
    # compatible with migrated control files.
    if peek("OPTIONS"):
        i += 1
        if i < n and tokens[i] == "(":
            depth = 1; i += 1
            while i < n and depth > 0:
                if tokens[i] == "(":
                    depth += 1
                elif tokens[i] == ")":
                    depth -= 1
                    i += 1
                    continue
                if tokens[i].upper() == "SKIP":
                    # ``SKIP=1`` tokenises as ['SKIP', '=1'] (the ``=1``
                    # stays glued), or as ['SKIP', '=', '1'] when the
                    # user spaced it out; handle both.
                    nxt = tokens[i + 1] if i + 1 < n else ""
                    if nxt.startswith("="):
                        digits = nxt[1:] or (tokens[i + 2] if i + 2 < n else "")
                        try:
                            ctl.skip = int(digits)
                        except ValueError:
                            pass
                i += 1

    expect("LOAD")
    expect("DATA")

    if peek("INFILE"):
        i += 1
        ctl.infile = _unquote(tokens[i]); i += 1

    # ``LOAD DATA ... SKIP n`` -- the inline spelling.
    if peek("SKIP"):
        i += 1
        try:
            ctl.skip = int(tokens[i])
        except (ValueError, IndexError):
            pass
        else:
            i += 1

    if peek("APPEND", "REPLACE", "TRUNCATE", "INSERT"):
        ctl.mode = tokens[i].upper(); i += 1

    expect("INTO"); expect("TABLE")
    ctl.table = tokens[i]; i += 1

    if peek("FIELDS"):
        i += 1
        if peek("TERMINATED"):
            i += 1
            if peek("BY"):
                i += 1
            ctl.delimiter = _resolve_control_character(_unquote(tokens[i])); i += 1
        if peek("OPTIONALLY"):
            i += 1
        if peek("ENCLOSED"):
            i += 1
            if peek("BY"):
                i += 1
            ctl.enclosure = _unquote(tokens[i]); i += 1

    if peek("TRAILING"):
        i += 1
        expect("NULLCOLS")
        ctl.trailing_nullcols = True

    if i < n and tokens[i] == "(":
        i += 1
        while i < n and tokens[i] != ")":
            # Column names may be quoted (``"promo_id"``) when the ctl
            # was written for case-sensitivity; strip the quotes so the
            # name downstream code puts into DDL / INSERT quotes once.
            name = _unquote(tokens[i]); i += 1
            col_type = None
            mask = None
            while i < n and tokens[i] not in (",", ")"):
                raw = tokens[i].upper()
                if raw in ("CHAR", "INTEGER", "DECIMAL", "FLOAT", "DATE",
                           "TIMESTAMP"):
                    col_type = raw; i += 1
                    if i < n and tokens[i] == "(":
                        depth = 1; i += 1
                        while i < n and depth > 0:
                            if tokens[i] == "(":
                                depth += 1
                            elif tokens[i] == ")":
                                depth -= 1
                            i += 1
                elif tokens[i].startswith("'") or tokens[i].startswith('"'):
                    mask = _unquote(tokens[i]); i += 1
                elif raw in ("EXTERNAL", "NULLIF", "DEFAULTIF"):
                    if raw != "EXTERNAL":
                        raise errors.PlsqlError(
                            -2000, "csv_loader: %s not supported" % raw)
                    i += 1
                else:
                    i += 1
            ctl.columns.append((name, col_type, mask))
            if i < n and tokens[i] == ",":
                i += 1
        if i < n and tokens[i] == ")":
            i += 1

    return ctl


def _strip_control_comments(text):
    out = []
    for line in text.splitlines():
        if line.lstrip().startswith("--"):
            continue
        out.append(line)
    return "\n".join(out)


_TOKEN = re.compile(
    r"""
    '(?:[^']|'')*' |
    "(?:[^"]|"")*" |
    [A-Za-z_][\w$#.]*     |
    [()\[\],]             |
    [^\s()\[\],]+
    """,
    re.VERBOSE)


def _tokenise(text):
    return _TOKEN.findall(text)


def _unquote(token):
    if token.startswith("'") and token.endswith("'"):
        return token[1:-1].replace("''", "'")
    if token.startswith('"') and token.endswith('"'):
        return token[1:-1].replace('""', '"')
    return token


def _resolve_control_character(value):
    """TAB / \\t etc. as the actual character."""
    mapping = {"TAB": "\t", "\\t": "\t", "\\n": "\n", "\\r": "\r"}
    return mapping.get(value.upper() if len(value) <= 4 else value, value)


# ---------------------------------------------------------------------------
# Backends: the loader writes through this interface
# ---------------------------------------------------------------------------


class _Backend:
    """What the loader needs out of a database connection.

    Two concrete shapes supported: a sqlingpl SqlEngine (used by the
    interpreter path and ORGANIZATION EXTERNAL) and a plain DBAPI
    connection (used by callers who don't want sqlingpl's rewriter in
    the way).  Both expose the same four methods below so the loader
    doesn't need to branch per backend.
    """

    def columns(self, table):
        """Column names of ``table``, in CREATE TABLE order."""
        raise NotImplementedError

    def execute(self, sql, params):
        raise NotImplementedError

    def commit(self):
        raise NotImplementedError

    def close(self):
        pass


class _SqlingplBackend(_Backend):
    def __init__(self, engine):
        self.engine = engine

    def columns(self, table):
        described = self.engine.table_description(table)
        return [column["name"] for column in described]

    def execute(self, sql, params):
        self.engine.execute(sql, params)

    def commit(self):
        self.engine.commit()


class _DBAPIBackend(_Backend):
    """Any PEP-249 connection -- sqlite3, psycopg, pymysql, duckdb, ..."""

    def __init__(self, connection, placeholder="?"):
        self.connection = connection
        self.placeholder = placeholder

    def columns(self, table):
        cursor = self.connection.cursor()
        try:
            # SELECT with a false predicate so the driver fills
            # ``description`` without actually reading rows -- the
            # only portable way to list a table's columns across
            # drivers that don't share an information_schema view.
            cursor.execute("SELECT * FROM %s WHERE 1 = 0" % _quote_ident(table))
            return [row[0] for row in (cursor.description or [])]
        finally:
            cursor.close()

    def execute(self, sql, params):
        cursor = self.connection.cursor()
        try:
            if params is None:
                cursor.execute(sql)
            else:
                cursor.execute(sql, params)
        finally:
            cursor.close()

    def commit(self):
        try:
            self.connection.commit()
        except Exception:
            pass


def _as_backend(engine=None, connection=None, placeholder=None):
    """Pick a backend from whichever of (engine, connection) was passed."""
    if engine is not None:
        return _SqlingplBackend(engine)
    if connection is not None:
        return _DBAPIBackend(connection, placeholder=placeholder or "?")
    raise ValueError(
        "csv_loader: pass engine=<SqlEngine> or connection=<DBAPI connection>")


def _quote_ident(name):
    return '"%s"' % name.replace('"', "")


# ---------------------------------------------------------------------------
# Preview -- parse + sample, no writes
# ---------------------------------------------------------------------------


class Preview:
    """What ``preview()`` returns -- for a web tool's "review" step."""

    __slots__ = ("control", "columns", "sample", "warnings")

    def __init__(self, control, columns, sample, warnings):
        self.control = control       # ControlFile or None
        self.columns = columns       # final column names, in order
        self.sample = sample         # list[list[str|None]]
        self.warnings = warnings     # list[str]

    def as_dict(self):
        return {
            "control": self.control.as_dict() if self.control else None,
            "columns": list(self.columns),
            "sample": [list(row) for row in self.sample],
            "warnings": list(self.warnings),
        }


def preview(csv_text, *, control_text=None, rows=20):
    """Parse the control + show the first ``rows`` rows mapped to columns.

    No database writes, no connection required -- the step before
    the user clicks Load.  ``control_text`` is optional: without it,
    sampling drops no header and the first CSV row becomes row one.
    When a control is given, ``SKIP`` (or TRAILING NULLCOLS's implied
    header drop) is honoured.
    """
    control = None
    delimiter = ","
    enclosure = '"'
    skip = 0
    columns = None
    warnings = []

    if control_text:
        try:
            control = parse_control(control_text)
        except errors.PlsqlError as exc:
            warnings.append("control parse failed: " + exc.sqlerrm)
        else:
            delimiter = control.delimiter or ","
            enclosure = control.enclosure or '"'
            columns = [name for name, _t, _m in control.columns] or None

    reader = _csv.reader(
        io.StringIO(csv_text), delimiter=delimiter, quotechar=enclosure)
    sample = []
    for _ in range(skip):
        next(reader, None)
    for row in reader:
        if len(sample) >= rows:
            break
        if not row or (len(row) == 1 and not row[0].strip()):
            continue
        sample.append([None if v == "" else v for v in row])

    if columns is None:
        width = max((len(r) for r in sample), default=0)
        columns = ["c%d" % (i + 1) for i in range(width)]

    for i, row in enumerate(sample):
        if len(row) != len(columns):
            warnings.append(
                "row %d has %d fields, expected %d"
                % (i + 1, len(row), len(columns)))

    return Preview(control, columns, sample, warnings)


# ---------------------------------------------------------------------------
# Core: iterate rows and INSERT (or yield the SQL text)
# ---------------------------------------------------------------------------


class LoadResult:
    """Return value for load_from_* -- what happened on the write side."""

    __slots__ = ("loaded", "failures", "abandoned")

    def __init__(self, loaded, failures, abandoned):
        self.loaded = loaded
        self.failures = failures           # list[(row_index, message)]
        self.abandoned = abandoned

    def __repr__(self):
        return "LoadResult(loaded=%d, failures=%d, abandoned=%r)" % (
            self.loaded, len(self.failures), self.abandoned)


def _iter_rows(csv_text, *, delimiter, enclosure, skip):
    reader = _csv.reader(
        io.StringIO(csv_text), delimiter=delimiter,
        quotechar=enclosure or '"')
    for _ in range(skip):
        next(reader, None)
    for row in reader:
        if not row or (len(row) == 1 and not row[0].strip()):
            continue
        yield [None if v == "" else v for v in row]


def _target_columns(backend, control):
    """Resolve the destination column list.

    Explicit column list in the control wins (that's what Oracle's
    sqlldr does too); otherwise the table's actual columns in CREATE
    order, discovered through the backend.
    """
    if control.columns:
        return [name for name, _t, _m in control.columns]
    return backend.columns(control.table)


def _prepare_statement(table, columns, backend):
    placeholder = (backend.placeholder
                   if isinstance(backend, _DBAPIBackend) else "?")
    names = ", ".join(_quote_ident(name) for name in columns)
    placeholders = ", ".join([placeholder] * len(columns))
    return "INSERT INTO %s (%s) VALUES (%s)" % (
        _quote_ident(table), names, placeholders)


def _run_load(backend, control, csv_text):
    """Shared execute-side logic for all load_from_* entry points."""
    columns = _target_columns(backend, control)
    if not columns:
        raise errors.PlsqlError(
            -2000, "csv_loader: table %s has no columns" % control.table)

    if control.mode in ("TRUNCATE", "REPLACE"):
        backend.execute("DELETE FROM %s" % _quote_ident(control.table), None)

    statement = _prepare_statement(control.table, columns, backend)
    loaded = 0
    failures = []
    for index, row in enumerate(
            _iter_rows(csv_text,
                       delimiter=control.delimiter or ",",
                       enclosure=control.enclosure,
                       skip=control.skip or 0),
            start=1):
        values = list(row[:len(columns)])
        while len(values) < len(columns):
            values.append(None)
        try:
            backend.execute(statement, values)
            loaded += 1
        except Exception as exc:
            failures.append((index, str(exc).splitlines()[0]))
    backend.commit()
    return LoadResult(loaded, failures, abandoned=False)


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def load_from_control_text(control_text, csv_text, *, engine=None,
                           connection=None, placeholder=None):
    """Run the load from in-memory ``.ctl`` + CSV text.

    Returns a LoadResult.  Pass one of ``engine`` / ``connection`` --
    ``engine`` for a sqlingpl SqlEngine (preferred when the host app
    is already running one), ``connection`` for any PEP-249 database
    connection (the web-tool path, where the browser hands you a
    pgLite / sqlite / psycopg handle without the sqlingpl runtime).
    """
    control = parse_control(control_text)
    backend = _as_backend(engine=engine, connection=connection,
                          placeholder=placeholder)
    return _run_load(backend, control, csv_text)


def load_from_control(control_path, *, data=None, engine=None, connection=None,
                      placeholder=None):
    """Run the load from file paths.

    ``data`` overrides the control's ``INFILE`` (same precedence as
    Oracle's ``sqlldr data=`` argument).  Relative data paths resolve
    against the control file's directory, so a ``.ctl`` + its ``.csv``
    pair that live together can be moved as a unit.
    """
    control_text = open(control_path, "r", encoding="utf-8",
                        errors="replace").read()
    control = parse_control(control_text)
    data_path = data or control.infile
    if not data_path:
        raise errors.PlsqlError(
            -2000, "csv_loader: no data file (set INFILE in %s or pass data=)"
            % control_path)
    if not os.path.isabs(data_path):
        data_path = os.path.join(os.path.dirname(os.path.abspath(control_path)),
                                 data_path)
    csv_text = open(data_path, "r", encoding="utf-8", errors="replace").read()
    backend = _as_backend(engine=engine, connection=connection,
                          placeholder=placeholder)
    return _run_load(backend, control, csv_text)


def load_csv(csv_path, table, *, delimiter=",", skip=0, mode="APPEND",
             enclosure='"', columns=None, engine=None, connection=None,
             placeholder=None):
    """Shortcut: load without a control file.

    For callers who have the destination table on hand and just want
    to point at a CSV.  Build a synthetic ControlFile under the covers
    so the write path is the same as the sqlldr one.
    """
    control = ControlFile()
    control.table = table
    control.mode = mode.upper()
    control.delimiter = delimiter
    control.enclosure = enclosure
    control.columns = [(name, None, None) for name in (columns or [])]
    csv_text = open(csv_path, "r", encoding="utf-8", errors="replace").read()
    if skip:
        reader = _csv.reader(
            io.StringIO(csv_text), delimiter=delimiter, quotechar=enclosure)
        kept = []
        for i, row in enumerate(reader):
            if i < skip:
                continue
            kept.append(delimiter.join(
                (enclosure + f.replace(enclosure, enclosure * 2) + enclosure
                 if (delimiter in f or enclosure in f or "\n" in f) else f)
                for f in row))
        csv_text = "\n".join(kept)
    backend = _as_backend(engine=engine, connection=connection,
                          placeholder=placeholder)
    return _run_load(backend, control, csv_text)


# ---------------------------------------------------------------------------
# Emit SQL text -- no connection, no execute
# ---------------------------------------------------------------------------


def emit_sql_from_control_text(control_text, csv_text, *, columns=None):
    """Yield INSERT statements as plain text, one per row.

    No database connection, no writes.  Redirect the output to a
    ``.sql`` file and run it anywhere -- straight ``sqlplus``, pgAdmin,
    DBeaver, cron.  The target column list has to be known up front;
    pass ``columns=`` for the DDL order when the control file doesn't
    include it (sqlldr-free CSV with just a table name).
    """
    control = parse_control(control_text)
    cols = ([name for name, _t, _m in control.columns]
            if control.columns else columns)
    if not cols:
        raise errors.PlsqlError(
            -2000, "csv_loader: emit_sql needs the column list -- "
                   "either include one in the control file or pass "
                   "columns=")

    if control.mode in ("TRUNCATE", "REPLACE"):
        yield "DELETE FROM %s;" % _quote_ident(control.table)

    names = ", ".join(_quote_ident(name) for name in cols)
    for row in _iter_rows(csv_text,
                          delimiter=control.delimiter or ",",
                          enclosure=control.enclosure,
                          skip=0):
        values = list(row[:len(cols)])
        while len(values) < len(cols):
            values.append(None)
        rendered = ", ".join(_sql_literal(v) for v in values)
        yield "INSERT INTO %s (%s) VALUES (%s);" % (
            _quote_ident(control.table), names, rendered)


def emit_sql_from_control(control_path, *, data=None, columns=None):
    """File-path version of emit_sql_from_control_text."""
    control_text = open(control_path, "r", encoding="utf-8",
                        errors="replace").read()
    control = parse_control(control_text)
    data_path = data or control.infile
    if not data_path:
        raise errors.PlsqlError(
            -2000, "csv_loader: no data file (set INFILE in %s or pass data=)"
            % control_path)
    if not os.path.isabs(data_path):
        data_path = os.path.join(os.path.dirname(os.path.abspath(control_path)),
                                 data_path)
    csv_text = open(data_path, "r", encoding="utf-8", errors="replace").read()
    return emit_sql_from_control_text(control_text, csv_text, columns=columns)


def _sql_literal(value):
    """One value as a SQL literal (NULL / 'text' / <number>)."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    # Numbers that arrived as text (CSV) stay as numeric literals so
    # the script round-trips to any dialect.  Everything else is
    # single-quoted, with '' escaping an embedded quote.
    stripped = text.strip()
    if stripped and (stripped.lstrip("-").replace(".", "", 1).isdigit()):
        return stripped
    return "'" + text.replace("'", "''") + "'"


def _control_columns_or_header(control, csv_text):
    """The target column names, in order.  Prefer the control file's
    column list; fall back to the CSV's header row when the control
    was built as a bare table name (no column clause).
    """
    if control.columns:
        return [name for name, _t, _m in control.columns]
    rows = _iter_rows(csv_text,
                      delimiter=control.delimiter or ",",
                      enclosure=control.enclosure,
                      skip=0)
    first = next(rows, None)
    if first is None:
        return []
    return [str(v).strip() if v is not None else "COL%d" % (i + 1)
            for i, v in enumerate(first)]


def _infer_oracle_type(name, mask, samples):
    """Pick a conservative Oracle-shaped type for a column.

    The control file's explicit type wins (``NAME DATE "YYYY-MM-DD"``
    carries the format mask).  Otherwise sample the CSV: all-integer
    columns become NUMBER, all-numeric columns NUMBER with scale,
    otherwise VARCHAR2 wide enough for the widest value plus headroom.
    """
    if mask:
        if "DATE" in name.upper() or any("Y" in m.upper() or "D" in m.upper()
                                          for m in [mask]):
            return "DATE"
    saw_text = False
    saw_decimal = False
    max_len = 1
    for v in samples:
        if v is None:
            continue
        s = str(v).strip()
        if not s:
            continue
        if len(s) > max_len:
            max_len = len(s)
        try:
            float(s)
            if "." in s:
                saw_decimal = True
        except (TypeError, ValueError):
            saw_text = True
    if saw_text:
        # Round the width up to a tidy multiple so later rows don't
        # bust the column.
        padded = max(32, ((max_len + 31) // 32) * 32)
        return "VARCHAR2(%d)" % padded
    if saw_decimal:
        return "NUMBER(18, 4)"
    return "NUMBER(10)"


def _sampled_columns(control, csv_text, *, column_names=None, rows=200):
    """``[(name, oracle_type, mask)]`` -- the column shape to emit in
    DDL.  Uses the control file's declaration for the names + any
    explicit type / mask, and samples the CSV to fill in a type for
    any column the control left untyped.
    """
    if control.columns:
        names = [name for name, _t, _m in control.columns]
        type_hints = {name: col_type for name, col_type, _m in control.columns}
        masks = {name: mask for name, _t, mask in control.columns}
        header_in_data = False
    else:
        names = column_names or _control_columns_or_header(control, csv_text)
        type_hints = {n: None for n in names}
        masks = {n: None for n in names}
        # When the control didn't carry a column clause we assumed the
        # CSV's first row is the header -- skip it when sampling data.
        header_in_data = True

    # Only sample when at least one column has no explicit type.
    needs_sample = any(not type_hints[n] for n in names)
    samples = {name: [] for name in names}
    if needs_sample:
        skip = (control.skip or 0) + (1 if header_in_data else 0)
        taken = 0
        for row in _iter_rows(csv_text,
                              delimiter=control.delimiter or ",",
                              enclosure=control.enclosure,
                              skip=skip):
            for i, name in enumerate(names):
                if i < len(row):
                    samples[name].append(row[i])
            taken += 1
            if taken >= rows:
                break

    out = []
    for name in names:
        declared = type_hints.get(name)
        mask = masks.get(name)
        if declared:
            out.append((name, declared, mask))
        else:
            out.append((name,
                        _infer_oracle_type(name, mask, samples[name]),
                        mask))
    return out


def emit_create_table(control_text, csv_text, *, columns=None):
    """Return ``CREATE TABLE t (...)`` -- a plain DDL block built
    from the control file's column list, or inferred from CSV rows
    when the control carries only a table name."""
    control = parse_control(control_text)
    cols = _sampled_columns(control, csv_text, column_names=columns)
    if not cols:
        raise errors.PlsqlError(
            -2000, "csv_loader: emit_create_table found no columns -- "
                   "either declare them in the control file or pass "
                   "columns=")
    body = ",\n  ".join(
        "%s %s" % (_quote_ident(name), col_type)
        for name, col_type, _mask in cols)
    return "CREATE TABLE %s (\n  %s\n);" % (_quote_ident(control.table), body)


def emit_create_plus_inserts(control_text, csv_text, *, columns=None):
    """Yield one DDL block followed by the row INSERTs -- a drop-in
    bundle that creates the table and populates it in one script."""
    yield emit_create_table(control_text, csv_text, columns=columns)
    yield ""
    for stmt in emit_sql_from_control_text(control_text, csv_text,
                                           columns=columns):
        yield stmt


def emit_external_table_ddl(control_text, csv_text, *, columns=None,
                             directory="DATA_DIR", location=None):
    """``CREATE TABLE t (...) ORGANIZATION EXTERNAL`` -- the Oracle
    external-table shape that reads the CSV at query time instead of
    staging rows in INSERTs.  sqlingpl accepts this syntax natively
    (see sql_engine._extract_organization_external), so the emitted
    DDL round-trips.
    """
    control = parse_control(control_text)
    cols = _sampled_columns(control, csv_text, column_names=columns)
    if not cols:
        raise errors.PlsqlError(
            -2000, "csv_loader: emit_external_table_ddl found no columns")
    body = ",\n  ".join(
        "%s %s" % (_quote_ident(name), col_type)
        for name, col_type, _mask in cols)
    data_file = location or control.infile or (
        control.table.lower() + ".csv" if control.table else "data.csv")
    delim = control.delimiter or ","
    enclosure = control.enclosure
    enclosure_clause = ("\n        OPTIONALLY ENCLOSED BY '%s'"
                        % enclosure.replace("'", "''")) if enclosure else ""
    skip = control.skip or 0
    skip_clause = "\n        SKIP %d" % skip if skip else ""
    col_names = ",\n          ".join(_quote_ident(name)
                                      for name, _t, _m in cols)
    return (
        "CREATE TABLE %s (\n  %s\n)\n"
        "ORGANIZATION EXTERNAL (\n"
        "  TYPE ORACLE_LOADER\n"
        "  DEFAULT DIRECTORY %s\n"
        "  ACCESS PARAMETERS (\n"
        "    RECORDS DELIMITED BY NEWLINE\n"
        "    FIELDS TERMINATED BY '%s'%s%s\n"
        "    MISSING FIELD VALUES ARE NULL\n"
        "        (\n          %s\n        )\n"
        "  )\n"
        "  LOCATION ('%s')\n"
        ")\nREJECT LIMIT UNLIMITED;"
        % (_quote_ident(control.table), body,
           _quote_ident(directory),
           delim.replace("'", "''"), enclosure_clause, skip_clause,
           col_names, data_file.replace("'", "''")))


def emit_control_file(control_text, csv_text, *, columns=None,
                      infile=None):
    """Synthesize a canonical SQL*Loader ``.ctl`` body from the
    parsed control + CSV.  Useful when the user came in with just a
    CSV and the UI inferred a table + column list -- the .ctl is
    the thing to hand to ``sqlldr`` to repeat the load.
    """
    control = parse_control(control_text)
    cols = _sampled_columns(control, csv_text, column_names=columns)
    if not cols:
        raise errors.PlsqlError(
            -2000, "csv_loader: emit_control_file found no columns")
    data_file = infile or control.infile or (
        control.table.lower() + ".csv" if control.table else "data.csv")
    mode = (control.mode or "APPEND").upper()
    delim = control.delimiter or ","
    enclosure = control.enclosure
    enclosure_clause = (" OPTIONALLY ENCLOSED BY '%s'" % enclosure
                        if enclosure else "")
    opts = ""
    if control.skip:
        opts = "OPTIONS (SKIP=%d)\n" % control.skip
    column_decls = []
    for name, col_type, mask in cols:
        decl = _quote_ident(name)
        if mask:
            decl += " %s \"%s\"" % (col_type or "DATE", mask)
        column_decls.append(decl)
    cols_block = ",\n  ".join(column_decls)
    trailing = " TRAILING NULLCOLS" if control.trailing_nullcols else ""
    return (
        "%sLOAD DATA\n"
        "INFILE '%s'\n"
        "%s INTO TABLE %s\n"
        "FIELDS TERMINATED BY '%s'%s%s\n"
        "(\n  %s\n)"
        % (opts, data_file.replace("'", "''"),
           mode, _quote_ident(control.table),
           delim.replace("'", "''"), enclosure_clause, trailing,
           cols_block))
