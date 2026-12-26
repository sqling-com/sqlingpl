"""Oracle's hierarchical SELECT, rewritten to a recursive CTE.

CONNECT BY has a mechanical lowering to ``WITH RECURSIVE``: the
``START WITH`` filter is the anchor; the ``CONNECT BY [PRIOR]``
condition is the recursive join; ``LEVEL``, ``SYS_CONNECT_BY_PATH``
and ``CONNECT_BY_ROOT`` are carry-forward columns in the CTE
walked downward by the step; ``ORDER SIBLINGS BY`` becomes an
accumulated-path ORDER BY on the outer SELECT.  The result is
syntax every target engine (SQLite / DuckDB / Postgres) already
understands -- no backend extensions needed, no server-side state.

Phases 1 + 2 handle the common shape:

    SELECT ... [FROM one_table [alias]] [WHERE other_filter]
    START WITH anchor_cond
    CONNECT BY [NOCYCLE] [PRIOR] edge_cond
    [ORDER SIBLINGS BY cols]

Supported pseudo-columns in the SELECT list:
  * ``LEVEL``
  * ``SYS_CONNECT_BY_PATH(expr, sep)``
  * ``CONNECT_BY_ROOT col``
  * ``CONNECT_BY_ISLEAF`` (phase 2) -- 1 when no walk row descends
    from this one, 0 otherwise.
  * ``CONNECT_BY_ISCYCLE`` (phase 2, with ``NOCYCLE``) -- 1 on the
    row whose child would have revisited an ancestor, 0 otherwise.

``NOCYCLE`` (phase 2) stops the recursion before it revisits a
node, so a graph with cycles finishes rather than looping to the
engine's recursion limit.

``WHERE`` is applied to the walk result in the outer SELECT, the
way Oracle applies it -- a Phase 1 build hoisted it into the
anchor, which produced the wrong answer for ``WHERE level > 1``
and similar post-walk predicates.

Phase 3 extends the FROM list to accept multiple tables: the
CONNECT BY walks whichever table its ``PRIOR`` operand names (the
"driving" table), and the others become joins against the walk
result in the outer SELECT.  Oracle's semantics for
``FROM emp e, dept d ... CONNECT BY PRIOR e.empno = e.mgr`` is
"walk emp, join dept per walked row"; the user's ``WHERE`` carries
through as the outer join predicate.
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

from .errors import PlsqlError


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

# a comment may sit between the two words: CONNECT /* tree */ BY
_GAP = r"(?:\s|/\*.*?\*/|--[^\n]*\n)+"
_CONNECT_BY = re.compile(r"(?is)\bCONNECT%sBY\b" % _GAP)
_START_WITH = re.compile(r"(?is)\bSTART%sWITH\b" % _GAP)
_ORDER_SIBLINGS = re.compile(r"(?i)\bORDER\s+SIBLINGS\s+BY\b")
_SELECT_HEAD = re.compile(r"(?i)^\s*SELECT\b")
_SELECT_WORD = re.compile(r"(?i)\bSELECT\b")
_WHERE = re.compile(r"(?i)\bWHERE\b")
_FROM = re.compile(r"(?i)\bFROM\b")
_ORDER_BY = re.compile(r"(?i)\bORDER\s+BY\b")
_GROUP_BY = re.compile(r"(?i)\bGROUP\s+BY\b")
_HAVING = re.compile(r"(?i)\bHAVING\b")

_LEVEL = re.compile(r"(?i)(?<![\w$#.])LEVEL\b")
_CONNECT_BY_ROOT = re.compile(r"(?i)(?<![\w$#.])CONNECT_BY_ROOT\s+")
_SYS_CONNECT_BY_PATH = re.compile(
    r"(?i)(?<![\w$#.])SYS_CONNECT_BY_PATH\s*\(")
_CONNECT_BY_ISLEAF = re.compile(
    r"(?i)(?<![\w$#.])CONNECT_BY_ISLEAF(?![\w$#])")
_CONNECT_BY_ISCYCLE = re.compile(
    r"(?i)(?<![\w$#.])CONNECT_BY_ISCYCLE(?![\w$#])")
_PRIOR = re.compile(r"(?i)(?<![\w$#.])PRIOR\b")
_NOCYCLE = re.compile(r"(?i)^NOCYCLE\s+")


def has_connect_by(sql):
    """True if the SQL carries ``CONNECT BY`` anywhere outside a
    string literal, at any paren depth.
    """
    if not sql or "CONNECT" not in sql.upper():
        return False
    return _find_any_depth(sql, _CONNECT_BY) is not None


def rewrite(sql):
    """Rewrite each top-level CONNECT BY SELECT in ``sql`` to the
    equivalent recursive CTE.  Returns ``sql`` unchanged when the
    statement carries no CONNECT BY the rewriter can read.

    A shape the rewriter cannot parse (missing START WITH, multiple
    FROM tables, CONNECT BY inside a HAVING, ...) is left as written
    -- the engine will see the Oracle syntax and raise, which is
    better than a half-rewritten statement that answers wrong.
    """
    if not has_connect_by(sql):
        return sql
    try:
        # one CONNECT BY at a time: a compound query can carry one per branch
        for _ in range(20):
            rewritten = _rewrite_one(sql)
            if rewritten == sql or not has_connect_by(rewritten):
                return rewritten
            sql = rewritten
        return sql
    except _ConnectByShapeUnsupported:
        return sql


_ROWNUM = re.compile(r"(?i)(?<![\w$#.])ROWNUM\b")
_GENERATOR_LIMIT = 1000000


def _rewrite_generator(stmt, cb, start_with=None):
    """``SELECT level FROM dual CONNECT BY level <= n`` -- Oracle's row generator.

    No START WITH and no PRIOR: every source row is a root at level 1, and a further
    level exists while the CONNECT BY condition holds for it.  From a one-row source
    (DUAL, or a subquery of one row) that counts 1, 2, ... n.  LEVEL and ROWNUM in the
    condition are the level being tried; in the select list and WHERE, the row's level.
    A condition that never fails stops at a million rows rather than running forever.
    """
    edge_end = _clause_end(stmt, cb.end(), stops=(_ORDER_SIBLINGS, _ORDER_BY, _GROUP_BY, _HAVING))
    edge = stmt[cb.end():edge_end].strip()
    edge = _NOCYCLE.sub("", edge, count=1).strip()
    if _PRIOR.search(edge):
        raise _ConnectByShapeUnsupported("CONNECT BY PRIOR needs START WITH here")
    select_head = _SELECT_HEAD.match(stmt)
    if select_head is None:
        raise _ConnectByShapeUnsupported("no leading SELECT")
    from_match = _find_top_level(stmt, _FROM, after=select_head.end())
    if from_match is None:
        raise _ConnectByShapeUnsupported("no FROM clause")
    where = _find_top_level(stmt, _WHERE, after=from_match.end())
    from_end = where.start() if where is not None and where.start() < cb.start() else cb.start()
    from_src = stmt[from_match.end():from_end].strip()
    if not re.fullmatch(r"(?is)(SYS\.)?DUAL(\s+\w+)?", from_src):
        return _rewrite_generator_over(stmt, select_head, from_match, from_src, where, cb, edge,
                                       edge_end, start_with)
    user_where = stmt[where.end():cb.start()].strip() if where is not None and where.start() < cb.start() else None
    tail = stmt[edge_end:]                       # GROUP BY / HAVING / ORDER BY ...
    level = "__cb_gen.lvl"
    step = _ROWNUM.sub("(__cb_gen.lvl + 1)", _LEVEL.sub("(__cb_gen.lvl + 1)", edge))
    select_list = _ROWNUM.sub(level, _LEVEL.sub(level, stmt[select_head.end():from_match.start()]))
    # START WITH without PRIOR: the one root row has to pass it, or there are no rows
    anchor = "SELECT 1" if start_with is None else \
        "SELECT 1 FROM (SELECT 1 AS one) __cb_root WHERE (%s)" % start_with
    out = ("SELECT %s FROM (WITH RECURSIVE __cb_gen(lvl) AS (%s UNION ALL "
           "SELECT __cb_gen.lvl + 1 FROM __cb_gen WHERE (%s) AND __cb_gen.lvl < %d) "
           "SELECT lvl FROM __cb_gen) __cb_gen"
           % (select_list.strip(), anchor, step, _GENERATOR_LIMIT))
    if user_where:
        out += " WHERE " + _ROWNUM.sub(level, _LEVEL.sub(level, user_where))
    if tail.strip():
        out += " " + _ROWNUM.sub(level, _LEVEL.sub(level, tail.strip()))
    return out


_SOURCE = re.compile(r"(?is)\s*((?:\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?)"
                     r"(?:\s+(?:AS\s+)?(?!(?:WHERE|CONNECT|START|ORDER|GROUP)\b)(\"[^\"]+\"|[\w$#]+))?\s*")


def _rewrite_generator_over(stmt, select_head, from_match, from_src, where, cb, edge, edge_end,
                            start_with=None):
    """CONNECT BY with no PRIOR over a table, view or WITH query, not DUAL --
    ``FROM params CONNECT BY LEVEL <= h - 1``.  Oracle connects every row to every row
    at the next level while the condition holds for the new row, with LEVEL the new
    level: from a one-row source that is 1 .. n, as over DUAL, and the condition can read
    the row's columns.  The rows are numbered and the walk carries only (level, row
    number), so the condition's columns are the source's alone; the rows are joined
    back under the source's own name for the select list."""
    m = _SOURCE.fullmatch(from_src)
    if m is None:
        raise _ConnectByShapeUnsupported("a row generator over more than one table")
    name = m.group(1)
    alias = m.group(2) or name.split(".")[-1].strip()
    user_where = stmt[where.end():cb.start()].strip() if where is not None and where.start() < cb.start() else None
    tail = stmt[edge_end:]
    level = alias + ".__cb_lvl"                 # the outer row's level
    step = _ROWNUM.sub("(__cb_gen.__cb_lvl + 1)", _LEVEL.sub("(__cb_gen.__cb_lvl + 1)", edge))
    select_list = _ROWNUM.sub(level, _LEVEL.sub(level, stmt[select_head.end():from_match.start()]))
    root = "" if start_with is None else " WHERE (%s)" % start_with
    out = ("SELECT %s FROM (WITH RECURSIVE __cb_src AS (SELECT ROW_NUMBER() OVER (ORDER BY 1) AS __cb_rn, "
           "%s.* FROM %s %s), "
           "__cb_gen(__cb_lvl, __cb_rn) AS (SELECT 1, %s.__cb_rn FROM __cb_src %s%s UNION ALL "
           "SELECT __cb_gen.__cb_lvl + 1, %s.__cb_rn FROM __cb_gen, __cb_src %s "
           "WHERE (%s) AND __cb_gen.__cb_lvl < %d) "
           "SELECT __cb_gen.__cb_lvl, %s.* FROM __cb_gen JOIN __cb_src %s ON %s.__cb_rn = __cb_gen.__cb_rn) %s"
           % (select_list.strip(), alias, name, alias,
              alias, alias, root,
              alias, alias, step, _GENERATOR_LIMIT,
              alias, alias, alias, alias))
    if user_where:
        out += " WHERE " + _ROWNUM.sub(level, _LEVEL.sub(level, user_where))
    if tail.strip():
        out += " " + _ROWNUM.sub(level, _LEVEL.sub(level, tail.strip()))
    return out


class _ConnectByShapeUnsupported(Exception):
    """Signal that the current CONNECT BY shape is outside Phase 1's
    coverage -- the rewriter bails and leaves the SQL unchanged."""


# ---------------------------------------------------------------------------
# The main rewriter
# ---------------------------------------------------------------------------

def _rewrite_one(sql):
    """Find the SELECT containing CONNECT BY and emit the CTE form."""
    cb_match = _find_any_depth(sql, _CONNECT_BY)
    if cb_match is None:
        return sql
    select_start = _find_matching_select_start(sql, cb_match.start())
    select_end = _find_select_end(sql, cb_match.end())
    inner = sql[select_start:select_end]
    rewritten = _rewrite_single_select(inner)
    after = sql[select_end:]
    if after[:1] and not after[:1].isspace() and after[:1] not in ");":
        after = " " + after                    # EXCEPT SELECT ..., the next branch
    return sql[:select_start] + rewritten + after


def _rewrite_single_select(stmt):
    """Lower one SELECT whose text spans exactly one CONNECT BY query."""
    # Find START WITH and CONNECT BY, in whichever order they land.
    sw = _find_top_level(stmt, _START_WITH)
    cb = _find_top_level(stmt, _CONNECT_BY)
    if sw is None and cb is not None:
        return _rewrite_generator(stmt, cb)
    if sw is not None and cb is not None:
        # START WITH with no PRIOR -- CONNECT BY LEVEL < 4 START WITH 1 = 1, in either
        # order -- is still the row generator: take START WITH out and filter the root
        stops = (_CONNECT_BY, _ORDER_SIBLINGS, _ORDER_BY, _GROUP_BY, _HAVING)
        edge = stmt[cb.end():_clause_end(stmt, cb.end(), stops=stops + (_START_WITH,))]
        if not _PRIOR.search(edge):
            sw_end = _clause_end(stmt, sw.end(), stops=stops)
            condition = stmt[sw.end():sw_end].strip()
            if _LEVEL.search(condition) or _ROWNUM.search(condition):
                raise _ConnectByShapeUnsupported("LEVEL in START WITH")
            stmt = stmt[:sw.start()] + " " + stmt[sw_end:]
            cb = _find_top_level(stmt, _CONNECT_BY)
            return _rewrite_generator(stmt, cb, start_with=condition)
    if sw is None or cb is None:
        raise _ConnectByShapeUnsupported("missing START WITH or CONNECT BY")
    sibling = _find_top_level(stmt, _ORDER_SIBLINGS)
    order_by = _find_top_level(stmt, _ORDER_BY) if sibling is None else None
    # GROUP BY / HAVING are not supported in the Phase 1 recursive
    # shape: Oracle disallows aggregates inside CONNECT BY anyway,
    # and the rare uses outside the walk (``GROUP BY ... CONNECT BY
    # ...``) need a wrapping SELECT -- deferred.
    if _find_top_level(stmt, _GROUP_BY) is not None:
        raise _ConnectByShapeUnsupported("GROUP BY with CONNECT BY not supported")
    if _find_top_level(stmt, _HAVING) is not None:
        raise _ConnectByShapeUnsupported("HAVING with CONNECT BY not supported")

    # SELECT list is between SELECT and FROM.
    select_head = _SELECT_HEAD.match(stmt)
    if select_head is None:
        raise _ConnectByShapeUnsupported("no leading SELECT")
    from_match = _find_top_level(stmt, _FROM, after=select_head.end())
    if from_match is None:
        raise _ConnectByShapeUnsupported("no FROM clause")
    select_list = stmt[select_head.end():from_match.start()].strip()

    # FROM-source: one table, optionally aliased.  The clause runs
    # up to the first of WHERE / START WITH / CONNECT BY / ORDER.
    terminators = [sw.start(), cb.start()]
    where = _find_top_level(stmt, _WHERE, after=from_match.end())
    if where is not None:
        terminators.append(where.start())
    if sibling is not None:
        terminators.append(sibling.start())
    elif order_by is not None:
        terminators.append(order_by.start())
    from_end = min(terminators)
    from_src = stmt[from_match.end():from_end].strip()
    all_tables = _parse_from_source(from_src)
    # Child-side alias used in the recursive step.  The anchor keeps
    # the original FROM clause (so user WHERE still binds).
    child_alias = "__cb_c"

    # WHERE sits between FROM and START WITH; a Phase 1 WHERE must
    # NOT contain CONNECT BY itself.
    user_where = None
    if where is not None and where.start() < sw.start() and where.start() < cb.start():
        where_end = min(sw.start(), cb.start())
        user_where = stmt[where.end():where_end].strip()
        if user_where == "":
            user_where = None

    # START WITH / CONNECT BY bodies.
    sw_end = _clause_end(stmt, sw.end(),
                         stops=(_CONNECT_BY, _ORDER_SIBLINGS, _ORDER_BY))
    anchor_cond = stmt[sw.end():sw_end].strip()
    cb_end = _clause_end(stmt, cb.end(),
                         stops=(_START_WITH, _ORDER_SIBLINGS, _ORDER_BY))
    edge_body = stmt[cb.end():cb_end].strip()
    # ``CONNECT BY NOCYCLE ...`` -- stop recursing before revisiting
    # a node.  Carries a visited-path accumulator through the walk;
    # the step filters out rows whose step-side value is already in
    # the path, and CONNECT_BY_ISCYCLE flags the last row before
    # the cut.
    nocycle = bool(_NOCYCLE.match(edge_body))
    if nocycle:
        edge_body = _NOCYCLE.sub("", edge_body, count=1).strip()
    prior_side, prior_bare, step_cond = _split_connect_by(edge_body)
    step_bare = _extract_step_side(step_cond, prior_bare)

    # Multi-table FROM: the CONNECT BY walks ONE table (the one
    # named in its PRIOR operand); the others become joins against
    # the walk result in the outer SELECT.  Oracle's semantics for
    # ``FROM emp e, dept d ... CONNECT BY PRIOR e.empno = e.mgr``
    # is "walk emp, then look up dept per row".
    walk_entry = _pick_walk_table(all_tables, prior_bare, anchor_cond)
    other_tables = [t for t in all_tables if t != walk_entry]
    table_name, alias = walk_entry

    # ORDER SIBLINGS BY / ORDER BY body (may be absent).
    sibling_cols = None
    outer_order = None
    if sibling is not None:
        sibling_cols = stmt[sibling.end():].strip().rstrip(";").strip()
    elif order_by is not None:
        outer_order = stmt[order_by.end():].strip().rstrip(";").strip()

    walk_name = "__cb_walk"
    # Build the carry-forward columns needed by the SELECT list +
    # ORDER SIBLINGS BY.
    carry = _CarryForward(from_alias=alias, child_alias=child_alias,
                          nocycle=nocycle, step_bare=step_bare)
    # Pseudo-column replacements first, so carry captures the user's
    # expressions in FROM-alias form (which anchor_extra wants).
    # Then retarget any remaining ``<from_alias>.col`` references in
    # the outer SELECT list to the walk alias.
    rewritten_select_list = _rewrite_select_list(select_list, carry)
    rewritten_select_list = _retarget_alias(
        rewritten_select_list, alias, walk_name)
    # ``WHERE`` can reference LEVEL / CONNECT_BY_ISLEAF /
    # CONNECT_BY_ISCYCLE too -- noting them in the carry here makes
    # sure the CTE columns are emitted.  (The actual substitution
    # happens in _build_outer_select, after the walk is defined.)
    if user_where:
        _note_pseudo_cols_from_where(user_where, carry)
    if sibling_cols is not None:
        # Store as-written against the FROM alias; anchor_extra and
        # step_extra each retarget to their own branch's alias.
        carry.sibling_path(sibling_cols)
    # The join predicate.  PRIOR marks the parent-row column; the
    # recursive step references ``walk.<prior_bare>``, the step row
    # uses the matching ``<child_alias>.<other>``.  No PRIOR at all
    # is a non-recursive edge -- Oracle treats it as "join every
    # child to every parent" which almost always produces nothing
    # useful.  Phase 1 refuses that shape so a mistyped query gets
    # a clear error instead of a silently wrong answer.
    if prior_side is None:
        raise _ConnectByShapeUnsupported(
            "CONNECT BY without PRIOR is not supported")
    join_cond = _build_join_cond(step_cond, prior_side, prior_bare,
                                 walk_name, child_alias, alias)
    # NOCYCLE guard: a child whose step-side value is already in the
    # visited-path accumulator would close a cycle.  Append the
    # ``NOT IN`` filter to the step join condition so the step row
    # never adds a repeated node.
    if nocycle:
        join_cond = ("(%s) AND "
                     "INSTR(%s.__cb_visited, "
                     "'|' || CAST(%s.%s AS VARCHAR) || '|') = 0"
                     % (join_cond, walk_name,
                        child_alias, step_bare))

    anchor_select = _build_anchor_select(table_name, alias, user_where,
                                         anchor_cond, carry,
                                         step_bare=step_bare)
    step_select = _build_step_select(table_name, child_alias, walk_name,
                                     join_cond, carry,
                                     step_bare=step_bare)
    outer_select = _build_outer_select(
        rewritten_select_list, walk_name,
        sibling_cols, outer_order, carry,
        user_where=user_where, from_alias=alias,
        prior_bare=prior_bare, step_bare=step_bare,
        other_tables=other_tables)

    cte = ("WITH %s AS (\n  %s\n  UNION ALL\n  %s\n)\n%s"
           % (walk_name, anchor_select, step_select, outer_select))
    return cte


def _extract_step_side(step_cond, prior_bare):
    """From ``PRIOR empno = mgr`` (step_cond already) + prior_bare
    = ``empno``, return ``mgr`` -- the step-side bare column of the
    equality.  Used to build the ``NOT EXISTS`` behind
    CONNECT_BY_ISLEAF and the visited-path guard behind NOCYCLE.
    """
    # Strip PRIOR + the prior leaf from the condition; what remains
    # is ``= <step-side>``, modulo ``=`` operand order.
    cleaned = re.sub(r"(?i)\bPRIOR\s+", "", step_cond)
    # A simple equality is enough for Phase 1/2.
    parts = [p.strip() for p in cleaned.split("=", 1)]
    if len(parts) != 2:
        return None
    prior_leaf = prior_bare.rsplit(".", 1)[-1]
    # The side that is NOT the prior operand is the step side.  Dotted
    # names (``e.mgr``) collapse to their leaf because the walk row
    # exposes columns via ``t.*`` under no alias.
    def _leaf(s):
        return s.rsplit(".", 1)[-1].strip().strip('"')
    if _leaf(parts[0]) == prior_leaf:
        return _leaf(parts[1])
    return _leaf(parts[0])


# ---------------------------------------------------------------------------
# SELECT-list pseudo-columns
# ---------------------------------------------------------------------------

class _CarryForward:
    """Columns to synthesize in the recursive CTE so the outer
    SELECT can read Oracle's hierarchical pseudo-columns off the
    walk result."""

    def __init__(self, from_alias=None, child_alias=None,
                 nocycle=False, step_bare=None):
        self.need_level = False
        self.roots = []        # list of expr the user asked CONNECT_BY_ROOT for
        self.paths = []        # list of (expr, sep)
        self.sibling_sort = None
        self.need_isleaf = False
        self.need_iscycle = False
        self.nocycle = nocycle
        self.step_bare = step_bare
        # Aliases: the anchor branch binds under the user's FROM
        # alias (``e.name``); the step branch rebinds the same
        # expression under the step alias (``__cb_c.name``).
        self.from_alias = from_alias
        self.child_alias = child_alias

    @property
    def needs_visited(self):
        """True when the walk needs the visited-path accumulator --
        NOCYCLE always carries it; CONNECT_BY_ISCYCLE reads it."""
        return self.nocycle or self.need_iscycle

    def isleaf_alias(self):
        self.need_isleaf = True
        return "__cb_isleaf"

    def iscycle_alias(self):
        self.need_iscycle = True
        return "__cb_iscycle"

    def _for_child(self, expr):
        """Retarget an expression authored against the FROM alias to
        the step alias so it binds in the step branch.  Also qualifies
        bare column references with the step alias so the FROM list's
        join (child + walk) doesn't leave them ambiguous."""
        if self.from_alias and self.child_alias \
                and self.from_alias != self.child_alias:
            expr = _retarget_alias(expr, self.from_alias,
                                   self.child_alias)
        return _qualify_bare_cols_with(
            expr, self.child_alias or "",
            skip_aliases=(self.child_alias or "", self.from_alias or ""))

    def level_alias(self):
        self.need_level = True
        return "__cb_level"

    def root_alias(self, expr):
        expr = expr.strip()
        for i, existing in enumerate(self.roots):
            if existing == expr:
                return "__cb_root_%d" % i
        self.roots.append(expr)
        return "__cb_root_%d" % (len(self.roots) - 1)

    def path_alias(self, expr, sep):
        expr = expr.strip()
        sep = sep.strip()
        for i, existing in enumerate(self.paths):
            if existing == (expr, sep):
                return "__cb_path_%d" % i
        self.paths.append((expr, sep))
        return "__cb_path_%d" % (len(self.paths) - 1)

    def sibling_path(self, cols):
        self.sibling_sort = cols

    def anchor_extra(self, step_bare=None):
        """Column-list additions on the anchor row.  LEVEL starts at
        1; a CONNECT_BY_ROOT column snapshots the anchor's value;
        a SYS_CONNECT_BY_PATH column starts with ``sep || expr``;
        the visited-path accumulator (NOCYCLE / ISCYCLE) starts
        with a single ``|<anchor-side-of-edge>|`` entry so the
        step's "has this id been visited" check compares like for
        like.
        """
        bits = []
        if self.need_level:
            bits.append("1 AS __cb_level")
        for i, expr in enumerate(self.roots):
            bits.append("%s AS __cb_root_%d" % (expr, i))
        for i, (expr, sep) in enumerate(self.paths):
            bits.append("(%s || CAST(%s AS VARCHAR)) AS __cb_path_%d"
                        % (sep, expr, i))
        if self.sibling_sort is not None:
            bits.append("CAST(%s AS VARCHAR) AS __cb_sibsort"
                        % self.sibling_sort)
        if self.needs_visited and step_bare is not None:
            bits.append(
                "('|' || CAST(%s AS VARCHAR) || '|') AS __cb_visited"
                % step_bare)
        return (", " + ", ".join(bits)) if bits else ""

    def step_sibling_expr(self, child, walk):
        """The accumulator value for the step branch's sibling path.
        Retargets any ``from_alias.`` to the step alias so the
        expression binds in the step branch, and qualifies bare
        column names with the step alias too."""
        expr = self.sibling_sort
        if self.from_alias:
            expr = _retarget_alias(expr, self.from_alias, child)
        return _qualify_bare_cols_with(
            expr, child, skip_aliases=(walk, child, self.from_alias or ""))

    def step_extra(self, child, walk, step_bare=None):
        bits = []
        if self.need_level:
            bits.append("%s.__cb_level + 1 AS __cb_level" % walk)
        for i in range(len(self.roots)):
            bits.append("%s.__cb_root_%d AS __cb_root_%d"
                        % (walk, i, i))
        for i, (expr, sep) in enumerate(self.paths):
            expr_for_child = self._for_child(expr)
            bits.append("(%s.__cb_path_%d || %s || CAST(%s AS VARCHAR))"
                        " AS __cb_path_%d"
                        % (walk, i, sep, expr_for_child, i))
        if self.sibling_sort is not None:
            sort_for_child = self.step_sibling_expr(child, walk)
            bits.append(
                "(%s.__cb_sibsort || '/' || CAST(%s AS VARCHAR))"
                " AS __cb_sibsort" % (walk, sort_for_child))
        if self.needs_visited and step_bare is not None:
            bits.append(
                "(%s.__cb_visited || CAST(%s.%s AS VARCHAR) || '|')"
                " AS __cb_visited" % (walk, child, step_bare))
        return (", " + ", ".join(bits)) if bits else ""


def _rewrite_select_list(select_list, carry):
    """Replace LEVEL / SYS_CONNECT_BY_PATH / CONNECT_BY_ROOT in the
    outer select list with references to carry-forward columns.
    """
    text = select_list
    # SYS_CONNECT_BY_PATH(expr, sep).
    def _sub_path(m):
        inner, close = _balanced(text, m.end() - 1)
        if inner is None:
            raise _ConnectByShapeUnsupported("unclosed SYS_CONNECT_BY_PATH")
        parts = _split_args(inner)
        if len(parts) != 2:
            raise _ConnectByShapeUnsupported(
                "SYS_CONNECT_BY_PATH needs exactly 2 arguments")
        alias = carry.path_alias(parts[0].strip(), parts[1].strip())
        _sub_path._end = close
        return alias

    while True:
        m = _SYS_CONNECT_BY_PATH.search(text)
        if m is None:
            break
        _sub_path._end = None
        replacement = _sub_path(m)
        text = text[:m.start()] + replacement + text[_sub_path._end:]

    # CONNECT_BY_ROOT expr.  The ``expr`` is a bare column (or dotted
    # column) up to the next , or FROM-like keyword or EOF.
    while True:
        m = _CONNECT_BY_ROOT.search(text)
        if m is None:
            break
        end = _read_simple_expr_end(text, m.end())
        expr = text[m.end():end].strip()
        if not expr:
            raise _ConnectByShapeUnsupported("CONNECT_BY_ROOT needs an expression")
        alias = carry.root_alias(expr)
        text = text[:m.start()] + alias + text[end:]

    # Bare LEVEL -- scan all occurrences; each becomes the level
    # column.
    text, replacements = _replace_bare_level(text, carry)
    if replacements:
        carry.need_level = True
    # CONNECT_BY_ISLEAF / CONNECT_BY_ISCYCLE -- substitute placeholder
    # aliases now; _build_outer_select expands them to the real
    # expression once it knows the walk alias + edge columns.
    def _mark_pseudo(pattern, marker, set_flag):
        nonlocal text
        new_text = []
        pos = 0
        hit = False
        for m in pattern.finditer(text):
            if _inside_quote(text, m.start()):
                continue
            new_text.append(text[pos:m.start()])
            new_text.append(marker)
            pos = m.end()
            hit = True
        new_text.append(text[pos:])
        if hit:
            text = "".join(new_text)
            set_flag()
    _mark_pseudo(_CONNECT_BY_ISLEAF, "__cb_isleaf",
                 lambda: setattr(carry, "need_isleaf", True))
    _mark_pseudo(_CONNECT_BY_ISCYCLE, "__cb_iscycle",
                 lambda: setattr(carry, "need_iscycle", True))
    return text


def _note_pseudo_cols_from_where(where, carry):
    """Flag any hierarchical pseudo-column referenced in ``where``
    so the walk carries the matching column; the substitution is
    done later by ``_build_outer_select``."""
    if _LEVEL.search(where) and not _inside_quote(
            where, _LEVEL.search(where).start()):
        carry.need_level = True
    if _CONNECT_BY_ISLEAF.search(where):
        carry.need_isleaf = True
    if _CONNECT_BY_ISCYCLE.search(where):
        carry.need_iscycle = True


def _replace_bare_level(text, carry):
    """Rewrite every top-level, outside-strings, LEVEL reference in
    ``text`` to the carry-forward column alias."""
    alias = carry.level_alias()  # harmless if nothing to replace --
    out = []
    pos = 0
    count = 0
    for m in _LEVEL.finditer(text):
        if _inside_quote(text, m.start()):
            continue
        out.append(text[pos:m.start()])
        out.append(alias)
        pos = m.end()
        count += 1
    out.append(text[pos:])
    if count == 0:
        # Reset -- the alias was speculative; carry hasn't marked
        # itself yet.
        carry.need_level = False
    return "".join(out), count


def _read_simple_expr_end(text, start):
    """Find the end of a ``CONNECT_BY_ROOT`` operand -- a dotted
    identifier.  Anything more complex is outside Phase 1.
    """
    i = start
    n = len(text)
    while i < n and text[i].isspace():
        i += 1
    while i < n and (text[i].isalnum() or text[i] in "_$#.\""):
        i += 1
    return i


# ---------------------------------------------------------------------------
# FROM / join / anchor / step helpers
# ---------------------------------------------------------------------------

def _parse_from_source(src):
    """Comma-separated FROM list -> list of (table, alias).

    ``emp e, dept d`` -> ``[("emp", "e"), ("dept", "d")]``.
    ``emp`` -> ``[("emp", "emp")]`` (bare name, no alias).
    AS keyword tolerated.
    """
    # Split on top-level commas -- a subquery in parens would already
    # have been peeled off by the outer SELECT scan.
    entries = [e.strip() for e in _split_top_level_commas(src) if e.strip()]
    if not entries:
        raise _ConnectByShapeUnsupported("empty FROM clause")
    out = []
    for entry in entries:
        tokens = entry.split()
        name = tokens[0]
        alias = name
        if len(tokens) >= 2 and tokens[1].upper() == "AS":
            if len(tokens) < 3:
                raise _ConnectByShapeUnsupported("AS without alias")
            alias = tokens[2]
        elif len(tokens) >= 2:
            alias = tokens[1]
        out.append((name, alias))
    return out


def _split_top_level_commas(text):
    """Split on commas not inside parentheses or quotes."""
    parts = []
    depth = 0
    i = 0
    n = len(text)
    start = 0
    while i < n:
        ch = text[i]
        if ch == "'":
            k = text.find("'", i + 1)
            while k > 0 and k + 1 < n and text[k + 1] == "'":
                k = text.find("'", k + 2)
            i = (k + 1) if k > 0 else n
            continue
        if ch == '"':
            k = text.find('"', i + 1)
            i = (k + 1) if k > 0 else n
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts


def _pick_walk_table(tables, prior_bare, anchor_cond):
    """Decide which FROM table the CONNECT BY walks.  The PRIOR
    operand's alias prefix is the strongest signal; a bare PRIOR
    operand falls back to the first table that mentions it in the
    anchor condition.
    """
    if "." in prior_bare:
        prior_alias = prior_bare.split(".", 1)[0].strip('"').upper()
        for name, alias in tables:
            if alias.strip('"').upper() == prior_alias \
                    or name.strip('"').upper() == prior_alias:
                return (name, alias)
        raise _ConnectByShapeUnsupported(
            "PRIOR references alias %r that no FROM table matches"
            % prior_alias)
    # Bare PRIOR operand: find the first table whose alias appears in
    # the anchor condition, else take the first table in the list.
    if len(tables) == 1:
        return tables[0]
    for name, alias in tables:
        prefix = alias.strip('"').upper()
        if re.search(r"(?<![\w$#.])" + re.escape(prefix) + r"\s*\.",
                     anchor_cond, re.IGNORECASE):
            return (name, alias)
    return tables[0]


_PRIOR_PREFIX = re.compile(r"(?i)PRIOR\s+")


def _split_connect_by(cond):
    """Split ``A OP B`` where exactly one side has PRIOR.  Returns
    (prior_side, prior_bare, step_cond_template) -- step_cond_template
    is the original with ``PRIOR`` stripped.
    """
    text = cond.strip()
    # Which side carries PRIOR?  Walk the top-level operator -- a
    # single ``=`` suffices for Phase 1.  More complex predicates
    # (``AND``, functions, ...) are supported if PRIOR appears on
    # exactly one dotted-identifier operand; the step condition is
    # the rest unchanged with PRIOR stripped.
    priors = [m for m in _PRIOR.finditer(text) if not _inside_quote(text, m.start())]
    if len(priors) != 1:
        raise _ConnectByShapeUnsupported(
            "Phase 1 needs exactly one PRIOR; found %d" % len(priors))
    m = priors[0]
    # Figure out which side of ``=`` carries PRIOR -- walk a top-
    # level ``=`` back from the end of PRIOR.
    eq_match = re.search(r"=", text)
    if eq_match is None:
        raise _ConnectByShapeUnsupported("CONNECT BY needs an equality edge")
    side = "left" if m.start() < eq_match.start() else "right"
    # The expression tagged by PRIOR, with the word stripped.
    # We only need its bare operand text; the step join cond
    # recreates both sides from scratch.
    rest = text[m.end():].lstrip()
    operand_end = _read_simple_expr_end(rest, 0)
    prior_bare = rest[:operand_end].strip()
    if not prior_bare:
        raise _ConnectByShapeUnsupported("PRIOR without operand")
    return side, prior_bare, text


def _build_join_cond(step_cond, prior_side, prior_bare,
                     walk, child, from_alias):
    """``PRIOR empno = mgr`` -> ``walk.empno = child.mgr``.

    The prior-tagged operand is bound to the walk row (so the step
    reads the parent's value from the CTE output); the other side is
    retargeted to the step-row alias so the FROM alias doesn't
    collide with the walk reference.
    """
    cond = step_cond
    # Replace the PRIOR-marked operand with ``walk.<leaf>``.  This
    # handles both ``PRIOR empno`` (bare leaf) and ``PRIOR e.empno``
    # (alias-qualified) -- we rewrite the first ``PRIOR <expr>`` run
    # we see.
    cond = re.sub(
        r"(?i)\bPRIOR\s+(?:[A-Za-z_][\w$#]*\s*\.\s*)?([A-Za-z_][\w$#]*)",
        lambda m: walk + "." + m.group(1),
        cond, count=1)
    # Everything else: the ORIGINAL FROM alias means the step row.
    cond = _retarget_alias(cond, from_alias, child)
    # Any bare column still unqualified belongs on the step row --
    # the walk alias (which has ``emp.*`` columns) would make it
    # ambiguous.  Skip the walk + child aliases so their ``alias.col``
    # continuations are left alone.
    cond = _qualify_bare_cols_with(cond, child, skip_aliases=(walk, child))
    return cond


def _qualify_bare_cols_with(cond, alias, skip_aliases=()):
    """Qualify every bare column reference in ``cond`` with ``alias.``
    unless the identifier itself is a known alias (then its ``.col``
    continuation is left alone), or the position already carries a
    dotted qualifier.
    """
    out = []
    pos = 0
    _KEYWORDS = {
        "AND", "OR", "NOT", "IS", "NULL", "TRUE", "FALSE", "LIKE",
        "IN", "BETWEEN", "CASE", "WHEN", "THEN", "ELSE", "END", "AS",
        "PRIOR", "DISTINCT", "FROM", "WHERE", "ON", "USING"}
    known_aliases = {a.rstrip(".") for a in skip_aliases}
    for m in re.finditer(r"(?<![\w$#.])([A-Za-z_][\w$#]*)(?![\w$#])", cond):
        word = m.group(1)
        if word.upper() in _KEYWORDS:
            continue
        start = m.start()
        end = m.end()
        # Already qualified by something upstream?
        if start > 0 and cond[start - 1] == ".":
            continue
        # This identifier IS a known alias -- leave it alone so the
        # ``alias.col`` after it stays bound.
        if word in known_aliases:
            continue
        # The identifier is followed by ``.`` -- it is a qualifier
        # itself (an unknown-to-us table alias); keep it as written.
        peek = end
        while peek < len(cond) and cond[peek] == " ":
            peek += 1
        if peek < len(cond) and cond[peek] == ".":
            continue
        out.append(cond[pos:start])
        out.append(alias + "." + word)
        pos = end
    out.append(cond[pos:])
    return "".join(out)


def _retarget_alias(cond, old_alias, new_alias):
    """Rename ``old_alias.col`` to ``new_alias.col`` throughout
    ``cond``."""
    if old_alias == new_alias:
        return cond
    pattern = re.compile(
        r"(?<![\w$#.])" + re.escape(old_alias) + r"\s*\.")
    return pattern.sub(new_alias + ".", cond)


def _qualify_bare_cols(expr, alias):
    """Qualify every bare column reference in ``expr`` with ``alias.``
    -- used when the expression comes from the user's SELECT list
    and goes into the step row's accumulator."""
    out = []
    pos = 0
    for m in re.finditer(r"(?<![\w$#.])([A-Za-z_][\w$#]*)(?![\w$#(])",
                          expr):
        word = m.group(1)
        upper = word.upper()
        # Skip SQL keywords and literals.
        if upper in {"NULL", "TRUE", "FALSE", "AND", "OR", "NOT",
                     "LIKE", "IS", "IN", "BETWEEN", "CASE", "WHEN",
                     "THEN", "ELSE", "END", "AS", "DISTINCT",
                     "FROM", "WHERE"}:
            continue
        # Already qualified?
        if m.start() > 0 and expr[m.start() - 1] == ".":
            continue
        out.append(expr[pos:m.start()])
        out.append(alias + "." + word)
        pos = m.end()
    out.append(expr[pos:])
    return "".join(out)


def _build_anchor_select(table, alias, user_where, anchor_cond, carry,
                         step_bare=None):
    """``SELECT <alias>.*, 1 AS __cb_level, ... FROM <table> <alias>
    WHERE <anchor>``.  The ``user_where`` from the enclosing SELECT
    is applied to the walk result in the outer SELECT (Oracle's
    semantics), not here -- hoisting it into the anchor filters out
    the pool before walking, which gives the wrong answer when the
    predicate references ``LEVEL`` or walk-derived columns.
    """
    cols = "%s.*" % alias + carry.anchor_extra(step_bare=step_bare)
    from_clause = "%s %s" % (table, alias) if alias != table else table
    return "SELECT %s FROM %s WHERE %s" % (cols, from_clause, anchor_cond)


def _build_step_select(table, child_alias, walk, join_cond, carry,
                       step_bare=None):
    """``SELECT c.*, w.__cb_level + 1 AS __cb_level, ... FROM table c
    JOIN walk w ON <join>``."""
    cols = "%s.*" % child_alias + carry.step_extra(
        child_alias, walk, step_bare=step_bare)
    return ("SELECT %s FROM %s %s JOIN %s ON %s"
            % (cols, table, child_alias, walk, join_cond))


def _build_outer_select(select_list, walk, sibling_cols, outer_order, carry,
                        user_where=None, from_alias=None,
                        prior_bare=None, step_bare=None,
                        other_tables=None):
    # CONNECT_BY_ISLEAF -> ``CASE WHEN NOT EXISTS (SELECT 1 FROM walk
    # w2 WHERE w2.<step_bare> = <walk>.<prior_bare>) THEN 1 ELSE 0 END``.
    # Dropped in verbatim via a placeholder scheme: _rewrite_select_list
    # tagged ``__cb_isleaf`` where the user wrote CONNECT_BY_ISLEAF; the
    # alias stays if the real pseudo-column was referenced.
    if carry.need_isleaf and prior_bare is not None and step_bare is not None:
        prior_leaf = prior_bare.rsplit(".", 1)[-1]
        isleaf_expr = (
            "(CASE WHEN NOT EXISTS ("
            "SELECT 1 FROM %s __cb_leaf WHERE __cb_leaf.%s = %s.%s"
            ") THEN 1 ELSE 0 END)"
            % (walk, step_bare, walk, prior_leaf))
        select_list = re.sub(
            r"(?<![\w$#.])__cb_isleaf(?![\w$#])",
            isleaf_expr, select_list)
    # CONNECT_BY_ISCYCLE -> whether the current row's step-key
    # already appears in its ancestor path (walk.__cb_visited
    # without this row's own entry).  Only meaningful when the
    # walk carries the visited column; otherwise collapses to 0.
    if carry.need_iscycle:
        if carry.needs_visited and prior_bare is not None:
            # The step adds a child WHERE child.<step_bare> =
            # walk.<prior_bare>.  If walk.<prior_bare>'s value is
            # already in the visited set of step-bare values, the
            # child would close a cycle -- flag this row as ISCYCLE.
            prior_leaf = prior_bare.rsplit(".", 1)[-1]
            iscycle_expr = (
                "(CASE WHEN %s.__cb_visited LIKE "
                "('%%|' || CAST(%s.%s AS VARCHAR) || '|%%')"
                " THEN 1 ELSE 0 END)" % (walk, walk, prior_leaf))
        else:
            iscycle_expr = "0"
        select_list = re.sub(
            r"(?<![\w$#.])__cb_iscycle(?![\w$#])",
            iscycle_expr, select_list)
    # Multi-table FROM: ``FROM walk, other_t1, other_t2 ...`` so a
    # per-row join to a lookup table resolves against the walk's
    # output.  Oracle's semantics for ``FROM emp e, dept d ...
    # CONNECT BY PRIOR e.empno = e.mgr`` is "walk emp; join dept
    # per row"; the user's WHERE still carries whatever join
    # predicate they wrote.
    from_list = walk
    if other_tables:
        from_list = walk + ", " + ", ".join(
            ("%s %s" % (n, a) if a != n else n) for (n, a) in other_tables)
    out = "SELECT %s FROM %s" % (select_list, from_list)
    if user_where:
        where = user_where
        if from_alias and from_alias != walk:
            where = _retarget_alias(where, from_alias, walk)
        # Allow ``LEVEL`` and ``CONNECT_BY_ISLEAF`` et al. in a WHERE,
        # mapped to the same CTE columns the SELECT list sees.
        where = _rewrite_outer_where_pseudo_cols(where, walk,
                                                  prior_bare, step_bare,
                                                  carry)
        out += " WHERE " + where
    if sibling_cols is not None:
        # Depth-first order: by the accumulated sibling path.
        out += " ORDER BY %s.__cb_sibsort" % walk
    elif outer_order is not None:
        out += " ORDER BY " + outer_order
    return out


def _rewrite_outer_where_pseudo_cols(where, walk, prior_bare, step_bare, carry):
    """Make LEVEL / CONNECT_BY_ISLEAF / CONNECT_BY_ISCYCLE usable in
    the outer WHERE by substituting the matching CTE column."""
    # LEVEL -> walk.__cb_level.
    where = re.sub(r"(?i)(?<![\w$#.])LEVEL(?![\w$#])",
                   walk + ".__cb_level", where)
    # CONNECT_BY_ISLEAF -> same NOT EXISTS probe used in the SELECT.
    if prior_bare is not None and step_bare is not None:
        prior_leaf = prior_bare.rsplit(".", 1)[-1]
        isleaf = (
            "(CASE WHEN NOT EXISTS ("
            "SELECT 1 FROM %s __cb_leaf2 WHERE __cb_leaf2.%s = %s.%s"
            ") THEN 1 ELSE 0 END)"
            % (walk, step_bare, walk, prior_leaf))
        where = re.sub(r"(?i)(?<![\w$#.])CONNECT_BY_ISLEAF(?![\w$#])",
                       isleaf, where)
    if carry.needs_visited and step_bare is not None:
        iscycle = (
            "(CASE WHEN %s.__cb_visited LIKE "
            "('%%|' || CAST(%s.%s AS VARCHAR) || '|%%|')"
            " THEN 1 ELSE 0 END)" % (walk, walk, step_bare))
        where = re.sub(r"(?i)(?<![\w$#.])CONNECT_BY_ISCYCLE(?![\w$#])",
                       iscycle, where)
    return where


# ---------------------------------------------------------------------------
# String + paren utilities (top-level only, out of strings)
# ---------------------------------------------------------------------------

def _find_top_level(sql, pattern, after=0, target_depth=None):
    """First match of ``pattern`` not inside quotes.  By default,
    returns matches at depth 0 (top-level); pass ``target_depth``
    for a nested SELECT whose CONNECT BY lives inside parens.
    """
    for m in pattern.finditer(sql, after):
        if _inside_quote(sql, m.start()):
            continue
        d = _depth_at(sql, m.start())
        if target_depth is None:
            if d == 0:
                return m
        else:
            if d == target_depth:
                return m
    return None


def _find_any_depth(sql, pattern):
    """First match of ``pattern`` not inside quotes, at any depth."""
    for m in pattern.finditer(sql):
        if not _inside_quote(sql, m.start()):
            return m
    return None


def _find_matching_select_start(sql, before):
    """Walk backward from a CONNECT BY match for the opening SELECT
    at the same paren depth, so a CONNECT BY inside a subquery
    rewrites only its own SELECT."""
    target_depth = _depth_at(sql, before)
    best = None
    for cand in _SELECT_WORD.finditer(sql):
        if cand.start() >= before:
            break
        if _inside_quote(sql, cand.start()):
            continue
        if _depth_at(sql, cand.start()) == target_depth:
            best = cand
    return best.start() if best else 0


_SET_OPERATOR = re.compile(r"(?i)(?:UNION|INTERSECT|MINUS|EXCEPT)(?![\w$#])")


def _find_select_end(sql, after):
    """Where the SELECT ends: at the next ``;`` at the same depth,
    at a ``)`` that drops us to a shallower depth (for a nested
    SELECT), or at EOF.
    """
    start_depth = _depth_at(sql, after)
    depth = start_depth
    i = after
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = sql.find("'", i + 1)
            while j > 0 and j + 1 < n and sql[j + 1] == "'":
                j = sql.find("'", j + 2)
            i = (j + 1) if j > 0 else n
            continue
        if ch == '"':
            j = sql.find('"', i + 1)
            i = (j + 1) if j > 0 else n
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == start_depth:
                # The ``)`` that encloses this SELECT -- stop before it.
                return i
            depth -= 1
        elif ch == ";" and depth == start_depth:
            return i
        elif depth == start_depth and ch in "UuIiMmEe" and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] in "_$#")) \
                and _SET_OPERATOR.match(sql, i):
            # the next branch of a UNION / INTERSECT / MINUS / EXCEPT is a
            # SELECT of its own
            return i
        i += 1
    return n


def _clause_end(sql, start, stops):
    """Where a WHERE / START WITH / CONNECT BY body ends: at the
    next top-level stop keyword."""
    best = len(sql)
    for stop in stops:
        m = _find_top_level(sql, stop, after=start)
        if m is not None and m.start() < best:
            best = m.start()
    # Also stop at the first ``;`` at this depth.
    for i in range(start, best):
        if sql[i] == ";" and _depth_at(sql, i) == 0 \
                and not _inside_quote(sql, i):
            return i
    return best


def _depth_at(sql, pos):
    depth = 0
    i = 0
    while i < pos:
        ch = sql[i]
        if ch == "'":
            j = sql.find("'", i + 1)
            while j > 0 and j + 1 < len(sql) and sql[j + 1] == "'":
                j = sql.find("'", j + 2)
            i = (j + 1) if j > 0 else len(sql)
            continue
        if ch == '"':
            j = sql.find('"', i + 1)
            i = (j + 1) if j > 0 else len(sql)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        i += 1
    return depth


def _inside_quote(sql, pos):
    """True if ``pos`` sits inside a '...' or "..." span."""
    in_single = False
    in_double = False
    i = 0
    while i < pos:
        ch = sql[i]
        if in_single:
            if ch == "'":
                if i + 1 < len(sql) and sql[i + 1] == "'":
                    i += 2; continue
                in_single = False
        elif in_double:
            if ch == '"':
                in_double = False
        else:
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
        i += 1
    return in_single or in_double


def _balanced(text, start):
    """``(inner, close+1)`` for the ``(`` at position ``start``;
    ``(None, start)`` if the parens are unbalanced."""
    if start >= len(text) or text[start] != "(":
        return None, start
    depth = 1
    i = start + 1
    n = len(text)
    while i < n and depth > 0:
        ch = text[i]
        if ch == "'":
            j = text.find("'", i + 1)
            i = (j + 1) if j > 0 else n
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[start + 1:i], i + 1
        i += 1
    return None, i


def _split_args(inner):
    """Split a function-call argument list at top-level commas."""
    out = []
    buf = []
    depth = 0
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "'":
            buf.append(ch)
            j = inner.find("'", i + 1)
            if j < 0:
                buf.append(inner[i + 1:]); break
            buf.append(inner[i + 1:j + 1])
            i = j + 1; continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(buf))
            buf = []
            i += 1; continue
        buf.append(ch)
        i += 1
    if buf:
        out.append("".join(buf))
    return out
