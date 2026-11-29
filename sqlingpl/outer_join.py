"""Oracle's ``(+)`` outer join, turned into the ANSI join both engines run.

Oracle marks the *optional* side of a join by putting ``(+)`` on the column
that may be missing:

    SELECT e.ename, d.dname
      FROM emp e, dept d
     WHERE e.deptno = d.deptno (+)

means "every employee, with their department where there is one" -- so
``dept`` is the null-supplying side:

    SELECT e.ename, d.dname
      FROM emp e LEFT JOIN dept d ON e.deptno = d.deptno

Neither SQLite nor DuckDB has the old syntax, and a query using it does not
fail in some interesting way: it is a syntax error at the bracket, so the
whole statement is refused.  In the module corpus this is 17 record group
queries across 16 forms -- a list of values behind each one, coming up empty
with an error instead of a list.

Two rules do all the work:

* the table whose columns carry ``(+)`` is the one that may be absent, so it
  becomes the right-hand side of a ``LEFT JOIN``;
* a predicate carrying ``(+)`` belongs in that join's ``ON``, not in the
  ``WHERE``.  The distinction is the whole point of an outer join -- a
  condition on the optional table evaluated in the WHERE would throw away
  exactly the rows the outer join was there to keep.

What this deliberately will not do is guess.  A statement it cannot read
with confidence is handed back untouched, so it fails the way it does today
rather than succeeding with rows nobody asked for -- a wrong join returns a
plausible answer, which is the worst thing a translation can do.
"""

import contextvars
import re

from .merge import _Text, MergeUnsupported

# How to ask a table which columns it has, for the length of one rewrite():
# a callable (table name -> column names, empty or None when it cannot say).
_COLUMNS = contextvars.ContextVar("outer_join_columns", default=None)


class OuterJoinUnsupported(Exception):
    """A ``(+)`` this module will not translate."""


# The mark itself. Oracle writes it after the column, with any spacing.
PLUS = re.compile(r"\(\s*\+\s*\)")

_SELECT = re.compile(r"\bSELECT\b", re.I)
# ``FROM`` as a SQL clause is never preceded by ``DISTINCT`` (that
# would be the ``IS NOT DISTINCT FROM`` predicate the DECODE / NVL
# rewriters emit).  The negative lookbehind steers `_Text.find`
# away from that case; ``EXTRACT(YEAR FROM x)`` is already covered
# by the depth==0 filter in `_Text.find`.
_FROM = re.compile(r"(?<!DISTINCT\s)(?<!distinct\s)\bFROM\b", re.I)
# Everything that can end a FROM list. UNION and friends end the whole query
# block, which is as good a boundary for this purpose.
_AFTER_FROM = re.compile(
    r"\b(?:WHERE|START\s+WITH|CONNECT\s+BY|GROUP\s+BY|HAVING|ORDER\s+BY"
    r"|UNION|INTERSECT|MINUS|FOR\s+UPDATE)\b", re.I)
_AFTER_WHERE = re.compile(
    r"\b(?:START\s+WITH|CONNECT\s+BY|GROUP\s+BY|HAVING|ORDER\s+BY"
    r"|UNION|INTERSECT|MINUS|FOR\s+UPDATE)\b", re.I)
_AND = re.compile(r"\bAND\b", re.I)
_OR = re.compile(r"\bOR\b", re.I)
_JOIN = re.compile(r"\bJOIN\b", re.I)
# The set-operator keywords that split a compound query into branches
# that must each be rewritten on their own -- a ``(+)`` in the second
# branch of a UNION ALL is bound to that branch's FROM list, not the
# first branch's.  Written as two patterns so ``UNION ALL`` matches as
# a single boundary rather than as ``UNION`` followed by an ``ALL``
# that then reads as a table alias.
_SET_OP = re.compile(
    r"\b(UNION(?:\s+ALL)?|INTERSECT|MINUS)\b", re.I)

# A table reference: name, optionally schema-qualified, optionally aliased.
# Oracle does not accept AS for a table alias; it is read anyway, because a
# statement written for another engine and pasted in is not worth failing on.
_TABLE_REF = re.compile(
    r'^\s*((?:"[^"]+"|[A-Za-z_][\w$#]*)(?:\.(?:"[^"]+"|[A-Za-z_][\w$#]*)){0,2})'
    r'(?:\s+(?:AS\s+)?(?!WHERE\b|ORDER\b|GROUP\b|HAVING\b|CONNECT\b|START\b)'
    r'("[^"]+"|[A-Za-z_][\w$#]*))?\s*$', re.I)

# The operand a (+) is attached to, read backwards from the bracket.
_OPERAND = re.compile(
    r'((?:"[^"]+"|[A-Za-z_][\w$#]*)(?:\.(?:"[^"]+"|[A-Za-z_][\w$#]*)){0,2})\s*$')
# Every qualified reference in a fragment, for working out which tables a
# predicate touches. Up to three parts, because a column can be written
# PURCH.TBLLEASES_V.EID -- reading only the first two takes PURCH, the schema,
# for the table, and then no table in the FROM list ever answers to it.
_REFERENCE = re.compile(
    r'(?<![\w$#."])((?:"[^"]+"|[A-Za-z_][\w$#]*)'
    r'(?:\s*\.\s*(?:"[^"]+"|[A-Za-z_][\w$#]*)){1,2})')


def _bare(name):
    """A name with its quotes off, folded for comparison."""
    name = name.strip()
    if name.startswith('"') and name.endswith('"'):
        return name[1:-1]
    return name.upper()


def has_outer_join(sql):
    """Whether this statement uses ``(+)`` anywhere a rewrite would see it."""
    if not PLUS.search(sql or ""):
        return False
    text = _Text(sql)
    return any(text.code[m.start()] for m in PLUS.finditer(sql))


def _unwrap(text, start, end):
    """The inside of a bracket that wraps this whole fragment, or None.

    Transparent only when the bracket is pure grouping. A scalar subquery
    is not: its own WHERE belongs to its own FROM, and flattening it would
    hand its predicates to the outer query.
    """
    while start < end and text.sql[start].isspace():
        start += 1
    while end > start and text.sql[end - 1].isspace():
        end -= 1
    if end - start < 2 or text.sql[start] != "(" or not text.code[start]:
        return None
    if text.group_end(start) != end:
        return None
    if text.sql[start + 1:end - 1].lstrip()[:6].upper() == "SELECT":
        return None
    return start + 1, end - 1


def _conjunct_spans(text, start, end, depth=0):
    """The AND-separated predicates of a WHERE, seeing through grouping.

    `WHERE (a.x = b.y (+) AND c.z = d.w (+))` is the same conjunction as the
    one without the brackets, and modules write it both ways -- two of the
    seventeen in the corpus do. Read only at the top level, a wrapped WHERE
    comes back as a single predicate carrying two marks on different tables,
    which looks exactly like the one thing Oracle forbids.
    """
    spans, at = [], start
    for match in _AND.finditer(text.sql, start, end):
        index = match.start()
        if not (text.code[index] and text.depth[index] == depth):
            continue
        spans.append((at, index))
        at = match.end()
    spans.append((at, end))

    out = []
    for first, last in spans:
        inner = _unwrap(text, first, last)
        if inner is None:
            out.append((first, last, depth))
        else:
            out.extend(_conjunct_spans(text, inner[0], inner[1], depth + 1))
    return out


def _split_commas(text, start, end):
    """The FROM list, split on its own commas."""
    spans, at = [], start
    for index in range(start, end):
        if text.code[index] and text.depth[index] == 0 and text.sql[index] == ",":
            spans.append((at, index))
            at = index + 1
    spans.append((at, end))
    return spans


class _Ref(object):
    """One table in the FROM list."""

    def __init__(self, sql, name, alias):
        # Strip trailing ``-- line comments`` from the fragment: they
        # get concatenated with the ``ON`` clause the rewriter emits
        # right after this reference, and a comment terminator at
        # that boundary would swallow the ON.
        self.sql = _strip_trailing_comments(sql).strip()
        self.name = name
        self.alias = alias
        self.query = None                 # a subquery's text
        # What a column can be qualified by: its alias if it has one,
        # otherwise the table name -- and Oracle accepts the bare name of a
        # schema-qualified table as a qualifier too.
        self.keys = {_bare(alias)} if alias else {
            _bare(name), _bare(name.split(".")[-1])}


def _refs(text, start, end):
    """The FROM list as table references, or None if it is not a plain list.

    Accepts three shapes per entry:

    * ``<schema.>?<table>[ [AS] <alias>]`` -- the plain case;
    * ``(<subquery>) [AS] <alias>`` -- Oracle exports use this shape
      as an inline lookup and then apply ``(+)`` on the alias
      (``(SELECT ...) ORACLE_ID`` with ``ORACLE_ID.pk (+) = ...``);
    * ANSI JOINs are refused -- mixing ``(+)`` and JOIN in one FROM
      list is Oracle's own error, not something to rescue here.
    """
    out = []
    for at, to in _split_commas(text, start, end):
        fragment = text.sql[at:to]
        if not fragment.strip():
            return None
        if _JOIN.search(fragment):
            return None
        # Skip leading ``-- line comment`` / ``/* block comment */``
        # so a comment inside the FROM list -- typical of hand-edited
        # Oracle dumps -- does not defeat the subquery/table check
        # that follows.
        fragment_start = at + _leading_noncode(text, at, to)
        if fragment_start >= to:
            return None
        entry = text.sql[fragment_start:to]
        stripped = entry.lstrip()
        # Subquery entry: parenthesised group at top level of this
        # entry, followed by an optional alias.  The group's contents
        # can span multiple lines; use the depth map to find its close.
        if stripped.startswith("("):
            paren_at = fragment_start + (len(entry) - len(stripped))
            close = text.group_end(paren_at)
            if close is None or close > to:
                return None
            tail = text.sql[close:to].strip()
            alias_match = _SUBQUERY_ALIAS.match(tail)
            if alias_match:
                ref = _Ref(fragment, "(subquery)", alias_match.group(1))
            else:
                # No alias: Oracle still reads its bare columns, (+) and all
                # (checked on 26ai).  It is given one for the JOIN it becomes.
                alias = "sqlingpl_oj%d" % len(out)
                ref = _Ref(fragment.rstrip() + " " + alias, "(subquery)", alias)
            ref.query = text.sql[paren_at + 1:close - 1]
            out.append(ref)
            continue
        if "(" in stripped:
            # A function call in FROM (``TABLE(x)``, package pipelined
            # function) that isn't a subquery -- treat like Oracle does
            # and refuse.
            return None
        match = _TABLE_REF.match(stripped)
        if not match:
            return None
        out.append(_Ref(fragment, match.group(1), match.group(2)))
    return out or None


def _leading_noncode(text, start, end):
    """How many bytes of pure comment / whitespace begin ``[start:end]``.
    Uses ``text.code`` so both ``-- line`` and ``/* block */`` count."""
    i = start
    while i < end and (text.sql[i].isspace() or not text.code[i]):
        i += 1
    return i - start


def _strip_trailing_comments(fragment):
    """Drop ``-- line comments`` / ``/* block comments */`` that trail
    at the end of ``fragment``.  A trailing ``-- ...`` gets swallowed
    into whatever the caller concatenates next; the (+) rewriter
    stitches ON clauses onto FROM entries and a comment terminator
    at that seam would silently remove the ON."""
    # Walk backwards over trailing whitespace / comments.
    out = fragment
    while True:
        stripped = out.rstrip()
        if stripped == out:
            # No trailing whitespace was consumed; look for a comment
            # at the current end.
            pass
        else:
            out = stripped
            continue
        # ``-- ... \n`` -- easy: the last line starts with `--`.
        nl = out.rfind("\n")
        line = out[nl + 1:] if nl >= 0 else out
        if line.lstrip().startswith("--"):
            out = out[:nl] if nl >= 0 else ""
            continue
        # ``/* ... */`` closing at the very end.
        if out.endswith("*/"):
            open_at = out.rfind("/*")
            if open_at >= 0:
                out = out[:open_at]
                continue
        return out


# ``[AS] <alias>`` -- what follows a ``(subquery)`` entry in FROM.
# Optional AS.  Alias is a bare identifier or a quoted one.
_SUBQUERY_ALIAS = re.compile(
    r'^\s*(?:AS\s+)?("[^"]+"|[A-Za-z_][\w$#]*)', re.I)


class _Conjunct(object):
    """One AND-separated piece of the WHERE clause."""

    def __init__(self, text, start, end, depth=0):
        self.start, self.end, self.depth = start, end, depth
        self.sql = text.sql[start:end].strip()
        # A mark's own bracket sits one level deeper than the predicate it
        # is written on, so that is what "at this level" means here.
        found = [m for m in PLUS.finditer(text.sql, start, end)
                 if text.code[m.start()]]
        self.marks = [m for m in found
                      if text.depth[m.start()] == depth + 1]
        # Anything deeper is inside a bracket of its own -- a subquery, or
        # an IN list. Its join is that query's, not this one's, and moving
        # it out here would change which rows the subquery returns.
        self.nested_marks = [m for m in found
                             if text.depth[m.start()] > depth + 1]
        self.binds = text.placeholders(start, end)
        self.bind_base = text.placeholders(0, start)

    @property
    def outer(self):
        return bool(self.marks)

    def without_marks(self):
        """The predicate as ANSI SQL: the same text with the marks removed."""
        out, at = [], 0
        body = self.sql
        for match in PLUS.finditer(body):
            out.append(body[at:match.start()])
            at = match.end()
        out.append(body[at:])
        text = "".join(out)
        # A ``--`` line comment that survives the whitespace-collapse
        # below would swallow every token to the end of the joined
        # single line -- including a UNION ALL that comes right after
        # the predicate in the original.  Drop line comments outright;
        # a rewritten predicate needs no explanatory prose.
        text = re.sub(r"--[^\n]*", "", text)
        return re.sub(r"\s+", " ", text).strip()


def _resolve(parts, by_key):
    """Which table in the FROM list a dotted name belongs to.

    Longest first: PURCH.TBLLEASES_V.EID is that table's EID, not PURCH's
    TBLLEASES_V. Returns None for anything the FROM list does not answer to
    -- a package call, a schema prefix on something else -- because a name
    this cannot place is not evidence of a table.
    """
    for take in range(len(parts) - 1, 0, -1):
        key = _bare(".".join(parts[:take]))
        if key in by_key:
            return key
    return None


def _referenced(fragment, by_key):
    """Every table of the FROM list this fragment names."""
    found = set()
    for match in _REFERENCE.finditer(fragment):
        parts = [p.strip() for p in match.group(1).split(".")]
        key = _resolve(parts, by_key)
        if key is not None:
            found.add(key)
    if _COLUMNS.get() is not None:
        # A bare column names its table too, when only one table has it.
        for match in _BARE_NAME.finditer(re.sub(r"'(?:[^']|'')*'", "''", fragment)):
            key = _owner(match.group(1), by_key)
            if key is not None:
                found.add(key)
    return found


_BARE_NAME = re.compile(r'(?<![\w$#."])("[^"]+"|[A-Za-z_][\w$#]*)(?![\w$#"]|\s*[.(])')


def _owner(column, by_key):
    """The key of the one FROM-list table that has this bare column, or None
    (no column lookup, no table has it, or more than one does)."""
    lookup = _COLUMNS.get()
    if lookup is None:
        return None
    wanted = _bare(column).upper()
    owners, seen = [], set()
    for key, ref in by_key.items():
        if id(ref) in seen:
            continue
        seen.add(id(ref))
        try:
            if ref.name == "(subquery)":
                # its select list: the lookup is asked about the query itself
                columns = lookup("(%s)" % ref.query) if getattr(ref, "query", None) else ()
            else:
                columns = lookup(ref.name)
            columns = columns or ()
        except Exception:
            columns = ()
        if wanted in {str(c).strip('"').upper() for c in columns}:
            owners.append(key)
    return owners[0] if len(owners) == 1 else None


def _marked_qualifier(conjunct, text, by_key):
    """Which table the ``(+)`` marks in this predicate.

    Read backwards from the bracket: the mark sits on the column, and
    the column names its table. An unqualified one cannot be resolved
    without knowing every table's columns, so it is refused rather
    than guessed.

    Uses ``conjunct.marks`` (already filtered for code position) so a
    ``(+)`` sitting inside a ``-- line comment`` in the middle of the
    predicate is not read as a real mark.  Reads the operand out of
    the ORIGINAL sql at the mark's position, so a ``.upper()`` /
    substring pass on ``conjunct.sql`` (which strips leading
    whitespace) does not throw off the coordinate arithmetic.
    """
    found = set()
    for match in conjunct.marks:
        # Read the operand from the original sql, starting at the
        # conjunct's start and ending just before the mark's ``(``.
        operand = _OPERAND.search(text.sql[conjunct.start:match.start()])
        if not operand:
            raise OuterJoinUnsupported(
                "ORA-00936: missing expression before (+)")
        parts = [p.strip() for p in operand.group(1).split(".")]
        if len(parts) < 2:
            # Oracle finds the table by its columns; so do we when we can ask.
            key = _owner(parts[0], by_key)
            if key is not None:
                found.add(key)
                continue
            raise OuterJoinUnsupported(
                "ORA-00918: column ambiguously defined: an outer-joined column"
                " must say which table it belongs to")
        key = _resolve(parts, by_key)
        if key is None:
            raise OuterJoinUnsupported(
                'ORA-00904: "%s": invalid identifier' % ".".join(parts[:-1]))
        found.add(key)
    if len(found) > 1:
        # Oracle's own rule, and for the same reason: there is no single
        # optional side to build a join around.
        raise OuterJoinUnsupported(
            "ORA-01468: a predicate may reference only one outer-joined table")
    return found.pop()


def rewrite(sql, columns=None):
    """``(sql, order)`` -- the ANSI form and where its binds came from.

    `order` is the original position of each ``?`` in the rewritten
    statement, or None when nothing was changed: moving a predicate from the
    WHERE into an ON moves its placeholders with it, and the caller has to
    reorder the parameters to match.

    Compound queries (``UNION [ALL]`` / ``INTERSECT`` / ``MINUS``) are
    split into their branches -- each ``(+)`` belongs to the branch it
    sits in, and the branches share nothing beyond the row shape.  Each
    branch is rewritten on its own and the results reassembled.

    ``columns`` (table name -> its column names) lets an unqualified column
    carrying the mark be placed, as Oracle places it, by the table that has it.
    """
    if not has_outer_join(sql):
        return sql, None
    token = _COLUMNS.set(columns)
    try:
        return _rewrite_top(sql)
    finally:
        _COLUMNS.reset(token)


def _rewrite_top(sql):
    try:
        # Some Oracle CREATE VIEW definitions wrap the entire body in
        # parens (``CREATE VIEW v AS (SELECT ... FROM ... (+) ...) WITH
        # READ ONLY``).  ``_Text.find`` skips SELECTs inside parens
        # since they sit at depth > 0, so the whole rewriter would
        # then refuse the statement.  Peel one layer of wrapper if
        # the first non-CREATE-header content is a paren group
        # holding the entire query.
        sql, inner_order = _rewrite_nested(sql)
        if not has_outer_join(sql):
            return sql, inner_order
        head, body, tail, order_shift = _split_wrapping_parens(sql)
        rewritten, order = _rewrite_compound(body)
        if inner_order is not None and order is not None:
            order = [inner_order[i] for i in order]
        return head + rewritten + tail, (order if order is not None else inner_order)
    except MergeUnsupported as exc:            # unbalanced brackets
        raise OuterJoinUnsupported(str(exc)) from None


def _split_wrapping_parens(sql):
    """Return ``(head, body, tail, shift)`` -- if the query body sits
    inside one wrapping paren pair (``... AS (SELECT ...)``), split
    them off so the rewriter sees the SELECT at depth 0.  When there
    is no wrapper, returns ``('', sql, '', 0)`` and the body is the
    input as-is.

    Recognises exactly the ``CREATE [OR REPLACE] VIEW ... AS ( ... )
    [WITH READ ONLY] [;]`` shape and nothing else -- an in-body
    subquery, a scalar-subquery in the projection, a normal SELECT
    that happens to start with a paren, all trip false positives on
    the more permissive detectors we tried before.
    """
    match = _WRAPPED_VIEW_HEAD.match(sql)
    if not match:
        return "", sql, "", 0
    text = _Text(sql)
    open_at = match.end() - 1                          # position of the ``(``
    if text.depth[open_at] != 1 or not text.code[open_at]:
        return "", sql, "", 0
    close = text.group_end(open_at)
    if close is None:
        return "", sql, "", 0
    inner = sql[open_at + 1:close - 1]
    if not _SELECT.search(inner) or not PLUS.search(inner):
        return "", sql, "", 0
    # The wrapper is fully identified: strict head match plus a
    # balanced ``)`` at the same depth.  Whatever sits after the
    # close is preserved verbatim in tail -- typical trailing
    # clauses (``WITH READ ONLY``, ``;``, or a misplaced ``LIMIT``
    # left by an upstream ROWNUM rewrite) just pass through.
    return sql[:open_at], inner, sql[close:], 0


def _rewrite_nested(sql):
    """Every bracketed subquery that carries a ``(+)`` rewritten on its own,
    innermost first.

    A mark inside ``(SELECT ...)`` belongs to that query's FROM list, wherever
    the subquery sits -- an inline view in FROM, a scalar subquery in the
    select list, an ``IN (SELECT ...)`` in the WHERE. ``(sql, order)`` as for
    `rewrite`, with ``order`` None when nothing moved.
    """
    text = _Text(sql)
    pieces, order, at, index, changed = [], [], 0, 0, False
    while index < len(sql):
        if not (text.code[index] and sql[index] == "("):
            index += 1
            continue
        close = text.group_end(index)
        inner = sql[index + 1:close - 1]
        if not (_SELECT.match(inner.lstrip()) and has_outer_join(inner)):
            index += 1
            continue
        base = text.placeholders(0, index + 1)
        count = text.placeholders(index + 1, close - 1)
        rewritten, sub = rewrite(inner, _COLUMNS.get())
        pieces.append(sql[at:index + 1])
        order.extend(range(len(order), base))
        pieces.append(rewritten)
        if sub is None:
            order.extend(range(base, base + count))
        else:
            order.extend(base + i for i in sub)
        changed = True
        at = index = close - 1
    if not changed:
        return sql, None
    pieces.append(sql[at:])
    order.extend(range(len(order), text.placeholders(0, len(sql))))
    return "".join(pieces), order


# ``CREATE [OR REPLACE] [modifiers] VIEW <name> [(cols)] AS (`` --
# strict head-of-statement match so we peel only where the wrapper
# is unmistakable.  ``.*?`` in place of a real column-list matcher
# stops greedily at the ``AS`` boundary, and DOTALL lets the head
# span multiple lines.
_WRAPPED_VIEW_HEAD = re.compile(
    r"\s*CREATE(\s+OR\s+REPLACE)?"
    r"(\s+(?:EDITIONABLE|NONEDITIONABLE|FORCE|NOFORCE))*"
    r"\s+VIEW\b[^;]*?\bAS\s*\(",
    re.IGNORECASE | re.DOTALL)


def _rewrite_compound(sql):
    """Split on top-level UNION / INTERSECT / MINUS, rewrite each branch.

    A branch with no ``(+)`` is left untouched (nothing to translate), so
    the enclosing set operator is safe over branches that are already
    ANSI SQL.  Placeholders are numbered across the whole statement, so
    branch-local rewrites contribute their offset to the overall
    ``order`` map.
    """
    text = _Text(sql)
    boundaries = [(m.start(), m.end())
                   for m in _SET_OP.finditer(sql)
                   if text.code[m.start()] and text.depth[m.start()] == 0]
    if not boundaries:
        return _rewrite(sql)

    pieces, order = [], []
    at = 0
    total_binds_before = 0
    for start, end in boundaries + [(len(sql), len(sql))]:
        branch = sql[at:start]
        branch_binds = text.placeholders(at, start)
        if PLUS.search(branch):
            rewritten, sub_order = _rewrite(branch)
            # _rewrite collapses whitespace inside moved predicates and
            # can leave the branch ending flush against a token; the
            # set-operator keyword that follows would then bind to the
            # last identifier (``emp.pkUNION ALL``).  Force a separator.
            if rewritten and not rewritten[-1].isspace():
                rewritten += " "
            pieces.append(rewritten)
            if sub_order is not None:
                order.extend(total_binds_before + i for i in sub_order)
            else:
                order.extend(range(total_binds_before,
                                    total_binds_before + branch_binds))
        else:
            pieces.append(branch)
            order.extend(range(total_binds_before,
                                total_binds_before + branch_binds))
        total_binds_before += branch_binds
        if end < len(sql):
            pieces.append(sql[start:end])
            # Set-operator keyword carries no placeholders.
        at = end
    return "".join(pieces), order


def _rewrite(sql):
    text = _Text(sql)

    select = text.find(_SELECT)
    if select is None:
        raise OuterJoinUnsupported(
            "ORA-00933: (+) is only meaningful in a query")
    from_at = text.find(_FROM, select.end())
    if from_at is None:
        raise OuterJoinUnsupported("ORA-00923: FROM keyword not found")

    after = text.find(_AFTER_FROM, from_at.end())
    from_end = after.start() if after else len(sql)
    refs = _refs(text, from_at.end(), from_end)
    if refs is None:
        raise OuterJoinUnsupported(
            "ORA-00933: (+) is not supported with a join, a subquery or a"
            " table function in the FROM clause")

    # One table and nothing to join it to: the mark has no partner, and
    # Oracle reads the predicate as the plain filter it then is. This is
    # the shape of a correlated subquery -- ``(SELECT n.note FROM notes n
    # WHERE n.owner (+) = outer_table.id)`` -- whose other side is outside.
    if len(refs) == 1:
        out, at = [], 0
        for match in PLUS.finditer(sql):
            if text.code[match.start()]:
                out.append(sql[at:match.start()])
                at = match.end()
        out.append(sql[at:])
        return "".join(out), list(range(text.placeholders(0, len(sql))))

    # Only a WHERE can carry the marks. One in a HAVING or a CONNECT BY is
    # not something to move into a join.
    where_sql = after.group(0).upper().split()[0] if after else ""
    if where_sql != "WHERE":
        raise OuterJoinUnsupported(
            "ORA-00920: (+) outside a WHERE clause")

    tail_at = text.find(_AFTER_WHERE, after.end())
    where_end = tail_at.start() if tail_at else len(sql)
    tail = sql[where_end:]

    conjuncts = [_Conjunct(text, at, to, depth)
                 for at, to, depth in _conjunct_spans(text, after.end(), where_end)]
    if any(c.nested_marks for c in conjuncts):
        raise OuterJoinUnsupported(
            "ORA-00933: (+) inside a subquery is not supported")

    # A mark under an OR has no join to move into: the row it would keep is
    # decided by the other branch. Oracle refuses this too.
    for conjunct in conjuncts:
        if conjunct.outer and any(
                text.code[m.start()] and text.depth[m.start()] == conjunct.depth
                for m in _OR.finditer(text.sql, conjunct.start, conjunct.end)):
            raise OuterJoinUnsupported(
                "ORA-01719: outer join operator (+) not allowed in operand of"
                " OR or IN")

    by_key = {}
    for ref in refs:
        for key in ref.keys:
            by_key[key] = ref

    # Group the marked predicates by the table they make optional.
    optional, order_seen = {}, []
    for conjunct in conjuncts:
        if not conjunct.outer:
            continue
        qualifier = _marked_qualifier(conjunct, text, by_key)
        ref = by_key[qualifier]
        if id(ref) not in optional:
            optional[id(ref)] = []
            order_seen.append(ref)
        optional[id(ref)].append(conjunct)

    # Order the joins so every table a condition names is already in the tree.
    kept = [r for r in refs if id(r) not in optional]
    if not kept:
        raise OuterJoinUnsupported(
            "ORA-01417: a table may be outer joined to at most one other table")

    placed = set()
    for ref in kept:
        placed |= ref.keys
    joins, pending = [], list(order_seen)
    while pending:
        for index, ref in enumerate(pending):
            needed = set()
            for conjunct in optional[id(ref)]:
                needed.update(_referenced(conjunct.without_marks(), by_key))
            needed -= ref.keys
            if needed <= placed:
                joins.append(ref)
                placed |= ref.keys
                pending.pop(index)
                break
        else:
            # Every remaining join needs a table that is itself still waiting.
            raise OuterJoinUnsupported(
                "ORA-01416: two tables cannot be outer-joined to each other")

    # -- put it back together -------------------------------------------
    pieces, order = [], []

    def add(fragment, base=0, count=0):
        pieces.append(fragment)
        order.extend(range(base, base + count))

    head_binds = text.placeholders(0, from_at.end())
    add(sql[:from_at.end()], 0, head_binds)

    # CROSS JOIN, not a comma. The comma binds looser than JOIN, so
    # `a, b LEFT JOIN c ON ...` parses as `a CROSS JOIN (b LEFT JOIN c)` --
    # and the ON, sitting inside that bracket, cannot see `a` at all. Written
    # as `a CROSS JOIN b LEFT JOIN c ON ...` the tree is left-deep and every
    # table joined before the ON is in scope for it, which is what a join
    # condition carried over from a WHERE clause needs.
    add(" " + " CROSS JOIN ".join(r.sql for r in kept))
    for ref in joins:
        add(" LEFT JOIN " + ref.sql + " ON ")
        for index, conjunct in enumerate(optional[id(ref)]):
            if index:
                add(" AND ")
            add(conjunct.without_marks(), conjunct.bind_base, conjunct.binds)

    remaining = [c for c in conjuncts if not c.outer and c.sql]
    if remaining:
        add(" WHERE ")
        for index, conjunct in enumerate(remaining):
            if index:
                add(" AND ")
            # Strip trailing ``--`` line comments before writing back:
            # the WHERE will be followed by more tokens (a UNION ALL, an
            # ORDER BY, an outer ``)``) on the same "line" for the parser
            # -- add() joins these fragments with no separator -- so any
            # ``-- comment`` in the tail runs on to the next keyword.
            body = re.sub(r"--[^\n]*", "", conjunct.sql)
            add(body, conjunct.bind_base, conjunct.binds)

    if tail:
        base = text.placeholders(0, where_end)
        add(" " + tail.strip(), base, text.placeholders(where_end, len(sql)))

    result = "".join(pieces)
    # The invariant worth stating: nothing may leave here still carrying a
    # mark. A statement that kept one is not translated, it is broken -- and
    # it would reach the engine as the syntax error this exists to avoid.
    leftover = _Text(result)
    if any(leftover.code[m.start()] for m in PLUS.finditer(result)):
        raise OuterJoinUnsupported(
            "ORA-00933: (+) in a position this cannot translate")
    return result, order


def unsupported(exc):
    """The error a refused rewrite should surface as."""
    from .errors import PlsqlError
    message = str(exc)
    match = re.match(r"ORA-(\d+):\s*(.*)", message)
    if match:
        return PlsqlError(-int(match.group(1)), match.group(2))
    return PlsqlError(-933, message)
