"""SQL*Plus report formatting: COLUMN, BREAK, COMPUTE, TTITLE and BTITLE.

The five commands interlock, which is why they live together: COLUMN decides
each column's heading and format, BREAK decides where groups end and whether
repeated values are suppressed, COMPUTE emits subtotals at those breaks, and
the titles bracket the pages that result.

The work is in three layers, so that the SQL*Plus text layout is a choice
rather than an assumption:

    spec      what the user asked for -- the COLUMN/BREAK/COMPUTE/TTITLE
              declarations and the commands that build them
    document  what the report is -- a result set walked once into rows,
              break rules, subtotals and page breaks, values already
              formatted, with no notion of width or page
    text      how it looks -- the fixed-width SQL*Plus renderer, and the
              only layer that knows about LINESIZE, PAGESIZE or wrapping

A renderer for HTML or PDF is a fourth module implementing `render(document,
stream, settings, state)` and an entry in RENDERERS; it would reuse the first
two layers unchanged.  The document deliberately carries each row's raw
values alongside its display text, since a renderer that is not laying out
characters wants the number rather than the string.

Defining any of the five switches result output from the bordered grid to the
report layout: a subtotal inside a box would look wrong, and these commands
exist to produce SQL*Plus-shaped reports.  CLEAR COLUMNS/BREAKS/COMPUTES puts
the grid back.
"""

from __future__ import annotations

from . import document as document_module
from . import text as text_module
from .document import (Blank, Block, Column, Document, PageBreak, Row, Rule,
                       Total, build)
from .spec import (FUNCTIONS, BreakSpec, ColumnFormat, ComputeSpec,
                   ReportState, Title, apply_break, apply_column,
                   apply_compute, apply_title, default_text)

# Output formats a report can be rendered in.  Adding one means writing a
# module with a render(document, stream, settings, state) function and naming
# it here; nothing in spec or document needs to change.
RENDERERS = {
    "text": text_module.render,
}

DEFAULT_FORMAT = "text"

__all__ = [
    "Blank", "Block", "BreakSpec", "Column", "ColumnFormat", "ComputeSpec",
    "Document", "FUNCTIONS", "PageBreak", "RENDERERS", "ReportState", "Row",
    "Rule", "Title", "Total", "apply_break", "apply_column", "apply_compute",
    "apply_title", "build", "default_text", "render",
]


def render(columns, rows, stream, settings, state, format=DEFAULT_FORMAT):
    """Emit a result set under the COLUMN / BREAK / COMPUTE rules."""
    report = document_module.build(columns, rows, settings, state)
    RENDERERS[format](report, stream, settings, state)
