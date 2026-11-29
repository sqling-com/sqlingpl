"""The PL/SQL Web Toolkit's HTP and HTF packages: every routine Oracle's
specifications declare, with Oracle's parameter names, defaults and markup.

HTF.<tag> returns markup; HTP.<tag> writes what the function returns to the
page, as in Oracle.  Arguments follow the toolkit's own lists --
htf.formText(cname, csize, cmaxlength, cvalue, cattributes) -- so positional
and ``name =>`` calls both work, a parameter skipped in named notation gets
Oracle's default (htf.formOpen's cmethod is 'post'), and every tag that takes
``cattributes`` adds it to the tag as written.

The markup is what Oracle Database 23ai/26ai's toolkit emits, checked tag by
tag against a real one: lower-case tags, attributes in Oracle's order, empty
elements closed XHTML-style (``<br />``), flags written out
(``nowrap="nowrap"``, ``checked="checked"``), and a few of Oracle's own
oddities kept because callers see them (``<!-- ''text -->``,
``<nextid n="x>``, ``<param name=n value= "v" >``, ``<table >``).

Escaping.  Oracle's HTF has SET_HTML_ESCAPING_MODE: in mode 'Y' every tag
escapes what it is given -- text content, attribute values, URLs, script --
so htf.bold(htf.italic('x')) comes out as ``<b>&lt;i&gt;x&lt;&#x2F;i&gt;</b>``.
An Oracle session starts in 'Y'.  Here a session starts in 'N', values going
in as written, because the mod_plsql applications this runs were written
before escaping existed and nest htf calls everywhere; a session that wants
Oracle's escaping calls htf.set_html_escaping_mode('Y') and gets it, done the
way Oracle does it.  HTF.ESCAPE_SC / ESCAPE_URL and HTP.PRINTS / PS escape in
either mode.

The page.  HTP writes rows to a list on the interpreter (packages
._htp_buffer), and the gateway sends their concatenation.  HTP.GET_PAGE reads
them back as Oracle does: the first read puts the default header in front
(Content-type, Content-length, a blank line) unless the page wrote its own or
HTP.ADDDEFAULTHTMLHDR(FALSE) said not to; rows are at most 255 characters; and
each read carries on where the last stopped (RESET_GET_PAGE starts again).
"""
from decimal import Decimal

from . import errors
from .packages import (SUPPLIED, SUPPLIED_CONSTANTS, SUPPLIED_DEFAULTS, SUPPLIED_PARAMS,
                       SUPPLIED_TYPE_DEFS, FUNCTIONS, _htp_buffer, _text)


def _s(value):
    """A value as Oracle's VARCHAR2 parameter would hold it ('' is NULL)."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        value = int(value) if value == value.to_integral_value() else value.normalize()
    value = str(value)
    return value if value != "" else None


# ---- Oracle's escapers (mode 'Y'), as its toolkit applies them ------------------

_IMMUNE_ATTR = frozenset(",.-_")


def _esc_text(s):
    """Text content: & < > " ' / and every non-ASCII character."""
    out = []
    for ch in s:
        if ch == "&":
            out.append("&amp;")
        elif ch == "<":
            out.append("&lt;")
        elif ch == ">":
            out.append("&gt;")
        elif ch == '"':
            out.append("&quot;")
        elif ch in "'/" or ord(ch) > 127:
            out.append("&#x%X;" % ord(ch))
        else:
            out.append(ch)
    return "".join(out)


def _esc_attr(s):
    """An attribute value: everything but ASCII letters, digits and , . - _"""
    return "".join(ch if (ch.isascii() and ch.isalnum()) or ch in _IMMUNE_ATTR
                   else "&#x%X;" % ord(ch) for ch in s)


def _esc_sc(s):
    """HTF.ESCAPE_SC: & < > and " (a single quote stays)."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _esc_url(s):
    """HTF.ESCAPE_URL, also what mode 'Y' does to href / src / action: ESCAPE_SC
    and % as %25."""
    return _esc_sc(s).replace("%", "%25")


def _esc_js(s):
    """Script text in mode 'Y': a quoted JavaScript string, the risky
    characters as \\uXXXX."""
    out = []
    for ch in s:
        if ch in "<>&\"'/%\\" or ord(ch) > 127 or ord(ch) < 32:
            b = ch.encode("utf-16-be")
            out.extend("\\u%02X%02X" % (b[i], b[i + 1]) for i in range(0, len(b), 2))
        else:
            out.append(ch)
    return "'" + "".join(out) + "'"


def _escaping(interp):
    return bool(getattr(interp, "_htf_escaping", False))


class _A:
    """The call's arguments by parameter name, and the pieces a tag is made of.

    A parameter the caller left off has its default (NULL unless the tag says
    otherwise); ``esc`` is the session's escaping mode.
    """

    def __init__(self, params, args, defaults=None, esc=False, interp=None):
        defaults = defaults or {}
        self._v = {p: (args[i] if i < len(args) else defaults.get(p.upper()))
                   for i, p in enumerate(params)}
        self.esc = esc
        self.interp = interp

    def __getattr__(self, name):
        return self._v.get(name)

    def text(self, value):
        s = _s(value) or ""
        return _esc_text(s) if self.esc else s

    def attr(self, name, value, always=False):
        """ name="value" -- left out when NULL unless ``always``."""
        s = _s(value)
        if s is None and not always:
            return ""
        s = s or ""
        return ' %s="%s"' % (name, _esc_attr(s) if self.esc else s)

    def url(self, name, value, always=False, prefix=""):
        s = _s(value)
        if s is None and not always:
            return ""
        s = s or ""
        return ' %s="%s%s"' % (name, prefix, _esc_url(s) if self.esc else s)

    @staticmethod
    def verbatim(name, value, always=False):
        """An attribute Oracle passes through unescaped in either mode."""
        s = _s(value)
        if s is None and not always:
            return ""
        return ' %s="%s"' % (name, s or "")

    @staticmethod
    def flag(name, value):
        return "" if _s(value) is None else ' %s="%s"' % (name, name)

    @property
    def extra(self):
        """cattributes, written into the tag (only < and > escaped in mode 'Y')."""
        s = _s(self.cattributes)
        if not s:
            return ""
        return " " + (s.replace("<", "&lt;").replace(">", "&gt;") if self.esc else s)

    def bare(self, value):
        """A value written into the tag with no attribute name or quotes."""
        s = _s(value) or ""
        return _esc_attr(s) if self.esc else s


# name -> (params, render(a) -> markup, defaults).  Params in Oracle's order.
TAGS = {}


def tag(name, *params, defaults=None):
    def register(render):
        TAGS[name] = (params, render, {k.upper(): v for k, v in (defaults or {}).items()})
        return render
    return register


def constant(name, markup):
    """A tag without arguments -- in Oracle's HTF a constant (htf.htmlOpen)."""
    TAGS[name] = ((), lambda a, _m=markup: _m, {})


# ---- structure and head --------------------------------------------------------------

for _name, _markup in (("HTMLOPEN", "<html>"), ("HTMLCLOSE", "</html>"), ("HEADOPEN", "<head>"),
                       ("HEADCLOSE", "</head>"), ("BODYCLOSE", "</body>"), ("MAPCLOSE", "</map>"),
                       ("PARA", "<p>"), ("PRECLOSE", "</pre>"), ("LISTINGOPEN", "<listing>"),
                       ("LISTINGCLOSE", "</listing>"), ("WBR", "<wbr>"), ("CENTEROPEN", "<center>"),
                       ("CENTERCLOSE", "</center>"), ("BLOCKQUOTECLOSE", "</blockquote>"),
                       ("ULISTCLOSE", "</ul>"), ("OLISTCLOSE", "</ol>"), ("DLISTCLOSE", "</dl>"),
                       ("MENULISTOPEN", "<menu>"), ("MENULISTCLOSE", "</menu>"), ("DIRLISTOPEN", "<dir>"),
                       ("DIRLISTCLOSE", "</dir>"), ("FONTCLOSE", "</font>"), ("FORMSELECTCLOSE", "</select>"),
                       ("FORMTEXTAREACLOSE", "</textarea>"), ("FORMCLOSE", "</form>"),
                       ("TABLEROWCLOSE", "</tr>"), ("TABLECLOSE", "</table>"), ("FRAMESETCLOSE", "</frameset>"),
                       ("NOFRAMESOPEN", "<noframes>"), ("NOFRAMESCLOSE", "</noframes>"),
                       ("APPLETCLOSE", "</applet>")):
    constant(_name, _markup)


@tag("BODYOPEN", "cbackground", "cattributes")
def _(a): return "<body%s%s>" % (a.attr("background", a.cbackground), a.extra)


@tag("TITLE", "ctitle")
def _(a): return "<title>%s</title>" % a.text(a.ctitle)


def _header_level(nsize):
    """h1..h6 -- below 0 is 1 and above 6 is 6 (0 stays 0, as Oracle has it);
    NULL leaves the number off (<h>)."""
    if nsize is None:
        return ""
    value = Decimal(str(nsize))
    if value != value.to_integral_value():
        raise errors.value_error("character string buffer too small")
    value = int(value)
    return str(1 if value < 0 else min(6, value))


def _header(a, text):
    level = _header_level(a.nsize)
    return "<h%s%s%s%s%s>%s</h%s>" % (level, a.attr("align", a.calign), a.attr("clear", a.cclear),
                                       a.flag("nowrap", a.cnowrap), a.extra, a.text(text), level)


@tag("HTITLE", "ctitle", "nsize", "calign", "cnowrap", "cclear", "cattributes", defaults={"nsize": 1})
def _(a): return "<title>%s</title>%s" % (a.text(a.ctitle), _header(a, a.ctitle))


def _cgi(interp, name):
    """A CGI variable of this request, through OWA_UTIL.GET_CGI_ENV when the
    session has one (the gateway's OWA_UTIL), else NULL."""
    if interp is None:
        return None
    try:
        return _s(interp.call("OWA_UTIL.GET_CGI_ENV", name))
    except Exception:
        return None


@tag("BASE", "ctarget", "cattributes")
def _(a):
    """<base> carrying the address of the page itself, from the request:
    REQUEST_PROTOCOL://SERVER_NAME:SERVER_PORT SCRIPT_NAME PATH_INFO, as Oracle
    builds it ("http://:" outside a request)."""
    i = a.interp
    href = "%s://%s:%s%s%s" % (_cgi(i, "REQUEST_PROTOCOL") or "http", _cgi(i, "SERVER_NAME") or "",
                               _cgi(i, "SERVER_PORT") or "", _cgi(i, "SCRIPT_NAME") or "",
                               _cgi(i, "PATH_INFO") or "")
    return "<base%s%s%s />" % (a.attr("target", a.ctarget), a.extra, a.url("href", href, True))


@tag("ISINDEX", "cprompt", "curl")
def _(a): return "<isindex%s%s>" % (a.attr("prompt", a.cprompt), a.url("href", a.curl))


@tag("LINKREL", "crel", "curl", "ctitle")
def _(a): return "<link%s%s%s>" % (a.attr("rel", a.crel, True), a.url("href", a.curl, True),
                                   a.attr("title", a.ctitle))


@tag("LINKREV", "crev", "curl", "ctitle")
def _(a): return "<link%s%s%s>" % (a.attr("rev", a.crev, True), a.url("href", a.curl, True),
                                   a.attr("title", a.ctitle))


@tag("META", "chttp_equiv", "cname", "ccontent")
def _(a): return "<meta%s%s%s>" % (a.attr("http-equiv", a.chttp_equiv, True), a.attr("name", a.cname, True),
                                   a.attr("content", a.ccontent, True))


@tag("NEXTID", "cidentifier")
def _(a):
    # Oracle's markup: the closing quote is missing.
    return '<nextid n="%s>' % a.bare(a.cidentifier)


@tag("STYLE", "cstyle")
def _(a): return "<style>%s</style>" % (_s(a.cstyle) or "")


@tag("SCRIPT", "cscript", "clanguage")
def _(a):
    language = _s(a.clanguage)
    language = "" if language is None else " language='%s'" % (_esc_attr(language) if a.esc else language)
    script = _s(a.cscript) or ""
    return "<script%s>%s</script>" % (language, _esc_js(script) if a.esc else script)


# ---- rules, breaks, headers, links, images ----------------------------------------

for _name in ("HR", "LINE"):
    tag(_name, "cclear", "csrc", "cattributes")(
        lambda a: "<hr%s%s%s />" % (a.attr("clear", a.cclear), a.url("src", a.csrc), a.extra))
for _name in ("BR", "NL"):
    tag(_name, "cclear", "cattributes")(lambda a: "<br%s%s />" % (a.attr("clear", a.cclear), a.extra))


@tag("HEADER", "nsize", "cheader", "calign", "cnowrap", "cclear", "cattributes")
def _(a): return _header(a, a.cheader)


@tag("ANCHOR", "curl", "ctext", "cname", "cattributes")
def _(a): return "<a%s%s%s>%s</a>" % (a.url("href", a.curl, True), a.attr("name", a.cname), a.extra,
                                      a.text(a.ctext))


@tag("ANCHOR2", "curl", "ctext", "cname", "ctarget", "cattributes")
def _(a): return "<a%s%s%s%s>%s</a>" % (a.url("href", a.curl, True), a.attr("name", a.cname),
                                        a.attr("target", a.ctarget), a.extra, a.text(a.ctext))


@tag("MAILTO", "caddress", "ctext", "cname", "cattributes")
def _(a): return "<a%s%s%s>%s</a>" % (a.url("href", a.caddress, True, prefix="mailto:"),
                                      a.attr("name", a.cname), a.extra, a.text(a.ctext))


@tag("IMG", "curl", "calign", "calt", "cismap", "cattributes")
def _(a): return "<img%s%s%s%s%s />" % (a.url("src", a.curl, True), a.attr("align", a.calign),
                                        a.attr("alt", a.calt), a.flag("ismap", a.cismap), a.extra)


@tag("IMG2", "curl", "calign", "calt", "cismap", "cusemap", "cattributes")
def _(a):
    # Oracle leaves img2's src unescaped even in mode 'Y'.
    return "<img%s%s%s%s%s%s />" % (a.verbatim("src", a.curl, True), a.attr("align", a.calign),
                                    a.attr("alt", a.calt), a.flag("ismap", a.cismap),
                                    a.attr("usemap", a.cusemap), a.extra)


@tag("AREA", "ccoords", "cshape", "chref", "cnohref", "ctarget", "cattributes")
def _(a): return "<area%s%s%s%s%s%s />" % (a.attr("shape", a.cshape), a.attr("coords", a.ccoords, True),
                                           a.url("href", a.chref), a.flag("nohref", a.cnohref),
                                           a.attr("target", a.ctarget), a.extra)


@tag("MAPOPEN", "cname", "cattributes")
def _(a): return "<map%s%s>" % (a.attr("name", a.cname, True), a.extra)


@tag("BGSOUND", "csrc", "cloop", "cattributes")
def _(a): return "<bgsound%s%s%s>" % (a.attr("src", a.csrc, True), a.attr("loop", a.cloop), a.extra)


# ---- paragraphs and blocks ---------------------------------------------------------

@tag("PARAGRAPH", "calign", "cnowrap", "cclear", "cattributes")
def _(a): return "<p%s%s%s%s>" % (a.attr("align", a.calign), a.attr("clear", a.cclear),
                                  a.flag("nowrap", a.cnowrap), a.extra)


@tag("DIV", "calign", "cattributes")
def _(a): return "<div%s%s>" % (a.attr("align", a.calign), a.extra)


@tag("ADDRESS", "cvalue", "cnowrap", "cclear", "cattributes")
def _(a): return "<address%s%s%s>%s</address>" % (a.attr("clear", a.cclear), a.flag("nowrap", a.cnowrap),
                                                  a.extra, a.text(a.cvalue))


@tag("COMMENT", "ctext")
def _(a):
    # Oracle's markup, the two quotes included.
    return "<!-- ''%s -->" % a.text(a.ctext)


@tag("PREOPEN", "cclear", "cwidth", "cattributes")
def _(a): return "<pre%s%s%s>" % (a.attr("clear", a.cclear), a.attr("width", a.cwidth), a.extra)


@tag("NOBR", "ctext")
def _(a): return "<nobr>%s</nobr>" % a.text(a.ctext)


@tag("CENTER", "ctext")
def _(a): return "<center>%s</center>" % a.text(a.ctext)


@tag("BLOCKQUOTEOPEN", "cnowrap", "cclear", "cattributes")
def _(a): return "<blockquote%s%s%s>" % (a.attr("clear", a.cclear), a.flag("nowrap", a.cnowrap), a.extra)


# ---- lists -------------------------------------------------------------------------

@tag("LISTHEADER", "ctext", "cattributes")
def _(a): return "<lh%s>%s</lh>" % (a.extra, a.text(a.ctext))


@tag("LISTITEM", "ctext", "cclear", "cdingbat", "csrc", "cattributes")
def _(a): return "<li%s%s%s%s>%s" % (a.attr("clear", a.cclear), a.attr("dingbat", a.cdingbat),
                                     a.attr("src", a.csrc), a.extra, a.text(a.ctext))


@tag("ULISTOPEN", "cclear", "cwrap", "cdingbat", "csrc", "cattributes")
def _(a): return "<ul%s%s%s%s%s>" % (a.attr("clear", a.cclear), a.attr("wrap", a.cwrap),
                                     a.attr("dingbat", a.cdingbat), a.attr("src", a.csrc), a.extra)


@tag("OLISTOPEN", "cclear", "cwrap", "cattributes")
def _(a): return "<ol%s%s%s>" % (a.attr("clear", a.cclear), a.attr("wrap", a.cwrap), a.extra)


@tag("DLISTOPEN", "cclear", "cattributes")
def _(a): return "<dl%s%s>" % (a.attr("clear", a.cclear), a.extra)


@tag("DLISTTERM", "ctext", "cclear", "cattributes")
def _(a): return "<dt%s%s>%s" % (a.attr("clear", a.cclear), a.extra, a.text(a.ctext))


@tag("DLISTDEF", "ctext", "cclear", "cattributes")
def _(a): return "<dd%s%s>%s" % (a.attr("clear", a.cclear), a.extra, a.text(a.ctext))


# ---- character formatting --------------------------------------------------------------

def _wrap(element):
    """<element cattributes>ctext</element> -- the text-style tags."""
    return lambda a: "<%s%s>%s</%s>" % (element, a.extra, a.text(a.ctext), element)


for _name, _element in (("BOLD", "b"), ("ITALIC", "i"), ("EMPHASIS", "em"), ("EM", "em"), ("STRONG", "strong"),
                        ("UNDERLINE", "u"), ("BIG", "big"), ("SMALL", "small"), ("CODE", "code"), ("CITE", "cite"),
                        ("KEYBOARD", "kbd"), ("KBD", "kbd"), ("SAMPLE", "samp"), ("VARIABLE", "var"),
                        ("TELETYPE", "tt"), ("STRIKE", "strike"), ("S", "s"), ("DFN", "dfn"),
                        ("PLAINTEXT", "plaintext")):
    tag(_name, "ctext", "cattributes")(_wrap(_element))

for _name, _element in (("SUB", "sub"), ("SUP", "sup")):
    tag(_name, "ctext", "calign", "cattributes")(
        lambda a, _e=_element: "<%s%s%s>%s</%s>" % (_e, a.attr("align", a.calign), a.extra, a.text(a.ctext), _e))


@tag("BASEFONT", "nsize", "cattributes")
def _(a): return "<basefont%s%s />" % (a.attr("size", a.nsize, True), a.extra)


@tag("FONTOPEN", "ccolor", "cface", "csize", "cattributes")
def _(a): return "<font%s%s%s%s>" % (a.attr("color", a.ccolor), a.attr("face", a.cface), a.attr("size", a.csize),
                                     a.extra)


# ---- forms ---------------------------------------------------------------------------------

@tag("FORMOPEN", "curl", "cmethod", "ctarget", "cenctype", "cattributes", defaults={"cmethod": "post"})
def _(a): return "<form%s%s%s%s%s>" % (a.url("action", a.curl, True), a.attr("method", a.cmethod, True),
                                       a.attr("target", a.ctarget), a.attr("enctype", a.cenctype), a.extra)


@tag("FORMCHECKBOX", "cname", "cvalue", "cchecked", "cattributes", defaults={"cvalue": "on"})
def _(a): return '<input type="checkbox"%s%s%s%s />' % (a.attr("name", a.cname, True), a.attr("value", a.cvalue),
                                                        a.flag("checked", a.cchecked), a.extra)


@tag("FORMFILE", "cname", "caccept", "cattributes")
def _(a): return '<input type="file"%s%s%s />' % (a.attr("name", a.cname), a.attr("accept", a.caccept), a.extra)


@tag("FORMHIDDEN", "cname", "cvalue", "cattributes")
def _(a): return '<input type="hidden"%s%s%s />' % (a.attr("name", a.cname, True),
                                                    a.attr("value", a.cvalue, True), a.extra)


@tag("FORMIMAGE", "cname", "csrc", "calign", "cattributes")
def _(a): return '<input type="image"%s%s%s%s />' % (a.attr("name", a.cname, True), a.attr("src", a.csrc, True),
                                                     a.attr("align", a.calign), a.extra)


def _text_input(kind):
    return lambda a: '<input type="%s"%s%s%s%s%s />' % (
        kind, a.attr("name", a.cname, True), a.attr("size", a.csize), a.attr("maxlength", a.cmaxlength),
        a.attr("value", a.cvalue), a.extra)


tag("FORMPASSWORD", "cname", "csize", "cmaxlength", "cvalue", "cattributes")(_text_input("password"))
tag("FORMTEXT", "cname", "csize", "cmaxlength", "cvalue", "cattributes")(_text_input("text"))


@tag("FORMRADIO", "cname", "cvalue", "cchecked", "cattributes")
def _(a): return '<input type="radio"%s%s%s%s />' % (a.attr("name", a.cname, True),
                                                     a.attr("value", a.cvalue, True),
                                                     a.flag("checked", a.cchecked), a.extra)


@tag("FORMRESET", "cvalue", "cattributes", defaults={"cvalue": "Reset"})
def _(a):
    # VALUE in capitals is Oracle's spelling.
    return '<input type="reset"%s%s />' % (a.attr("VALUE", a.cvalue, True), a.extra)


@tag("FORMSUBMIT", "cname", "cvalue", "cattributes", defaults={"cvalue": "Submit"})
def _(a): return '<input type="submit"%s%s%s />' % (a.attr("name", a.cname), a.attr("value", a.cvalue), a.extra)


@tag("FORMSELECTOPEN", "cname", "cprompt", "nsize", "cattributes")
def _(a):
    # The prompt goes in front as given, unescaped in either mode (Oracle's way).
    return "%s<select%s%s%s>" % (_s(a.cprompt) or "", a.attr("name", a.cname, True), a.attr("size", a.nsize),
                                 a.extra)


@tag("FORMSELECTOPTION", "cvalue", "cselected", "cattributes")
def _(a): return "<option%s%s>%s</option>" % (a.flag("selected", a.cselected), a.extra, a.text(a.cvalue))


def _textarea(wrap, close):
    def render(a):
        return "<textarea%s%s%s%s%s%s>%s" % (
            a.attr("name", a.cname, True), a.attr("rows", a.nrows, True), a.attr("cols", a.ncolumns, True),
            a.attr("align", a.calign), a.attr("wrap", a.cwrap) if wrap else "", a.extra,
            "</textarea>" if close else "")
    return render


tag("FORMTEXTAREA", "cname", "nrows", "ncolumns", "calign", "cattributes")(_textarea(False, True))
tag("FORMTEXTAREA2", "cname", "nrows", "ncolumns", "calign", "cwrap", "cattributes")(_textarea(True, True))
tag("FORMTEXTAREAOPEN", "cname", "nrows", "ncolumns", "calign", "cattributes")(_textarea(False, False))
tag("FORMTEXTAREAOPEN2", "cname", "nrows", "ncolumns", "calign", "cwrap", "cattributes")(_textarea(True, False))


# ---- tables --------------------------------------------------------------------------------

@tag("TABLEOPEN", "cborder", "calign", "cnowrap", "cclear", "cattributes")
def _(a):
    # "<table " and then the parts, so a bare table is "<table >": Oracle's markup.
    border = _s(a.cborder)
    return "<table %s%s%s%s%s>" % ("" if border is None else " " + a.bare(border), a.flag("nowrap", a.cnowrap),
                                   a.attr("align", a.calign), a.attr("clear", a.cclear), a.extra)


@tag("TABLECAPTION", "ccaption", "calign", "cattributes")
def _(a): return "<caption%s%s>%s</caption>" % (a.attr("align", a.calign), a.extra, a.text(a.ccaption))


@tag("TABLEROWOPEN", "calign", "cvalign", "cdp", "cnowrap", "cattributes")
def _(a): return "<tr%s%s%s%s%s>" % (a.attr("align", a.calign), a.attr("valign", a.cvalign), a.attr("dp", a.cdp),
                                     a.flag("nowrap", a.cnowrap), a.extra)


def _cell(element):
    return lambda a: "<%s%s%s%s%s%s%s>%s</%s>" % (
        element, a.attr("align", a.calign), a.attr("dp", a.cdp), a.attr("rowspan", a.crowspan),
        a.attr("colspan", a.ccolspan), a.flag("nowrap", a.cnowrap), a.extra, a.text(a.cvalue), element)


tag("TABLEHEADER", "cvalue", "calign", "cdp", "cnowrap", "crowspan", "ccolspan", "cattributes")(_cell("th"))
tag("TABLEDATA", "cvalue", "calign", "cdp", "cnowrap", "crowspan", "ccolspan", "cattributes")(_cell("td"))


@tag("FORMAT_CELL", "columnvalue", "format_numbers")
def _(a):
    # Oracle's documentation says a non-NULL format_numbers right-aligns numbers
    # to two places; its toolkit writes the value as it is either way.  So does this.
    return "<td>%s</td>" % a.text(a.columnvalue)


# ---- frames, applets ------------------------------------------------------------------------

@tag("FRAMESETOPEN", "crows", "ccols", "cattributes")
def _(a): return "<frameset%s%s%s>" % (a.attr("rows", a.crows), a.attr("cols", a.ccols), a.extra)


@tag("FRAME", "csrc", "cname", "cmarginwidth", "cmarginheight", "cscrolling", "cnoresize", "cattributes")
def _(a):
    # Oracle leaves the frame's src unescaped even in mode 'Y'.
    return "<frame%s%s%s%s%s%s%s />" % (a.verbatim("src", a.csrc, True), a.attr("name", a.cname),
                                        a.attr("marginwidth", a.cmarginwidth),
                                        a.attr("marginheight", a.cmarginheight),
                                        a.attr("scrolling", a.cscrolling), a.flag("noresize", a.cnoresize), a.extra)


@tag("APPLETOPEN", "ccode", "cwidth", "cheight", "cattributes")
def _(a):
    code = _s(a.ccode) or ""
    return "<applet code=%s width=%s height=%s%s>" % (_esc_url(code) if a.esc else code, _s(a.cwidth) or "",
                                                     _s(a.cheight) or "", a.extra)


@tag("PARAM", "cname", "cvalue")
def _(a): return '<param name=%s value= "%s" >' % (a.bare(a.cname), a.bare(a.cvalue))


def _register(name, params, render, defaults):
    def htf(interp, args, _p=params, _r=render, _d=defaults):
        return _r(_A(_p, list(args), _d, _escaping(interp), interp))

    def htp(interp, args, _p=params, _r=render, _d=defaults):
        _write(interp, _r(_A(_p, list(args), _d, _escaping(interp), interp)) + "\n")
        return None

    SUPPLIED["HTF." + name] = htf
    FUNCTIONS.add("HTF." + name)
    packages = ("HTF.",)
    if name != "FORMAT_CELL":                      # HTF only
        SUPPLIED["HTP." + name] = htp
        packages = ("HTF.", "HTP.")
    for package in packages:
        if params:
            SUPPLIED_PARAMS[package + name] = params
        if defaults:
            SUPPLIED_DEFAULTS[package + name] = defaults


# ===========================================================================
# The page: what HTP writes, and GET_PAGE reads back
# ===========================================================================

HTBUF_LEN = 255
SUPPLIED_CONSTANTS["HTP.HTBUF_LEN"] = Decimal(HTBUF_LEN)


def _htbuf_arr():
    """TYPE htbuf_arr IS TABLE OF VARCHAR2(256) INDEX BY BINARY_INTEGER"""
    from .types import CollectionType, IntegerType, StringType
    return CollectionType("HTP.HTBUF_ARR", "ASSOC", StringType(256), IntegerType("BINARY_INTEGER"))


def _htraw_arr():
    """TYPE htraw_arr IS TABLE OF RAW(256) INDEX BY BINARY_INTEGER"""
    from .types import CollectionType, IntegerType, scalar_type
    return CollectionType("HTP.HTRAW_ARR", "ASSOC", scalar_type("RAW", 256), IntegerType("BINARY_INTEGER"))


SUPPLIED_TYPE_DEFS["HTP.HTBUF_ARR"] = _htbuf_arr
SUPPLIED_TYPE_DEFS["HTP.HTRAW_ARR"] = _htraw_arr


class _RawRow(str):
    """A row written in RAW transfer mode, or by PUTRAW.  As text it is what the
    gateway sends (PUTRAW's is empty); GET_PAGE shows it as NULL, as Oracle's
    does; GET_PAGE_RAW returns ``raw``; ``size`` is what Content-length counts."""

    def __new__(cls, text, raw, size=None):
        row = super().__new__(cls, text)
        row.raw = bytes(raw)
        row.size = len(text.encode("utf-8")) if size is None else size
        return row


def _write(interp, text):
    buf = _htp_buffer(interp)
    if buf.get("mode") == "RAW":
        buf["lines"].append(_RawRow(text, text.encode("utf-8")))
    else:
        buf["lines"].append(text)


def _size(row):
    return row.size if isinstance(row, _RawRow) else len(row.encode("utf-8"))


def _headers_written(interp, buf):
    """Has the page written its own header (OWA_UTIL.MIME_HEADER and the like)?
    SQLING_OWA.HEADERS_WRITTEN marks the page (owa_toolkit)."""
    return bool(buf.get("headers_written"))


def _prepare(interp):
    """Before a read: on the first, the header Oracle adds; then the rows from
    where reading stands cut to 255 characters."""
    buf = _htp_buffer(interp)
    lines = buf["lines"]
    if not buf.get("header_done"):
        buf["header_done"] = True
        if _headers_written(interp, buf):
            # The page's own header, closed by its blank line: Oracle puts the
            # length in just before that line.
            blank = next((i for i, row in enumerate(lines) if row == "\n"), None)
            if blank is not None and not any(r.lower().startswith("content-length:") for r in lines[:blank]):
                lines.insert(blank, "Content-length: %d\n" % sum(_size(r) for r in lines[blank + 1:]))
        elif buf.get("default_header", True):
            # in front of the first written row -- after any PUTRAW rows before it, as Oracle has it
            at = next((i for i, r in enumerate(lines) if not (isinstance(r, _RawRow) and r == "")), len(lines))
            lines[at:at] = ["Content-type: text/html\n", "Content-length: %d\n" % sum(_size(r) for r in lines),
                            "\n"]
    start = min(buf.get("read", 0), len(lines))
    cut = []
    for row in lines[start:]:
        if isinstance(row, _RawRow) or len(row) <= HTBUF_LEN:
            cut.append(row)
        else:
            cut.extend(row[i:i + HTBUF_LEN] for i in range(0, len(row), HTBUF_LEN))
    lines[start:] = cut
    buf["read"] = start
    return buf


def _count(value):
    if value is None:
        return None
    try:
        return int(Decimal(str(value)))
    except Exception:
        raise errors.value_error("numeric or value error") from None


def _take(interp, irows):
    """The next ``irows`` rows (all that are left when NULL), moving the read on."""
    buf = _prepare(interp)
    lines = buf["lines"]
    start = buf["read"]
    want = _count(irows)
    end = len(lines) if want is None else min(len(lines), start + max(0, want))
    buf["read"] = end
    return lines[start:end]


def _row_text(row):
    return None if isinstance(row, _RawRow) or row == "" else str(row)


def _define(name, params=(), function=False, defaults=None):
    def register(impl):
        SUPPLIED[name] = impl
        if function:
            FUNCTIONS.add(name)
        if params:
            SUPPLIED_PARAMS[name] = params
        if defaults:
            SUPPLIED_DEFAULTS[name] = {k.upper(): v for k, v in defaults.items()}
        return impl
    return register


@_define("HTP.GET_PAGE", ("thepage", "irows"))
def _get_page(interp, args):
    """GET_PAGE(thepage OUT htbuf_arr, irows IN OUT integer): up to irows rows of
    the page from where the last read stopped, and irows set to how many came."""
    from .types import AssocArray
    rows = _take(interp, args[1] if len(args) > 1 else None)
    page = AssocArray(_htbuf_arr())
    for i, row in enumerate(rows, start=1):
        page.data[i] = _row_text(row)
    return {"__out__": {0: page, 1: Decimal(len(rows))}}


@_define("HTP.GET_PAGE_CHARSET_CONVERT", ("thepage", "irows", "charset"))
def _get_page_charset_convert(interp, args):
    """GET_PAGE, the rows converted to ``charset``.  The page is held as Unicode
    text here, so there is nothing to convert: the rows are GET_PAGE's."""
    return _get_page(interp, args[:2])


@_define("HTP.GET_PAGE_RAW", ("thepage", "irows"))
def _get_page_raw(interp, args):
    """GET_PAGE for RAW transfer mode: the rows as bytes (UTF-8 for text), in
    pieces of at most 256.  In CHAR mode Oracle has no raw page and raises
    NO_DATA_FOUND; so does this."""
    from .types import AssocArray
    if _htp_buffer(interp).get("mode") != "RAW":
        raise errors.no_data_found()
    rows = _take(interp, args[1] if len(args) > 1 else None)
    page = AssocArray(_htraw_arr())
    n = 0
    for row in rows:
        data = row.raw if isinstance(row, _RawRow) else row.encode("utf-8")
        for i in range(0, max(len(data), 1), 256):
            n += 1
            page.data[n] = data[i:i + 256] or None
    return {"__out__": {0: page, 1: Decimal(n)}}


@_define("HTP.GET_LINE", ("irows",), function=True)
def _get_line(interp, args):
    """GET_LINE(irows OUT) RETURN VARCHAR2: the next row.  irows is 1 while more
    rows follow and 0 with the last; past the end the value is NULL."""
    rows = _take(interp, 1)
    buf = _htp_buffer(interp)
    more = 1 if buf["read"] < len(buf["lines"]) else 0
    return {"__out__": {0: Decimal(more)}, "__return__": _row_text(rows[0]) if rows else None}


@_define("HTP.RESET_GET_PAGE")
def _reset_get_page(interp, args):
    """The next GET_PAGE / GET_LINE starts again from the top of the page."""
    _htp_buffer(interp)["read"] = 0
    return None


@_define("HTP.INIT")
def _init(interp, args):
    """An empty page: rows, read position, header and transfer mode start over.
    ADDDEFAULTHTMLHDR's choice and the escaping mode stay, as in Oracle."""
    buf = _htp_buffer(interp)
    keep = {k: buf[k] for k in ("default_header",) if k in buf}
    buf.clear()
    buf.update(keep)
    buf["lines"] = []
    return None


@_define("HTP.FLUSH")
def _flush(interp, args):
    """Oracle's FLUSH hands what is buffered to the gateway early.  The gateway
    here sends the page when the procedure ends, so the rows stay where they
    are, and a later GET_PAGE / SHOWPAGE still reads them."""
    return None


@_define("HTP.FLUSH_CHARSET_CONVERT", ("charset",))
def _flush_charset_convert(interp, args):
    """FLUSH, converting to ``charset`` first.  The page is Unicode text and goes
    out as UTF-8, so this is FLUSH: nothing to do."""
    return None


@_define("HTP.GET_PAGE_SIZE", function=True)
def _get_page_size(interp, args):
    """The number of rows written so far (not one of Oracle's)."""
    return Decimal(len(_htp_buffer(interp)["lines"]))


@_define("HTP.ADDDEFAULTHTMLHDR", ("baddhtmlhdr",))
def _add_default_html_hdr(interp, args):
    """ADDDEFAULTHTMLHDR(bAddHTMLHdr BOOLEAN): FALSE leaves Content-type /
    Content-length off a page that writes no header of its own."""
    _htp_buffer(interp)["default_header"] = bool(args[0]) if args and args[0] is not None else True
    return None


@_define("HTP.SET_TRANSFER_MODE", ("tmode",))
def _set_transfer_mode(interp, args):
    """'RAW': what HTP writes from here on is raw, for GET_PAGE_RAW; 'CHAR', the
    default, is text.  Any other value is taken without complaint, as Oracle
    takes it, and means CHAR."""
    mode = (_s(args[0]) if args else None) or "CHAR"
    _htp_buffer(interp)["mode"] = mode.upper()
    return None


@_define("HTP.SETHTTPCHARSET", ("iana_charset", "ora_charset"))
def _set_http_charset(interp, args):
    """SETHTTPCHARSET(iana_charset, ora_charset DEFAULT NULL): the charset the
    page goes out in.  Everything here is UTF-8 end to end, so it is recorded
    and changes nothing -- Oracle's own GET_PAGE shows no change either."""
    _htp_buffer(interp)["charset"] = (_s(args[0]) if args else None, _s(args[1]) if len(args) > 1 else None)
    return None


@_define("HTP.PRINT_HEADER", ("cbuf", "nline"))
def _print_header(interp, args):
    """An internal of Oracle's header handling.  Called directly, Oracle's puts
    nothing on the page; neither does this."""
    return None


@_define("HTP.PUTRAW", ("bbuf", "buflen"))
def _putraw(interp, args):
    """PUTRAW(bbuf RAW, buflen DEFAULT NULL): bytes onto the page, for
    GET_PAGE_RAW.  As Oracle's: GET_PAGE sees the row as NULL, the bytes are all
    written whatever buflen says, and Content-length counts them (buflen of
    them, when it is given) only in RAW transfer mode."""
    data = args[0] if args else None
    if data is None:
        data = b""
    elif isinstance(data, str):
        try:
            data = bytes.fromhex(data)
        except ValueError:
            data = data.encode("utf-8")
    data = bytes(data)
    buf = _htp_buffer(interp)
    size = 0
    if buf.get("mode") == "RAW":
        size = _count(args[1]) if len(args) > 1 and args[1] is not None else len(data)
    buf["lines"].append(_RawRow("", data, size))
    return None


@_define("HTP.DOWNLOAD_FILE", ("sfilename", "bcompress"), defaults={"bcompress": False})
def _download_file(interp, args):
    """DOWNLOAD_FILE(sFileName, bCompress DEFAULT FALSE): names the document the
    gateway sends in place of the page; GET_DOWNLOAD_FILES_LIST reads it back."""
    _htp_buffer(interp)["download"] = (_s(args[0]) if args else None,
                                       bool(args[1]) if len(args) > 1 and args[1] else False)
    return None


@_define("HTP.GET_DOWNLOAD_FILES_LIST", ("sfileslist", "ncompress"))
def _get_download_files_list(interp, args):
    """GET_DOWNLOAD_FILES_LIST(sFilesList OUT, nCompress OUT): the file
    DOWNLOAD_FILE named, and 1 if it asked for compression, else 0."""
    name, compress = _htp_buffer(interp).get("download") or (None, False)
    return {"__out__": {0: name, 1: Decimal(1 if compress else 0)}}


@_define("HTP.SHOWPAGE")
def _showpage(interp, args):
    """The page so far, to DBMS_OUTPUT -- OWA_UTIL.SHOWPAGE."""
    return SUPPLIED["OWA_UTIL.SHOWPAGE"](interp, args)


# ---- printing ------------------------------------------------------------------------

def _print(newline):
    def impl(interp, args):
        text = "" if not args or args[0] is None else _text(args[0])
        _write(interp, text + ("\n" if newline else ""))
        return None
    return impl


SUPPLIED["HTP.P"] = SUPPLIED["HTP.PRINT"] = _print(True)
SUPPLIED["HTP.PRN"] = _print(False)
for _name in ("HTP.P", "HTP.PRINT", "HTP.PRN"):
    SUPPLIED_PARAMS[_name] = ("cbuf",)


def _prints(interp, args):
    """PRINTS / PS / ESCAPE_SC: the text with & < > " escaped, and a newline."""
    text = "" if not args or args[0] is None else _text(args[0])
    _write(interp, _esc_sc(text) + "\n")
    return None


for _name in ("HTP.PRINTS", "HTP.PS", "HTP.ESCAPE_SC"):
    SUPPLIED[_name] = _prints
    SUPPLIED_PARAMS[_name] = ("ctext",)


# ---- HTF's own functions --------------------------------------------------------------

@_define("HTF.ESCAPE_SC", ("ctext",), function=True)
def _escape_sc(interp, args):
    """& < > and " as entities -- a single quote is left, as Oracle leaves it."""
    text = _s(args[0]) if args else None
    return None if text is None else _esc_sc(text)


@_define("HTF.ESCAPE_URL", ("p_url",), function=True)
def _escape_url(interp, args):
    """Oracle's ESCAPE_URL makes a URL safe to put in a page; it is not a URL
    encoder: & < > " become entities and % becomes %25, while spaces, slashes
    and the rest stay as they are."""
    text = _s(args[0]) if args else None
    return None if text is None else _esc_url(text)


@_define("HTF.CODEPOINT", ("p_char",), function=True)
def _codepoint(interp, args):
    """The Unicode code point of the first character (NULL for NULL)."""
    text = _s(args[0]) if args else None
    return None if text is None else Decimal(ord(text[0]))


@_define("HTF.SET_HTML_ESCAPING_MODE", ("p_mode",))
def _set_html_escaping_mode(interp, args):
    """'N' turns the tags' escaping off; anything else -- 'Y', NULL, 'n' --
    turns it on, as in Oracle.  A session here starts with it off (see the
    module notes)."""
    interp._htf_escaping = (_s(args[0]) if args else None) != "N"
    return None


for _name, (_params, _render, _defaults) in TAGS.items():
    _register(_name, _params, _render, _defaults)



def _htp_basefont(interp, args, _htf=SUPPLIED["HTF.BASEFONT"]):
    """HTP.BASEFONT takes only nsize (HTF.BASEFONT has cattributes too)."""
    if len(args) > 1:
        raise errors.PlsqlError(-6550, "PLS-00306: wrong number or types of arguments in call to 'BASEFONT'")
    _write(interp, _htf(interp, args) + "\n")
    return None


SUPPLIED["HTP.BASEFONT"] = _htp_basefont
SUPPLIED_PARAMS["HTP.BASEFONT"] = ("nsize",)
