"""Result-set renderers behind ``SET SQLFORMAT``.

Each renderer takes the same shape -- columns, rows, a stream, and the current
settings -- so adding a format means adding a function and a name, not touching
the interpreter.

The point of the feature is that it turns ``SPOOL`` into an export tool:

    SET SQLFORMAT CSV
    SET FEEDBACK OFF
    SPOOL employees.csv
    SELECT * FROM emp;
    SPOOL OFF

Values are rendered through ``to_display`` so NUMBER comes out as Oracle would
write it rather than as a Decimal repr -- except in JSON, where a number has to
stay a number rather than become a quoted string.
"""

from __future__ import annotations

import datetime
import json
import re
from decimal import Decimal

from .types import is_number, to_display

# Recognised SQLFORMAT names.  "default" is the bordered grid; the rest are
# machine-readable or plain-text alternatives.
FORMATS = (
    "default", "ansiconsole", "text", "csv", "delimited", "fixed", "loader",
    "insert", "json", "json-formatted", "xml", "html",
)

_XML_NAME = re.compile(r"[^A-Za-z0-9_.-]")


def render(name, columns, rows, stream, settings, table=None, args=()):
    """Write a result set in the named format."""
    renderer = _RENDERERS.get(name, _render_default)
    renderer(columns, rows, stream, settings, table=table, args=args)


# ---------------------------------------------------------------------------
# Value conversion
# ---------------------------------------------------------------------------

def _text(value, settings):
    """A value as display text, honouring SET NULL."""
    return settings.null if value is None else to_display(value)


def _json_value(value):
    """Keep numbers numeric and dates ISO-formatted; everything else is text."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        # float() would reintroduce binary error the Decimal model avoids, so
        # integral values go out as int and the rest as a JSON number via str.
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, int):
        return value
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat(" " if isinstance(value, datetime.datetime) else "")
    return to_display(value)


def _sql_literal(value):
    """A value as it would be written inside an INSERT statement."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if is_number(value):
        return to_display(value)
    if isinstance(value, (datetime.datetime, datetime.date)):
        return "TO_DATE('%s','YYYY-MM-DD HH24:MI:SS')" % (
            value.strftime("%Y-%m-%d %H:%M:%S")
            if isinstance(value, datetime.datetime)
            else value.strftime("%Y-%m-%d 00:00:00"))
    return "'%s'" % to_display(value).replace("'", "''")


def _quote(text, quote='"'):
    """Quote a field, doubling any embedded quote character."""
    return quote + text.replace(quote, quote * 2) + quote


def _needs_quoting(text, delimiter):
    return any(ch in text for ch in (delimiter, '"', "\n", "\r"))


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------

def _render_default(columns, rows, stream, settings, table=None, args=()):
    """The bordered grid: the interpreter's own layout, used when no other
    format is selected.  Implemented in the interpreter because it also has to
    handle PAGESIZE heading repetition; this is only the dispatch entry."""
    from .interpreter import render_bordered_grid
    render_bordered_grid(columns, rows, stream, settings)


def _render_text(columns, rows, stream, settings, table=None, args=()):
    """SQL*Plus's own layout: headings underlined with dashes, no box."""
    body = [[_text(v, settings) for v in row] for row in rows]
    widths = [len(str(c)) for c in columns]
    for row in body:
        for index, cell in enumerate(row):
            if index < len(widths):
                widths[index] = max(widths[index], len(cell))

    if settings.heading and settings.pagesize != 0:
        print(" ".join(str(c).ljust(w) for c, w in zip(columns, widths)).rstrip(),
              file=stream)
        print(" ".join("-" * w for w in widths), file=stream)
    for row in body:
        print(" ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip(),
              file=stream)


def _render_csv(columns, rows, stream, settings, table=None, args=()):
    _delimited(columns, rows, stream, settings, ",", '"', '"')


def _render_delimited(columns, rows, stream, settings, table=None, args=()):
    """``SET SQLFORMAT DELIMITED <delim> <left> <right>``."""
    delimiter = args[0] if len(args) > 0 else ","
    left = args[1] if len(args) > 1 else '"'
    right = args[2] if len(args) > 2 else left
    _delimited(columns, rows, stream, settings, delimiter, left, right)


def _delimited(columns, rows, stream, settings, delimiter, left, right):
    def field(text):
        if left and (_needs_quoting(text, delimiter) or left != '"'):
            return left + text.replace(right, right * 2) + right
        return text

    if settings.heading:
        print(delimiter.join(field(str(c)) for c in columns), file=stream)
    for row in rows:
        print(delimiter.join(field(_text(v, settings)) for v in row), file=stream)


def _render_loader(columns, rows, stream, settings, table=None, args=()):
    """SQL*Loader's default shape: pipe separated, no heading, no quoting."""
    for row in rows:
        print("|".join(_text(v, settings) for v in row), file=stream)


def _render_fixed(columns, rows, stream, settings, table=None, args=()):
    """Every field quoted and padded to its column's width."""
    body = [[_text(v, settings) for v in row] for row in rows]
    widths = [len(str(c)) for c in columns]
    for row in body:
        for index, cell in enumerate(row):
            if index < len(widths):
                widths[index] = max(widths[index], len(cell))

    if settings.heading:
        print("".join(_quote(str(c).ljust(w)) for c, w in zip(columns, widths)),
              file=stream)
    for row in body:
        print("".join(_quote(c.ljust(w)) for c, w in zip(row, widths)),
              file=stream)


def _render_insert(columns, rows, stream, settings, table=None, args=()):
    """One INSERT statement per row -- a portable way to move data."""
    name = table or "TABLE_NAME"
    column_list = ",".join(str(c) for c in columns)
    for row in rows:
        values = ",".join(_sql_literal(v) for v in row)
        print("INSERT INTO %s (%s) VALUES (%s);" % (name, column_list, values),
              file=stream)


def _render_json(columns, rows, stream, settings, table=None, args=()):
    print(json.dumps(_as_dicts(columns, rows), default=str), file=stream)


def _render_json_formatted(columns, rows, stream, settings, table=None, args=()):
    print(json.dumps(_as_dicts(columns, rows), indent=2, default=str),
          file=stream)


def _as_dicts(columns, rows):
    names = [str(c) for c in columns]
    return [dict(zip(names, (_json_value(v) for v in row))) for row in rows]


def _render_xml(columns, rows, stream, settings, table=None, args=()):
    names = [_xml_name(c) for c in columns]
    print("<?xml version='1.0' encoding='UTF-8'?>", file=stream)
    print("<RESULTS>", file=stream)
    for row in rows:
        print("  <ROW>", file=stream)
        for name, value in zip(names, row):
            if value is None:
                print("    <%s/>" % name, file=stream)
            else:
                print("    <%s>%s</%s>" % (name, _escape(to_display(value)), name),
                      file=stream)
        print("  </ROW>", file=stream)
    print("</RESULTS>", file=stream)


def _xml_name(column):
    """A column label made safe as an element name."""
    name = _XML_NAME.sub("_", str(column)).upper()
    return name if name and not name[0].isdigit() else "_" + name


def _render_html(columns, rows, stream, settings, table=None, args=()):
    print("<table>", file=stream)
    if settings.heading:
        print("  <tr>%s</tr>"
              % "".join("<th>%s</th>" % _escape(str(c)) for c in columns),
              file=stream)
    for row in rows:
        print("  <tr>%s</tr>"
              % "".join("<td>%s</td>" % _escape(_text(v, settings)) for v in row),
              file=stream)
    print("</table>", file=stream)


def _escape(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))


_RENDERERS = {
    "default": _render_default,
    # ansiconsole in SQLcl auto-sizes and colourises; the plain aligned layout
    # is the same shape without the colour, which a spooled file wants anyway.
    "ansiconsole": _render_text,
    "text": _render_text,
    "csv": _render_csv,
    "delimited": _render_delimited,
    "fixed": _render_fixed,
    "loader": _render_loader,
    "insert": _render_insert,
    "json": _render_json,
    "json-formatted": _render_json_formatted,
    "xml": _render_xml,
    "html": _render_html,
}
