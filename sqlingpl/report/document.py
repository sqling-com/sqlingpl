"""The report as a document: what it contains, not how it looks.

`build` walks a result set once under the BREAK and COMPUTE rules and turns it
into an ordered list of blocks -- rows, break rules, subtotals, blank space,
page breaks -- with every value already rendered through its column's FORMAT.
Nothing here knows about character widths, line counts or pages: those are a
renderer's business, and a renderer targeting HTML or PDF would have no use
for them.

Building the whole document before rendering is also what lets a text renderer
measure a subtotal exactly.  Emitting and measuring at once cannot: the width
of the SUM column has to be fixed before the first row is printed, long before
any subtotal exists, which previously meant bounding it with an estimate.
"""

from __future__ import annotations

from decimal import Decimal

from ..types import is_number, to_decimal
from .spec import default_text


class Column:
    """A column as the finished report sees it."""

    __slots__ = ("index", "name", "heading", "align", "visible", "definition", "numeric")

    def __init__(self, index, name, heading, align, visible, definition):
        self.index = index
        self.name = name
        self.heading = heading         # heading lines: "Dept|No" split on "|"
        self.align = align             # LEFT, RIGHT or CENTER
        self.visible = visible
        self.definition = definition   # the ColumnFormat, or None
        self.numeric = False           # holds numbers (NUMWIDTH applies)

    def __repr__(self):
        return "<Column %s>" % self.name


class Block:
    """One element of the report body."""

    __slots__ = ()


class Row(Block):
    """A data row.  Cells a BREAK suppressed are already blank."""

    __slots__ = ("cells", "values")

    def __init__(self, cells, values):
        self.cells = cells             # column index -> display text
        self.values = values           # column index -> the raw value


class Rule(Block):
    """The line over a computed total: stars under the column that has just
    broken (none for a report-wide total), dashes under each computed column."""

    __slots__ = ("column", "computed")

    def __init__(self, column, computed=()):
        self.column = column
        self.computed = tuple(computed)


class Total(Block):
    """A computed line: one or more subtotals, and the label naming them."""

    __slots__ = ("cells", "label", "label_index", "computes")

    def __init__(self, cells, label, label_index, computes):
        self.cells = cells             # column index -> display text
        self.label = label
        self.label_index = label_index
        self.computes = computes       # the ComputeSpecs that produced it


class Blank(Block):
    """Vertical space asked for by BREAK ... SKIP n."""

    __slots__ = ("count",)

    def __init__(self, count):
        self.count = count


class PageBreak(Block):
    """BREAK ... SKIP PAGE."""

    __slots__ = ()


class Document:
    """A finished report, ready for any renderer."""

    __slots__ = ("columns", "visible", "blocks", "ttitle", "btitle",
                 "repheader", "repfooter")

    def __init__(self, columns, blocks, ttitle, btitle,
                 repheader=None, repfooter=None):
        self.columns = columns
        self.visible = [c for c in columns if c.visible]
        self.blocks = blocks
        self.ttitle = ttitle
        self.btitle = btitle
        self.repheader = repheader
        self.repfooter = repfooter

    def rows(self):
        return [b for b in self.blocks if isinstance(b, Row)]


def build(columns, rows, settings, state):
    """Turn a result set into a Document under the report's rules."""
    return _Builder(columns, rows, settings, state).build()


class _Builder:
    def __init__(self, columns, rows, settings, state):
        self.settings = settings
        self.state = state
        self.names = [str(c) for c in columns]
        self.rows = list(rows)
        self.columns = [self._column(index, name)
                        for index, name in enumerate(self.names)]
        self.visible = [c for c in self.columns if c.visible]
        self.texts = [[self._text(index, row[index])
                       for index in range(len(self.names))]
                      for row in self.rows]

    # -- columns ----------------------------------------------------------

    def _column(self, index, name):
        definition = self.state.column(name)
        # NOPRINT and OFF columns are still available to BREAK and COMPUTE,
        # they simply are not shown -- which is how a report groups by a
        # column it does not display.
        visible = not (definition
                       and (definition.noprint or not definition.enabled))
        # Oracle keeps an unquoted name in capitals, so SQL*Plus heads "deptno"
        # DEPTNO; SQLite hands it back as written.  A mixed-case name came from
        # a quoted alias and stays as it is.
        heading = name.upper() if name == name.lower() else name
        if definition and definition.heading is not None:
            heading = definition.heading
        align = definition.justify if definition and definition.justify else None
        if align is None:
            # Numbers right-align by default, as SQL*Plus does.
            align = "RIGHT" if self._is_numeric(index) else "LEFT"
        column = Column(index, name, heading.split("|"), align, visible,
                        definition)
        column.numeric = self._is_numeric(index)
        return column

    def _is_numeric(self, index):
        for row in self.rows:
            value = row[index]
            if value is not None:
                return is_number(value)
        return False

    def _text(self, index, value):
        definition = self.columns[index].definition
        if definition:
            return definition.render(value, self.settings)
        if value is None:
            return self.settings.null
        return default_text(value, self.settings)

    def _index_of(self, name):
        for index, actual in enumerate(self.names):
            if actual.upper() == name.upper():
                return index
        return None

    # -- the walk ---------------------------------------------------------

    def build(self):
        blocks = []
        accumulators = {id(spec): _Accumulator(spec)
                        for spec in self.state.computes}
        previous = None

        for position, row in enumerate(self.texts):
            if previous is not None:
                for spec in self._breaks_at(row, previous):
                    blocks.extend(self._totals(spec, accumulators))
                    if spec.skip:
                        blocks.append(Blank(spec.skip))
                    if spec.skip_page:
                        blocks.append(PageBreak())
            for spec in self.state.computes:
                index = self._index_of(spec.of_column)
                accumulators[id(spec)].add(
                    None if index is None else self.rows[position][index])
            blocks.append(self._row(position, row, previous))
            previous = row

        # ON REPORT totals, and any group still open at the end.
        if self.texts:
            for spec in self.state.breaks:
                blocks.extend(self._totals(spec, accumulators, final=True))
            # SQL*Plus wants BREAK ON REPORT before a COMPUTE ... ON REPORT
            # will fire, and silently prints nothing otherwise.  Emit the
            # grand total regardless: a missing total is a trap, and this is
            # the same latitude already taken when no BREAK exists at all.
            if not any(spec.column is None for spec in self.state.breaks):
                blocks.extend(self._totals(None, accumulators, final=True))

        return Document(self.columns, blocks,
                        self.state.ttitle, self.state.btitle,
                        self.state.repheader, self.state.repfooter)

    def _row(self, position, row, previous):
        suppressed = self._suppressed(row, previous)
        cells = {c.index: ("" if c.index in suppressed else row[c.index])
                 for c in self.visible}
        # The raw values travel with the row: a renderer that is not laying
        # out characters -- HTML, a chart -- wants the number, not its text.
        values = {c.index: self.rows[position][c.index] for c in self.visible}
        return Row(cells, values)

    # -- breaks -----------------------------------------------------------

    def _breaks_at(self, row, previous):
        """Break specs whose column changed between these two rows.

        Outer breaks fire first, and a change in an outer column implies a
        change in every inner one -- which is what makes nested subtotals come
        out in the right order.
        """
        fired = []
        changed = False
        for spec in self.state.breaks:
            if spec.column is None:
                continue
            index = self._index_of(spec.column)
            if index is None:
                continue
            if changed or row[index] != previous[index]:
                changed = True
                fired.append(spec)
        return fired

    def _suppressed(self, row, previous):
        """Indexes whose repeated value BREAK says to blank out."""
        if previous is None:
            return set()
        hidden = set()
        for spec in self.state.breaks:
            if spec.column is None or spec.duplicates:
                continue
            index = self._index_of(spec.column)
            if index is not None and row[index] == previous[index]:
                hidden.add(index)
            else:
                break            # an outer change makes inner values print again
        return hidden

    # -- computes ---------------------------------------------------------

    def _totals(self, spec, accumulators, final=False):
        """The blocks owed at this break: the rule, and the computed line."""
        target = None if spec is None else spec.column
        if final:
            # At the end, only the report-wide computes are still owed here
            # unless this is a column break closing its last group.
            owed = [c for c in self.state.computes
                    if (target is None and c.on_column is None)
                    or (target is not None and c.on_column
                        and c.on_column.upper() == target.upper())]
        else:
            owed = [c for c in self.state.computes
                    if (c.on_column is None) == (target is None)
                    and (target is None
                         or (c.on_column or "").upper() == target.upper())]
        if not owed:
            return []

        marker = None if target is None else self._index_of(target)
        visible_indexes = {c.index for c in self.visible}

        blocks = []
        # The row of stars sits under the column that broke, and dashes under
        # each computed column -- SQL*Plus's one line over a subtotal; a report
        # total has the dashes alone.  With nothing to mark the line would be
        # blank, and is left out.
        computed = [self._index_of(c.of_column) for c in owed]
        computed = [i for i in computed if i in visible_indexes]
        breaking = self.columns[marker] if marker is not None and marker in visible_indexes else None
        if breaking is not None or computed:
            blocks.append(Rule(breaking, computed))

        cells = {}
        label = None
        label_index = None
        for compute in owed:
            index = self._index_of(compute.of_column)
            if index in visible_indexes:
                # Render the subtotal through the column's own FORMAT, so a
                # money column's total looks like its values.
                cells[index] = self._text(
                    index, accumulators[id(compute)].value())
            if label is None and marker in visible_indexes:
                label, label_index = compute.label, marker
        # A report total's label goes in the first column; a break total's sits
        # under its break column, and with that column NOPRINT there is no label
        # at all -- SQL*Plus prints the figure alone.
        if label is None and self.visible and marker is None:
            label, label_index = owed[0].label, self.visible[0].index
        if label_index is not None:
            cells.setdefault(label_index, label)

        blocks.append(Total(cells, label, label_index, owed))
        for compute in owed:
            accumulators[id(compute)].reset()
        return blocks


class _Accumulator:
    """Running state for one COMPUTE."""

    __slots__ = ("spec", "count", "total", "low", "high")

    def __init__(self, spec):
        self.spec = spec
        self.reset()

    def reset(self):
        self.count = 0
        self.total = Decimal(0)
        self.low = None
        self.high = None

    def add(self, value):
        if value is None:
            return
        self.count += 1
        if is_number(value):
            number = to_decimal(value)
            self.total += number
            self.low = number if self.low is None else min(self.low, number)
            self.high = number if self.high is None else max(self.high, number)
        else:
            self.low = value if self.low is None else min(self.low, value)
            self.high = value if self.high is None else max(self.high, value)

    def value(self):
        """The computed result, unformatted -- the caller applies the column's
        FORMAT so a subtotal matches the values above it."""
        function = self.spec.function
        if function in ("COUNT", "NUMBER", "NUM"):
            return Decimal(self.count)
        if function == "SUM":
            return self.total
        if function == "AVG":
            return None if not self.count else self.total / Decimal(self.count)
        if function == "MIN":
            return self.low
        if function == "MAX":
            return self.high
        return None
