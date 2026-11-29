"""The PL/SQL Web Toolkit's OWA packages -- OWA, OWA_UTIL, OWA_COOKIE, OWA_TEXT, OWA_PATTERN,
OWA_IMAGE, OWA_OPT_LOCK, OWA_CACHE, OWA_SEC -- and what they need that PL/SQL cannot do
by itself, as SQLING_OWA.* (never callable from a URL: the gateway excludes it).

The packages are PL/SQL (owa_packages.sql beside this file, supplied through
plsql_library: a session gets them unless its database has packages of those names).
They run anywhere the engine does. Outside a web request -- the PL/SQL playground, a
SQL*Plus script -- the request is empty, as Oracle's is in SQL*Plus: headers go into
the page buffer with the page, OWA_UTIL.SHOWPAGE prints both, and OWA.INIT_CGI_ENV
sets the CGI environment GET_CGI_ENV reads. A gateway (owart) fills ``interp._owa_request``
for each request it answers -- the CGI environment, cookies, the HTTP Basic sign-in --
and reads back what the page set: headers written, extra headers, a status, a download.
"""
import datetime
import re
from decimal import Decimal

from .packages import supplied, supplied_function


def request(interp):
    """The request this interpreter is answering (set by the gateway)."""
    state = getattr(interp, "_owa_request", None)
    if state is None:
        state = {"cgi": {}, "cookies": [], "headers_written": False}
        interp._owa_request = state
    return state


def _text(args, index=0):
    return None if len(args) <= index or args[index] is None else str(args[index])


def _index(args):
    return int(args[0]) if args and args[0] is not None else 0


@supplied_function("SQLING_OWA.CGI")
def _cgi(interp, args):
    name = (_text(args) or "").upper()
    return request(interp)["cgi"].get(name)


@supplied_function("SQLING_OWA.CGI_COUNT")
def _cgi_count(interp, args):
    return Decimal(len(request(interp)["cgi"]))


@supplied_function("SQLING_OWA.CGI_NAME")
def _cgi_name(interp, args):
    names = list(request(interp)["cgi"])
    i = _index(args)
    return names[i - 1] if 1 <= i <= len(names) else None


@supplied_function("SQLING_OWA.COOKIE_COUNT")
def _cookie_count(interp, args):
    return Decimal(len(request(interp)["cookies"]))


@supplied_function("SQLING_OWA.COOKIE_NAME")
def _cookie_name(interp, args):
    cookies = request(interp)["cookies"]
    i = _index(args)
    return cookies[i - 1][0] if 1 <= i <= len(cookies) else None


@supplied_function("SQLING_OWA.COOKIE_VALUE")
def _cookie_value(interp, args):
    cookies = request(interp)["cookies"]
    i = _index(args)
    return cookies[i - 1][1] if 1 <= i <= len(cookies) else None


@supplied("SQLING_OWA.HEADERS_WRITTEN")
def _headers_written(interp, args):
    """The page began with its own header: marked on the page (HTP.INIT starts a
    new one without) and on the request, for the gateway to read the header off."""
    from .packages import _htp_buffer
    _htp_buffer(interp)["headers_written"] = True
    request(interp)["headers_written"] = True
    return None


@supplied_function("SQLING_OWA.HTTP_DATE")
def _http_date(interp, args):
    """A cookie's expires=, in the form browsers read: Thu, 01 Jan 2026 00:00:00 GMT."""
    value = args[0] if args else None
    if value is None:
        return None
    if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
        value = datetime.datetime.combine(value, datetime.time())
    return value.strftime("%a, %d %b %Y %H:%M:%S GMT")


# -- the response beyond the page: headers, status, and who signed in ----------
# OWA_CACHE adds headers (ETag, Cache-Control) and can answer 304; OWA_SEC reads the
# HTTP Basic sign-in and names the realm a 401 asks for. The gateway applies them.

@supplied("SQLING_OWA.ADD_HEADER")
def _add_header(interp, args):
    name, value = _text(args, 0), _text(args, 1)
    if name:
        headers = request(interp).setdefault("extra_headers", [])
        headers[:] = [(n, v) for n, v in headers if n.lower() != name.lower()]
        headers.append((name, value or ""))
    return None


@supplied("SQLING_OWA.SET_STATUS")
def _set_status(interp, args):
    request(interp)["status"] = int(args[0]) if args and args[0] is not None else None
    return None


@supplied_function("SQLING_OWA.AUTH_USER")
def _auth_user(interp, args):
    auth = request(interp).get("auth")
    return auth[0] if auth else None


@supplied_function("SQLING_OWA.AUTH_PASSWORD")
def _auth_password(interp, args):
    auth = request(interp).get("auth")
    return auth[1] if auth else None


@supplied("SQLING_OWA.SET_REALM")
def _set_realm(interp, args):
    request(interp)["realm"] = _text(args, 0)
    return None


@supplied("SQLING_OWA.SET_CGI")
def _set_cgi(interp, args):
    """OWA.INIT_CGI_ENV: a test, or a batch job, sets the request's environment."""
    name = (_text(args, 0) or "").upper()
    if name:
        request(interp).setdefault("cgi", {})[name] = _text(args, 1)
    return None


@supplied("SQLING_OWA.CLEAR_CGI")
def _clear_cgi(interp, args):
    request(interp)["cgi"] = {}
    return None


@supplied_function("SQLING_OWA.CHECKSUM")
def _checksum(interp, args):
    """OWA_OPT_LOCK's checksum: stable for the same text, different when it changes."""
    import zlib
    text = _text(args, 0) or ""
    return Decimal(zlib.crc32(text.encode("utf-8")))


# -- OWA_PATTERN: Oracle's Web Toolkit regular expressions --------------------
# Its syntax is the Perl-like one (^ $ . * + ? \d \w \s, classes, groups), which
# Python's re reads as it is; flags are 'i' (any case) and, for CHANGE, 'g' (every
# match). In a replacement, & is the whole match and \& a literal ampersand.

def _owa_re(pattern, flags):
    return re.compile(pattern or "", re.IGNORECASE if "i" in (flags or "").lower() else 0)


@supplied_function("SQLING_OWA.PAT_SEARCH")
def _pat_search(interp, args):
    """'start|end|group1\x1fgroup2...' of the first match at or after a 1-based
    position, or NULL. anchored=1 matches only at the position (AMATCH)."""
    line, pattern, flags = _text(args, 0) or "", _text(args, 1), _text(args, 2)
    start = int(args[3]) if len(args) > 3 and args[3] is not None else 1
    anchored = len(args) > 4 and args[4] is not None and int(args[4]) == 1
    rx = _owa_re(pattern, flags)
    found = (rx.match if anchored else rx.search)(line, max(0, start - 1))
    if found is None:
        return None
    groups = "\x1f".join(g if g is not None else "" for g in found.groups())
    return "%d|%d|%s" % (found.start() + 1, found.end() + 1, groups)


@supplied_function("SQLING_OWA.PAT_CHANGE")
def _pat_change(interp, args):
    """'count|new line' -- every match when flags has g, else the first."""
    line, pattern, to, flags = _text(args, 0) or "", _text(args, 1), _text(args, 2) or "", _text(args, 3) or ""
    rx = _owa_re(pattern, flags)

    def replace(match):
        out, i = [], 0
        while i < len(to):
            if to[i] == "\\" and to[i + 1:i + 2] == "&":
                out.append("&")
                i += 2
            elif to[i] == "&":
                out.append(match.group(0))
                i += 1
            else:
                out.append(to[i])
                i += 1
        return "".join(out)
    changed, count = rx.subn(replace, line, count=0 if "g" in flags.lower() else 1)
    return "%d|%s" % (count, changed)


# -- OWA_UTIL's query printers: TABLEPRINT, CELLSPRINT, LISTPRINT, CALENDARPRINT --
# The markup is Oracle's (checked against Oracle 26ai's OWA_UTIL), one tag per line.
# Two places differ on purpose: 26ai's CALENDARPRINT escapes its own <b> and <br />
# into the page as text, and its SIGNATURE writes PL&#x2F;SQL -- both are printed
# here as the markup they are meant to be.

def _rows_for(interp, query, cursor):
    """(columns, rows) of a query text, or of a DBMS_SQL cursor already parsed and bound."""
    if cursor is not None:
        # run the way DBMS_SQL.EXECUTE runs it: its binds by name, the SQL as dynamic SQL
        from . import packages
        state = packages._dbms_sql_cursor(interp, cursor)
        sql, params = packages._rewrite_dbms_sql_binds(state.sql or "", state.binds)
        result = interp.engine.execute(interp.dynamic_sql(sql),
                                       [interp.to_db_param(p) for p in params], fetch=True)
        return list(result.columns), list(result.rows)
    return interp.query(query)


def _shown(value):
    """A value as Oracle's implicit conversion to text shows it."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if isinstance(value, (datetime.datetime, datetime.date)):
        from .types import format_date_default
        return format_date_default(value)
    return str(value)


def _esc(text):
    from xml.sax.saxutils import escape
    return escape(text or "", {'"': "&quot;"})


def _split_columns(text):
    from .sql_engine import _split_top_level
    return _split_top_level(text or "")


def _heading(column):
    """A column's name as Oracle's dictionary has it: an unquoted name in capitals."""
    name = str(column)
    return name.upper() if re.fullmatch(r"[A-Za-z][A-Za-z0-9_$#]*", name) else name


@supplied_function("SQLING_OWA.TABLE_PRINT")
def _table_print(interp, args):
    """'M' or 'N' (more rows than nrow_max?) then the table."""
    (ctable, cattributes, ntable_type, ccolumns, cclauses, ccol_aliases,
     nrow_min, nrow_max) = (list(args) + [None] * 8)[:8]
    sql = "SELECT %s FROM %s %s" % (ccolumns or "*", ctable, cclauses or "")
    cols, rows = interp.query(sql)
    # the aliases; else the columns as the list wrote them; else, for *, as the dictionary names them
    listed = [c.strip() for c in _split_columns(ccolumns)] if ccolumns and ccolumns.strip() != "*" else None
    heads = ([h.strip() for h in ccol_aliases.split(",")] if ccol_aliases else
             listed if listed and len(listed) == len(cols) else [_heading(c) for c in cols])
    first = int(nrow_min or 0)
    last = int(nrow_max) if nrow_max is not None else None
    shown = rows[first:last] if last is not None else rows[first:]
    more = last is not None and len(rows) > last
    out = []
    if int(ntable_type or 1) == 2:                       # PRE_TABLE
        cells = [[_shown(v) or "" for v in r] for r in shown]
        widths = [max([len(h)] + [len(r[k]) for r in cells]) for k, h in enumerate(heads)]
        out.append("<pre>")
        out.append("")
        out.append("  ".join(h.ljust(widths[k]) for k, h in enumerate(heads)).rstrip())
        out.append("")
        for r in cells:
            out.append("  ".join(v.ljust(widths[k]) for k, v in enumerate(r)).rstrip())
        out.append("")
        out.append("</pre>")
    else:                                                # HTML_TABLE
        out.append("<table " + (" " + cattributes if cattributes else "") + ">")
        out.append("<tr>")
        out.extend("<th>%s</th>" % _esc(h) for h in heads)
        out.append("</tr>")
        for r in shown:
            out.append("<tr>")
            out.extend('<td align="left">%s</td>' % _esc(_shown(v)) for v in r)
            out.append("</tr>")
        out.append("</table>")
    return ("M" if more else "N") + "\n".join(out) + "\n"


@supplied_function("SQLING_OWA.CELLS_PRINT")
def _cells_print(interp, args):
    """'M' or 'N' (more rows after these?) then <tr><td> rows -- the caller has the table."""
    query, cursor, max_rows, format_numbers, skip = (list(args) + [None] * 5)[:5]
    cols, rows = _rows_for(interp, query, cursor)
    skip = int(skip or 0)
    limit = int(max_rows) if max_rows is not None else 100
    numeric = [any(isinstance(r[k], (int, float, Decimal)) for r in rows) for k in range(len(cols))]
    page = rows[skip:skip + limit]
    more = len(rows) > skip + limit
    out = []
    for r in page:
        out.append("<tr>")
        for k, v in enumerate(r):
            if v is None and format_numbers and numeric[k]:
                out.append('<td align="right">(null)</td>')
            else:
                out.append("<td>%s</td>" % _esc(_shown(v)))
        out.append("</tr>")
    return ("M" if more else "N") + "\n".join(out) + ("\n" if out else "")


@supplied_function("SQLING_OWA.LIST_PRINT")
def _list_print(interp, args):
    """A <select> from a query of (value, text, selected-when-not-null)."""
    query, cursor, cname, nsize, multiple = (list(args) + [None] * 5)[:5]
    cols, rows = _rows_for(interp, query, cursor)
    out = ['<select name="%s" size="%s"%s>' % (_esc(cname), int(nsize or 1),
                                               " multiple" if multiple == "Y" else "")]
    for r in rows:
        value, text = _shown(r[0]), _shown(r[1]) if len(r) > 1 else _shown(r[0])
        chosen = len(r) > 2 and r[2] is not None
        out.append('<option %svalue="%s">%s</option>' % ('selected="selected" ' if chosen else "",
                                                         _esc(value), _esc(text)))
    out.append("</select>")
    return "\n".join(out) + "\n"


@supplied_function("SQLING_OWA.CALENDAR_PRINT")
def _calendar_print(interp, args):
    """A month table for each month the query has dates in; each day lists the
    rows of that date -- text, linked when the third column has a URL."""
    import calendar
    query, cursor, mf_only = (list(args) + [None] * 3)[:3]
    cols, rows = _rows_for(interp, query, cursor)
    by_day = {}
    for r in rows:
        when = r[0]
        if when is None:
            continue
        if isinstance(when, str):
            when = datetime.datetime.fromisoformat(when[:19])
        day = when.date() if isinstance(when, datetime.datetime) else when
        by_day.setdefault(day, []).append((_shown(r[1]) if len(r) > 1 else "", _shown(r[2]) if len(r) > 2 else None))
    if not by_day:
        return ""
    weekdays_only = (mf_only or "N").upper() == "Y"
    names = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
    columns = list(range(1, 6)) if weekdays_only else list(range(7))      # 0 = Sunday
    out = []
    # only the months with rows, as Oracle's (a month between with none is left out)
    for y, m in sorted({(d.year, d.month) for d in by_day}):
        # names padded to nine, as TO_CHAR's Month and Day write them
        out.append('<table  border width="100%">')
        out.append("<caption>%s %d</caption>" % (calendar.month_name[m].ljust(9), y))
        for c in columns:
            out.append('<th width="15%%">%s</th>' % names[c].ljust(9))
        cal = calendar.Calendar(firstweekday=6)                              # weeks start on Sunday
        for week in cal.monthdatescalendar(y, m):
            out.append("<tr>")
            for c in columns:
                day = week[c]
                if day.month != m:
                    out.append("<td><br /></td>")
                    continue
                out.append('<td valign="TOP" width="15%">')
                out.append("<i><b>%02d</b></i><br />" % day.day)
                for text, link in by_day.get(day, []):
                    out.append("&#187;")
                    out.append('<a href="%s">%s</a>' % (_esc(link), _esc(text)) if link else _esc(text))
                    out.append("<br />")
                out.append("</td>")
            out.append("</tr>")
        out.append("</table>")
    return "\n".join(out) + "\n"


@supplied_function("SQLING_OWA.SOURCE_OF")
def _source_of(interp, args):
    """The stored source of a unit, for OWA_UTIL.SHOWSOURCE (package spec, then body)."""
    name = (_text(args, 0) or "").upper().split(".")[0]
    try:
        cols, rows = interp.query(
            "SELECT text FROM all_source WHERE name = '%s' ORDER BY "
            "CASE type WHEN 'PACKAGE' THEN 1 WHEN 'PACKAGE BODY' THEN 2 ELSE 3 END, line"
            % name.replace("'", "''"))
    except Exception:
        return None
    return "".join(str(r[0]) if str(r[0]).endswith("\n") else str(r[0]) + "\n" for r in rows) or None


# -- WPG_DOCLOAD: a download in place of the page -----------------------------
# Python rather than PL/SQL so the one name takes both of Oracle's overloads:
# download_file(name) reads the DAD's document table, download_file(blob)
# sends the bytes it is given.  The gateway does the sending.

@supplied("WPG_DOCLOAD.DOWNLOAD_FILE")
def _download_file(interp, args):
    value = args[0] if args else None
    if isinstance(value, (bytes, bytearray, memoryview)):
        request(interp)["download"] = ("blob", bytes(value))
    elif value is not None:
        request(interp)["download"] = ("name", str(value))
    return None


@supplied_function("WPG_DOCLOAD.IS_FILE_DOWNLOAD")
def _is_file_download(interp, args):
    return request(interp).get("download") is not None
