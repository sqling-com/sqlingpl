"""Shorten an Oracle DDL export by keeping the first N INSERTs per table.

Streams line by line so a multi-gigabyte export stays well under RAM;
prints a running count of input bytes, statements seen, kept, and
dropped to stderr every few seconds so you can watch it work.

A naive line-wise filter mangles rows whose values contain embedded
newlines: Oracle exports strings verbatim, so a DESCRIPTION like
``'line 1\nline 2'`` spans two source lines.  Chopping on a line
boundary leaves a half-INSERT with unbalanced quotes.

This splitter is quote-aware: it buffers characters until it sees a
``;`` or a lone ``/`` outside any string / comment, then yields the
whole statement regardless of how many source lines it spans.  All
non-INSERT statements pass through; the first N INSERTs per target
table are kept.

Usage:
    python shorten-ddl.py <input.ddl> <output.ddl> [--per-table N]
                                                   [--progress-seconds S]
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time


_INSERT_HEAD = re.compile(
    r"^\s*(?:--[^\n]*\n|/\*.*?\*/|\s)*INSERT\s+INTO\s+"
    r"(?:(\"?[A-Za-z0-9_$#]+\"?)\.)?(\"?[A-Za-z0-9_$#]+\"?)",
    re.IGNORECASE | re.DOTALL,
)


class StreamingSplitter:
    """A quote/comment-aware SQL statement splitter driven line by line.

    The state machine is char-based so lines can be fed as they arrive
    off disk.  States: NORMAL, SINGLE (inside '...'), DOUBLE (inside
    "..."), LINE_COMMENT (-- to EOL), BLOCK_COMMENT (/* to */).  A
    statement is complete at a ``;`` or a lone ``/`` on its own line
    outside every string / comment, and is handed off to feed()'s
    caller as a complete string buffer.
    """

    NORMAL, SINGLE, DOUBLE, LINE_COMMENT, BLOCK_COMMENT = range(5)

    def __init__(self):
        self.buf = []
        self.state = self.NORMAL
        self.at_line_start = True        # start-of-line flag for lone-``/``

    def feed(self, line):
        """Feed one source line (newline included).  Yields complete statements."""
        i = 0
        n = len(line)
        buf = self.buf
        while i < n:
            c = line[i]
            if self.state == self.SINGLE:
                buf.append(c)
                if c == "'":
                    if i + 1 < n and line[i + 1] == "'":
                        buf.append(line[i + 1])
                        i += 2
                        continue
                    self.state = self.NORMAL
                i += 1
                continue
            if self.state == self.DOUBLE:
                buf.append(c)
                if c == '"':
                    self.state = self.NORMAL
                i += 1
                continue
            if self.state == self.LINE_COMMENT:
                buf.append(c)
                if c == "\n":
                    self.state = self.NORMAL
                    self.at_line_start = True
                i += 1
                continue
            if self.state == self.BLOCK_COMMENT:
                buf.append(c)
                if c == "*" and i + 1 < n and line[i + 1] == "/":
                    buf.append("/")
                    self.state = self.NORMAL
                    i += 2
                    continue
                i += 1
                continue

            # NORMAL
            if c == "'":
                buf.append(c)
                self.state = self.SINGLE
                self.at_line_start = False
                i += 1
                continue
            if c == '"':
                buf.append(c)
                self.state = self.DOUBLE
                self.at_line_start = False
                i += 1
                continue
            if c == "-" and i + 1 < n and line[i + 1] == "-":
                buf.append(c)
                self.state = self.LINE_COMMENT
                self.at_line_start = False
                i += 1
                continue
            if c == "/" and i + 1 < n and line[i + 1] == "*":
                buf.append(c)
                buf.append("*")
                self.state = self.BLOCK_COMMENT
                self.at_line_start = False
                i += 2
                continue
            if c == ";":
                buf.append(";")
                piece = "".join(buf)
                self.buf = buf = []
                self.at_line_start = False
                yield piece
                i += 1
                continue
            # A ``/`` alone on its own line is the SQL*Plus block
            # terminator (CREATE PROCEDURE / TRIGGER / anonymous
            # DECLARE/BEGIN).
            if c == "/" and self.at_line_start:
                j = i + 1
                while j < n and line[j] in " \t":
                    j += 1
                if j == n or line[j] in "\r\n":
                    piece = "".join(buf)
                    self.buf = buf = []
                    if piece.strip():
                        yield piece
                    yield "/\n"
                    i = j
                    self.at_line_start = (j == n)
                    continue
            if c == "\n":
                buf.append(c)
                self.at_line_start = True
                i += 1
                continue
            if c in " \t":
                buf.append(c)
                i += 1
                continue
            buf.append(c)
            self.at_line_start = False
            i += 1

    def flush(self):
        """Yield any trailing statement without a terminator (end of file)."""
        if self.buf:
            piece = "".join(self.buf)
            self.buf = []
            if piece.strip():
                yield piece


def classify(statement):
    """Return the target table for an INSERT, or None for anything else."""
    match = _INSERT_HEAD.match(statement)
    if match is None:
        return None
    schema = (match.group(1) or "").strip('"').upper()
    table = match.group(2).strip('"').upper()
    return f"{schema}.{table}" if schema else table


def _fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024.0:
            return f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}PB"


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input")
    parser.add_argument("output")
    parser.add_argument("--per-table", type=int, default=500,
                        help="keep this many INSERTs per target table (default 500)")
    parser.add_argument("--progress-seconds", type=float, default=2.0,
                        help="print a status line every S seconds (default 2.0; 0 to disable)")
    opts = parser.parse_args()

    try:
        total_bytes = os.path.getsize(opts.input)
    except OSError:
        total_bytes = None

    counts = {}
    kept = dropped = seen = 0
    processed_bytes = 0
    last_tick = time.monotonic()
    start = last_tick

    def status(final=False):
        now = time.monotonic()
        elapsed = max(0.001, now - start)
        rate = processed_bytes / elapsed
        pct = ""
        if total_bytes:
            pct = f" ({100.0 * processed_bytes / total_bytes:.1f}%)"
        bar = (f"[{_fmt_bytes(processed_bytes)}/{_fmt_bytes(total_bytes)}{pct}"
               if total_bytes else
               f"[{_fmt_bytes(processed_bytes)}")
        line = (f"{bar} @ {_fmt_bytes(rate)}/s  "
                f"seen={seen:,}  kept={kept:,}  dropped={dropped:,}  "
                f"tables={len(counts):,}")
        sep = "\n" if final else "\r"
        sys.stderr.write(line.ljust(100) + sep)
        sys.stderr.flush()

    splitter = StreamingSplitter()
    with open(opts.input, "r", encoding="utf-8", errors="replace") as src, \
            open(opts.output, "w", encoding="utf-8") as out:
        for raw in src:
            processed_bytes += len(raw.encode("utf-8", errors="replace"))
            for statement in splitter.feed(raw):
                seen += 1
                table = classify(statement)
                if table is None:
                    out.write(statement)
                    if not statement.endswith("\n"):
                        out.write("\n")
                    continue
                counts[table] = counts.get(table, 0) + 1
                if counts[table] <= opts.per_table:
                    out.write(statement)
                    if not statement.endswith("\n"):
                        out.write("\n")
                    kept += 1
                else:
                    dropped += 1
            if opts.progress_seconds > 0:
                now = time.monotonic()
                if now - last_tick >= opts.progress_seconds:
                    status()
                    last_tick = now
        for statement in splitter.flush():
            seen += 1
            table = classify(statement)
            if table is None:
                out.write(statement)
                if not statement.endswith("\n"):
                    out.write("\n")
            else:
                counts[table] = counts.get(table, 0) + 1
                if counts[table] <= opts.per_table:
                    out.write(statement)
                    if not statement.endswith("\n"):
                        out.write("\n")
                    kept += 1
                else:
                    dropped += 1

    status(final=True)
    sys.stderr.write(f"done: kept {kept:,} INSERT(s), dropped {dropped:,}, "
                      f"touched {len(counts):,} table(s)\n")


if __name__ == "__main__":
    main()
