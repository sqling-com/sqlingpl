"""The plain SQL*Plus renderer: a Document painted in fixed-width characters.

Everything monospace-specific lives here -- column widths, LINESIZE trimming,
wrapping, and the pagination that PAGESIZE and NEWPAGE describe.  A renderer
for HTML or PDF would share `spec` and `document` and replace this file
entirely; none of what follows would mean anything to it.
"""

from __future__ import annotations

from . import spec as spec_module
from .document import Blank, PageBreak, Row, Rule, Total


def render(document, stream, settings, state):
    """Emit a Document as SQL*Plus-style text."""
    _TextReport(document, settings, state).emit(stream)


class _TextReport:
    def __init__(self, document, settings, state):
        self.document = document
        self.settings = settings
        self.state = state
        self.visible = document.visible
        self.widths = self._widths()

    # -- measuring --------------------------------------------------------

    def _widths(self):
        """How wide each column has to be to hold everything in it.

        The whole document is already built, so a subtotal can be measured
        rather than estimated: a column of four-digit salaries whose SUM runs
        to five digits widens to fit, and nothing is silently truncated.
        """
        widths = {column.index: max([len(line) for line in column.heading] + [1])
                  for column in self.visible}

        def note(index, text):
            if index in widths:
                widths[index] = max(widths[index], len(text))

        for block in self.document.blocks:
            if isinstance(block, (Row, Total)):
                for index, text in block.cells.items():
                    note(index, text)

        # An explicit FORMAT is honoured exactly -- which is also what makes
        # SQL*Plus truncate a COMPUTE label too long for its column.  A number
        # column is the wider of its FORMAT and its heading, as SQL*Plus has it:
        # 'Employee|ID' over 999990 is eight wide, not seven.
        numwidth = getattr(self.settings, "numwidth", 10) or 10
        for column in self.visible:
            heading = max([len(line) for line in column.heading] + [1])
            if column.definition and column.definition.format:
                width = column.definition.width(widths[column.index])
                if column.definition.is_number_format():
                    width = max(width, heading)
                widths[column.index] = width
            elif getattr(column, "numeric", False):
                # A number with no FORMAT is NUMWIDTH wide, as SQL*Plus has it
                # (or wider, for a long heading or a long number).
                widths[column.index] = max(widths[column.index], numwidth)

        # Keep the whole line inside LINESIZE, trimming the widest first.
        limit = self.settings.linesize
        while widths and sum(widths.values()) + len(widths) - 1 > limit:
            widest = max(widths, key=lambda i: widths[i])
            if widths[widest] <= 3:
                break
            widths[widest] -= 1
        return widths

    # -- emitting ---------------------------------------------------------

    def emit(self, stream):
        pager = _Pager(self, stream)
        for block in self.document.blocks:
            if isinstance(block, Row):
                self._emit_cells(pager, block.cells)
            elif isinstance(block, Rule):
                self._emit_rule(pager, block)
            elif isinstance(block, Total):
                self._emit_total(pager, block)
            elif isinstance(block, Blank):
                for _ in range(block.count):
                    pager.write("")
            elif isinstance(block, PageBreak):
                pager.page_break()
        pager.finish()

    def _emit_cells(self, pager, cells):
        lines = list(self._wrap(cells))
        for line in lines:
            pager.write(" ".join(line).rstrip())
        # SET RECSEP: SQL*Plus's blank line after a record -- by default only
        # after one that wrapped onto more lines.
        recsep = str(getattr(self.settings, "recsep", "WRAPPED") or "WRAPPED").upper()
        if recsep.startswith("EA") or (recsep.startswith("WR") and len(lines) > 1):
            pager.write("")

    def _emit_rule(self, pager, block):
        marker = block.column.index if block.column is not None else None
        computed = set(block.computed)
        pager.write(" ".join(
            "*" * self.widths[c.index] if c.index == marker
            else "-" * self.widths[c.index] if c.index in computed
            else " " * self.widths[c.index]
            for c in self.visible).rstrip())

    def _emit_total(self, pager, block):
        # The label is left-justified even in a numeric column, as SQL*Plus
        # does -- it is a word, not one of the column's values.
        pager.write(" ".join(
            self._pad(c.index, block.cells[c.index], "LEFT")
            if c.index == block.label_index and c.index in block.cells
            else self._align(c, block.cells.get(c.index, ""))
            for c in self.visible).rstrip())

    def heading_lines(self):
        """The heading block, repeated at the top of every page."""
        depth = max([len(c.heading) for c in self.visible] or [1])
        lines = []
        for level in range(depth):
            cells = []
            for column in self.visible:
                # Multi-line headings are bottom-aligned, as in SQL*Plus.
                offset = level - (depth - len(column.heading))
                text = (column.heading[offset]
                        if 0 <= offset < len(column.heading) else "")
                cells.append(self._align(column, text))
            lines.append(" ".join(cells).rstrip())
        lines.append(" ".join("-" * self.widths[c.index]
                              for c in self.visible))
        return lines

    def headings_wanted(self):
        return self.settings.heading and self.settings.pagesize != 0

    def _wrap(self, cells):
        """Split each cell to its width, yielding one list per physical line."""
        pieces = {}
        for column in self.visible:
            width = self.widths[column.index]
            text = cells.get(column.index, "")
            if column.definition and column.definition.wrap == "TRUNCATED":
                pieces[column.index] = [text[:width]]
            elif len(text) <= width:
                pieces[column.index] = [text]
            elif column.definition and column.definition.wrap == "WORD_WRAPPED":
                # At a space, a word too long for the column cut where it must.
                import textwrap
                pieces[column.index] = textwrap.wrap(text, width) or [""]
            else:
                pieces[column.index] = [text[at:at + width]
                                        for at in range(0, len(text), width)]
        depth = max(len(p) for p in pieces.values()) if pieces else 0
        for level in range(depth):
            yield [self._align(column,
                               pieces[column.index][level]
                               if level < len(pieces[column.index]) else "")
                   for column in self.visible]

    def _align(self, column, text):
        return self._pad(column.index, text, column.align)

    def _pad(self, index, text, align):
        width = self.widths[index]
        text = text[:width]
        if align == "RIGHT":
            return text.rjust(width)
        if align == "CENTER":
            return text.center(width)
        return text.ljust(width)


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

class _Pager:
    """Writes report lines, opening and closing pages as they fill.

    PAGESIZE counts every line on the page -- title, headings and data alike
    -- which is what makes a title reappear at a predictable interval.  The
    footer is reserved out of that budget up front, so BTITLE lands at the
    foot of the page rather than wherever the data happened to stop.
    """

    def __init__(self, report, stream):
        self.report = report
        self.stream = stream
        self.settings = report.settings
        self.document = report.document
        self.page = 0
        self.used = 0
        self.open = False
        self.capacity = 0
        self.fresh = False

    def write(self, text=""):
        if self.fresh and not text.strip():
            # A blank owed by BREAK ... SKIP that fell across a page boundary.
            # SQL*Plus swallows it: the page break already did the separating.
            return
        if not self.open or self.used >= self.capacity:
            self._turn()
            if not text.strip():
                return
        print(text, file=self.stream)
        self.used += 1
        self.fresh = False

    def page_break(self):
        """Start a new page before the next line -- BREAK ... SKIP PAGE.

        Deferred rather than immediate, so a break on the last row does not
        leave an empty page behind it.
        """
        if self.open:
            self.used = max(self.used, self.capacity)

    def finish(self):
        if self.open:
            for line in self._title(self.document.repfooter):
                # Written as body, so it is inside the page and the footer
                # still lands at the foot.
                self.write(line)
            self._close()

    # -- pages ------------------------------------------------------------

    def _turn(self):
        if self.open:
            self._close()
        self.page += 1
        self.used = 0
        self.open = True
        self.fresh = True

        pagesize = self.settings.pagesize
        if pagesize <= 0:
            # PAGESIZE 0 suppresses headings, titles and paging alike.
            self.capacity = float("inf")
            return

        # NEWPAGE blank lines open every page, the first one too, and count
        # toward PAGESIZE -- SQL*Plus's report starts with them.
        self.used += self._separate()
        self.capacity = pagesize - len(self._foot())
        for line in self._head():
            print(line, file=self.stream)
            self.used += 1
        # A page too small for its own furniture still has to make progress,
        # or nothing would ever be written.
        self.capacity = max(self.capacity, self.used + 1)

    def _close(self):
        foot = self._foot()
        if foot:
            while self.used < self.capacity:
                print("", file=self.stream)
                self.used += 1
            for line in foot:
                print(line, file=self.stream)
        self.open = False

    def _separate(self):
        """What opens a page -- SET NEWPAGE: that many blank lines, or a form
        feed for 0.  Returns the lines it used."""
        newpage = getattr(self.settings, "newpage", 1)
        if newpage == 0:
            print("\f", end="", file=self.stream)
            return 0
        for _ in range(newpage):
            print("", file=self.stream)
        return newpage

    def _head(self):
        lines = self._title(self.document.ttitle)
        if self.page == 1:
            # The report's own header sits under the first page's title and
            # above the column headings, as in SQL*Plus.
            lines.extend(self._title(self.document.repheader))
        if self.report.headings_wanted():
            lines.extend(self.report.heading_lines())
        return lines

    def _foot(self):
        if self.settings.pagesize <= 0:
            return []
        return self._title(self.document.btitle)

    def _title(self, title):
        if not title.defined():
            return []
        return title_lines(title, self.settings.linesize, self.page,
                           getattr(self.settings, "numwidth", 10) or 10)


def title_lines(title, width, page, numwidth=10):
    """Lay a TTITLE or BTITLE out in character columns.

    The positioning words move an insertion point along the line; text is
    placed wherever the point has got to, and elements are joined without a
    separator -- which is why the idiom is ``RIGHT 'Page ' SQL.PNO``, with the
    space inside the quotes.
    """
    lines = []
    line = ""
    run = []
    align = "LEFT"
    mask = None
    dirty = False

    def place():
        """Put the pending text at the insertion point."""
        nonlocal line, run, dirty
        if not run:
            return
        text = "".join(run)
        run = []
        if align == "CENTER":
            start = max(len(line), (width - len(text)) // 2)
        elif align == "RIGHT":
            start = max(len(line), width - len(text))
        else:
            start = len(line)
        line = line.ljust(start) + text
        dirty = True

    def end_line():
        nonlocal line, dirty
        place()
        lines.append(line.rstrip())
        line = ""
        dirty = False

    for op, argument in title.elements:
        if op == "TEXT":
            run.append(spec_module.title_element_text(argument, page, mask, numwidth))
        elif op in ("LEFT", "CENTER", "RIGHT"):
            place()
            align = op
        elif op == "SKIP":
            end_line()
            for _ in range(max(0, argument - 1)):
                lines.append("")
        elif op == "COL":
            place()
            line = line.ljust(max(0, argument - 1))
        elif op == "TAB":
            place()
            line = line + " " * max(0, argument)
        elif op == "FORMAT":
            place()
            mask = argument
    place()
    if dirty or not lines:
        lines.append(line.rstrip())
    return lines
