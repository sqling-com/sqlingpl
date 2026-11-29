"""COLUMN, BREAK, COMPUTE and CLEAR -- SQL*Plus report formatting."""

import pytest

from sqlingpl.errors import PlsqlError

SCHEMA = """
CREATE TABLE emp (deptno INTEGER, ename VARCHAR2(20), job VARCHAR2(12),
                  sal NUMBER, comm NUMBER);
INSERT INTO emp VALUES (10,'CLARK','MANAGER',2450,NULL);
INSERT INTO emp VALUES (10,'KING','PRESIDENT',5000,NULL);
INSERT INTO emp VALUES (10,'MILLER','CLERK',1300,NULL);
INSERT INTO emp VALUES (20,'SMITH','CLERK',800,NULL);
INSERT INTO emp VALUES (20,'FORD','ANALYST',3000,NULL);
INSERT INTO emp VALUES (30,'ALLEN','SALESMAN',1600,300);
"""

QUERY = "SELECT deptno, ename, sal FROM emp ORDER BY deptno, ename;\n"


class _Page:
    """The session, with each report read from its first printed line: every
    page opens with SET NEWPAGE's blank line (as SQL*Plus prints it -- see
    test_sqlplus_reports.py, against SQL*Plus's own output), and these tests
    are about what follows it."""

    def __init__(self, session):
        self.session = session

    def run(self, source):
        out = self.session.run(source)
        return out[1:] if out and out[0] == "" else out

    def __getattr__(self, name):
        return getattr(self.session, name)


@pytest.fixture
def emp(session):
    session.run("SET FEEDBACK OFF\n" + SCHEMA)
    return _Page(session)


def lines(out):
    return [line for line in out if line.strip()]


# ---------------------------------------------------------------------------
# Switching layouts
# ---------------------------------------------------------------------------

def test_the_grid_is_used_until_a_report_command_appears(emp):
    assert emp.run(QUERY)[0].startswith("+")


def test_a_column_format_switches_to_the_report_layout(emp):
    out = emp.run("COLUMN sal FORMAT 9999\n" + QUERY)
    assert not any(line.startswith("+") for line in out)
    assert set(out[1]) <= {"-", " "}          # headings underlined instead


def test_clear_columns_restores_the_grid(emp):
    emp.run("COLUMN sal FORMAT 9999\n")
    assert emp.run("CLEAR COLUMNS\n" + QUERY)[0].startswith("+")


def test_clear_breaks_restores_the_grid(emp):
    emp.run("BREAK ON deptno\n")
    assert emp.run("CLEAR BREAKS\n" + QUERY)[0].startswith("+")


def test_clear_computes_restores_the_grid(emp):
    emp.run("COMPUTE SUM OF sal ON REPORT\n")
    assert emp.run("CLEAR COMPUTES\n" + QUERY)[0].startswith("+")


def test_clear_takes_several_targets_at_once(emp):
    """SQL*Plus's canonical "put the formatting away" line is
    ``CLEAR COLUMNS BREAKS COMPUTES`` -- one command clears all three.
    Only clearing the first target would leave a report script with the
    sums it just tried to remove."""
    emp.run("COLUMN sal FORMAT 9999\n"
            "BREAK ON deptno\n"
            "COMPUTE SUM OF sal ON REPORT\n")
    out = emp.run("CLEAR COLUMNS BREAKS COMPUTES\n" + QUERY)
    # The grid returns (BREAK / COMPUTE both take the report out of grid
    # mode) and no compute row appears at the tail.
    assert out[0].startswith("+")
    assert not any("sum" in line.lower() for line in out)


def test_a_bare_column_definition_does_not_switch_layout(emp):
    # "COLUMN sal" with no attributes only queries; it should not take over.
    emp.run("COLUMN sal\n")
    assert emp.run(QUERY)[0].startswith("+")


# ---------------------------------------------------------------------------
# COLUMN
# ---------------------------------------------------------------------------

def test_heading_replaces_the_column_name(emp):
    out = emp.run("COLUMN sal HEADING 'Salary'\n" + QUERY)
    assert "Salary" in out[0]
    assert "sal " not in out[0]


def test_a_pipe_splits_the_heading_over_lines(emp):
    out = emp.run("COLUMN deptno HEADING 'Dept|No'\n" + QUERY)
    assert out[0].strip().startswith("Dept")
    assert out[1].strip().startswith("No")


def test_a_number_format_is_applied(emp):
    out = emp.run("COLUMN sal FORMAT $99,990.00\n" + QUERY)
    assert any("$2,450.00" in line for line in out)


def test_a_character_format_sets_the_width(emp):
    out = emp.run("COLUMN ename FORMAT A4\nCOLUMN ename TRUNCATED\n" + QUERY)
    assert any("MILL" in line and "MILLER" not in line for line in out)


def test_wrapped_is_the_default_for_a_narrow_column(emp):
    out = emp.run("COLUMN ename FORMAT A4\n" + QUERY)
    text = "\n".join(out)
    assert "MILL" in text and "ER" in text        # continued on the next line


def test_noprint_hides_a_column(emp):
    out = emp.run("COLUMN deptno NOPRINT\n" + QUERY)
    assert "DEPTNO" not in out[0]
    assert "ENAME" in out[0]


def test_null_text_per_column(emp):
    out = emp.run("COLUMN comm NULL '(none)'\n"
                  "SELECT ename, comm FROM emp ORDER BY ename;\n")
    assert any("(none)" in line for line in out)


def test_justify(emp):
    out = emp.run("COLUMN ename JUSTIFY RIGHT FORMAT A10\n" + QUERY)
    assert any(line.rstrip().endswith("     CLARK") or "     CLARK" in line
               for line in out)


def test_numbers_right_align_by_default(emp):
    out = emp.run("COLUMN sal FORMAT 99999\n" + QUERY)
    data = [line for line in out if "CLARK" in line][0]
    assert data.rstrip().endswith("2450")


def test_column_off_hides_it_and_on_restores_it(emp):
    assert "deptno" not in "\n".join(emp.run("COLUMN deptno OFF\n" + QUERY))
    assert "deptno" in "\n".join(emp.run("COLUMN deptno ON\n" + QUERY))


def test_column_clear_removes_one_definition(emp):
    emp.run("COLUMN sal FORMAT $99,990.00\nCOLUMN deptno HEADING 'D'\n")
    out = emp.run("COLUMN sal CLEAR\n" + QUERY)
    assert not any("$2,450.00" in line for line in out)
    assert "D" in out[0]                        # the other definition survives


def test_column_like_copies_another(emp):
    out = emp.run("COLUMN sal FORMAT $99,990.00\n"
                  "COLUMN comm LIKE sal\n"
                  "SELECT ename, comm FROM emp WHERE comm IS NOT NULL;\n")
    assert any("$300.00" in line for line in out)


def test_column_with_no_arguments_lists_the_definitions(emp):
    out = emp.run("COLUMN sal FORMAT 9999 HEADING 'Pay'\nCOLUMN\n")
    assert out == ["COLUMN SAL HEADING 'Pay' FORMAT 9999"]


def test_column_with_a_name_shows_that_one(emp):
    emp.run("COLUMN sal FORMAT 9999\n")
    assert "FORMAT 9999" in emp.run("COLUMN sal\n")[0]


def test_an_undefined_column_says_so(emp):
    assert "not defined" in emp.run("COLUMN nope\n")[0]


def test_an_unknown_attribute_is_reported(emp):
    with pytest.raises(PlsqlError) as info:
        emp.run("COLUMN sal NONSENSE\n")
    assert "unknown COLUMN attribute" in str(info.value)


def test_an_attribute_missing_its_value_is_reported(emp):
    with pytest.raises(PlsqlError) as info:
        emp.run("COLUMN sal FORMAT\n")
    assert "needs a value" in str(info.value)


# ---------------------------------------------------------------------------
# BREAK
# ---------------------------------------------------------------------------

def test_break_suppresses_repeated_values(emp):
    out = emp.run("BREAK ON deptno\n" + QUERY)
    data = [line for line in out[2:] if line.strip()]
    assert data[0].strip().startswith("10")
    assert not data[1].strip().startswith("10")      # blanked


def test_break_skip_inserts_blank_lines(emp):
    out = emp.run("BREAK ON deptno SKIP 2\n" + QUERY)
    # Two blank lines between the last dept-10 row and the first dept-20 row.
    joined = "\n".join(out)
    assert "\n\n\n" in joined


def test_break_duplicates_keeps_repeating_the_value(emp):
    out = emp.run("BREAK ON deptno DUPLICATES\n" + QUERY)
    tens = [line for line in out if line.strip().startswith("10")]
    assert len(tens) == 3


def test_nested_breaks(emp):
    out = emp.run("BREAK ON deptno ON job\n"
                  "SELECT deptno, job, ename FROM emp ORDER BY deptno, job;\n")
    assert any("CLERK" in line for line in out)


def test_break_with_no_arguments_lists_it(emp):
    emp.run("BREAK ON deptno SKIP 2\n")
    assert emp.run("BREAK\n") == ["BREAK ON DEPTNO SKIP 2"]


def test_break_without_a_definition_says_so(emp):
    assert emp.run("BREAK\n") == ["no BREAK defined"]


def test_break_requires_on(emp):
    with pytest.raises(PlsqlError) as info:
        emp.run("BREAK deptno\n")
    assert "BREAK expects ON" in str(info.value)


def test_break_skip_needs_a_number_or_page(emp):
    with pytest.raises(PlsqlError) as info:
        emp.run("BREAK ON deptno SKIP soon\n")
    assert "a number or PAGE" in str(info.value)


# ---------------------------------------------------------------------------
# COMPUTE
# ---------------------------------------------------------------------------

def test_compute_sum_at_a_break(emp):
    out = emp.run("BREAK ON deptno\nCOMPUTE SUM OF sal ON deptno\n" + QUERY)
    text = "\n".join(out)
    assert "8750" in text and "3800" in text and "1600" in text


def test_compute_sum_on_report(emp):
    out = emp.run("COMPUTE SUM OF sal ON REPORT\n" + QUERY)
    assert any("14150" in line for line in out)


def test_a_subtotal_uses_the_columns_format(emp):
    out = emp.run("COLUMN sal FORMAT $99,990.00\n"
                  "BREAK ON deptno\nCOMPUTE SUM OF sal ON deptno\n" + QUERY)
    assert any("$8,750.00" in line for line in out)


def test_compute_count(emp):
    out = emp.run("BREAK ON deptno\nCOMPUTE COUNT OF ename ON deptno\n" + QUERY)
    assert any(line.strip().endswith("3") for line in out)


def test_compute_avg(emp):
    out = emp.run("COMPUTE AVG OF sal ON REPORT\n" + QUERY)
    # 14150 / 6
    assert any("2358" in line for line in out)


def test_compute_min_and_max(emp):
    out = emp.run("COMPUTE MIN OF sal ON REPORT\nCOMPUTE MAX OF sal ON REPORT\n"
                  + QUERY)
    text = "\n".join(out)
    assert "800" in text and "5000" in text


def test_compute_label(emp):
    out = emp.run("BREAK ON deptno\n"
                  "COMPUTE SUM LABEL Total OF sal ON deptno\n" + QUERY)
    assert any("Total" in line for line in out)


def test_a_noprint_break_column_still_groups(emp):
    out = emp.run("COLUMN deptno NOPRINT\nBREAK ON deptno SKIP 1\n"
                  "COMPUTE COUNT OF ename ON deptno\n" + QUERY)
    assert "deptno" not in out[0]
    assert [line for line in lines(out) if line.strip() == "3"]


def test_compute_with_no_arguments_lists_it(emp):
    emp.run("COMPUTE AVG OF sal ON deptno\n")
    assert emp.run("COMPUTE\n") == ["COMPUTE AVG OF SAL ON DEPTNO"]


def test_an_unknown_compute_function_is_reported(emp):
    with pytest.raises(PlsqlError) as info:
        emp.run("COMPUTE MEDIAN OF sal ON deptno\n")
    assert "COMPUTE expects one of" in str(info.value)


def test_compute_needs_of(emp):
    with pytest.raises(PlsqlError) as info:
        emp.run("COMPUTE SUM sal ON deptno\n")
    assert "needs OF" in str(info.value)


def test_compute_needs_on(emp):
    with pytest.raises(PlsqlError) as info:
        emp.run("COMPUTE SUM OF sal\n")
    assert "needs ON" in str(info.value)


# ---------------------------------------------------------------------------
# CLEAR
# ---------------------------------------------------------------------------

def test_clear_timing(session):
    session.run("SET TIMING ON\n")
    session.run("CLEAR TIMING\n")
    assert session.run("SHOW TIMING\n") == ["timing OFF"]


def test_clear_screen_emits_the_escape(session):
    assert "\033[2J" in "".join(session.run("CLEAR SCREEN\n"))


def test_clear_buffer_is_accepted(session):
    assert session.run("CLEAR BUFFER\n") == []


def test_clear_needs_a_target(session):
    with pytest.raises(PlsqlError) as info:
        session.run("CLEAR\n")
    assert "CLEAR needs" in str(info.value)


def test_clear_of_something_unknown_is_reported(session):
    with pytest.raises(PlsqlError) as info:
        session.run("CLEAR NONSENSE\n")
    assert "cannot CLEAR" in str(info.value)


# ---------------------------------------------------------------------------
# Interaction with the rest
# ---------------------------------------------------------------------------

def test_sqlformat_wins_over_the_report_layout(emp):
    # An explicit export format is a deliberate choice; honour it.
    out = emp.run("COLUMN sal FORMAT 9999\nSET SQLFORMAT csv\n" + QUERY)
    assert out[0] == "deptno,ename,sal"
    emp.run("SET SQLFORMAT default\n")


def test_heading_off_suppresses_the_headings(emp):
    out = emp.run("COLUMN sal FORMAT 9999\nSET HEADING OFF\n" + QUERY)
    assert "ename" not in "\n".join(out)


def test_feedback_still_reports(emp):
    out = emp.run("COLUMN sal FORMAT 9999\nSET FEEDBACK ON\n" + QUERY)
    assert "6 rows selected." in out


def test_internal_listings_keep_the_grid(emp):
    out = emp.run("COLUMN sal FORMAT 9999\nSHOW TABLES\n")
    assert any(line.startswith("+") for line in out)


def test_a_report_can_be_spooled(emp, tmp_path):
    path = str(tmp_path / "report.lst")
    emp.run("COLUMN sal FORMAT $99,990.00\nBREAK ON deptno\n"
            "COMPUTE SUM OF sal ON deptno\nSPOOL %s\n" % path + QUERY +
            "SPOOL OFF\n")
    with open(path) as handle:
        text = handle.read()
    assert "$8,750.00" in text


def test_a_subtotal_wider_than_its_column_is_not_truncated(emp):
    # Four-digit salaries sum to five digits; the column has to widen.
    out = emp.run("COMPUTE SUM OF sal ON REPORT\n" + QUERY)
    assert any("14150" in line for line in out)
    assert not any("1415 " in line for line in out)


# ---------------------------------------------------------------------------
# TTITLE / BTITLE, and the pagination they need
# ---------------------------------------------------------------------------

def test_a_title_is_centred_and_switches_to_the_report_layout(emp):
    out = emp.run("SET LINESIZE 40\nTTITLE 'Monthly Report'\n" + QUERY)
    assert not any(line.startswith("+") for line in out)
    assert out[0] == "Monthly Report".center(40).rstrip()


def test_the_old_form_takes_every_word_as_the_title(emp):
    out = emp.run("TTITLE Monthly Payroll Report\n" + QUERY)
    assert out[0].strip() == "Monthly Payroll Report"


def test_positioning_words_place_text_on_the_line(emp):
    out = emp.run("SET LINESIZE 40\nTTITLE LEFT 'Acme' RIGHT 'Payroll'\n" + QUERY)
    assert out[0] == "Acme" + " " * (40 - len("AcmePayroll")) + "Payroll"


def test_skip_ends_the_line_and_adds_blanks(emp):
    out = emp.run("TTITLE LEFT 'one' SKIP 2 LEFT 'two'\n" + QUERY)
    assert out[:3] == ["one", "", "two"]


def test_col_moves_to_a_column(emp):
    out = emp.run("TTITLE COL 10 'here'\n" + QUERY)
    assert out[0] == " " * 9 + "here"


def test_sql_pno_is_the_page_number(emp):
    # Unformatted, a number in NUMWIDTH (10), right-justified -- as SQL*Plus prints it.
    out = emp.run("SET PAGESIZE 6\nTTITLE LEFT 'Page ' SQL.PNO\n" + QUERY)
    # Six lines a page -- blank, title, heading, underline, two rows: three
    # pages for six rows, as SQL*Plus prints it.
    assert [line for line in out if line.startswith("Page")] == \
        ["Page          1", "Page          2", "Page          3"]


def test_a_title_format_applies_to_the_page_number(emp):
    out = emp.run("TTITLE LEFT 'Page' FORMAT 099 SQL.PNO\n" + QUERY)
    assert out[0] == "Page 001"


def test_btitle_sits_at_the_foot_of_the_page(emp):
    out = emp.run("SET PAGESIZE 8\nBTITLE LEFT 'end of page'\n" + QUERY)
    # PAGESIZE counts every line -- the NEWPAGE blank too -- so the footer is the
    # page's eighth line, the seventh after that blank.
    assert out[6] == "end of page"


def test_a_short_last_page_is_padded_so_btitle_stays_at_the_foot(emp):
    out = emp.run("SET PAGESIZE 8\nBTITLE LEFT 'foot'\n" + QUERY)
    assert out[-1] == "foot"
    assert len(out) == 8 + 8 - 1          # two full pages, read from after the first blank


def test_headings_repeat_on_each_page(emp):
    out = emp.run("SET PAGESIZE 6\nCOLUMN sal FORMAT 9999\n" + QUERY)
    assert out.count("    DEPTNO ENAME    SAL") == 2


def test_pagesize_zero_suppresses_titles_headings_and_paging(emp):
    out = emp.run("SET PAGESIZE 0\nTTITLE 'Report'\nBTITLE 'End'\n" + QUERY)
    assert not any("Report" in line or "End" in line for line in out)
    assert len(lines(out)) == 6           # the data rows, nothing else


def test_newpage_sets_the_gap_between_pages(emp):
    out = emp.run("SET PAGESIZE 6\nSET NEWPAGE 3\nCOLUMN sal FORMAT 9999\n"
                  + QUERY)
    first = out.index("    DEPTNO ENAME    SAL")
    second = out.index("    DEPTNO ENAME    SAL", first + 1)
    assert out[second - 3:second] == ["", "", ""]


def test_newpage_zero_sends_a_form_feed(emp):
    text = emp.raw("SET PAGESIZE 6\nSET NEWPAGE 0\nCOLUMN sal FORMAT 9999\n"
                   + QUERY)
    assert "\f" in text


def test_title_off_and_on(emp):
    assert not any("Report" in line
                   for line in emp.run("TTITLE 'Report'\nTTITLE OFF\n" + QUERY))
    out = emp.run("TTITLE 'Report'\nTTITLE OFF\nTTITLE ON\n" + QUERY)
    assert out[0].strip() == "Report"


def test_show_ttitle_echoes_the_definition(emp):
    assert emp.run("SHOW TTITLE") == ["TTITLE is not defined"]
    out = emp.run("TTITLE LEFT 'Acme Corp' RIGHT 'Page ' SQL.PNO\nSHOW TTITLE")
    assert out == ["TTITLE ON: LEFT 'Acme Corp' RIGHT 'Page ' SQL.PNO"]


def test_break_skip_page_starts_a_new_page(emp):
    out = emp.run("SET PAGESIZE 20\nTTITLE LEFT 'P' SQL.PNO\n"
                  "BREAK ON deptno SKIP PAGE\nCOLUMN sal FORMAT 9999\n" + QUERY)
    assert [line for line in out if line.startswith("P")] == \
        ["P         1", "P         2", "P         3"]


def test_skip_page_on_the_last_group_leaves_no_empty_page(emp):
    out = emp.run("SET PAGESIZE 20\nTTITLE LEFT 'P' SQL.PNO\n"
                  "BREAK ON deptno SKIP PAGE\nCOLUMN sal FORMAT 9999\n" + QUERY)
    assert out[-1].strip() != "" and not out[-1].startswith("P")


def test_a_quoted_heading_keeps_its_spaces(emp):
    out = emp.run("COLUMN ename HEADING 'Employee Name' FORMAT A14\n" + QUERY)
    assert "Employee Name" in out[0]


def test_a_report_total_does_not_need_break_on_report(emp):
    out = emp.run("BREAK ON deptno\nCOMPUTE SUM OF sal ON REPORT\n"
                  "COLUMN sal FORMAT 99999\n" + QUERY)
    assert "14150" in "\n".join(out)


def test_titles_and_computes_share_the_page(emp):
    out = emp.run("SET PAGESIZE 30\nTTITLE CENTER 'Payroll'\n"
                  "BTITLE CENTER 'confidential'\n"
                  "BREAK ON deptno\nCOMPUTE SUM OF sal ON REPORT\n"
                  "COLUMN sal FORMAT 99999\n" + QUERY)
    assert out[0].strip() == "Payroll"
    assert out[-1].strip() == "confidential"
    assert "14150" in "\n".join(out)


def test_a_title_may_continue_across_lines(emp):
    out = emp.run("SET LINESIZE 40\n"
                  "TTITLE LEFT 'one' -\n       RIGHT 'two'\n" + QUERY)
    assert out[0] == "one" + " " * (40 - 6) + "two"


def test_a_trailing_minus_in_sql_is_still_a_subtraction(emp):
    out = emp.run("SELECT sal -\n comm AS net FROM emp WHERE comm IS NOT NULL;\n")
    assert "1300" in "\n".join(out)


def test_a_break_skip_is_not_carried_to_the_top_of_a_page(emp):
    out = emp.run("SET PAGESIZE 9\nCOLUMN sal FORMAT 9999\n"
                  "BREAK ON deptno SKIP 1\n" + QUERY)
    underline = [i for i, line in enumerate(out) if set(line) <= {"-", " "}
                 and line.strip()]
    for index in underline:
        assert out[index + 1].strip(), "page opened with a blank line"


def test_a_report_label_is_not_truncated_by_a_data_width(emp):
    out = emp.run("COLUMN sal FORMAT 99999\n"
                  "COMPUTE SUM LABEL 'TOTAL' OF sal ON REPORT\n" + QUERY)
    assert out[-1].startswith("TOTAL")


def test_a_number_column_is_as_wide_as_its_heading(emp):
    # SQL*Plus: DEPTNO over FORMAT 999 is six wide, so the label fits whole.
    out = emp.run("COLUMN deptno FORMAT 999\nCOLUMN sal FORMAT 99999\n"
                  "COMPUTE SUM LABEL 'TOTAL' OF sal ON REPORT\n" + QUERY)
    assert out[-1].startswith("TOTAL ")


# ---------------------------------------------------------------------------
# REPHEADER / REPFOOTER -- titles of the report rather than of each page
# ---------------------------------------------------------------------------

def test_repheader_appears_once_under_the_page_title(emp):
    out = emp.run("SET PAGESIZE 8\nSET LINESIZE 40\n"
                  "TTITLE CENTER 'ACME'\nREPHEADER CENTER 'Salary Report'\n"
                  + QUERY)
    assert out[0].strip() == "ACME"
    assert out[1].strip() == "Salary Report"
    assert len([line for line in out if "Salary Report" in line]) == 1


def test_the_page_title_still_repeats_while_the_repheader_does_not(emp):
    out = emp.run("SET PAGESIZE 8\nSET LINESIZE 40\n"
                  "TTITLE CENTER 'ACME'\nREPHEADER CENTER 'Once'\n" + QUERY)
    assert len([line for line in out if "ACME" in line]) > 1
    assert len([line for line in out if "Once" in line]) == 1


def test_repfooter_appears_once_at_the_end(emp):
    out = emp.run("SET PAGESIZE 30\nSET LINESIZE 40\n"
                  "REPFOOTER CENTER 'End of report'\n" + QUERY)
    assert out[-1].strip() == "End of report"


def test_repfooter_sits_above_the_page_footer(emp):
    """BTITLE is the foot of the page; REPFOOTER is the end of the report."""
    out = emp.run("SET PAGESIZE 30\nSET LINESIZE 40\n"
                  "BTITLE CENTER '- page -'\n"
                  "REPFOOTER CENTER 'End of report'\n" + QUERY)
    assert out[-1].strip() == "- page -"
    body = [line for line in out if line.strip()]
    assert body[-2].strip() == "End of report"


def test_repheader_off(emp):
    out = emp.run("REPHEADER CENTER 'Gone'\nREPHEADER OFF\n" + QUERY)
    assert not any("Gone" in line for line in out)


def test_a_repheader_alone_switches_to_the_report_layout(emp):
    out = emp.run("REPHEADER CENTER 'Report'\n" + QUERY)
    assert not any(line.startswith("+") for line in out)
