"""HTP and HTF complete: every routine of Oracle's Web Toolkit specifications,
with Oracle's parameter names and defaults, and markup that is Oracle's.

The tables below were taken from Oracle Database 26ai Free (htp.get_page after
htf calls, and ALL_ARGUMENTS for the parameter lists), escaping mode 'N' and
'Y' both.  A session here starts in mode 'N' (see sqlingpl/web_toolkit.py).
"""
import pytest

from sqlingpl import packages
from sqlingpl.packages import SUPPLIED, SUPPLIED_CONSTANTS, SUPPLIED_PARAMS, SUPPLIED_TYPE_DEFS

# Every member of Oracle's HTP and HTF package specifications (ALL_PROCEDURES),
# and the HTF constants (htf.htmlOpen and the other tags without arguments).
ORACLE_HTP = """ADDDEFAULTHTMLHDR ADDRESS ANCHOR ANCHOR2 APPLETCLOSE APPLETOPEN AREA BASE BASEFONT BGSOUND
BIG BLOCKQUOTECLOSE BLOCKQUOTEOPEN BODYCLOSE BODYOPEN BOLD BR CENTER CENTERCLOSE CENTEROPEN CITE CODE
COMMENT DFN DIRLISTCLOSE DIRLISTOPEN DIV DLISTCLOSE DLISTDEF DLISTOPEN DLISTTERM DOWNLOAD_FILE EM EMPHASIS
ESCAPE_SC FLUSH FLUSH_CHARSET_CONVERT FONTCLOSE FONTOPEN FORMCHECKBOX FORMCLOSE FORMFILE FORMHIDDEN FORMIMAGE
FORMOPEN FORMPASSWORD FORMRADIO FORMRESET FORMSELECTCLOSE FORMSELECTOPEN FORMSELECTOPTION FORMSUBMIT FORMTEXT
FORMTEXTAREA FORMTEXTAREA2 FORMTEXTAREACLOSE FORMTEXTAREAOPEN FORMTEXTAREAOPEN2 FRAME FRAMESETCLOSE
FRAMESETOPEN GET_DOWNLOAD_FILES_LIST GET_LINE GET_PAGE GET_PAGE_CHARSET_CONVERT GET_PAGE_RAW HEADCLOSE HEADER
HEADOPEN HR HTITLE HTMLCLOSE HTMLOPEN IMG IMG2 INIT ISINDEX ITALIC KBD KEYBOARD LINE LINKREL LINKREV
LISTHEADER LISTINGCLOSE LISTINGOPEN LISTITEM MAILTO MAPCLOSE MAPOPEN MENULISTCLOSE MENULISTOPEN META NEXTID
NL NOBR NOFRAMESCLOSE NOFRAMESOPEN OLISTCLOSE OLISTOPEN P PARA PARAGRAPH PARAM PLAINTEXT PRECLOSE PREOPEN
PRINT PRINTS PRINT_HEADER PRN PS PUTRAW RESET_GET_PAGE S SAMPLE SCRIPT SETHTTPCHARSET SET_TRANSFER_MODE
SHOWPAGE SMALL STRIKE STRONG STYLE SUB SUP TABLECAPTION TABLECLOSE TABLEDATA TABLEHEADER TABLEOPEN
TABLEROWCLOSE TABLEROWOPEN TELETYPE TITLE ULISTCLOSE ULISTOPEN UNDERLINE VARIABLE WBR""".split()

ORACLE_HTF = """ADDRESS ANCHOR ANCHOR2 APPLETOPEN AREA BASE BASEFONT BGSOUND BIG BLOCKQUOTEOPEN BODYOPEN BOLD BR
CENTER CITE CODE CODEPOINT COMMENT DFN DIV DLISTDEF DLISTOPEN DLISTTERM EM EMPHASIS ESCAPE_SC ESCAPE_URL
FONTOPEN FORMAT_CELL FORMCHECKBOX FORMFILE FORMHIDDEN FORMIMAGE FORMOPEN FORMPASSWORD FORMRADIO FORMRESET
FORMSELECTOPEN FORMSELECTOPTION FORMSUBMIT FORMTEXT FORMTEXTAREA FORMTEXTAREA2 FORMTEXTAREAOPEN
FORMTEXTAREAOPEN2 FRAME FRAMESETOPEN HEADER HR HTITLE IMG IMG2 ISINDEX ITALIC KBD KEYBOARD LINE LINKREL
LINKREV LISTHEADER LISTITEM MAILTO MAPOPEN META NEXTID NL NOBR OLISTOPEN PARAGRAPH PARAM PLAINTEXT PREOPEN S
SAMPLE SCRIPT SET_HTML_ESCAPING_MODE SMALL STRIKE STRONG STYLE SUB SUP TABLECAPTION TABLEDATA TABLEHEADER
TABLEOPEN TABLEROWOPEN TELETYPE TITLE ULISTOPEN UNDERLINE VARIABLE""".split()

ORACLE_HTF_CONSTANTS = """HTMLOPEN HTMLCLOSE HEADOPEN HEADCLOSE BODYCLOSE MAPCLOSE PARA PRECLOSE LISTINGOPEN
LISTINGCLOSE WBR CENTEROPEN CENTERCLOSE BLOCKQUOTECLOSE ULISTCLOSE OLISTCLOSE DLISTCLOSE MENULISTOPEN
MENULISTCLOSE DIRLISTOPEN DIRLISTCLOSE FONTCLOSE FORMSELECTCLOSE FORMTEXTAREACLOSE FORMCLOSE TABLEROWCLOSE
TABLECLOSE FRAMESETCLOSE NOFRAMESOPEN NOFRAMESCLOSE APPLETCLOSE""".split()

ORACLE_PARAMS = {
    "HTF.ADDRESS": ('cvalue', 'cnowrap', 'cclear', 'cattributes'),
    "HTF.ANCHOR": ('curl', 'ctext', 'cname', 'cattributes'),
    "HTF.ANCHOR2": ('curl', 'ctext', 'cname', 'ctarget', 'cattributes'),
    "HTF.APPLETOPEN": ('ccode', 'cwidth', 'cheight', 'cattributes'),
    "HTF.AREA": ('ccoords', 'cshape', 'chref', 'cnohref', 'ctarget', 'cattributes'),
    "HTF.BASE": ('ctarget', 'cattributes'),
    "HTF.BASEFONT": ('nsize', 'cattributes'),
    "HTF.BGSOUND": ('csrc', 'cloop', 'cattributes'),
    "HTF.BIG": ('ctext', 'cattributes'),
    "HTF.BLOCKQUOTEOPEN": ('cnowrap', 'cclear', 'cattributes'),
    "HTF.BODYOPEN": ('cbackground', 'cattributes'),
    "HTF.BOLD": ('ctext', 'cattributes'),
    "HTF.BR": ('cclear', 'cattributes'),
    "HTF.CENTER": ('ctext',),
    "HTF.CITE": ('ctext', 'cattributes'),
    "HTF.CODE": ('ctext', 'cattributes'),
    "HTF.CODEPOINT": ('p_char',),
    "HTF.COMMENT": ('ctext',),
    "HTF.DFN": ('ctext', 'cattributes'),
    "HTF.DIV": ('calign', 'cattributes'),
    "HTF.DLISTDEF": ('ctext', 'cclear', 'cattributes'),
    "HTF.DLISTOPEN": ('cclear', 'cattributes'),
    "HTF.DLISTTERM": ('ctext', 'cclear', 'cattributes'),
    "HTF.EM": ('ctext', 'cattributes'),
    "HTF.EMPHASIS": ('ctext', 'cattributes'),
    "HTF.ESCAPE_SC": ('ctext',),
    "HTF.ESCAPE_URL": ('p_url',),
    "HTF.FONTOPEN": ('ccolor', 'cface', 'csize', 'cattributes'),
    "HTF.FORMAT_CELL": ('columnvalue', 'format_numbers'),
    "HTF.FORMCHECKBOX": ('cname', 'cvalue', 'cchecked', 'cattributes'),
    "HTF.FORMFILE": ('cname', 'caccept', 'cattributes'),
    "HTF.FORMHIDDEN": ('cname', 'cvalue', 'cattributes'),
    "HTF.FORMIMAGE": ('cname', 'csrc', 'calign', 'cattributes'),
    "HTF.FORMOPEN": ('curl', 'cmethod', 'ctarget', 'cenctype', 'cattributes'),
    "HTF.FORMPASSWORD": ('cname', 'csize', 'cmaxlength', 'cvalue', 'cattributes'),
    "HTF.FORMRADIO": ('cname', 'cvalue', 'cchecked', 'cattributes'),
    "HTF.FORMRESET": ('cvalue', 'cattributes'),
    "HTF.FORMSELECTOPEN": ('cname', 'cprompt', 'nsize', 'cattributes'),
    "HTF.FORMSELECTOPTION": ('cvalue', 'cselected', 'cattributes'),
    "HTF.FORMSUBMIT": ('cname', 'cvalue', 'cattributes'),
    "HTF.FORMTEXT": ('cname', 'csize', 'cmaxlength', 'cvalue', 'cattributes'),
    "HTF.FORMTEXTAREA": ('cname', 'nrows', 'ncolumns', 'calign', 'cattributes'),
    "HTF.FORMTEXTAREA2": ('cname', 'nrows', 'ncolumns', 'calign', 'cwrap', 'cattributes'),
    "HTF.FORMTEXTAREAOPEN": ('cname', 'nrows', 'ncolumns', 'calign', 'cattributes'),
    "HTF.FORMTEXTAREAOPEN2": ('cname', 'nrows', 'ncolumns', 'calign', 'cwrap', 'cattributes'),
    "HTF.FRAME": ('csrc', 'cname', 'cmarginwidth', 'cmarginheight', 'cscrolling', 'cnoresize', 'cattributes'),
    "HTF.FRAMESETOPEN": ('crows', 'ccols', 'cattributes'),
    "HTF.HEADER": ('nsize', 'cheader', 'calign', 'cnowrap', 'cclear', 'cattributes'),
    "HTF.HR": ('cclear', 'csrc', 'cattributes'),
    "HTF.HTITLE": ('ctitle', 'nsize', 'calign', 'cnowrap', 'cclear', 'cattributes'),
    "HTF.IMG": ('curl', 'calign', 'calt', 'cismap', 'cattributes'),
    "HTF.IMG2": ('curl', 'calign', 'calt', 'cismap', 'cusemap', 'cattributes'),
    "HTF.ISINDEX": ('cprompt', 'curl'),
    "HTF.ITALIC": ('ctext', 'cattributes'),
    "HTF.KBD": ('ctext', 'cattributes'),
    "HTF.KEYBOARD": ('ctext', 'cattributes'),
    "HTF.LINE": ('cclear', 'csrc', 'cattributes'),
    "HTF.LINKREL": ('crel', 'curl', 'ctitle'),
    "HTF.LINKREV": ('crev', 'curl', 'ctitle'),
    "HTF.LISTHEADER": ('ctext', 'cattributes'),
    "HTF.LISTITEM": ('ctext', 'cclear', 'cdingbat', 'csrc', 'cattributes'),
    "HTF.MAILTO": ('caddress', 'ctext', 'cname', 'cattributes'),
    "HTF.MAPOPEN": ('cname', 'cattributes'),
    "HTF.META": ('chttp_equiv', 'cname', 'ccontent'),
    "HTF.NEXTID": ('cidentifier',),
    "HTF.NL": ('cclear', 'cattributes'),
    "HTF.NOBR": ('ctext',),
    "HTF.OLISTOPEN": ('cclear', 'cwrap', 'cattributes'),
    "HTF.PARAGRAPH": ('calign', 'cnowrap', 'cclear', 'cattributes'),
    "HTF.PARAM": ('cname', 'cvalue'),
    "HTF.PLAINTEXT": ('ctext', 'cattributes'),
    "HTF.PREOPEN": ('cclear', 'cwidth', 'cattributes'),
    "HTF.S": ('ctext', 'cattributes'),
    "HTF.SAMPLE": ('ctext', 'cattributes'),
    "HTF.SCRIPT": ('cscript', 'clanguage'),
    "HTF.SET_HTML_ESCAPING_MODE": ('p_mode',),
    "HTF.SMALL": ('ctext', 'cattributes'),
    "HTF.STRIKE": ('ctext', 'cattributes'),
    "HTF.STRONG": ('ctext', 'cattributes'),
    "HTF.STYLE": ('cstyle',),
    "HTF.SUB": ('ctext', 'calign', 'cattributes'),
    "HTF.SUP": ('ctext', 'calign', 'cattributes'),
    "HTF.TABLECAPTION": ('ccaption', 'calign', 'cattributes'),
    "HTF.TABLEDATA": ('cvalue', 'calign', 'cdp', 'cnowrap', 'crowspan', 'ccolspan', 'cattributes'),
    "HTF.TABLEHEADER": ('cvalue', 'calign', 'cdp', 'cnowrap', 'crowspan', 'ccolspan', 'cattributes'),
    "HTF.TABLEOPEN": ('cborder', 'calign', 'cnowrap', 'cclear', 'cattributes'),
    "HTF.TABLEROWOPEN": ('calign', 'cvalign', 'cdp', 'cnowrap', 'cattributes'),
    "HTF.TELETYPE": ('ctext', 'cattributes'),
    "HTF.TITLE": ('ctitle',),
    "HTF.ULISTOPEN": ('cclear', 'cwrap', 'cdingbat', 'csrc', 'cattributes'),
    "HTF.UNDERLINE": ('ctext', 'cattributes'),
    "HTF.VARIABLE": ('ctext', 'cattributes'),
    "HTP.ADDDEFAULTHTMLHDR": ('baddhtmlhdr',),
    "HTP.ADDRESS": ('cvalue', 'cnowrap', 'cclear', 'cattributes'),
    "HTP.ANCHOR": ('curl', 'ctext', 'cname', 'cattributes'),
    "HTP.ANCHOR2": ('curl', 'ctext', 'cname', 'ctarget', 'cattributes'),
    "HTP.APPLETOPEN": ('ccode', 'cwidth', 'cheight', 'cattributes'),
    "HTP.AREA": ('ccoords', 'cshape', 'chref', 'cnohref', 'ctarget', 'cattributes'),
    "HTP.BASE": ('ctarget', 'cattributes'),
    "HTP.BASEFONT": ('nsize',),
    "HTP.BGSOUND": ('csrc', 'cloop', 'cattributes'),
    "HTP.BIG": ('ctext', 'cattributes'),
    "HTP.BLOCKQUOTEOPEN": ('cnowrap', 'cclear', 'cattributes'),
    "HTP.BODYOPEN": ('cbackground', 'cattributes'),
    "HTP.BOLD": ('ctext', 'cattributes'),
    "HTP.BR": ('cclear', 'cattributes'),
    "HTP.CENTER": ('ctext',),
    "HTP.CITE": ('ctext', 'cattributes'),
    "HTP.CODE": ('ctext', 'cattributes'),
    "HTP.COMMENT": ('ctext',),
    "HTP.DFN": ('ctext', 'cattributes'),
    "HTP.DIV": ('calign', 'cattributes'),
    "HTP.DLISTDEF": ('ctext', 'cclear', 'cattributes'),
    "HTP.DLISTOPEN": ('cclear', 'cattributes'),
    "HTP.DLISTTERM": ('ctext', 'cclear', 'cattributes'),
    "HTP.DOWNLOAD_FILE": ('sfilename', 'bcompress'),
    "HTP.EM": ('ctext', 'cattributes'),
    "HTP.EMPHASIS": ('ctext', 'cattributes'),
    "HTP.ESCAPE_SC": ('ctext',),
    "HTP.FLUSH_CHARSET_CONVERT": ('charset',),
    "HTP.FONTOPEN": ('ccolor', 'cface', 'csize', 'cattributes'),
    "HTP.FORMCHECKBOX": ('cname', 'cvalue', 'cchecked', 'cattributes'),
    "HTP.FORMFILE": ('cname', 'caccept', 'cattributes'),
    "HTP.FORMHIDDEN": ('cname', 'cvalue', 'cattributes'),
    "HTP.FORMIMAGE": ('cname', 'csrc', 'calign', 'cattributes'),
    "HTP.FORMOPEN": ('curl', 'cmethod', 'ctarget', 'cenctype', 'cattributes'),
    "HTP.FORMPASSWORD": ('cname', 'csize', 'cmaxlength', 'cvalue', 'cattributes'),
    "HTP.FORMRADIO": ('cname', 'cvalue', 'cchecked', 'cattributes'),
    "HTP.FORMRESET": ('cvalue', 'cattributes'),
    "HTP.FORMSELECTOPEN": ('cname', 'cprompt', 'nsize', 'cattributes'),
    "HTP.FORMSELECTOPTION": ('cvalue', 'cselected', 'cattributes'),
    "HTP.FORMSUBMIT": ('cname', 'cvalue', 'cattributes'),
    "HTP.FORMTEXT": ('cname', 'csize', 'cmaxlength', 'cvalue', 'cattributes'),
    "HTP.FORMTEXTAREA": ('cname', 'nrows', 'ncolumns', 'calign', 'cattributes'),
    "HTP.FORMTEXTAREA2": ('cname', 'nrows', 'ncolumns', 'calign', 'cwrap', 'cattributes'),
    "HTP.FORMTEXTAREAOPEN": ('cname', 'nrows', 'ncolumns', 'calign', 'cattributes'),
    "HTP.FORMTEXTAREAOPEN2": ('cname', 'nrows', 'ncolumns', 'calign', 'cwrap', 'cattributes'),
    "HTP.FRAME": ('csrc', 'cname', 'cmarginwidth', 'cmarginheight', 'cscrolling', 'cnoresize', 'cattributes'),
    "HTP.FRAMESETOPEN": ('crows', 'ccols', 'cattributes'),
    "HTP.GET_DOWNLOAD_FILES_LIST": ('sfileslist', 'ncompress'),
    "HTP.GET_LINE": ('irows',),
    "HTP.GET_PAGE": ('thepage', 'irows'),
    "HTP.GET_PAGE_CHARSET_CONVERT": ('thepage', 'irows', 'charset'),
    "HTP.GET_PAGE_RAW": ('thepage', 'irows'),
    "HTP.HEADER": ('nsize', 'cheader', 'calign', 'cnowrap', 'cclear', 'cattributes'),
    "HTP.HR": ('cclear', 'csrc', 'cattributes'),
    "HTP.HTITLE": ('ctitle', 'nsize', 'calign', 'cnowrap', 'cclear', 'cattributes'),
    "HTP.IMG": ('curl', 'calign', 'calt', 'cismap', 'cattributes'),
    "HTP.IMG2": ('curl', 'calign', 'calt', 'cismap', 'cusemap', 'cattributes'),
    "HTP.ISINDEX": ('cprompt', 'curl'),
    "HTP.ITALIC": ('ctext', 'cattributes'),
    "HTP.KBD": ('ctext', 'cattributes'),
    "HTP.KEYBOARD": ('ctext', 'cattributes'),
    "HTP.LINE": ('cclear', 'csrc', 'cattributes'),
    "HTP.LINKREL": ('crel', 'curl', 'ctitle'),
    "HTP.LINKREV": ('crev', 'curl', 'ctitle'),
    "HTP.LISTHEADER": ('ctext', 'cattributes'),
    "HTP.LISTITEM": ('ctext', 'cclear', 'cdingbat', 'csrc', 'cattributes'),
    "HTP.MAILTO": ('caddress', 'ctext', 'cname', 'cattributes'),
    "HTP.MAPOPEN": ('cname', 'cattributes'),
    "HTP.META": ('chttp_equiv', 'cname', 'ccontent'),
    "HTP.NEXTID": ('cidentifier',),
    "HTP.NL": ('cclear', 'cattributes'),
    "HTP.NOBR": ('ctext',),
    "HTP.OLISTOPEN": ('cclear', 'cwrap', 'cattributes'),
    "HTP.PARAGRAPH": ('calign', 'cnowrap', 'cclear', 'cattributes'),
    "HTP.PARAM": ('cname', 'cvalue'),
    "HTP.PLAINTEXT": ('ctext', 'cattributes'),
    "HTP.PREOPEN": ('cclear', 'cwidth', 'cattributes'),
    "HTP.PRINTS": ('ctext',),
    "HTP.PRINT_HEADER": ('cbuf', 'nline'),
    "HTP.PS": ('ctext',),
    "HTP.PUTRAW": ('bbuf', 'buflen'),
    "HTP.S": ('ctext', 'cattributes'),
    "HTP.SAMPLE": ('ctext', 'cattributes'),
    "HTP.SCRIPT": ('cscript', 'clanguage'),
    "HTP.SETHTTPCHARSET": ('iana_charset', 'ora_charset'),
    "HTP.SET_TRANSFER_MODE": ('tmode',),
    "HTP.SMALL": ('ctext', 'cattributes'),
    "HTP.STRIKE": ('ctext', 'cattributes'),
    "HTP.STRONG": ('ctext', 'cattributes'),
    "HTP.STYLE": ('cstyle',),
    "HTP.SUB": ('ctext', 'calign', 'cattributes'),
    "HTP.SUP": ('ctext', 'calign', 'cattributes'),
    "HTP.TABLECAPTION": ('ccaption', 'calign', 'cattributes'),
    "HTP.TABLEDATA": ('cvalue', 'calign', 'cdp', 'cnowrap', 'crowspan', 'ccolspan', 'cattributes'),
    "HTP.TABLEHEADER": ('cvalue', 'calign', 'cdp', 'cnowrap', 'crowspan', 'ccolspan', 'cattributes'),
    "HTP.TABLEOPEN": ('cborder', 'calign', 'cnowrap', 'cclear', 'cattributes'),
    "HTP.TABLEROWOPEN": ('calign', 'cvalign', 'cdp', 'cnowrap', 'cattributes'),
    "HTP.TELETYPE": ('ctext', 'cattributes'),
    "HTP.TITLE": ('ctitle',),
    "HTP.ULISTOPEN": ('cclear', 'cwrap', 'cdingbat', 'csrc', 'cattributes'),
    "HTP.UNDERLINE": ('ctext', 'cattributes'),
    "HTP.VARIABLE": ('ctext', 'cattributes'),
}

# (expression, Oracle 26ai's result) -- escaping mode 'N'
ORACLE_MARKUP = [
    ("htf.address('v1')",
     '<address>v1</address>'),
    ("htf.address('v1', 'v2', 'v3', 'v4')",
     '<address clear="v3" nowrap="nowrap" v4>v1</address>'),
    ("htf.address('v1', NULL, NULL, NULL)",
     '<address>v1</address>'),
    ("htf.anchor('v1', 'v2')",
     '<a href="v1">v2</a>'),
    ("htf.anchor('v1', 'v2', 'v3', 'v4')",
     '<a href="v1" name="v3" v4>v2</a>'),
    ("htf.anchor('v1', 'v2', NULL, NULL)",
     '<a href="v1">v2</a>'),
    ("htf.anchor2('v1', 'v2')",
     '<a href="v1">v2</a>'),
    ("htf.anchor2('v1', 'v2', 'v3', 'v4', 'v5')",
     '<a href="v1" name="v3" target="v4" v5>v2</a>'),
    ("htf.anchor2('v1', 'v2', NULL, NULL, NULL)",
     '<a href="v1">v2</a>'),
    ("htf.appletopen('v1', 4, 5)",
     '<applet code=v1 width=4 height=5>'),
    ("htf.appletopen('v1', 4, 5, 'v4')",
     '<applet code=v1 width=4 height=5 v4>'),
    ("htf.appletopen('v1', 4, 5, NULL)",
     '<applet code=v1 width=4 height=5>'),
    ("htf.area('v1')",
     '<area coords="v1" />'),
    ("htf.area('v1', 'v2', 'v3', 'v4', 'v5', 'v6')",
     '<area shape="v2" coords="v1" href="v3" nohref="nohref" target="v5" v6 />'),
    ("htf.area('v1', NULL, NULL, NULL, NULL, NULL)",
     '<area coords="v1" />'),
    ('htf.base()',
     '<base href="http://:" />'),
    ("htf.base('v1', 'v2')",
     '<base target="v1" v2 href="http://:" />'),
    ('htf.base(NULL, NULL)',
     '<base href="http://:" />'),
    ('htf.basefont(3)',
     '<basefont size="3" />'),
    ("htf.basefont(3, 'v2')",
     '<basefont size="3" v2 />'),
    ('htf.basefont(3, NULL)',
     '<basefont size="3" />'),
    ("htf.bgsound('v1')",
     '<bgsound src="v1">'),
    ("htf.bgsound('v1', 'v2', 'v3')",
     '<bgsound src="v1" loop="v2" v3>'),
    ("htf.bgsound('v1', NULL, NULL)",
     '<bgsound src="v1">'),
    ("htf.big('v1')",
     '<big>v1</big>'),
    ("htf.big('v1', 'v2')",
     '<big v2>v1</big>'),
    ("htf.big('v1', NULL)",
     '<big>v1</big>'),
    ('htf.blockquoteopen()',
     '<blockquote>'),
    ("htf.blockquoteopen('v1', 'v2', 'v3')",
     '<blockquote clear="v2" nowrap="nowrap" v3>'),
    ('htf.blockquoteopen(NULL, NULL, NULL)',
     '<blockquote>'),
    ('htf.bodyopen()',
     '<body>'),
    ("htf.bodyopen('v1', 'v2')",
     '<body background="v1" v2>'),
    ('htf.bodyopen(NULL, NULL)',
     '<body>'),
    ("htf.bold('v1')",
     '<b>v1</b>'),
    ("htf.bold('v1', 'v2')",
     '<b v2>v1</b>'),
    ("htf.bold('v1', NULL)",
     '<b>v1</b>'),
    ('htf.br()',
     '<br />'),
    ("htf.br('v1', 'v2')",
     '<br clear="v1" v2 />'),
    ('htf.br(NULL, NULL)',
     '<br />'),
    ("htf.center('v1')",
     '<center>v1</center>'),
    ("htf.cite('v1')",
     '<cite>v1</cite>'),
    ("htf.cite('v1', 'v2')",
     '<cite v2>v1</cite>'),
    ("htf.cite('v1', NULL)",
     '<cite>v1</cite>'),
    ("htf.code('v1')",
     '<code>v1</code>'),
    ("htf.code('v1', 'v2')",
     '<code v2>v1</code>'),
    ("htf.code('v1', NULL)",
     '<code>v1</code>'),
    ("htf.comment('v1')",
     "<!-- ''v1 -->"),
    ("htf.dfn('v1')",
     '<dfn>v1</dfn>'),
    ("htf.dfn('v1', 'v2')",
     '<dfn v2>v1</dfn>'),
    ("htf.dfn('v1', NULL)",
     '<dfn>v1</dfn>'),
    ('htf.div()',
     '<div>'),
    ("htf.div('v1', 'v2')",
     '<div align="v1" v2>'),
    ('htf.div(NULL, NULL)',
     '<div>'),
    ('htf.dlistdef()',
     '<dd>'),
    ("htf.dlistdef('v1', 'v2', 'v3')",
     '<dd clear="v2" v3>v1'),
    ('htf.dlistdef(NULL, NULL, NULL)',
     '<dd>'),
    ('htf.dlistopen()',
     '<dl>'),
    ("htf.dlistopen('v1', 'v2')",
     '<dl clear="v1" v2>'),
    ('htf.dlistopen(NULL, NULL)',
     '<dl>'),
    ('htf.dlistterm()',
     '<dt>'),
    ("htf.dlistterm('v1', 'v2', 'v3')",
     '<dt clear="v2" v3>v1'),
    ('htf.dlistterm(NULL, NULL, NULL)',
     '<dt>'),
    ("htf.em('v1')",
     '<em>v1</em>'),
    ("htf.em('v1', 'v2')",
     '<em v2>v1</em>'),
    ("htf.em('v1', NULL)",
     '<em>v1</em>'),
    ("htf.emphasis('v1')",
     '<em>v1</em>'),
    ("htf.emphasis('v1', 'v2')",
     '<em v2>v1</em>'),
    ("htf.emphasis('v1', NULL)",
     '<em>v1</em>'),
    ('htf.fontopen()',
     '<font>'),
    ("htf.fontopen('v1', 'v2', 'v3', 'v4')",
     '<font color="v1" face="v2" size="v3" v4>'),
    ('htf.fontopen(NULL, NULL, NULL, NULL)',
     '<font>'),
    ("htf.formcheckbox('v1')",
     '<input type="checkbox" name="v1" value="on" />'),
    ("htf.formcheckbox('v1', 'v2', 'v3', 'v4')",
     '<input type="checkbox" name="v1" value="v2" checked="checked" v4 />'),
    ("htf.formcheckbox('v1', NULL, NULL, NULL)",
     '<input type="checkbox" name="v1" />'),
    ("htf.formfile('v1')",
     '<input type="file" name="v1" />'),
    ("htf.formfile('v1', 'v2', 'v3')",
     '<input type="file" name="v1" accept="v2" v3 />'),
    ("htf.formfile('v1', NULL, NULL)",
     '<input type="file" name="v1" />'),
    ("htf.formhidden('v1')",
     '<input type="hidden" name="v1" value="" />'),
    ("htf.formhidden('v1', 'v2', 'v3')",
     '<input type="hidden" name="v1" value="v2" v3 />'),
    ("htf.formhidden('v1', NULL, NULL)",
     '<input type="hidden" name="v1" value="" />'),
    ("htf.formimage('v1', 'v2')",
     '<input type="image" name="v1" src="v2" />'),
    ("htf.formimage('v1', 'v2', 'v3', 'v4')",
     '<input type="image" name="v1" src="v2" align="v3" v4 />'),
    ("htf.formimage('v1', 'v2', NULL, NULL)",
     '<input type="image" name="v1" src="v2" />'),
    ("htf.formopen('v1')",
     '<form action="v1" method="post">'),
    ("htf.formopen('v1', 'v2', 'v3', 'v4', 'v5')",
     '<form action="v1" method="v2" target="v3" enctype="v4" v5>'),
    ("htf.formopen('v1', NULL, NULL, NULL, NULL)",
     '<form action="v1" method="">'),
    ("htf.formpassword('v1')",
     '<input type="password" name="v1" />'),
    ("htf.formpassword('v1', 'v2', 'v3', 'v4', 'v5')",
     '<input type="password" name="v1" size="v2" maxlength="v3" value="v4" v5 />'),
    ("htf.formpassword('v1', NULL, NULL, NULL, NULL)",
     '<input type="password" name="v1" />'),
    ("htf.formradio('v1', 'v2')",
     '<input type="radio" name="v1" value="v2" />'),
    ("htf.formradio('v1', 'v2', 'v3', 'v4')",
     '<input type="radio" name="v1" value="v2" checked="checked" v4 />'),
    ("htf.formradio('v1', 'v2', NULL, NULL)",
     '<input type="radio" name="v1" value="v2" />'),
    ('htf.formreset()',
     '<input type="reset" VALUE="Reset" />'),
    ("htf.formreset('v1', 'v2')",
     '<input type="reset" VALUE="v1" v2 />'),
    ('htf.formreset(NULL, NULL)',
     '<input type="reset" VALUE="" />'),
    ("htf.formselectopen('v1')",
     '<select name="v1">'),
    ("htf.formselectopen('v1', 'v2', 5, 'v4')",
     'v2<select name="v1" size="5" v4>'),
    ("htf.formselectopen('v1', NULL, NULL, NULL)",
     '<select name="v1">'),
    ("htf.formselectoption('v1')",
     '<option>v1</option>'),
    ("htf.formselectoption('v1', 'v2', 'v3')",
     '<option selected="selected" v3>v1</option>'),
    ("htf.formselectoption('v1', NULL, NULL)",
     '<option>v1</option>'),
    ('htf.formsubmit()',
     '<input type="submit" value="Submit" />'),
    ("htf.formsubmit('v1', 'v2', 'v3')",
     '<input type="submit" name="v1" value="v2" v3 />'),
    ('htf.formsubmit(NULL, NULL, NULL)',
     '<input type="submit" />'),
    ("htf.formtext('v1')",
     '<input type="text" name="v1" />'),
    ("htf.formtext('v1', 'v2', 'v3', 'v4', 'v5')",
     '<input type="text" name="v1" size="v2" maxlength="v3" value="v4" v5 />'),
    ("htf.formtext('v1', NULL, NULL, NULL, NULL)",
     '<input type="text" name="v1" />'),
    ("htf.formtextarea('v1', 4, 5)",
     '<textarea name="v1" rows="4" cols="5"></textarea>'),
    ("htf.formtextarea('v1', 4, 5, 'v4', 'v5')",
     '<textarea name="v1" rows="4" cols="5" align="v4" v5></textarea>'),
    ("htf.formtextarea('v1', 4, 5, NULL, NULL)",
     '<textarea name="v1" rows="4" cols="5"></textarea>'),
    ("htf.formtextarea2('v1', 4, 5)",
     '<textarea name="v1" rows="4" cols="5"></textarea>'),
    ("htf.formtextarea2('v1', 4, 5, 'v4', 'v5', 'v6')",
     '<textarea name="v1" rows="4" cols="5" align="v4" wrap="v5" v6></textarea>'),
    ("htf.formtextarea2('v1', 4, 5, NULL, NULL, NULL)",
     '<textarea name="v1" rows="4" cols="5"></textarea>'),
    ("htf.formtextareaopen('v1', 4, 5)",
     '<textarea name="v1" rows="4" cols="5">'),
    ("htf.formtextareaopen('v1', 4, 5, 'v4', 'v5')",
     '<textarea name="v1" rows="4" cols="5" align="v4" v5>'),
    ("htf.formtextareaopen('v1', 4, 5, NULL, NULL)",
     '<textarea name="v1" rows="4" cols="5">'),
    ("htf.formtextareaopen2('v1', 4, 5)",
     '<textarea name="v1" rows="4" cols="5">'),
    ("htf.formtextareaopen2('v1', 4, 5, 'v4', 'v5', 'v6')",
     '<textarea name="v1" rows="4" cols="5" align="v4" wrap="v5" v6>'),
    ("htf.formtextareaopen2('v1', 4, 5, NULL, NULL, NULL)",
     '<textarea name="v1" rows="4" cols="5">'),
    ("htf.frame('v1')",
     '<frame src="v1" />'),
    ("htf.frame('v1', 'v2', 'v3', 'v4', 'v5', 'v6', 'v7')",
     '<frame src="v1" name="v2" marginwidth="v3" marginheight="v4" scrolling="v5" noresize="noresize" v7 />'),
    ("htf.frame('v1', NULL, NULL, NULL, NULL, NULL, NULL)",
     '<frame src="v1" />'),
    ('htf.framesetopen()',
     '<frameset>'),
    ("htf.framesetopen('v1', 'v2', 'v3')",
     '<frameset rows="v1" cols="v2" v3>'),
    ('htf.framesetopen(NULL, NULL, NULL)',
     '<frameset>'),
    ("htf.header(3, 'v2')",
     '<h3>v2</h3>'),
    ("htf.header(3, 'v2', 'v3', 'v4', 'v5', 'v6')",
     '<h3 align="v3" clear="v5" nowrap="nowrap" v6>v2</h3>'),
    ("htf.header(3, 'v2', NULL, NULL, NULL, NULL)",
     '<h3>v2</h3>'),
    ('htf.hr()',
     '<hr />'),
    ("htf.hr('v1', 'v2', 'v3')",
     '<hr clear="v1" src="v2" v3 />'),
    ('htf.hr(NULL, NULL, NULL)',
     '<hr />'),
    ("htf.htitle('v1')",
     '<title>v1</title><h1>v1</h1>'),
    ("htf.htitle('v1', 4, 'v3', 'v4', 'v5', 'v6')",
     '<title>v1</title><h4 align="v3" clear="v5" nowrap="nowrap" v6>v1</h4>'),
    ("htf.htitle('v1', NULL, NULL, NULL, NULL, NULL)",
     '<title>v1</title><h>v1</h>'),
    ("htf.img('v1')",
     '<img src="v1" />'),
    ("htf.img('v1', 'v2', 'v3', 'v4', 'v5')",
     '<img src="v1" align="v2" alt="v3" ismap="ismap" v5 />'),
    ("htf.img('v1', NULL, NULL, NULL, NULL)",
     '<img src="v1" />'),
    ("htf.img2('v1')",
     '<img src="v1" />'),
    ("htf.img2('v1', 'v2', 'v3', 'v4', 'v5', 'v6')",
     '<img src="v1" align="v2" alt="v3" ismap="ismap" usemap="v5" v6 />'),
    ("htf.img2('v1', NULL, NULL, NULL, NULL, NULL)",
     '<img src="v1" />'),
    ('htf.isindex()',
     '<isindex>'),
    ("htf.isindex('v1', 'v2')",
     '<isindex prompt="v1" href="v2">'),
    ('htf.isindex(NULL, NULL)',
     '<isindex>'),
    ("htf.italic('v1')",
     '<i>v1</i>'),
    ("htf.italic('v1', 'v2')",
     '<i v2>v1</i>'),
    ("htf.italic('v1', NULL)",
     '<i>v1</i>'),
    ("htf.kbd('v1')",
     '<kbd>v1</kbd>'),
    ("htf.kbd('v1', 'v2')",
     '<kbd v2>v1</kbd>'),
    ("htf.kbd('v1', NULL)",
     '<kbd>v1</kbd>'),
    ("htf.keyboard('v1')",
     '<kbd>v1</kbd>'),
    ("htf.keyboard('v1', 'v2')",
     '<kbd v2>v1</kbd>'),
    ("htf.keyboard('v1', NULL)",
     '<kbd>v1</kbd>'),
    ('htf.line()',
     '<hr />'),
    ("htf.line('v1', 'v2', 'v3')",
     '<hr clear="v1" src="v2" v3 />'),
    ('htf.line(NULL, NULL, NULL)',
     '<hr />'),
    ("htf.linkrel('v1', 'v2')",
     '<link rel="v1" href="v2">'),
    ("htf.linkrel('v1', 'v2', 'v3')",
     '<link rel="v1" href="v2" title="v3">'),
    ("htf.linkrel('v1', 'v2', NULL)",
     '<link rel="v1" href="v2">'),
    ("htf.linkrev('v1', 'v2')",
     '<link rev="v1" href="v2">'),
    ("htf.linkrev('v1', 'v2', 'v3')",
     '<link rev="v1" href="v2" title="v3">'),
    ("htf.linkrev('v1', 'v2', NULL)",
     '<link rev="v1" href="v2">'),
    ("htf.listheader('v1')",
     '<lh>v1</lh>'),
    ("htf.listheader('v1', 'v2')",
     '<lh v2>v1</lh>'),
    ("htf.listheader('v1', NULL)",
     '<lh>v1</lh>'),
    ('htf.listitem()',
     '<li>'),
    ("htf.listitem('v1', 'v2', 'v3', 'v4', 'v5')",
     '<li clear="v2" dingbat="v3" src="v4" v5>v1'),
    ('htf.listitem(NULL, NULL, NULL, NULL, NULL)',
     '<li>'),
    ("htf.mailto('v1', 'v2')",
     '<a href="mailto:v1">v2</a>'),
    ("htf.mailto('v1', 'v2', 'v3', 'v4')",
     '<a href="mailto:v1" name="v3" v4>v2</a>'),
    ("htf.mailto('v1', 'v2', NULL, NULL)",
     '<a href="mailto:v1">v2</a>'),
    ("htf.mapopen('v1')",
     '<map name="v1">'),
    ("htf.mapopen('v1', 'v2')",
     '<map name="v1" v2>'),
    ("htf.mapopen('v1', NULL)",
     '<map name="v1">'),
    ("htf.meta('v1', 'v2', 'v3')",
     '<meta http-equiv="v1" name="v2" content="v3">'),
    ("htf.nextid('v1')",
     '<nextid n="v1>'),
    ('htf.nl()',
     '<br />'),
    ("htf.nl('v1', 'v2')",
     '<br clear="v1" v2 />'),
    ('htf.nl(NULL, NULL)',
     '<br />'),
    ("htf.nobr('v1')",
     '<nobr>v1</nobr>'),
    ('htf.olistopen()',
     '<ol>'),
    ("htf.olistopen('v1', 'v2', 'v3')",
     '<ol clear="v1" wrap="v2" v3>'),
    ('htf.olistopen(NULL, NULL, NULL)',
     '<ol>'),
    ('htf.paragraph()',
     '<p>'),
    ("htf.paragraph('v1', 'v2', 'v3', 'v4')",
     '<p align="v1" clear="v3" nowrap="nowrap" v4>'),
    ('htf.paragraph(NULL, NULL, NULL, NULL)',
     '<p>'),
    ("htf.param('v1', 'v2')",
     '<param name=v1 value= "v2" >'),
    ("htf.plaintext('v1')",
     '<plaintext>v1</plaintext>'),
    ("htf.plaintext('v1', 'v2')",
     '<plaintext v2>v1</plaintext>'),
    ("htf.plaintext('v1', NULL)",
     '<plaintext>v1</plaintext>'),
    ('htf.preopen()',
     '<pre>'),
    ("htf.preopen('v1', 'v2', 'v3')",
     '<pre clear="v1" width="v2" v3>'),
    ('htf.preopen(NULL, NULL, NULL)',
     '<pre>'),
    ("htf.s('v1')",
     '<s>v1</s>'),
    ("htf.s('v1', 'v2')",
     '<s v2>v1</s>'),
    ("htf.s('v1', NULL)",
     '<s>v1</s>'),
    ("htf.sample('v1')",
     '<samp>v1</samp>'),
    ("htf.sample('v1', 'v2')",
     '<samp v2>v1</samp>'),
    ("htf.sample('v1', NULL)",
     '<samp>v1</samp>'),
    ("htf.script('v1')",
     '<script>v1</script>'),
    ("htf.script('v1', 'v2')",
     "<script language='v2'>v1</script>"),
    ("htf.script('v1', NULL)",
     '<script>v1</script>'),
    ("htf.small('v1')",
     '<small>v1</small>'),
    ("htf.small('v1', 'v2')",
     '<small v2>v1</small>'),
    ("htf.small('v1', NULL)",
     '<small>v1</small>'),
    ("htf.strike('v1')",
     '<strike>v1</strike>'),
    ("htf.strike('v1', 'v2')",
     '<strike v2>v1</strike>'),
    ("htf.strike('v1', NULL)",
     '<strike>v1</strike>'),
    ("htf.strong('v1')",
     '<strong>v1</strong>'),
    ("htf.strong('v1', 'v2')",
     '<strong v2>v1</strong>'),
    ("htf.strong('v1', NULL)",
     '<strong>v1</strong>'),
    ("htf.style('v1')",
     '<style>v1</style>'),
    ("htf.sub('v1')",
     '<sub>v1</sub>'),
    ("htf.sub('v1', 'v2', 'v3')",
     '<sub align="v2" v3>v1</sub>'),
    ("htf.sub('v1', NULL, NULL)",
     '<sub>v1</sub>'),
    ("htf.sup('v1')",
     '<sup>v1</sup>'),
    ("htf.sup('v1', 'v2', 'v3')",
     '<sup align="v2" v3>v1</sup>'),
    ("htf.sup('v1', NULL, NULL)",
     '<sup>v1</sup>'),
    ("htf.tablecaption('v1')",
     '<caption>v1</caption>'),
    ("htf.tablecaption('v1', 'v2', 'v3')",
     '<caption align="v2" v3>v1</caption>'),
    ("htf.tablecaption('v1', NULL, NULL)",
     '<caption>v1</caption>'),
    ('htf.tabledata()',
     '<td></td>'),
    ("htf.tabledata('v1', 'v2', 'v3', 'v4', 'v5', 'v6', 'v7')",
     '<td align="v2" dp="v3" rowspan="v5" colspan="v6" nowrap="nowrap" v7>v1</td>'),
    ('htf.tabledata(NULL, NULL, NULL, NULL, NULL, NULL, NULL)',
     '<td></td>'),
    ('htf.tableheader()',
     '<th></th>'),
    ("htf.tableheader('v1', 'v2', 'v3', 'v4', 'v5', 'v6', 'v7')",
     '<th align="v2" dp="v3" rowspan="v5" colspan="v6" nowrap="nowrap" v7>v1</th>'),
    ('htf.tableheader(NULL, NULL, NULL, NULL, NULL, NULL, NULL)',
     '<th></th>'),
    ('htf.tableopen()',
     '<table >'),
    ("htf.tableopen('v1', 'v2', 'v3', 'v4', 'v5')",
     '<table  v1 nowrap="nowrap" align="v2" clear="v4" v5>'),
    ('htf.tableopen(NULL, NULL, NULL, NULL, NULL)',
     '<table >'),
    ('htf.tablerowopen()',
     '<tr>'),
    ("htf.tablerowopen('v1', 'v2', 'v3', 'v4', 'v5')",
     '<tr align="v1" valign="v2" dp="v3" nowrap="nowrap" v5>'),
    ('htf.tablerowopen(NULL, NULL, NULL, NULL, NULL)',
     '<tr>'),
    ("htf.teletype('v1')",
     '<tt>v1</tt>'),
    ("htf.teletype('v1', 'v2')",
     '<tt v2>v1</tt>'),
    ("htf.teletype('v1', NULL)",
     '<tt>v1</tt>'),
    ("htf.title('v1')",
     '<title>v1</title>'),
    ('htf.ulistopen()',
     '<ul>'),
    ("htf.ulistopen('v1', 'v2', 'v3', 'v4', 'v5')",
     '<ul clear="v1" wrap="v2" dingbat="v3" src="v4" v5>'),
    ('htf.ulistopen(NULL, NULL, NULL, NULL, NULL)',
     '<ul>'),
    ("htf.underline('v1')",
     '<u>v1</u>'),
    ("htf.underline('v1', 'v2')",
     '<u v2>v1</u>'),
    ("htf.underline('v1', NULL)",
     '<u>v1</u>'),
    ("htf.variable('v1')",
     '<var>v1</var>'),
    ("htf.variable('v1', 'v2')",
     '<var v2>v1</var>'),
    ("htf.variable('v1', NULL)",
     '<var>v1</var>'),
    ('htf.htmlOpen',
     '<html>'),
    ('htf.htmlClose',
     '</html>'),
    ('htf.headOpen',
     '<head>'),
    ('htf.headClose',
     '</head>'),
    ('htf.bodyClose',
     '</body>'),
    ('htf.mapClose',
     '</map>'),
    ('htf.para',
     '<p>'),
    ('htf.preClose',
     '</pre>'),
    ('htf.listingOpen',
     '<listing>'),
    ('htf.listingClose',
     '</listing>'),
    ('htf.wbr',
     '<wbr>'),
    ('htf.centerOpen',
     '<center>'),
    ('htf.centerClose',
     '</center>'),
    ('htf.blockquoteClose',
     '</blockquote>'),
    ('htf.ulistClose',
     '</ul>'),
    ('htf.olistClose',
     '</ol>'),
    ('htf.dlistClose',
     '</dl>'),
    ('htf.menulistOpen',
     '<menu>'),
    ('htf.menulistClose',
     '</menu>'),
    ('htf.dirlistOpen',
     '<dir>'),
    ('htf.dirlistClose',
     '</dir>'),
    ('htf.fontClose',
     '</font>'),
    ('htf.formSelectClose',
     '</select>'),
    ('htf.formTextareaClose',
     '</textarea>'),
    ('htf.formClose',
     '</form>'),
    ('htf.tableRowClose',
     '</tr>'),
    ('htf.tableClose',
     '</table>'),
    ('htf.framesetClose',
     '</frameset>'),
    ('htf.noframesOpen',
     '<noframes>'),
    ('htf.noframesClose',
     '</noframes>'),
    ('htf.appletClose',
     '</applet>'),
    ("htf.formopen('u','get')",
     '<form action="u" method="get">'),
    ("htf.formopen('u','GeT')",
     '<form action="u" method="GeT">'),
    ("htf.formcheckbox('n', NULL)",
     '<input type="checkbox" name="n" />'),
    ('htf.formsubmit(NULL, NULL)',
     '<input type="submit" />'),
    ('htf.formreset(NULL)',
     '<input type="reset" VALUE="" />'),
    ("htf.htitle('T', 2)",
     '<title>T</title><h2>T</h2>'),
    ("htf.anchor('u', NULL)",
     '<a href="u"></a>'),
    ('htf.img(NULL)',
     '<img src="" />'),
    ("htf.formtextarea('n', NULL, NULL)",
     '<textarea name="n" rows="" cols=""></textarea>'),
    ('htf.title(NULL)',
     '<title></title>'),
    ('htf.comment(NULL)',
     "<!-- '' -->"),
    ("htf.tableopen('BORDER=1')",
     '<table  BORDER=1>'),
    ("htf.bodyopen(cattributes => 'x=1')",
     '<body x=1>'),
    ('htf.escape_sc(NULL)',
     ''),
    ('htf.escape_url(NULL)',
     ''),
    ('htf.escape_url(\'http://x.com/a b?c=1&d=<"%>\')',
     'http://x.com/a b?c=1&amp;d=&lt;&quot;%25&gt;'),
    ("htf.nextid('n1')",
     '<nextid n="n1>'),
    ("htf.codepoint('A')",
     '65'),
    ("htf.mailto('a@b', 't')",
     '<a href="mailto:a@b">t</a>'),
    ('htf.listitem',
     '<li>'),
    ('htf.dlistterm',
     '<dt>'),
    ('htf.tabledata',
     '<td></td>'),
    ('htf.tableheader',
     '<th></th>'),
    ('htf.paragraph',
     '<p>'),
    ('htf.hr',
     '<hr />'),
    ('htf.br',
     '<br />'),
    ('htf.base',
     '<base href="http://:" />'),
    ('htf.isindex',
     '<isindex>'),
    ('htf.div',
     '<div>'),
    ('htf.framesetopen',
     '<frameset>'),
    ('htf.ulistopen',
     '<ul>'),
    ('htf.olistopen',
     '<ol>'),
    ('htf.dlistopen',
     '<dl>'),
    ('htf.preopen',
     '<pre>'),
    ('htf.blockquoteopen',
     '<blockquote>'),
    ('htf.fontopen',
     '<font>'),
    ('htf.tablerowopen',
     '<tr>'),
    ('htf.formsubmit',
     '<input type="submit" value="Submit" />'),
    ('htf.formreset',
     '<input type="reset" VALUE="Reset" />'),
    ('htf.formtext(NULL)',
     '<input type="text" name="" />'),
    ('htf.formradio(NULL, NULL)',
     '<input type="radio" name="" value="" />'),
    ('htf.meta(NULL,NULL,NULL)',
     '<meta http-equiv="" name="" content="">'),
    ('htf.linkrel(NULL,NULL)',
     '<link rel="" href="">'),
    ('htf.formimage(NULL,NULL)',
     '<input type="image" name="" src="" />'),
    ('htf.mapopen(NULL)',
     '<map name="">'),
    ('htf.bgsound(NULL)',
     '<bgsound src="">'),
    ('htf.area(NULL)',
     '<area coords="" />'),
    ('htf.frame(NULL)',
     '<frame src="" />'),
    ('htf.appletopen(NULL,NULL,NULL)',
     '<applet code= width= height=>'),
    ('htf.param(NULL,NULL)',
     '<param name= value= "" >'),
    ('htf.formselectopen(NULL)',
     '<select name="">'),
    ('htf.formselectoption(NULL)',
     '<option></option>'),
    ('htf.formfile(NULL)',
     '<input type="file" />'),
    ('htf.formcheckbox(NULL)',
     '<input type="checkbox" name="" value="on" />'),
    ('htf.basefont(NULL)',
     '<basefont size="" />'),
    ('htf.header(NULL,NULL)',
     '<h></h>'),
    ('htf.nextid(NULL)',
     '<nextid n=">'),
    ('htf.mailto(NULL,NULL)',
     '<a href="mailto:"></a>'),
    ('htf.script(NULL)',
     '<script></script>'),
    ('htf.style(NULL)',
     '<style></style>'),
    ('htf.bold(NULL)',
     '<b></b>'),
    ('htf.formhidden(NULL)',
     '<input type="hidden" name="" value="" />'),
    ('htf.formopen(NULL)',
     '<form action="" method="post">'),
    ('htf.formtextarea(NULL,NULL,NULL)',
     '<textarea name="" rows="" cols=""></textarea>'),
    ('htf.isindex(NULL)',
     '<isindex>'),
    ("htf.header(-1,'x')",
     '<h1>x</h1>'),
    ("htf.header(9,'x')",
     '<h6>x</h6>'),
    ("htf.formselectopen('n', nsize=>0)",
     '<select name="n" size="0">'),
    ("htf.formtextarea('n', 2.5, 3)",
     '<textarea name="n" rows="2.5" cols="3"></textarea>'),
    ("htf.appletopen('c', 2.5, 3)",
     '<applet code=c width=2.5 height=3>'),
    ('htf.basefont(2.5)',
     '<basefont size="2.5" />'),
    ("htf.formselectopen('n', nsize=>2.5)",
     '<select name="n" size="2.5">'),
    ("htf.style('<a>/')",
     '<style><a>/</style>'),
    ("htf.format_cell('<a>/')",
     '<td><a>/</td>'),
    ("htf.title('<a>/')",
     '<title><a>/</title>'),
    ("htf.nextid('<a>/')",
     '<nextid n="<a>/>'),
    ("htf.formselectopen('n', '<p>/')",
     '<p>/<select name="n">'),
    ("htf.meta('a<','b<','c<')",
     '<meta http-equiv="a<" name="b<" content="c<">'),
    ("htf.listheader('<x>')",
     '<lh><x></lh>'),
    ("htf.center('<x>')",
     '<center><x></center>'),
    ("htf.nobr('<x>')",
     '<nobr><x></nobr>'),
    ("htf.tableopen(calign=>'a b')",
     '<table  align="a b">'),
    ("htf.anchor('a/b c?d=%20&e=''f''', 'x')",
     '<a href="a/b c?d=%20&e=\'f\'">x</a>'),
    ("htf.img('a<b>/é')",
     '<img src="a<b>/é" />'),
    ("htf.bold('€ '||chr(9)||' x')",
     '<b>€ \t x</b>'),
    ("htf.formtext('€')",
     '<input type="text" name="€" />'),
    ('htf.tableopen(cnowrap=>\'Y\', cattributes=>\'<b>&"\')',
     '<table  nowrap="nowrap" <b>&">'),
    ("htf.hr(csrc=>'a b/%')",
     '<hr src="a b/%" />'),
    ("htf.isindex('p', 'a b/%')",
     '<isindex prompt="p" href="a b/%">'),
    ("htf.linkrel('r','a b/%')",
     '<link rel="r" href="a b/%">'),
    ("htf.formopen('a b/%')",
     '<form action="a b/%" method="post">'),
    ("htf.base('t')",
     '<base target="t" href="http://:" />'),
    ("htf.mailto('a b%','t')",
     '<a href="mailto:a b%">t</a>'),
    ("htf.bold(htf.italic('x'))",
     '<b><i>x</i></b>'),
    ("htf.tabledata(htf.anchor('a.html?x=1&y=2','go'))",
     '<td><a href="a.html?x=1&y=2">go</a></td>'),
    ("htf.formopen(curl=>'u', ctarget=>'_t')",
     '<form action="u" method="post" target="_t">'),
    ("htf.htitle(ctitle=>'T', calign=>'c')",
     '<title>T</title><h1 align="c">T</h1>'),
    ("htf.formsubmit(cname=>'s')",
     '<input type="submit" name="s" value="Submit" />'),
    ("htf.formcheckbox(cname=>'c', cchecked=>'Y')",
     '<input type="checkbox" name="c" value="on" checked="checked" />'),
    ("htf.formreset(cattributes=>'x')",
     '<input type="reset" VALUE="Reset" x />'),
    ("htf.htitle('t', nsize=>NULL)",
     '<title>t</title><h>t</h>'),
    ("htf.codepoint('é')",
     '233'),
    ("htf.codepoint('ab')",
     '97'),
    ("htf.formtextarea2('n', 1, 2, cwrap => 'soft')",
     '<textarea name="n" rows="1" cols="2" wrap="soft"></textarea>'),
]

# (expression, Oracle 26ai's result) -- escaping mode 'Y', Oracle's default
ORACLE_MARKUP_ESCAPED = [
    ('htf.address(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\')',
     '<address clear="v3&#x3C;&#x26;&#x22;" nowrap="nowrap" v4&lt;&">v1&lt;&amp;&quot;</address>'),
    ('htf.anchor(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\')',
     '<a href="v1&lt;&amp;&quot;" name="v3&#x3C;&#x26;&#x22;" v4&lt;&">v2&lt;&amp;&quot;</a>'),
    ('htf.anchor2(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\')',
     '<a href="v1&lt;&amp;&quot;" name="v3&#x3C;&#x26;&#x22;" target="v4&#x3C;&#x26;&#x22;" v5&lt;&">v2&lt;&amp;&quot;</a>'),
    ('htf.appletopen(\'v1<&"\', 4, 5, \'v4<&"\')',
     '<applet code=v1&lt;&amp;&quot; width=4 height=5 v4&lt;&">'),
    ('htf.area(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\', \'v6<&"\')',
     '<area shape="v2&#x3C;&#x26;&#x22;" coords="v1&#x3C;&#x26;&#x22;" href="v3&lt;&amp;&quot;" nohref="nohref" target="v5&#x3C;&#x26;&#x22;" v6&lt;&" />'),
    ('htf.base(\'v1<&"\', \'v2<&"\')',
     '<base target="v1&#x3C;&#x26;&#x22;" v2&lt;&" href="http://:" />'),
    ('htf.basefont(3, \'v2<&"\')',
     '<basefont size="3" v2&lt;&" />'),
    ('htf.bgsound(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<bgsound src="v1&#x3C;&#x26;&#x22;" loop="v2&#x3C;&#x26;&#x22;" v3&lt;&">'),
    ('htf.big(\'v1<&"\', \'v2<&"\')',
     '<big v2&lt;&">v1&lt;&amp;&quot;</big>'),
    ('htf.blockquoteopen(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<blockquote clear="v2&#x3C;&#x26;&#x22;" nowrap="nowrap" v3&lt;&">'),
    ('htf.bodyopen(\'v1<&"\', \'v2<&"\')',
     '<body background="v1&#x3C;&#x26;&#x22;" v2&lt;&">'),
    ('htf.bold(\'v1<&"\', \'v2<&"\')',
     '<b v2&lt;&">v1&lt;&amp;&quot;</b>'),
    ('htf.br(\'v1<&"\', \'v2<&"\')',
     '<br clear="v1&#x3C;&#x26;&#x22;" v2&lt;&" />'),
    ('htf.cite(\'v1<&"\', \'v2<&"\')',
     '<cite v2&lt;&">v1&lt;&amp;&quot;</cite>'),
    ('htf.code(\'v1<&"\', \'v2<&"\')',
     '<code v2&lt;&">v1&lt;&amp;&quot;</code>'),
    ('htf.dfn(\'v1<&"\', \'v2<&"\')',
     '<dfn v2&lt;&">v1&lt;&amp;&quot;</dfn>'),
    ('htf.div(\'v1<&"\', \'v2<&"\')',
     '<div align="v1&#x3C;&#x26;&#x22;" v2&lt;&">'),
    ('htf.dlistdef(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<dd clear="v2&#x3C;&#x26;&#x22;" v3&lt;&">v1&lt;&amp;&quot;'),
    ('htf.dlistopen(\'v1<&"\', \'v2<&"\')',
     '<dl clear="v1&#x3C;&#x26;&#x22;" v2&lt;&">'),
    ('htf.dlistterm(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<dt clear="v2&#x3C;&#x26;&#x22;" v3&lt;&">v1&lt;&amp;&quot;'),
    ('htf.em(\'v1<&"\', \'v2<&"\')',
     '<em v2&lt;&">v1&lt;&amp;&quot;</em>'),
    ('htf.emphasis(\'v1<&"\', \'v2<&"\')',
     '<em v2&lt;&">v1&lt;&amp;&quot;</em>'),
    ('htf.fontopen(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\')',
     '<font color="v1&#x3C;&#x26;&#x22;" face="v2&#x3C;&#x26;&#x22;" size="v3&#x3C;&#x26;&#x22;" v4&lt;&">'),
    ('htf.formcheckbox(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\')',
     '<input type="checkbox" name="v1&#x3C;&#x26;&#x22;" value="v2&#x3C;&#x26;&#x22;" checked="checked" v4&lt;&" />'),
    ('htf.formfile(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<input type="file" name="v1&#x3C;&#x26;&#x22;" accept="v2&#x3C;&#x26;&#x22;" v3&lt;&" />'),
    ('htf.formhidden(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<input type="hidden" name="v1&#x3C;&#x26;&#x22;" value="v2&#x3C;&#x26;&#x22;" v3&lt;&" />'),
    ('htf.formimage(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\')',
     '<input type="image" name="v1&#x3C;&#x26;&#x22;" src="v2&#x3C;&#x26;&#x22;" align="v3&#x3C;&#x26;&#x22;" v4&lt;&" />'),
    ('htf.formopen(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\')',
     '<form action="v1&lt;&amp;&quot;" method="v2&#x3C;&#x26;&#x22;" target="v3&#x3C;&#x26;&#x22;" enctype="v4&#x3C;&#x26;&#x22;" v5&lt;&">'),
    ('htf.formpassword(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\')',
     '<input type="password" name="v1&#x3C;&#x26;&#x22;" size="v2&#x3C;&#x26;&#x22;" maxlength="v3&#x3C;&#x26;&#x22;" value="v4&#x3C;&#x26;&#x22;" v5&lt;&" />'),
    ('htf.formradio(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\')',
     '<input type="radio" name="v1&#x3C;&#x26;&#x22;" value="v2&#x3C;&#x26;&#x22;" checked="checked" v4&lt;&" />'),
    ('htf.formreset(\'v1<&"\', \'v2<&"\')',
     '<input type="reset" VALUE="v1&#x3C;&#x26;&#x22;" v2&lt;&" />'),
    ('htf.formselectopen(\'v1<&"\', \'v2<&"\', 5, \'v4<&"\')',
     'v2<&"<select name="v1&#x3C;&#x26;&#x22;" size="5" v4&lt;&">'),
    ('htf.formselectoption(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<option selected="selected" v3&lt;&">v1&lt;&amp;&quot;</option>'),
    ('htf.formsubmit(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<input type="submit" name="v1&#x3C;&#x26;&#x22;" value="v2&#x3C;&#x26;&#x22;" v3&lt;&" />'),
    ('htf.formtext(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\')',
     '<input type="text" name="v1&#x3C;&#x26;&#x22;" size="v2&#x3C;&#x26;&#x22;" maxlength="v3&#x3C;&#x26;&#x22;" value="v4&#x3C;&#x26;&#x22;" v5&lt;&" />'),
    ('htf.formtextarea(\'v1<&"\', 4, 5, \'v4<&"\', \'v5<&"\')',
     '<textarea name="v1&#x3C;&#x26;&#x22;" rows="4" cols="5" align="v4&#x3C;&#x26;&#x22;" v5&lt;&"></textarea>'),
    ('htf.formtextarea2(\'v1<&"\', 4, 5, \'v4<&"\', \'v5<&"\', \'v6<&"\')',
     '<textarea name="v1&#x3C;&#x26;&#x22;" rows="4" cols="5" align="v4&#x3C;&#x26;&#x22;" wrap="v5&#x3C;&#x26;&#x22;" v6&lt;&"></textarea>'),
    ('htf.formtextareaopen(\'v1<&"\', 4, 5, \'v4<&"\', \'v5<&"\')',
     '<textarea name="v1&#x3C;&#x26;&#x22;" rows="4" cols="5" align="v4&#x3C;&#x26;&#x22;" v5&lt;&">'),
    ('htf.formtextareaopen2(\'v1<&"\', 4, 5, \'v4<&"\', \'v5<&"\', \'v6<&"\')',
     '<textarea name="v1&#x3C;&#x26;&#x22;" rows="4" cols="5" align="v4&#x3C;&#x26;&#x22;" wrap="v5&#x3C;&#x26;&#x22;" v6&lt;&">'),
    ('htf.frame(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\', \'v6<&"\', \'v7<&"\')',
     '<frame src="v1<&"" name="v2&#x3C;&#x26;&#x22;" marginwidth="v3&#x3C;&#x26;&#x22;" marginheight="v4&#x3C;&#x26;&#x22;" scrolling="v5&#x3C;&#x26;&#x22;" noresize="noresize" v7&lt;&" />'),
    ('htf.framesetopen(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<frameset rows="v1&#x3C;&#x26;&#x22;" cols="v2&#x3C;&#x26;&#x22;" v3&lt;&">'),
    ('htf.header(3, \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\', \'v6<&"\')',
     '<h3 align="v3&#x3C;&#x26;&#x22;" clear="v5&#x3C;&#x26;&#x22;" nowrap="nowrap" v6&lt;&">v2&lt;&amp;&quot;</h3>'),
    ('htf.hr(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<hr clear="v1&#x3C;&#x26;&#x22;" src="v2&lt;&amp;&quot;" v3&lt;&" />'),
    ('htf.htitle(\'v1<&"\', 4, \'v3<&"\', \'v4<&"\', \'v5<&"\', \'v6<&"\')',
     '<title>v1&lt;&amp;&quot;</title><h4 align="v3&#x3C;&#x26;&#x22;" clear="v5&#x3C;&#x26;&#x22;" nowrap="nowrap" v6&lt;&">v1&lt;&amp;&quot;</h4>'),
    ('htf.img(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\')',
     '<img src="v1&lt;&amp;&quot;" align="v2&#x3C;&#x26;&#x22;" alt="v3&#x3C;&#x26;&#x22;" ismap="ismap" v5&lt;&" />'),
    ('htf.img2(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\', \'v6<&"\')',
     '<img src="v1<&"" align="v2&#x3C;&#x26;&#x22;" alt="v3&#x3C;&#x26;&#x22;" ismap="ismap" usemap="v5&#x3C;&#x26;&#x22;" v6&lt;&" />'),
    ('htf.isindex(\'v1<&"\', \'v2<&"\')',
     '<isindex prompt="v1&#x3C;&#x26;&#x22;" href="v2&lt;&amp;&quot;">'),
    ('htf.italic(\'v1<&"\', \'v2<&"\')',
     '<i v2&lt;&">v1&lt;&amp;&quot;</i>'),
    ('htf.kbd(\'v1<&"\', \'v2<&"\')',
     '<kbd v2&lt;&">v1&lt;&amp;&quot;</kbd>'),
    ('htf.keyboard(\'v1<&"\', \'v2<&"\')',
     '<kbd v2&lt;&">v1&lt;&amp;&quot;</kbd>'),
    ('htf.line(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<hr clear="v1&#x3C;&#x26;&#x22;" src="v2&lt;&amp;&quot;" v3&lt;&" />'),
    ('htf.linkrel(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<link rel="v1&#x3C;&#x26;&#x22;" href="v2&lt;&amp;&quot;" title="v3&#x3C;&#x26;&#x22;">'),
    ('htf.linkrev(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<link rev="v1&#x3C;&#x26;&#x22;" href="v2&lt;&amp;&quot;" title="v3&#x3C;&#x26;&#x22;">'),
    ('htf.listheader(\'v1<&"\', \'v2<&"\')',
     '<lh v2&lt;&">v1&lt;&amp;&quot;</lh>'),
    ('htf.listitem(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\')',
     '<li clear="v2&#x3C;&#x26;&#x22;" dingbat="v3&#x3C;&#x26;&#x22;" src="v4&#x3C;&#x26;&#x22;" v5&lt;&">v1&lt;&amp;&quot;'),
    ('htf.mailto(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\')',
     '<a href="mailto:v1&lt;&amp;&quot;" name="v3&#x3C;&#x26;&#x22;" v4&lt;&">v2&lt;&amp;&quot;</a>'),
    ('htf.mapopen(\'v1<&"\', \'v2<&"\')',
     '<map name="v1&#x3C;&#x26;&#x22;" v2&lt;&">'),
    ('htf.nl(\'v1<&"\', \'v2<&"\')',
     '<br clear="v1&#x3C;&#x26;&#x22;" v2&lt;&" />'),
    ('htf.olistopen(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<ol clear="v1&#x3C;&#x26;&#x22;" wrap="v2&#x3C;&#x26;&#x22;" v3&lt;&">'),
    ('htf.paragraph(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\')',
     '<p align="v1&#x3C;&#x26;&#x22;" clear="v3&#x3C;&#x26;&#x22;" nowrap="nowrap" v4&lt;&">'),
    ('htf.plaintext(\'v1<&"\', \'v2<&"\')',
     '<plaintext v2&lt;&">v1&lt;&amp;&quot;</plaintext>'),
    ('htf.preopen(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<pre clear="v1&#x3C;&#x26;&#x22;" width="v2&#x3C;&#x26;&#x22;" v3&lt;&">'),
    ('htf.s(\'v1<&"\', \'v2<&"\')',
     '<s v2&lt;&">v1&lt;&amp;&quot;</s>'),
    ('htf.sample(\'v1<&"\', \'v2<&"\')',
     '<samp v2&lt;&">v1&lt;&amp;&quot;</samp>'),
    ('htf.script(\'v1<&"\', \'v2<&"\')',
     "<script language='v2&#x3C;&#x26;&#x22;'>'v1\\u003C\\u0026\\u0022'</script>"),
    ('htf.small(\'v1<&"\', \'v2<&"\')',
     '<small v2&lt;&">v1&lt;&amp;&quot;</small>'),
    ('htf.strike(\'v1<&"\', \'v2<&"\')',
     '<strike v2&lt;&">v1&lt;&amp;&quot;</strike>'),
    ('htf.strong(\'v1<&"\', \'v2<&"\')',
     '<strong v2&lt;&">v1&lt;&amp;&quot;</strong>'),
    ('htf.sub(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<sub align="v2&#x3C;&#x26;&#x22;" v3&lt;&">v1&lt;&amp;&quot;</sub>'),
    ('htf.sup(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<sup align="v2&#x3C;&#x26;&#x22;" v3&lt;&">v1&lt;&amp;&quot;</sup>'),
    ('htf.tablecaption(\'v1<&"\', \'v2<&"\', \'v3<&"\')',
     '<caption align="v2&#x3C;&#x26;&#x22;" v3&lt;&">v1&lt;&amp;&quot;</caption>'),
    ('htf.tabledata(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\', \'v6<&"\', \'v7<&"\')',
     '<td align="v2&#x3C;&#x26;&#x22;" dp="v3&#x3C;&#x26;&#x22;" rowspan="v5&#x3C;&#x26;&#x22;" colspan="v6&#x3C;&#x26;&#x22;" nowrap="nowrap" v7&lt;&">v1&lt;&amp;&quot;</td>'),
    ('htf.tableheader(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\', \'v6<&"\', \'v7<&"\')',
     '<th align="v2&#x3C;&#x26;&#x22;" dp="v3&#x3C;&#x26;&#x22;" rowspan="v5&#x3C;&#x26;&#x22;" colspan="v6&#x3C;&#x26;&#x22;" nowrap="nowrap" v7&lt;&">v1&lt;&amp;&quot;</th>'),
    ('htf.tableopen(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\')',
     '<table  v1&#x3C;&#x26;&#x22; nowrap="nowrap" align="v2&#x3C;&#x26;&#x22;" clear="v4&#x3C;&#x26;&#x22;" v5&lt;&">'),
    ('htf.tablerowopen(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\')',
     '<tr align="v1&#x3C;&#x26;&#x22;" valign="v2&#x3C;&#x26;&#x22;" dp="v3&#x3C;&#x26;&#x22;" nowrap="nowrap" v5&lt;&">'),
    ('htf.teletype(\'v1<&"\', \'v2<&"\')',
     '<tt v2&lt;&">v1&lt;&amp;&quot;</tt>'),
    ('htf.ulistopen(\'v1<&"\', \'v2<&"\', \'v3<&"\', \'v4<&"\', \'v5<&"\')',
     '<ul clear="v1&#x3C;&#x26;&#x22;" wrap="v2&#x3C;&#x26;&#x22;" dingbat="v3&#x3C;&#x26;&#x22;" src="v4&#x3C;&#x26;&#x22;" v5&lt;&">'),
    ('htf.underline(\'v1<&"\', \'v2<&"\')',
     '<u v2&lt;&">v1&lt;&amp;&quot;</u>'),
    ('htf.variable(\'v1<&"\', \'v2<&"\')',
     '<var v2&lt;&">v1&lt;&amp;&quot;</var>'),
    ('htf.escape_url(\'http://x.com/a b?c=1&d=<"%>\')',
     'http://x.com/a b?c=1&amp;d=&lt;&quot;%25&gt;'),
    ("htf.style('<a>/')",
     '<style><a>/</style>'),
    ("htf.format_cell('<a>/')",
     '<td>&lt;a&gt;&#x2F;</td>'),
    ("htf.title('<a>/')",
     '<title>&lt;a&gt;&#x2F;</title>'),
    ("htf.nextid('<a>/')",
     '<nextid n="&#x3C;a&#x3E;&#x2F;>'),
    ("htf.formselectopen('n', '<p>/')",
     '<p>/<select name="n">'),
    ("htf.meta('a<','b<','c<')",
     '<meta http-equiv="a&#x3C;" name="b&#x3C;" content="c&#x3C;">'),
    ("htf.listheader('<x>')",
     '<lh>&lt;x&gt;</lh>'),
    ("htf.center('<x>')",
     '<center>&lt;x&gt;</center>'),
    ("htf.nobr('<x>')",
     '<nobr>&lt;x&gt;</nobr>'),
    ("htf.anchor('a/b c?d=%20&e=''f''', 'x')",
     '<a href="a/b c?d=%2520&amp;e=\'f\'">x</a>'),
    ("htf.img('a<b>/é')",
     '<img src="a&lt;b&gt;/é" />'),
    ("htf.bold('€ '||chr(9)||' x')",
     '<b>&#x20AC; \t x</b>'),
    ("htf.formtext('€')",
     '<input type="text" name="&#x20AC;" />'),
    ('htf.tableopen(cnowrap=>\'Y\', cattributes=>\'<b>&"\')',
     '<table  nowrap="nowrap" &lt;b&gt;&">'),
    ("htf.hr(csrc=>'a b/%')",
     '<hr src="a b/%25" />'),
    ("htf.isindex('p', 'a b/%')",
     '<isindex prompt="p" href="a b/%25">'),
    ("htf.linkrel('r','a b/%')",
     '<link rel="r" href="a b/%25">'),
    ("htf.formopen('a b/%')",
     '<form action="a b/%25" method="post">'),
    ("htf.bold(htf.italic('x'))",
     '<b>&lt;i&gt;x&lt;&#x2F;i&gt;</b>'),
    ("htf.tabledata(htf.anchor('a.html?x=1&y=2','go'))",
     '<td>&lt;a href=&quot;a.html?x=1&amp;amp;y=2&quot;&gt;go&lt;&#x2F;a&gt;</td>'),
]


def test_every_oracle_name_is_supplied():
    missing = [n for n in ["HTP." + m for m in ORACLE_HTP] + ["HTF." + m for m in ORACLE_HTF + ORACLE_HTF_CONSTANTS]
               if n not in SUPPLIED]
    assert missing == []
    assert SUPPLIED_CONSTANTS["HTP.HTBUF_LEN"] == 255
    assert {"HTP.HTBUF_ARR", "HTP.HTRAW_ARR"} <= set(SUPPLIED_TYPE_DEFS)


def test_htf_functions_are_functions_and_htp_procedures_are_not():
    assert all("HTF." + m in packages.FUNCTIONS for m in ORACLE_HTF + ORACLE_HTF_CONSTANTS
               if m != "SET_HTML_ESCAPING_MODE")
    assert "HTF.SET_HTML_ESCAPING_MODE" not in packages.FUNCTIONS
    assert [m for m in ORACLE_HTP if "HTP." + m in packages.FUNCTIONS] == ["GET_LINE"]


@pytest.mark.parametrize("name", sorted(ORACLE_PARAMS))
def test_parameter_names_are_oracles(name):
    assert tuple(SUPPLIED_PARAMS.get(name, ())) == ORACLE_PARAMS[name]


def _page(session, body, declare=""):
    """What HTP wrote, read back with GET_PAGE (the default header dropped)."""
    out = session.block("htp.init; htp.addDefaultHTMLHdr(FALSE);\n" + body + """
        htp.get_page(pg_, n_);
        FOR i IN 1 .. n_ LOOP r_ := r_ || pg_(i); END LOOP;
        dbms_output.put_line(r_);""",
                        declare=declare + " pg_ htp.htbuf_arr; n_ INTEGER := 99999; r_ CLOB;")
    return "\n".join(out)


@pytest.fixture(scope="module")
def shared():
    """One session for the table-driven checks (each sets the mode it needs)."""
    from conftest import Session
    s = Session()
    yield s
    s.close()


@pytest.mark.parametrize("expression,expected", ORACLE_MARKUP)
def test_markup_is_oracles(shared, expression, expected):
    assert _page(shared, "htf.set_html_escaping_mode('N'); htp.p(%s);" % expression) == expected + "\n"


@pytest.mark.parametrize("expression,expected", ORACLE_MARKUP_ESCAPED)
def test_markup_is_oracles_in_escaping_mode_y(shared, expression, expected):
    assert _page(shared, "htf.set_html_escaping_mode('Y'); htp.p(%s);" % expression) == expected + "\n"


# ---- the tags this adds, by name, through HTP --------------------------------------

def test_frames_named_notation(session):
    page = _page(session, """
        htp.framesetOpen(ccols => '20%,*');
        htp.frame(csrc => 'menu.html', cname => 'menu', cscrolling => 'no', cnoresize => 'Y');
        htp.frame(csrc => 'a.html', cname => 'main');
        htp.noframesOpen; htp.p('No frames'); htp.noframesClose;
        htp.framesetClose;""")
    assert page == ('<frameset cols="20%,*">\n'
                    '<frame src="menu.html" name="menu" scrolling="no" noresize="noresize" />\n'
                    '<frame src="a.html" name="main" />\n'
                    '<noframes>\nNo frames\n</noframes>\n</frameset>\n')


def test_applet_and_param(session):
    page = _page(session, """
        htp.appletOpen('Clock.class', 100, 50, 'archive="c.jar"');
        htp.param(cname => 'tz', cvalue => 'UTC');
        htp.appletClose;""")
    assert page == ('<applet code=Clock.class width=100 height=50 archive="c.jar">\n'
                    '<param name=tz value= "UTC" >\n</applet>\n')


def test_image_map_area_and_bgsound(session):
    page = _page(session, """
        htp.mapOpen('m');
        htp.area('0,0,10,10', 'rect', 'x.html', ctarget => '_top');
        htp.area(ccoords => '1,2,3', cnohref => 'Y');
        htp.mapClose;
        htp.bgsound('s.wav', cloop => 'infinite');""")
    assert page == ('<map name="m">\n<area shape="rect" coords="0,0,10,10" href="x.html" target="_top" />\n'
                    '<area coords="1,2,3" nohref="nohref" />\n</map>\n<bgsound src="s.wav" loop="infinite">\n')


def test_div_isindex_lists_listing_wbr(session):
    page = _page(session, """
        htp.div(calign => 'center', cattributes => 'class="c"');
        htp.isindex(cprompt => 'Find', curl => 'search');
        htp.ulistOpen; htp.listHeader('Head'); htp.listItem('one', csrc => 'b.gif'); htp.ulistClose;
        htp.listingOpen; htp.p('code'); htp.wbr; htp.listingClose;""")
    assert page == ('<div align="center" class="c">\n<isindex prompt="Find" href="search">\n'
                    '<ul>\n<lh>Head</lh>\n<li src="b.gif">one\n</ul>\n'
                    '<listing>\ncode\n<wbr>\n</listing>\n')


def test_format_cell_escape_sc_nextid_codepoint(session):
    page = _page(session, """
        htp.p(htf.format_cell('abc')); htp.p(htf.format_cell(12.5, 'Y')); htp.p(htf.format_cell(NULL));
        htp.escape_sc('<b>&"''</b>');
        htp.nextid('n1');
        htp.p(htf.codepoint('A') || ' ' || htf.codepoint('é') || ' ' || COALESCE(TO_CHAR(htf.codepoint(NULL)), 'null'));""")
    assert page == ("<td>abc</td>\n<td>12.5</td>\n<td></td>\n&lt;b&gt;&amp;&quot;'&lt;/b&gt;\n"
                    '<nextid n="n1>\n65 233 null\n')


def test_constants_without_brackets(session):
    out = session.block("dbms_output.put_line(htf.htmlOpen || htf.wbr || htf.noframesClose || htf.appletClose);")
    assert out == ["<html><wbr></noframes></applet>"]


def test_named_notation_keeps_oracles_defaults(session):
    # a parameter skipped by name still has its default
    page = _page(session, """
        htp.formOpen(curl => 'save', ctarget => '_top');
        htp.formCheckbox(cname => 'ok', cchecked => 'Y');
        htp.formSubmit(cname => 'go');
        htp.formReset(cattributes => 'id=r');
        htp.htitle(ctitle => 'T', calign => 'center');""")
    assert page == ('<form action="save" method="post" target="_top">\n'
                    '<input type="checkbox" name="ok" value="on" checked="checked" />\n'
                    '<input type="submit" name="go" value="Submit" />\n'
                    '<input type="reset" VALUE="Reset" id=r />\n'
                    '<title>T</title><h1 align="center">T</h1>\n')


def test_htp_basefont_takes_only_nsize(session):
    assert _page(session, "htp.basefont(nsize => 3);") == '<basefont size="3" />\n'
    with pytest.raises(Exception, match="PLS-00306"):
        session.block("htp.basefont(3, 'x');")


def test_escaping_mode(session):
    # 'N' (this session's start) writes values as given; anything but 'N' escapes, as in Oracle
    assert _page(session, "htp.bold(htf.italic('x'));") == "<b><i>x</i></b>\n"
    assert _page(session, "htf.set_html_escaping_mode('Y'); htp.bold(htf.italic('x'));") == \
        "<b>&lt;i&gt;x&lt;&#x2F;i&gt;</b>\n"
    assert _page(session, "htf.set_html_escaping_mode('n'); htp.bold('<');") == "<b>&lt;</b>\n"
    # htp.init leaves the mode alone
    assert _page(session, "htf.set_html_escaping_mode(p_mode => 'N'); htp.init; htp.bold('<');") == "<b><</b>\n"


# ---- the page buffer -------------------------------------------------------------------

def _rows(session, body, declare=""):
    return session.block("htp.init;\n" + body, declare=declare + " pg htp.htbuf_arr; n INTEGER := 99999;")


def test_get_page_round_trip(session):
    out = _rows(session, """
        htp.p('one'); htp.prn('two'); htp.print(3);
        htp.get_page(pg, n);
        dbms_output.put_line('irows=' || n || ' count=' || pg.COUNT);
        FOR i IN 1 .. n LOOP dbms_output.put_line(i || ':' || REPLACE(pg(i), CHR(10), '~')); END LOOP;""")
    # the default header first, Content-length the page's bytes, as Oracle's
    assert out == ["irows=6 count=6", "1:Content-type: text/html~", "2:Content-length: 9~", "3:~",
                   "4:one~", "5:two", "6:3~"]


def test_get_page_irows_limits_and_consumes(session):
    out = _rows(session, """
        htp.p('a'); htp.p('b'); htp.p('c');
        n := 4; htp.get_page(pg, n);
        dbms_output.put_line(n || ' ' || REPLACE(pg(4), CHR(10), '~'));
        n := 99; htp.get_page(pg, n);
        dbms_output.put_line(n || ' ' || REPLACE(pg(1) || pg(2), CHR(10), '~'));
        n := 99; htp.get_page(pg, n);
        dbms_output.put_line('then ' || n);
        htp.p('d'); n := 99; htp.get_page(pg, n);
        dbms_output.put_line('new ' || n || ' ' || REPLACE(pg(1), CHR(10), '~'));
        htp.reset_get_page; n := 99; htp.get_page(pg, n);
        dbms_output.put_line('reset ' || n);""")
    assert out == ["4 a~", "2 b~c~", "then 0", "new 1 d~", "reset 7"]


def test_get_page_without_the_default_header(session):
    out = _rows(session, """
        htp.addDefaultHTMLHdr(FALSE); htp.p('only');
        htp.get_page(pg, n); dbms_output.put_line(n || ' ' || pg(1));""")
    assert out == ["1 only", ""]


def test_rows_are_at_most_255_characters(session):
    out = _rows(session, """
        htp.addDefaultHTMLHdr(FALSE); htp.p(RPAD('x', 300, 'y'));
        htp.get_page(pg, n); dbms_output.put_line(n || ' ' || LENGTH(pg(1)) || ' ' || LENGTH(pg(2)));""")
    assert out == ["2 255 46"]


def test_a_page_with_its_own_header_gets_only_the_length(session):
    out = _rows(session, """
        owa_util.mime_header('text/plain'); htp.p('a');
        htp.get_page(pg, n);
        FOR i IN 1 .. n LOOP dbms_output.put_line(REPLACE(pg(i), CHR(10), '~')); END LOOP;""")
    assert out == ["Content-type: text/plain~", "Content-length: 2~", "~", "a~"]


def test_get_line(session):
    out = _rows(session, """
        htp.addDefaultHTMLHdr(FALSE); htp.p('a'); htp.p('b');
        FOR i IN 1 .. 3 LOOP
          l := htp.get_line(k);
          dbms_output.put_line(COALESCE(REPLACE(l, CHR(10), '~'), 'NULL') || ' ' || k);
        END LOOP;""", declare="l VARCHAR2(300); k INTEGER;")
    assert out == ["a~ 1", "b~ 0", "NULL 0"]


def test_raw_transfer(session):
    out = _rows(session, """
        htp.addDefaultHTMLHdr(FALSE);
        htp.set_transfer_mode('RAW');
        htp.p('xy'); htp.putraw(HEXTORAW('4142'));
        n := 99; htp.get_page_raw(rp, n);
        dbms_output.put_line(n || ' ' || RAWTOHEX(rp(1)) || ' ' || RAWTOHEX(rp(2)));
        htp.reset_get_page; n := 99; htp.get_page(pg, n);
        dbms_output.put_line(n || ' ' || COALESCE(pg(1), 'NULL') || ' ' || COALESCE(pg(2), 'NULL'));""",
                declare="rp htp.htraw_arr;")
    # a raw row is NULL to GET_PAGE, as in Oracle
    assert out == ["2 78790A 4142", "2 NULL NULL"]


def test_get_page_raw_in_char_mode_is_no_data_found(session):
    with pytest.raises(Exception, match="ORA-01403"):
        _rows(session, "htp.p('a'); htp.get_page_raw(rp, n);", declare="rp htp.htraw_arr;")


def test_putraw_in_char_mode(session):
    out = _rows(session, """
        htp.putraw(utl_raw.cast_to_raw('hi'), buflen => 2); htp.p('x');
        htp.get_page(pg, n);
        FOR i IN 1 .. n LOOP dbms_output.put_line('[' || REPLACE(pg(i), CHR(10), '~') || ']'); END LOOP;""")
    # Oracle: the raw row is NULL, ahead of the header, and not counted in its length
    assert out == ["[]", "[Content-type: text/html~]", "[Content-length: 2~]", "[~]", "[x~]"]


def test_charset_routines_accept_and_change_nothing(session):
    out = _rows(session, """
        htp.setHTTPCharset('utf-8'); htp.setHTTPCharset(iana_charset => 'utf-8', ora_charset => 'AL32UTF8');
        htp.addDefaultHTMLHdr(bAddHTMLHdr => FALSE);
        htp.p('é'); htp.flush; htp.flush_charset_convert('AL32UTF8');
        htp.get_page_charset_convert(pg, n, 'AL32UTF8');
        dbms_output.put_line(n || ' ' || pg(1));""")
    assert out == ["1 é", ""]


def test_download_file(session):
    out = _rows(session, """
        htp.download_file('report.pdf');
        htp.get_download_files_list(f, c); dbms_output.put_line(f || ' ' || c);
        htp.download_file(sFileName => 'big.zip', bCompress => TRUE);
        htp.get_download_files_list(f, c); dbms_output.put_line(f || ' ' || c);""",
                declare="f VARCHAR2(200); c BINARY_INTEGER;")
    assert out == ["report.pdf 0", "big.zip 1"]


def test_set_transfer_mode_print_header_accept_anything(session):
    out = _rows(session, """
        htp.addDefaultHTMLHdr(FALSE);
        htp.set_transfer_mode('whatever'); htp.print_header('X-A: b', 1); htp.p('x');
        htp.get_page(pg, n); dbms_output.put_line(n || ' ' || pg(1));""")
    assert out == ["1 x", ""]


def test_htbuf_arr_as_a_parameter_type(session):
    session.run("""
CREATE OR REPLACE PROCEDURE page_rows(p OUT htp.htbuf_arr, k IN OUT INTEGER) IS
BEGIN
  htp.get_page(thepage => p, irows => k);
END;
/
""")
    out = session.block("""
        htp.init; htp.addDefaultHTMLHdr(FALSE); htp.p('q');
        page_rows(pg, n); dbms_output.put_line(n || ' ' || pg(1) || ' ' || htp.HTBUF_LEN);""",
                        declare="pg htp.htbuf_arr; n INTEGER := 10;")
    assert out == ["1 q", " 255"]


def test_init_empties_the_page(session):
    out = _rows(session, """
        htp.p('gone'); htp.init; htp.addDefaultHTMLHdr(FALSE); htp.p('kept');
        htp.get_page(pg, n); dbms_output.put_line(n || ' ' || pg(1));""")
    assert out == ["1 kept", ""]
