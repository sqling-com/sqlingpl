"""Cursor runtime: explicit cursors, cursor variables, and the implicit cursor.

Attribute semantics follow Oracle exactly, including the parts people trip over:

* ``%FOUND`` and ``%NOTFOUND`` are **NULL** between OPEN and the first FETCH,
  not FALSE.  Loops written as ``EXIT WHEN c%NOTFOUND`` depend on this.
* ``%ROWCOUNT`` is the number of rows fetched **so far**, not the query's total.
* Any attribute other than ``%ISOPEN`` on a closed cursor raises
  INVALID_CURSOR.
* For the implicit ``SQL`` cursor, ``%FOUND`` reflects the last DML statement
  and is NULL before any statement has run.
"""

from __future__ import annotations

from decimal import Decimal

from . import errors
from .types import (
    AnyType, AssocArray, CollectionType, IntegerType, NumberType, RecordType,
    RecordValue,
)


class CursorValue:
    """An open or closed cursor.

    Rows arrive from ``SqlEngine.open_cursor`` as an iterator, so a cursor FOR
    loop over a large table streams rather than materialising.

    A cursor opened on a ``SELECT ... FOR UPDATE`` carries two extras:
    ``base_table`` names the table its rows came from (so a later
    ``UPDATE t ... WHERE CURRENT OF c`` can be verified against it) and
    ``_rowid_index`` is the position of the engine's row identifier
    (``rowid`` on SQLite and DuckDB, nothing on Postgres) in each raw
    row, so the fetched identifier can be used to rewrite the WHERE
    CURRENT OF.  Both are None on a cursor that was not opened FOR
    UPDATE.  The user-visible row (what the caller sees from ``fetch``,
    what ``columns`` lists, what ``row_type`` describes) does not
    include the identifier -- it is stripped on the way out so the
    record the user sees matches the SELECT list they wrote.
    """

    __slots__ = ("name", "definition", "is_open", "columns", "_rows",
                 "rowcount", "found", "row_type", "sql", "_exhausted",
                 "base_table", "rowid_column", "_rowid_index",
                 "_rowid_width", "_current_rowid")

    def __init__(self, name, definition=None):
        self.name = name
        self.definition = definition
        self.is_open = False
        self.columns = []
        self._rows = None
        self.rowcount = 0
        self.found = None          # None until the first fetch
        self.row_type = None
        self.sql = None
        self._exhausted = False
        self.base_table = None
        self.rowid_column = None   # the engine's row identifier (``rowid``, ...)
        self._rowid_index = None
        self._rowid_width = 1      # columns from _rowid_index on: a primary key's
        self._current_rowid = None

    # -- lifecycle ------------------------------------------------------

    def open(self, columns, rows, sql=None, line=None,
             base_table=None, rowid_column=None, rowid_index=None,
             rowid_width=1):
        if self.is_open:
            raise errors.predefined("CURSOR_ALREADY_OPEN", line=line)
        self.columns = list(columns)
        self._rows = rows
        self.rowcount = 0
        self.found = None
        self._exhausted = False
        self.is_open = True
        self.sql = sql
        self.row_type = make_row_type(self.name, self.columns)
        self.base_table = base_table
        self.rowid_column = rowid_column
        self._rowid_index = rowid_index
        self._rowid_width = rowid_width
        self._current_rowid = None

    def fetch(self, line=None):
        """Return the next row as a tuple, or None when the cursor is dry.

        A FOR UPDATE cursor's raw row carries one extra column -- the
        engine's rowid -- so the fetched tuple is sliced to the user's
        select list on the way out and the rowid is stashed for
        ``current_rowid``.  Without the slice, the caller's %ROWTYPE
        record would have a trailing field it did not ask for.
        """
        if not self.is_open:
            raise errors.predefined("INVALID_CURSOR", line=line)
        try:
            row = next(self._rows)
        except StopIteration:
            self.found = False
            self._exhausted = True
            self._current_rowid = None
            return None
        self.rowcount += 1
        self.found = True
        if self._rowid_index is not None:
            # Where the engine has no rowid, a FOR UPDATE cursor carries the
            # row's primary key instead: several columns, kept as a tuple.
            at, width = self._rowid_index, self._rowid_width
            self._current_rowid = row[at] if width == 1 else tuple(row[at:at + width])
            row = tuple(row[:at]) + tuple(row[at + width:])
        return row

    @property
    def current_rowid(self):
        """The rowid of the row the cursor is parked on, or None.

        None before the first FETCH, after the cursor is dry, and on
        every cursor that was not opened FOR UPDATE on an engine that
        exposes a row identifier.
        """
        return self._current_rowid

    def close(self, line=None):
        if not self.is_open:
            raise errors.predefined("INVALID_CURSOR", line=line)
        self.is_open = False
        self._rows = None

    # -- attributes -----------------------------------------------------

    def attribute(self, name, line=None):
        name = name.upper()
        if name == "ISOPEN":
            return self.is_open
        if not self.is_open:
            raise errors.predefined("INVALID_CURSOR", line=line)
        if name == "FOUND":
            return self.found
        if name == "NOTFOUND":
            return None if self.found is None else not self.found
        if name == "ROWCOUNT":
            return Decimal(self.rowcount)
        raise errors.PlsqlError(
            -6550, "unsupported cursor attribute %%%s" % name, line=line)

    def to_record(self, row):
        """Wrap a fetched tuple in a RecordValue shaped like the select list.

        Each value is coerced to its field's type on the way in. Left as the
        database returned it, a DATE column fetched through a cursor stayed
        the text SQLite stores it as, so TO_CHAR on a cursor-loop record
        returned the raw timestamp and date arithmetic on one was wrong --
        quietly, since a string concatenates as happily as a date.

        A value the field cannot hold is kept as it came: the database
        accepted the row, and failing the fetch would be the worse answer.
        """
        record = RecordValue(self.row_type)
        values = []
        for index, field in enumerate(self.row_type.fields):
            value = row[index] if index < len(row) else None
            try:
                values.append(field[1].coerce(value))
            except errors.PlsqlError:
                values.append(value)
        record.values = values
        return record

    def __repr__(self):
        return "CursorValue(%s, open=%s, rowcount=%d)" % (
            self.name, self.is_open, self.rowcount)


class ImplicitCursor:
    """The ``SQL`` cursor: attributes of the most recent DML or SELECT INTO."""

    __slots__ = ("rowcount", "has_run", "bulk_rowcounts", "bulk_exceptions")

    # Everything Oracle offers on the implicit cursor.  Listing them lets a
    # typo be reported rather than silently returning zero.
    ATTRIBUTES = {"FOUND", "NOTFOUND", "ROWCOUNT", "ISOPEN", "BULK_ROWCOUNT",
                  "BULK_EXCEPTIONS"}

    def __init__(self):
        self.rowcount = 0
        self.has_run = False
        self.bulk_rowcounts = None
        self.bulk_exceptions = []

    def record(self, rowcount, per_iteration=None, exceptions=None):
        """Note what the last statement did.

        ``per_iteration`` is the list of row counts from a FORALL, one per
        iteration, which is what SQL%BULK_ROWCOUNT reports.
        """
        self.rowcount = rowcount
        self.has_run = True
        self.bulk_rowcounts = per_iteration
        # A statement with no SAVE EXCEPTIONS clears the list, so a stale one
        # from an earlier FORALL cannot be read as belonging to this statement.
        self.bulk_exceptions = list(exceptions or [])

    def attribute(self, name, line=None):
        name = name.upper()
        if name not in self.ATTRIBUTES:
            raise errors.PlsqlError(
                -6550, "unsupported cursor attribute SQL%%%s" % name, line=line)
        if name == "BULK_EXCEPTIONS":
            return self._bulk_exceptions()
        if name == "BULK_ROWCOUNT":
            return self._bulk_rowcount()
        if name == "ISOPEN":
            return False                # the implicit cursor is never "open"
        if not self.has_run:
            # Before any statement: FOUND/NOTFOUND are NULL, ROWCOUNT is 0.
            return None if name in ("FOUND", "NOTFOUND") else Decimal(0)
        if name == "FOUND":
            return self.rowcount > 0
        if name == "NOTFOUND":
            return self.rowcount == 0
        return Decimal(self.rowcount)

    def _bulk_exceptions(self):
        """Errors saved by FORALL ... SAVE EXCEPTIONS, as an indexed collection.

        Each element is a record of ERROR_INDEX (which iteration failed) and
        ERROR_CODE (the error number, positive as Oracle reports it).
        """
        collection_type = CollectionType(
            "SQL%BULK_EXCEPTIONS", "ASSOC", AnyType(),
            IntegerType("PLS_INTEGER"))
        collection = AssocArray(collection_type)
        for position, (iteration, code) in enumerate(self.bulk_exceptions,
                                                     start=1):
            record = RecordValue(BULK_EXCEPTION_TYPE)
            record.values = [Decimal(iteration), Decimal(abs(code))]
            collection.data[position] = record
        return collection

    def _bulk_rowcount(self):
        """An indexed collection: SQL%BULK_ROWCOUNT(i) is iteration i's count.

        Oracle exposes this as an associative array, so ``.COUNT``, ``.FIRST``
        and the rest work on it too.  After a non-FORALL statement it holds the
        single row count at index 1, which is what Oracle reports.
        """
        counts = self.bulk_rowcounts
        if counts is None:
            counts = [self.rowcount] if self.has_run else []
        element = CollectionType("SQL%BULK_ROWCOUNT", "ASSOC",
                                 NumberType(), IntegerType("PLS_INTEGER"))
        collection = AssocArray(element)
        for index, count in enumerate(counts, start=1):
            collection.set(index, Decimal(count))
        return collection


# The record SQL%BULK_EXCEPTIONS(i) yields.  ERROR_CODE is positive -- Oracle
# reports the absolute value, so scripts write SQLERRM(-error_code).
BULK_EXCEPTION_TYPE = RecordType("SQL%BULK_EXCEPTIONS_RECORD", [
    ("ERROR_INDEX", NumberType(), None),
    ("ERROR_CODE", NumberType(), None),
])


def make_row_type(name, columns):
    """Build the RECORD type a cursor's rows are delivered as.

    Column types are left unconstrained: the database already applied its own
    typing, and re-deriving a PL/SQL type from a driver's loose type names would
    reject values the query legitimately produced.
    """
    fields = []
    seen = {}
    for column in columns:
        label = column or "COLUMN"
        # Duplicate select-list labels get suffixed so both stay reachable.
        key = label.upper()
        if key in seen:
            seen[key] += 1
            label = "%s_%d" % (label, seen[key])
        else:
            seen[key] = 0
        fields.append((label, AnyType(), None))
    return RecordType("%s%%ROWTYPE" % name, fields)
