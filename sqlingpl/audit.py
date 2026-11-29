"""Side-by-side Oracle-in / target-out audit.

The CLI's ``--rewrite BACKEND`` emits only the translated side.  Review
work -- "which statements did sqling change, and how" -- wants both
columns.  ``audit()`` returns ``(oracle, target)`` pairs; ``format_*``
turn them into terminal text, HTML, or JSON.

Static only.  Dynamic SQL (EXECUTE IMMEDIATE, cursor FOR-loop bodies)
is not visible here; the Playground's Translate tape still covers that
case.  A future ``--audit --execute`` can run the Interpreter with a
trace hook and feed the taped (oracle, target) pairs into the same
formatters.
"""

from __future__ import annotations

import html as _html
import json as _json
from typing import List, NamedTuple


class AuditEntry(NamedTuple):
    index: int                   # 1-based statement number
    oracle: str                  # the input SQL, trimmed
    target: str                  # the backend-shaped SQL
    changed: bool                # True when target differs from oracle


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------

def _ensure_terminator(sql):
    """Put the ``;`` back on a statement text that the splitter stripped.

    The two-column audit looks more natural when each row reads like
    a complete statement.  Blocks already terminate with ``END;`` so
    they get the terminator either way; SQL*Plus directives are
    line-terminated and don't take one.
    """
    text = sql.rstrip()
    if not text or text.endswith(";"):
        return text
    return text + ";"


def audit(source, backend):
    """``[(oracle, target, changed), …]`` for every top-level statement.

    PL/SQL blocks (anonymous DECLARE / BEGIN … END, or named CREATE OR
    REPLACE PROCEDURE / FUNCTION / PACKAGE / TRIGGER / TYPE bodies) are
    grouped into one row -- the raw statement splitter breaks them on
    inner ``;``, which would otherwise show up as half a dozen rows
    with ``NULL``, ``END``, etc. masquerading as statements sent to the
    backend.  Non-SQL statements -- the whole PL/SQL family, plus
    SQL*Plus directives like SET / SHOW / WHENEVER -- are marked
    ``interpreted here`` in the target column rather than translated,
    because sqlingpl runs them locally and nothing reaches Postgres.

    A rewrite that raises is still rendered as a row, with the
    exception text in ``target``: the user needs to see "I didn't
    translate this one" rather than it being silently dropped.
    """
    from .sql_engine import rewrite_to_backend, split_sql_statements

    pieces = split_sql_statements(source)
    grouped = _group_plsql_blocks(pieces)

    entries = []
    index = 0
    for stmt, kind in grouped:
        stripped = stmt.strip()
        if not stripped:
            continue
        index += 1
        if kind == "plsql":
            entries.append(AuditEntry(
                index, _ensure_terminator(stripped),
                "-- PL/SQL block: interpreted in sqlingpl, "
                "nothing sent to %s --" % backend,
                False))
            continue
        if kind == "sqlplus":
            entries.append(AuditEntry(
                index, stripped,
                "-- SQL*Plus directive: handled by sqlingpl, "
                "nothing sent to %s --" % backend,
                False))
            continue
        try:
            rewritten = rewrite_to_backend(stripped, backend).rstrip()
        except Exception as exc:
            target = "/* not translated: %s: %s */" % (
                type(exc).__name__, exc)
            entries.append(AuditEntry(
                index, _ensure_terminator(stripped), target, True))
            continue
        changed = _normalise(stripped) != _normalise(rewritten)
        entries.append(AuditEntry(
            index, _ensure_terminator(stripped),
            _ensure_terminator(rewritten), changed))
    return entries


# Keywords whose first-word presence makes a statement a PL/SQL block
# opener.  CREATE OR REPLACE PROCEDURE / FUNCTION / PACKAGE / TRIGGER /
# TYPE are compiled into sqlingpl's catalogue -- nothing reaches
# Postgres.  DECLARE / BEGIN are anonymous blocks, same.
import re as _re

_PLSQL_OPENERS = _re.compile(
    r"""^\s*(?:
        DECLARE\b | BEGIN\b |
        CREATE\s+(?:OR\s+REPLACE\s+)?
            (?:EDITIONABLE\s+|NONEDITIONABLE\s+)?
            (?:PROCEDURE | FUNCTION |
               PACKAGE(?:\s+BODY)? |
               TRIGGER |
               TYPE(?:\s+BODY)?)\b
    )
    """,
    _re.IGNORECASE | _re.VERBOSE)

# SQL*Plus-style directives sqlingpl handles locally.  The runtime
# understands these; none of them should be shown in the audit as
# being sent to the backend.
_SQLPLUS_FIRST_WORDS = frozenset([
    "SET", "SHOW", "SHO", "SPOOL", "SPO", "WHENEVER", "VARIABLE",
    "VAR", "PRINT", "PRO", "PROMPT", "REMARK", "REM", "ACCEPT",
    "DEFINE", "DEF", "UNDEFINE", "UNDEF",
    "EXEC", "EXECUTE", "CONNECT", "DISCONNECT", "DESCRIBE", "DESC",
    "COLUMN", "COL", "BREAK", "BRE", "COMPUTE", "FEEDBACK", "HEADING",
    "TTITLE", "TTI", "BTITLE", "BTI", "HOST", "EXIT", "QUIT", "START",
    "@", "@@", "/",
])

# Mid-block fragments the raw splitter emits for a PL/SQL body with
# no closing ``/``.  Treated as pieces of the previous row rather
# than fresh statements.
_PLSQL_CONTINUATION_FIRST_WORDS = frozenset([
    "END", "EXCEPTION", "ELSIF", "ELSE", "WHEN",
])


def _first_word(sql):
    """Uppercased first token.  Empty string for a stripped blank."""
    stripped = sql.lstrip()
    if not stripped:
        return ""
    i = 0
    while i < len(stripped) and (stripped[i].isalnum() or stripped[i] in "@_"):
        i += 1
    return stripped[:i].upper()


def _group_plsql_blocks(pieces):
    """``[(statement, kind), …]`` where kind is 'sql', 'plsql', or 'sqlplus'.

    Walks ``pieces`` from the raw ``;`` / ``/`` splitter.  A piece that
    opens a PL/SQL block (DECLARE / BEGIN / CREATE OR REPLACE
    PROCEDURE…) absorbs following pieces until the matching END, so a
    body split in half by its own semicolons rejoins as one row.  A
    piece whose first word is a SQL*Plus directive is marked
    'sqlplus'; everything else is plain SQL destined for the backend.
    """
    out = []
    i = 0
    while i < len(pieces):
        piece = pieces[i]
        stripped = piece.strip()
        if not stripped:
            i += 1
            continue
        if _PLSQL_OPENERS.match(stripped):
            # Absorb until a piece arrives whose stripped text is the
            # terminator ``END`` (or ``END <block_label>``).  Inner
            # ``END IF`` / ``END LOOP`` are mid-block and keep the group
            # open; see _is_block_terminator for the rule.  If the
            # script ran out before an END arrived, the open block is
            # taken as-is and the user sees exactly what they wrote.
            parts = [piece]
            i += 1
            while i < len(pieces):
                nxt = pieces[i]
                parts.append(nxt)
                i += 1
                if _is_block_terminator(nxt):
                    break
            out.append((";\n".join(p.rstrip() for p in parts) + ";", "plsql"))
            continue
        first = _first_word(stripped)
        if first in _SQLPLUS_FIRST_WORDS:
            out.append((stripped, "sqlplus"))
            i += 1
            continue
        if first in _PLSQL_CONTINUATION_FIRST_WORDS:
            # An ``END`` or ``EXCEPTION`` arrived without an earlier
            # BEGIN -- the splitter saw a stray ``;`` inside a block
            # written without a trailing ``/``.  Fold it onto the
            # previous row if that was PL/SQL; otherwise show it as a
            # best-effort SQL row.
            if out and out[-1][1] == "plsql":
                out[-1] = (out[-1][0] + ";\n" + stripped, "plsql")
                i += 1
                continue
        out.append((stripped, "sql"))
        i += 1
    return out


# Terminator = a piece whose stripped text is exactly ``END`` or
# ``END <identifier>`` where <identifier> is NOT one of the inner
# END-partner keywords (IF / LOOP / CASE / WHILE / FOR).  The raw
# splitter breaks a block on inner ``;``, so the matching terminator
# arrives as its own piece.
_END_PIECE = _re.compile(
    r"^END(?:\s+([A-Za-z_][\w$#]*))?\s*$",
    _re.IGNORECASE)
_END_KEYWORDS = {"IF", "LOOP", "CASE", "WHILE", "FOR"}


def _is_block_terminator(piece):
    """True when ``piece`` is the ``END`` that closes a PL/SQL block.

    An inner ``END IF`` / ``END LOOP`` / ``END CASE`` is mid-block, not
    the terminator; recognised and excluded.  Bare ``END`` and
    ``END <block_label>`` qualify.
    """
    match = _END_PIECE.match(piece.strip())
    if match is None:
        return False
    tail = match.group(1)
    if tail is None:
        return True
    return tail.upper() not in _END_KEYWORDS


def _strip_strings_and_comments(sql):
    out = []
    i = 0
    n = len(sql)
    while i < n:
        c = sql[i]
        if c == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if c in ("'", '"'):
            quote = c
            i += 1
            while i < n:
                if sql[i] == quote:
                    i += 1
                    if i < n and sql[i] == quote:
                        i += 1
                        continue
                    break
                i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _normalise(sql):
    """Collapse whitespace + trailing ``;`` so cosmetic shuffles aren't
    reported as changes.  A rewrite that only reflows the SQL still
    reads as unchanged in the audit."""
    out = []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped:
            out.append(stripped)
    joined = " ".join(out).rstrip(";").strip()
    return " ".join(joined.split())


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------

def format_text(entries, width=None, only_changed=False, backend=""):
    """Two-column, aligned by statement number, wrapped to fit ``width``.

    Default width is 160, which fits a plain 80-col terminal pair of
    columns side-by-side -- most modern terminals are wider and this
    gives a comfortable ~75-column half each after accounting for the
    gutter and the index.  Callers that know the terminal width (CLI)
    should pass it in explicitly.
    """
    if width is None:
        width = 160
    index_w = max(2, len(str(entries[-1].index)) if entries else 2)
    gutter = "   "
    half = max(20, (width - index_w - 1 - len(gutter)) // 2)
    lines = []
    header_fmt = "%-*s  %-*s%s%s" % (
        index_w, "#", half, "Oracle", gutter, backend or "target")
    lines.append(header_fmt)
    lines.append("-" * len(header_fmt))
    kept = 0
    changed_count = 0
    unchanged = 0
    for entry in entries:
        if entry.changed:
            changed_count += 1
        else:
            unchanged += 1
        if only_changed and not entry.changed:
            continue
        kept += 1
        left = _wrap(entry.oracle, half)
        right = _wrap(entry.target, half)
        rows = max(len(left), len(right))
        for row in range(rows):
            idx_cell = str(entry.index) if row == 0 else ""
            l = left[row] if row < len(left) else ""
            r = right[row] if row < len(right) else ""
            lines.append("%-*s  %-*s%s%s" % (
                index_w, idx_cell, half, l, gutter, r))
        lines.append("")
    summary = ("%d statements · %d rewritten · %d unchanged"
               % (len(entries), changed_count, unchanged))
    if only_changed:
        summary += " (showing %d changed only)" % kept
    lines.append(summary)
    return "\n".join(lines) + "\n"


def _wrap(text, width):
    """Soft-wrap a SQL block to ``width`` columns, preserving original
    newlines first so an already-indented CREATE TABLE keeps its shape.
    """
    out = []
    for line in text.splitlines() or [""]:
        if not line:
            out.append("")
            continue
        while len(line) > width:
            cut = line.rfind(" ", 0, width)
            if cut <= 0:
                cut = width
            out.append(line[:cut].rstrip())
            line = line[cut:].lstrip()
        out.append(line)
    return out


def format_json(entries, only_changed=False):
    """JSONL, one object per line.  Pipes cleanly into ``jq`` et al."""
    out = []
    for entry in entries:
        if only_changed and not entry.changed:
            continue
        out.append(_json.dumps({
            "i": entry.index,
            "oracle": entry.oracle,
            "target": entry.target,
            "changed": entry.changed,
        }))
    return "\n".join(out) + ("\n" if out else "")


def format_html(entries, backend="target", only_changed=False, title=None):
    """One self-contained HTML page.  No external assets so a file: URL
    opens straight from the filesystem.
    """
    title = title or "sqlingpl audit — Oracle vs %s" % backend
    changed = sum(1 for e in entries if e.changed)
    unchanged = len(entries) - changed
    pieces = ["<!doctype html>",
              "<html><head><meta charset='utf-8'>",
              "<title>%s</title>" % _html.escape(title),
              "<style>%s</style>" % _HTML_CSS,
              "</head><body>",
              "<header><h1>%s</h1>" % _html.escape(title),
              "<p class='sum'>%d statements · %d rewritten · %d unchanged</p>"
              % (len(entries), changed, unchanged),
              "<p class='filter'><a id='all' href='#'>All</a> · "
              "<a id='only-changed' href='#'>Only changed</a></p>",
              "</header>",
              "<table><thead><tr><th>#</th><th>Oracle</th>"
              "<th>%s</th></tr></thead><tbody>" % _html.escape(backend)]
    for entry in entries:
        if only_changed and not entry.changed:
            continue
        cls = "changed" if entry.changed else "unchanged"
        pieces.append(
            "<tr class='%s'><td class='idx'>%d</td>"
            "<td><pre>%s</pre></td><td><pre>%s</pre></td></tr>"
            % (cls, entry.index,
               _html.escape(entry.oracle), _html.escape(entry.target)))
    pieces.append("</tbody></table>")
    pieces.append("<script>%s</script>" % _HTML_JS)
    pieces.append("</body></html>")
    return "\n".join(pieces)


_HTML_CSS = """
* { box-sizing: border-box; }
body { margin: 0; padding: 1.2rem 2rem; font: 14px/1.4 system-ui, sans-serif;
       color: #1a1a1a; }
header { max-width: 1600px; margin: 0 auto 1rem; }
h1 { font-size: 1.2rem; margin: 0 0 .3rem; }
.sum { color: #666; margin: 0 0 .3rem; }
.filter a { color: #1c66ff; text-decoration: none; margin-right: .6rem; }
.filter a.active { font-weight: 650; }
table { max-width: 1600px; margin: 0 auto; width: 100%;
        border-collapse: collapse; }
th { background: #f3f4f8; text-align: left; padding: .5rem .7rem;
     border-bottom: 1px solid #d8dae2; position: sticky; top: 0; }
td { padding: .5rem .7rem; vertical-align: top;
     border-bottom: 1px solid #eceef4; }
td.idx { width: 3rem; color: #888; font-variant-numeric: tabular-nums; }
pre { margin: 0; white-space: pre-wrap; word-break: break-word;
      font: 12.5px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; }
tr.unchanged pre { color: #808080; }
tr.changed { background: #fffdf4; }
"""

_HTML_JS = """
(function () {
  function set(mode) {
    document.querySelectorAll('tr').forEach(function (r) {
      if (!r.classList.contains('changed') && !r.classList.contains('unchanged'))
        return;
      r.style.display = (mode === 'changed' && r.classList.contains('unchanged'))
        ? 'none' : '';
    });
    document.getElementById('all').classList.toggle('active', mode !== 'changed');
    document.getElementById('only-changed').classList
      .toggle('active', mode === 'changed');
  }
  document.getElementById('all').addEventListener('click', function (e) {
    e.preventDefault(); set('all'); });
  document.getElementById('only-changed').addEventListener('click', function (e) {
    e.preventDefault(); set('changed'); });
})();
"""
