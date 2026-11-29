"""``LOAD`` / ``IMPORT`` -- bulk import of a file into a table.

    LOAD 'employees.csv' INTO emp
    IMPORT 'orders.json' INTO orders NEW
    LOAD 'data.txt' INTO emp FORMAT CSV TERMINATOR \';\' SKIP 1 TRUNCATE

File first, then ``INTO``, then the table: the reading order follows the data,
and ``INTO`` already means "destination" everywhere else in PL/SQL.  The older
``LOAD <table> <file>`` spelling is still accepted.

The format is taken from the file extension and overridden with ``FORMAT``.
Values are converted to the target column's type and inserted in batches inside
the current transaction, so a ``ROLLBACK`` undoes the whole load.

**Nested data is not decomposed.**  For JSON and XML, top-level scalars become
columns and anything nested is stored as JSON text.  Both engines can shred
that with SQL, and ``->>`` reads identically on each::

    SELECT id, address->>'$.city' FROM people;

which is more flexible than any fixed normalisation this could impose.
(``json_extract`` exists on both but differs: DuckDB returns the JSON value,
SQLite the bare scalar.)  ``NORMALIZE`` is reserved for the day that changes.

Bad rows do not stop the load.  Each failure is counted and reported with its
line number, up to ``ERRORS``, because the common case is a handful of dud
rows in an otherwise good file and aborting on the first one means finding
them one run at a time.
"""

from __future__ import annotations

import csv
import datetime
import json
import os
import re
import xml.etree.ElementTree as ElementTree
from decimal import Decimal, InvalidOperation

from . import errors, formats

# Option -> whether it takes a following value.
OPTIONS = {
    "FORMAT": True, "NEW": False, "CREATE": False, "TRUNCATE": False,
    "APPEND": False, "SKIP": True, "SKIP_ROWS": True, "TERMINATOR": True,
    "DELIMITER": True, "ENCLOSURE": True, "ENCLOSURES": True,
    "ROW_LIMIT": True, "BATCH_SIZE": True, "DATE_FORMAT": True,
    "ERRORS": True, "ENCODING": True, "RECORD": True, "NORMALIZE": False,
}

FORMATS = ("CSV", "DELIMITED", "JSON", "JSONL", "PARQUET", "XML")

# Which options mean anything for which format.  An option that does not apply
# is rejected rather than ignored, so a misunderstanding surfaces at once.
_FORMAT_ONLY = {
    "SKIP": ("CSV", "DELIMITED"), "SKIP_ROWS": ("CSV", "DELIMITED"),
    "TERMINATOR": ("CSV", "DELIMITED"), "DELIMITER": ("CSV", "DELIMITED"),
    "ENCLOSURE": ("CSV", "DELIMITED"), "ENCLOSURES": ("CSV", "DELIMITED"),
    "RECORD": ("XML",),
    "ENCODING": ("CSV", "DELIMITED", "JSON", "JSONL", "XML"),
}

# Extension -> format, when FORMAT is not given.
_BY_EXTENSION = {
    ".csv": "CSV", ".tsv": "CSV", ".txt": "CSV", ".dat": "CSV",
    ".json": "JSON", ".jsonl": "JSONL", ".ndjson": "JSONL", ".xml": "XML",
    ".parquet": "PARQUET", ".pq": "PARQUET",
}

# Formats that are not text.  Reading one as text raises UnicodeDecodeError
# deep in a codec, which is no way to tell someone they named the wrong file.
_BINARY_FORMATS = ("PARQUET",)

DEFAULT_BATCH = 500
DEFAULT_ERROR_LIMIT = 50
# Rows sampled to infer column types when creating the table with NEW.
SAMPLE_ROWS = 200


class LoadOptions:
    __slots__ = ("create", "truncate", "skip", "delimiter", "enclosure",
                 "row_limit", "batch_size", "date_format", "error_limit",
                 "encoding", "format", "record", "given")

    def __init__(self):
        self.format = None             # None means infer from the extension
        self.record = None             # XML: the element that marks one row
        self.given = set()             # option names the user actually wrote
        self.create = False
        self.truncate = False
        self.skip = 0
        self.delimiter = None          # None means sniff it
        self.enclosure = '"'
        self.row_limit = None
        self.batch_size = DEFAULT_BATCH
        self.date_format = None
        self.error_limit = DEFAULT_ERROR_LIMIT
        self.encoding = "utf-8"


def parse_options(words):
    options = LoadOptions()
    index = 0
    while index < len(words):
        word = words[index].upper()
        if word not in OPTIONS:
            raise errors.PlsqlError(
                -2000, "unknown LOAD option %r (expected one of %s)"
                % (words[index], ", ".join(sorted(OPTIONS))))
        options.given.add(word)
        takes_value = OPTIONS[word]
        value = None
        if takes_value:
            if index + 1 >= len(words):
                raise errors.PlsqlError(-2000, "LOAD %s needs a value" % word)
            value = words[index + 1].strip("'\"")
            index += 1
        index += 1

        if word == "FORMAT":
            options.format = value.upper()
            if options.format not in FORMATS:
                raise errors.PlsqlError(
                    -2000, "LOAD FORMAT expects one of %s, not %r"
                    % (", ".join(FORMATS), value))
        elif word == "RECORD":
            options.record = value
        elif word == "NORMALIZE":
            raise errors.PlsqlError(
                -2000, "LOAD ... NORMALIZE is reserved but not implemented; "
                       "nested values load as JSON text, which \"->>\" can "
                       "shred on either engine")
        elif word in ("NEW", "CREATE"):
            options.create = True
        elif word == "TRUNCATE":
            options.truncate = True
        elif word == "APPEND":
            options.truncate = False
        elif word in ("SKIP", "SKIP_ROWS"):
            options.skip = _whole_number(word, value)
        elif word in ("TERMINATOR", "DELIMITER"):
            options.delimiter = _control_character(value)
        elif word in ("ENCLOSURE", "ENCLOSURES"):
            options.enclosure = value
        elif word == "ROW_LIMIT":
            options.row_limit = _whole_number(word, value)
        elif word == "BATCH_SIZE":
            options.batch_size = max(1, _whole_number(word, value))
        elif word == "DATE_FORMAT":
            options.date_format = value
        elif word == "ERRORS":
            options.error_limit = _whole_number(word, value)
        elif word == "ENCODING":
            options.encoding = value
    return options


def resolve_format(path, options):
    """Decide the format, and reject options that do not apply to it."""
    chosen = options.format
    if chosen is None:
        chosen = _BY_EXTENSION.get(os.path.splitext(path)[1].lower(), "CSV")
    for name in options.given:
        applies = _FORMAT_ONLY.get(name)
        if applies is not None and chosen not in applies:
            raise errors.PlsqlError(
                -2000, "LOAD %s applies to FORMAT %s, not %s"
                % (name, "/".join(applies), chosen))
    return chosen


def _whole_number(option, value):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise errors.PlsqlError(
            -2000, "LOAD %s expects a number, not %r" % (option, value)) from None


def _control_character(value):
    """Allow \\t and the like to be written as an escape."""
    return {"\\t": "\t", "TAB": "\t", "\\n": "\n"}.get(value, value)


# ---------------------------------------------------------------------------
# The load itself
# ---------------------------------------------------------------------------

def load(interpreter, table, path, words=()):
    options = parse_options(list(words))
    full = path if os.path.isabs(path) else os.path.join(interpreter.script_dir,
                                                         path)
    if not os.path.exists(full):
        raise errors.PlsqlError(-29283, "cannot open file %r" % path)

    chosen = resolve_format(full, options)
    try:
        header, rows, unit = _READERS[chosen](full, options)
    except UnicodeDecodeError:
        # Almost always a binary file that fell through to a text reader --
        # an unknown extension defaults to CSV.  Say so, rather than letting a
        # codec error out of a routine the caller never asked about.
        raise errors.PlsqlError(
            -2000, "%r is not %s text. If it is a binary format, name it -- "
                   "FORMAT PARQUET -- or set ENCODING if it is text in another "
                   "encoding." % (os.path.basename(path), chosen)) from None
    if not header:
        raise errors.PlsqlError(-2000, "%r has no columns to load" % path)

    engine = interpreter.engine
    if options.create:
        _create_table(interpreter, table, header, rows)
    elif engine.object_kind(table) is None:
        raise errors.PlsqlError(
            -942, "table or view %s does not exist (use NEW to create it)"
            % table.upper())

    columns = _match_columns(engine, table, header)
    if options.truncate:
        engine.execute("DELETE FROM %s" % _quote(table))
        engine.invalidate_schema_cache()

    loaded, failures, abandoned = _insert(interpreter, table, columns, rows,
                                          options)
    _ = unit

    interpreter.report("%d row%s loaded." % (loaded, "" if loaded == 1 else "s"))
    if failures:
        interpreter.report("%d row%s rejected:"
                           % (len(failures), "" if len(failures) == 1 else "s"))
        shown = failures[:options.error_limit]
        for line, message in shown:
            interpreter.report("  %s %d: %s" % (unit, line, message))
        if len(failures) > len(shown):
            interpreter.report("  ... and %d more" % (len(failures) - len(shown)))
    if abandoned:
        interpreter.report("Load abandoned after %d errors (ERRORS %d)."
                           % (len(failures), options.error_limit))
    return loaded


def _read_delimited(path, options):
    """Return (header, rows, unit).  Rows carry the line they came from."""
    with open(path, "r", newline="", encoding=options.encoding) as handle:
        delimiter = options.delimiter
        if delimiter is None:
            sample = handle.read(8192)
            handle.seek(0)
            try:
                delimiter = csv.Sniffer().sniff(sample, ",;\t|").delimiter
            except csv.Error:
                delimiter = ","

        for _ in range(options.skip):
            handle.readline()

        reader = csv.reader(handle, delimiter=delimiter,
                            quotechar=options.enclosure or '"')
        try:
            header = next(reader)
        except StopIteration:
            return [], []

        rows = []
        for row in reader:
            if options.row_limit is not None and len(rows) >= options.row_limit:
                break
            if not row or (len(row) == 1 and not row[0].strip()):
                continue                       # a blank line is not a row
            rows.append((reader.line_num, row))
        return [h.strip() for h in header], rows, "line"


def _read_json(path, options):
    """A JSON array of objects becomes rows; a single object becomes one row."""
    with open(path, "r", encoding=options.encoding) as handle:
        try:
            document = json.load(handle)
        except ValueError as exc:
            raise errors.PlsqlError(-2000, "%r is not valid JSON: %s"
                                    % (os.path.basename(path), exc)) from None
    return _records_to_rows(_json_records(document, path), options)


def _json_records(document, path):
    if isinstance(document, list):
        return document
    if isinstance(document, dict):
        # A wrapper object with a single array inside is the common shape of
        # an API response, so look through it before giving up.
        arrays = [v for v in document.values() if isinstance(v, list)]
        if len(arrays) == 1 and all(isinstance(i, dict) for i in arrays[0]):
            return arrays[0]
        return [document]
    raise errors.PlsqlError(
        -2000, "%r must hold an object or an array of objects"
        % os.path.basename(path))


def _read_jsonl(path, options):
    """One JSON object per line."""
    records = []
    with open(path, "r", encoding=options.encoding) as handle:
        for number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except ValueError as exc:
                raise errors.PlsqlError(
                    -2000, "line %d of %r is not valid JSON: %s"
                    % (number, os.path.basename(path), exc)) from None
    return _records_to_rows(records, options)


def _read_xml(path, options):
    """Repeating elements become rows; their children and attributes columns."""
    try:
        root = ElementTree.parse(path).getroot()
    except ElementTree.ParseError as exc:
        raise errors.PlsqlError(-2000, "%r is not valid XML: %s"
                                % (os.path.basename(path), exc)) from None

    tag = options.record
    if tag is None:
        # Whichever child tag repeats most is the record; that is what a
        # document listing rows looks like.
        counts = {}
        for child in root:
            counts[child.tag] = counts.get(child.tag, 0) + 1
        if not counts:
            return [], [], "record"
        tag = max(counts, key=counts.get)

    records = [_element_to_record(element)
               for element in root.iter(tag) if element is not root]
    return _records_to_rows(records, options, unit="record")


def _element_to_record(element):
    """One XML element as a flat mapping, nesting serialised to JSON text."""
    record = dict(element.attrib)
    for child in element:
        if len(child):
            record[child.tag] = json.dumps(_element_to_nested(child))
        else:
            record[child.tag] = (child.text or "").strip()
    if not record and element.text:
        record["value"] = element.text.strip()
    return record


def _element_to_nested(element):
    nested = dict(element.attrib)
    for child in element:
        value = _element_to_nested(child) if len(child) else (child.text or "").strip()
        if child.tag in nested:
            existing = nested[child.tag]
            nested[child.tag] = (existing if isinstance(existing, list)
                                 else [existing]) + [value]
        else:
            nested[child.tag] = value
    return nested


def _records_to_rows(records, options, unit="record"):
    """Turn mappings into (header, rows), flattening nested values to JSON.

    Columns are the union of every record's keys, in order of first
    appearance, so a record that omits a key simply loads NULL there.
    """
    header = []
    seen = set()
    for record in records:
        if not isinstance(record, dict):
            raise errors.PlsqlError(
                -2000, "expected objects to load, found a %s"
                % type(record).__name__)
        for key in record:
            if key not in seen:
                seen.add(key)
                header.append(key)

    rows = []
    for position, record in enumerate(records, start=1):
        if options.row_limit is not None and len(rows) >= options.row_limit:
            break
        rows.append((position, [_flatten(record.get(name)) for name in header]))
    return header, rows, unit


def _flatten(value):
    """A field as text.  Nested structures are kept as JSON rather than lost."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def _read_parquet(path, options):
    """Columnar and already typed, so DuckDB does the reading.

    DuckDB is the only Parquet reader here, and it is used whichever engine
    the load is going *into*: a SQLite session can still take a Parquet file,
    as long as duckdb is installed.  That keeps LOAD the portable route it is
    meant to be -- unlike querying the file in place, which only DuckDB can do.
    """
    try:
        import duckdb
    except ImportError:
        raise errors.PlsqlError(
            -2000, "reading Parquet needs the duckdb package "
                   '(pip install "sqlingpl[duckdb]")') from None
    try:
        cursor = duckdb.connect().execute("SELECT * FROM read_parquet(?)",
                                          [path])
    except Exception as exc:
        raise errors.PlsqlError(
            -2000, "cannot read %r as Parquet: %s"
            % (os.path.basename(path), str(exc).splitlines()[0])) from None
    header = [description[0] for description in cursor.description]
    rows = []
    for position, row in enumerate(cursor.fetchall(), start=1):
        if options.row_limit is not None and len(rows) >= options.row_limit:
            break
        rows.append((position, [_parquet_value(value) for value in row]))
    return header, rows, "row"


def _parquet_value(value):
    """One Parquet value, as the rest of the loader expects to see it.

    Every other reader hands over text, and what follows -- type inference,
    the per-column converters -- is written for text.  Parquet is the one
    typed source, and its dates and decimals happen to be types neither
    driver will bind directly anyway, so they cross over as text and are
    parsed back into the target column's type like any other field.  Nested
    values become JSON, which is what JSON and XML loads already do.
    """
    if value is None or isinstance(value, (bytes, bytearray)):
        return value
    if isinstance(value, bool):
        return "1" if value else "0"        # before int: bool is an int
    if isinstance(value, (list, tuple, dict)):
        return _flatten(value)
    if isinstance(value, datetime.datetime):
        return value.isoformat(" ")         # a "T" separator will not parse
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return str(value)


_READERS = {
    "CSV": _read_delimited,
    "DELIMITED": _read_delimited,
    "JSON": _read_json,
    "JSONL": _read_jsonl,
    "PARQUET": _read_parquet,
    "XML": _read_xml,
}


def _match_columns(engine, table, header):
    """Map each header name onto a real column, or say which one is wrong."""
    described = engine.table_description(table)
    actual = {column["name"].upper(): column for column in described}
    matched = []
    for name in header:
        # NEW rewrites "first name" to "first_name" when creating the table,
        # so the raw header has to resolve through the same transformation.
        column = actual.get(name.upper()) or actual.get(_column_name(name).upper())
        if column is None:
            raise errors.PlsqlError(
                -904, 'invalid identifier: %s has no column "%s"'
                % (table.upper(), name))
        matched.append(column)
    return matched


def _insert(interpreter, table, columns, rows, options):
    engine = interpreter.engine
    names = ",".join(_quote(column["name"]) for column in columns)
    placeholders = ",".join("?" for _ in columns)
    statement = "INSERT INTO %s (%s) VALUES (%s)" % (
        _quote(table), names, placeholders)

    converters = [_converter_for(column, options) for column in columns]
    loaded = 0
    failures = []
    abandoned = False
    batch = []
    batch_lines = []

    def flush():
        nonlocal loaded
        if not batch:
            return
        try:
            engine.execute_many(statement, batch)
            loaded += len(batch)
        except errors.PlsqlError:
            # One bad row fails the whole batch, so retry singly to find it and
            # keep the rest -- a batch is an optimisation, not a unit of work.
            for line, values in zip(batch_lines, batch):
                try:
                    engine.execute(statement, values)
                    loaded += 1
                except errors.PlsqlError as exc:
                    failures.append((line, exc.sqlerrm))
        batch.clear()
        batch_lines.clear()

    for line, row in rows:
        if len(failures) > options.error_limit:
            abandoned = True
            break
        if len(row) != len(columns):
            failures.append(
                (line, "expected %d values, found %d" % (len(columns), len(row))))
            continue
        try:
            values = [convert(value) for convert, value in zip(converters, row)]
        except errors.PlsqlError as exc:
            failures.append((line, exc.sqlerrm))
            continue
        batch.append([interpreter.to_db_param(v) for v in values])
        batch_lines.append(line)
        if len(batch) >= options.batch_size:
            flush()
    flush()
    engine.invalidate_schema_cache()
    return loaded, failures, abandoned


# ---------------------------------------------------------------------------
# Value conversion
# ---------------------------------------------------------------------------

_INTEGER_TYPES = ("INT", "SERIAL", "HUGEINT")
_NUMBER_TYPES = ("NUM", "DEC", "FLOAT", "REAL", "DOUBLE")
_DATE_TYPES = ("DATE", "TIME")


def _converter_for(column, options):
    """A function turning one field of text into the column's type."""
    declared = (column["type"] or "").upper()

    def to_null_or(convert):
        def convert_field(text):
            text = text.strip()
            # An empty field is NULL, not an empty string -- the same rule
            # PL/SQL applies to VARCHAR2 everywhere else.
            return None if text == "" else convert(text)
        return convert_field

    if any(kind in declared for kind in _INTEGER_TYPES):
        return to_null_or(_to_integer)
    if any(kind in declared for kind in _NUMBER_TYPES):
        return to_null_or(_to_number)
    if any(declared.startswith(kind) for kind in _DATE_TYPES):
        return to_null_or(lambda text: _to_date(text, options.date_format))
    return to_null_or(lambda text: text)


def _to_integer(text):
    try:
        return int(Decimal(text))
    except (InvalidOperation, ValueError):
        raise errors.invalid_number(repr(text)) from None


def _to_number(text):
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation:
        raise errors.invalid_number(repr(text)) from None


def _to_date(text, mask):
    value = formats.parse_date(text, mask)
    if value is None:
        raise errors.PlsqlError(
            -1861, "literal does not match format string (%r)" % text)
    return value


# ---------------------------------------------------------------------------
# NEW: create the table from the file
# ---------------------------------------------------------------------------

def _create_table(interpreter, table, header, rows):
    """Create the target table, inferring each column's type from the data."""
    sample = [row for _line, row in rows[:SAMPLE_ROWS]]
    definitions = []
    for index, name in enumerate(header):
        values = [text for text in
                  (_sample_text(row[index]) for row in sample
                   if index < len(row)) if text]
        definitions.append("%s %s" % (_quote(_column_name(name)),
                                      _infer_type(values)))
    interpreter.engine.execute("CREATE TABLE %s (%s)"
                               % (_quote(table), ", ".join(definitions)))
    interpreter.engine.invalidate_schema_cache()


def _sample_text(value):
    """A sample value as text, whatever the reader produced."""
    return "" if value is None else str(value).strip()


def _column_name(name):
    """A header turned into something usable as a column name."""
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", name.strip())
    if not cleaned or cleaned[0].isdigit():
        cleaned = "C_" + cleaned
    return cleaned


def _infer_type(values):
    if not values:
        return "VARCHAR2(100)"
    if all(_looks_integer(v) for v in values):
        return "INTEGER"
    if all(_looks_number(v) for v in values):
        return "NUMBER"
    if all(formats.parse_date(v, None) is not None for v in values):
        return "DATE"
    width = max(len(v) for v in values)
    # Leave room for longer values than the sample happened to contain.
    return "VARCHAR2(%d)" % max(20, min(4000, width * 2))


def _looks_integer(text):
    try:
        return Decimal(text) == Decimal(text).to_integral_value()
    except InvalidOperation:
        return False


def _looks_number(text):
    try:
        Decimal(text.replace(",", ""))
        return True
    except InvalidOperation:
        return False


def _quote(identifier):
    return '"%s"' % str(identifier).replace('"', "")
