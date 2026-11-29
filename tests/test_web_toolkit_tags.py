"""HTF / HTP: the Web Toolkit's tag packages, with Oracle's parameter names and markup
(Oracle 23ai/26ai's: see tests/test_htp_complete.py)."""
from sqlingpl.interpreter import Interpreter  # noqa: F401
from sqlingpl import packages  # noqa: F401
from sqlingpl.packages import SUPPLIED


def htf(name, *args):
    return SUPPLIED["HTF." + name](None, list(args))


def test_attributes_are_not_dropped():
    assert htf("TABLEOPEN", "BORDER=1", None, None, None, 'class="g"') == '<table  BORDER=1 class="g">'      # Oracle's two spaces
    assert htf("TABLEDATA", "x", "right", None, None, None, "2") == '<td align="right" colspan="2">x</td>'
    assert htf("BOLD", "b", 'id="k"') == '<b id="k">b</b>'


def test_form_elements():
    assert htf("FORMTEXT", "p_name", 20, 30, "Dan") == \
        '<input type="text" name="p_name" size="20" maxlength="30" value="Dan" />'
    assert htf("FORMHIDDEN", "p_id", 7) == '<input type="hidden" name="p_id" value="7" />'
    # cvalue's default is 'on'; an explicit NULL leaves value off, as in Oracle
    assert htf("FORMCHECKBOX", "p_ok") == '<input type="checkbox" name="p_ok" value="on" />'
    assert htf("FORMCHECKBOX", "p_ok", None, "Y") == '<input type="checkbox" name="p_ok" checked="checked" />'
    assert htf("FORMSELECTOPTION", "20", "Y") == '<option selected="selected">20</option>'
    assert htf("FORMSUBMIT") == '<input type="submit" value="Submit" />'
    assert htf("FORMTEXTAREA", "n", 3, 40) == '<textarea name="n" rows="3" cols="40"></textarea>'
    assert htf("FORMOPEN", "proc") == '<form action="proc" method="post">'


def test_header_levels_and_anchor():
    assert htf("HEADER", 2, "T", "center") == '<h2 align="center">T</h2>'
    assert htf("ANCHOR2", "u", "t", None, "_top") == '<a href="u" target="_top">t</a>'
