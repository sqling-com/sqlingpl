"""The report document -- the format-independent layer under the text output.

These tests never render anything.  They exist to keep the seam honest: a
future HTML or PDF renderer consumes exactly what is asserted here, so if the
document ever starts leaking character widths or page geometry, this file is
where it should hurt first.
"""

import pytest

from sqlingpl import report
from sqlingpl.report import document as doc
from sqlingpl.settings import Settings

COLUMNS = ["deptno", "ename", "sal"]
ROWS = [
    (10, "CLARK", 2450),
    (10, "KING", 5000),
    (20, "FORD", 3000),
    (20, "SMITH", 800),
]


@pytest.fixture
def settings():
    return Settings()


@pytest.fixture
def state():
    return report.ReportState()


def build(state, settings, columns=COLUMNS, rows=ROWS):
    return report.build(columns, rows, settings, state)


def say(state, command, *words):
    """Apply a report command the way the interpreter would."""
    {"COLUMN": report.apply_column,
     "BREAK": report.apply_break,
     "COMPUTE": report.apply_compute}[command](state, list(words), lambda _: None)


def kinds(document):
    return [type(block).__name__ for block in document.blocks]


# ---------------------------------------------------------------------------
# Columns
# ---------------------------------------------------------------------------

def test_every_column_appears_with_its_heading_split_into_lines(state, settings):
    say(state, "COLUMN", "deptno", "HEADING", "Dept|No")
    document = build(state, settings)
    assert [c.name for c in document.columns] == COLUMNS
    assert document.columns[0].heading == ["Dept", "No"]
    assert document.columns[1].heading == ["ENAME"]       # Oracle's capitals


def test_numbers_align_right_and_text_left_without_being_told(state, settings):
    document = build(state, settings)
    assert [c.align for c in document.columns] == ["RIGHT", "LEFT", "RIGHT"]


def test_justify_overrides_the_inferred_alignment(state, settings):
    say(state, "COLUMN", "sal", "JUSTIFY", "LEFT")
    assert build(state, settings).columns[2].align == "LEFT"


def test_a_hidden_column_is_kept_but_marked(state, settings):
    say(state, "COLUMN", "deptno", "NOPRINT")
    document = build(state, settings)
    assert len(document.columns) == 3          # still there for BREAK to use
    assert document.columns[0].visible is False
    assert [c.name for c in document.visible] == ["ename", "sal"]


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

def test_a_row_carries_both_display_text_and_the_raw_value(state, settings):
    say(state, "COLUMN", "sal", "FORMAT", "$99,990.00")
    first = build(state, settings).rows()[0]
    assert first.cells[2] == " $2,450.00"       # the mask reserves a sign
    assert first.values[2] == 2450             # what a chart or HTML wants


def test_a_break_blanks_the_repeated_cell_in_the_document(state, settings):
    say(state, "BREAK", "ON", "deptno")
    rows = build(state, settings).rows()
    assert rows[0].cells[0] == "10"
    assert rows[1].cells[0] == ""
    assert rows[2].cells[0] == "20"


def test_duplicates_keeps_the_repeated_value(state, settings):
    say(state, "BREAK", "ON", "deptno", "DUPLICATES")
    assert build(state, settings).rows()[1].cells[0] == "10"


# ---------------------------------------------------------------------------
# Structure
# ---------------------------------------------------------------------------

def test_a_break_produces_a_rule_a_total_and_the_space_asked_for(state, settings):
    say(state, "BREAK", "ON", "deptno", "SKIP", "2")
    say(state, "COMPUTE", "SUM", "OF", "sal", "ON", "deptno")
    document = build(state, settings)
    assert kinds(document) == [
        "Row", "Row",                          # department 10
        "Rule", "Total", "Blank",              # its subtotal, then the gap
        "Row", "Row",                          # department 20
        "Rule", "Total",                       # its subtotal
    ]                                          # no ON REPORT compute, no total
    assert document.blocks[4].count == 2


def test_skip_page_becomes_a_page_break_block(state, settings):
    say(state, "BREAK", "ON", "deptno", "SKIP", "PAGE")
    assert "PageBreak" in kinds(build(state, settings))


def test_a_total_knows_its_label_and_where_the_label_goes(state, settings):
    say(state, "BREAK", "ON", "deptno")
    say(state, "COMPUTE", "SUM", "LABEL", "subtotal", "OF", "sal", "ON", "deptno")
    total = [b for b in build(state, settings).blocks
             if isinstance(b, doc.Total)][0]
    assert total.label == "subtotal"
    assert total.label_index == 0               # the column that broke
    assert total.cells[2] == "7450"


def test_a_report_total_labels_the_first_visible_column(state, settings):
    say(state, "COMPUTE", "SUM", "OF", "sal", "ON", "REPORT")
    total = [b for b in build(state, settings).blocks
             if isinstance(b, doc.Total)][0]
    assert total.label_index == 0
    assert total.cells[2] == "11250"


def test_a_hidden_break_column_rules_only_the_computed_column(state, settings):
    # SQL*Plus: no stars (the break column is not shown), dashes over the total,
    # and the total has no label.
    say(state, "COLUMN", "deptno", "NOPRINT")
    say(state, "BREAK", "ON", "deptno")
    say(state, "COMPUTE", "SUM", "OF", "sal", "ON", "deptno")
    blocks = build(state, settings).blocks
    rule = [b for b in blocks if isinstance(b, doc.Rule)][0]
    assert rule.column is None and rule.computed
    total = [b for b in blocks if isinstance(b, doc.Total)][0]
    assert total.label_index is None


def test_the_computes_behind_a_total_travel_with_it(state, settings):
    say(state, "COMPUTE", "AVG", "OF", "sal", "ON", "REPORT")
    total = [b for b in build(state, settings).blocks
             if isinstance(b, doc.Total)][0]
    assert [c.function for c in total.computes] == ["AVG"]


def test_an_empty_result_produces_no_blocks(state, settings):
    say(state, "COMPUTE", "SUM", "OF", "sal", "ON", "REPORT")
    assert build(state, settings, rows=[]).blocks == []


# ---------------------------------------------------------------------------
# The seam itself
# ---------------------------------------------------------------------------

def test_the_document_holds_no_widths_or_pages(state, settings):
    say(state, "COLUMN", "sal", "FORMAT", "$99,990.00")
    document = build(state, settings)
    leaked = [name for name in ("width", "widths", "page", "pagesize", "line")
              if any(hasattr(block, name) for block in document.blocks)
              or hasattr(document, name)]
    assert leaked == []


def test_a_renderer_is_chosen_by_name(state, settings):
    assert "text" in report.RENDERERS
    assert report.DEFAULT_FORMAT == "text"


def test_an_alternative_renderer_needs_only_the_document(state, settings):
    """Stand in for the HTML renderer: prove the model is enough to build one."""
    say(state, "BREAK", "ON", "deptno")
    say(state, "COMPUTE", "SUM", "OF", "sal", "ON", "deptno")

    def render_html(document, stream, settings, state):
        print("<table>", file=stream)
        print("<tr>%s</tr>" % "".join(
            "<th>%s</th>" % " ".join(c.heading) for c in document.visible),
            file=stream)
        for block in document.blocks:
            if isinstance(block, doc.Row):
                print("<tr>%s</tr>" % "".join(
                    '<td style="text-align:%s">%s</td>'
                    % (c.align.lower(), block.cells[c.index])
                    for c in document.visible), file=stream)
            elif isinstance(block, doc.Total):
                print('<tr class="total">%s</tr>' % "".join(
                    "<td>%s</td>" % block.cells.get(c.index, "")
                    for c in document.visible), file=stream)
        print("</table>", file=stream)

    import io
    stream = io.StringIO()
    report.RENDERERS["html"] = render_html
    try:
        report.render(COLUMNS, ROWS, stream, settings, state, format="html")
    finally:
        del report.RENDERERS["html"]

    html = stream.getvalue()
    assert "<th>Dept No</th>" not in html          # heading was not mangled
    assert '<td style="text-align:right">2450</td>' in html
    assert '<tr class="total">' in html
    assert "7450" in html and "3800" in html       # both subtotals
    assert "\f" not in html                        # no text pagination leaked
