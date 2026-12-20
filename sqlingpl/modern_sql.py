"""Oracle query syntax the engines underneath lack, rewritten into what they have.

* ``PIVOT`` / ``UNPIVOT`` (11g) -- conditional aggregation, and a UNION ALL per column;
* ``FETCH ... WITH TIES`` and ``FETCH ... PERCENT`` (12c) -- RANK / ROW_NUMBER over the
  query's own ORDER BY;
* ``INTERSECT ALL``, ``MINUS ALL`` / ``EXCEPT ALL`` (21c) -- each duplicate numbered, so
  the set operator matches them one for one; and Oracle's left-to-right reading of a chain
  of set operators where the engine gives INTERSECT the higher precedence (Postgres);
* ``FROM (VALUES (...), (...)) t (a, b)`` (23ai) -- a UNION ALL of SELECTs.

Several need the columns a query produces -- the grouping columns of a PIVOT are the
ones it does not name -- so the caller passes ``columns_of(select_text)``, which asks the
database (sql_engine.SqlEngine._columns_of) and answers None when it cannot tell; a
statement whose columns cannot be told is left as written, for the database to refuse.
"""
import re

from .sql_engine import _balanced, _find_top_level, _split_top_level, _strip_sql_noise

_KEYWORDS = {"SELECT", "FROM", "WHERE", "GROUP", "ORDER", "HAVING", "UNION", "INTERSECT",
             "MINUS", "EXCEPT", "FETCH", "OFFSET", "JOIN", "LEFT", "RIGHT", "FULL", "INNER",
             "CROSS", "OUTER", "ON", "CONNECT", "START", "WINDOW", "FOR", "LIMIT", "PIVOT",
             "UNPIVOT", "NATURAL", "MODEL", "AS"}


def rewrite(sql, backend, columns_of):
    """Every query-shape rewrite here that ``sql`` needs on ``backend`` (the
    functions are rewrite_functions, which prepare applies first)."""
    upper = sql.upper()
    if "PIVOT" in upper:
        sql = rewrite_pivot(sql, columns_of)
    if "VALUES" in upper and backend not in ("postgres", "pglite", "mariadb"):
        sql = rewrite_values_table(sql)
    if any(w in upper for w in ("INTERSECT", "MINUS", "EXCEPT")):
        sql = rewrite_set_operators(sql, backend, columns_of)
    if backend == "duckdb" and "UNION" in upper:
        sql = rewrite_union_order(sql)
    if "FETCH" in upper and ("TIES" in upper or "PERCENT" in upper):
        sql = rewrite_fetch(sql, backend, columns_of)
    if upper.lstrip().startswith("DELETE"):
        sql = rewrite_delete_join(sql)
    if "LATERAL" in upper or "APPLY" in upper:
        sql = rewrite_lateral(sql, backend)
    if "GROUP" in upper:
        sql = rewrite_nested_aggregates(sql, backend)
    return sql


# -- nested aggregates: MAX(COUNT(*)) over a grouped query -----------------------------

_NESTED_BLOCKERS = ("HAVING", "ORDER BY", "CONNECT BY", "START WITH", "UNION",
                    "INTERSECT", "MINUS", "EXCEPT", "FETCH", "OFFSET", "LIMIT",
                    "FOR UPDATE", "MODEL", "PIVOT", "UNPIVOT")


def _aggregate_calls(text):
    """(start, end, name) for every aggregate call in ``text``, or None if a
    call's parentheses do not balance."""
    calls = []
    for found in _AGGREGATE.finditer(text):
        inner, close = _balanced(text, found.end() - 1)
        if inner is None:
            return None
        calls.append((found.start(), close, found.group(1).upper()))
    return calls


def rewrite_nested_aggregates(sql, backend):
    """``MAX(COUNT(*)) ... GROUP BY x`` the way the standard spells it.

    Oracle lets one aggregate take another when the query groups: the inner
    one is computed per group, the outer one over the groups. No other engine
    here does -- SQLite answers "misuse of aggregate function count()" -- and
    the equivalent everywhere is the grouped query as a subquery with the
    outer aggregate over it:

        SELECT MAX(COUNT(*)) FROM a, d WHERE ... GROUP BY d.dept_id
     -> SELECT MAX(c1) FROM (SELECT COUNT(*) AS c1 FROM a, d
                             WHERE ... GROUP BY d.dept_id) sqlingpl_grouped

    A chart form opens with exactly that, to scale its
    bar chart to the busiest department -- and on Oracle it ran, so the form
    was right and this was the gap.

    Only the shape that is provably equivalent: one SELECT, a GROUP BY, and
    nothing after it. HAVING, ORDER BY, set operators and the rest are left
    alone, so a statement outside this range still reaches the database and
    is still refused there rather than being quietly rewritten into
    something that means something else.
    """
    if backend == "oracle":
        return sql                                   # takes it natively
    calls_total = _AGGREGATE.findall(sql)
    if len(calls_total) < 2 or not re.search(r"(?i)\bGROUP\s+BY\b", sql):
        return sql
    selects = list(_find_top_level(re.compile(r"(?i)\bSELECT\b"), sql))
    froms = list(_find_top_level(re.compile(r"(?i)\bFROM\b"), sql))
    if len(selects) != 1 or not froms or froms[0][0] < selects[0][1]:
        return sql
    select_list = sql[selects[0][1]:froms[0][0]]
    rest = sql[froms[0][1]:]
    if re.match(r"(?i)\s*(DISTINCT|UNIQUE|ALL)\b", select_list):
        return sql
    if not list(_find_top_level(re.compile(r"(?i)\bGROUP\s+BY\b"), rest)):
        return sql
    for word in _NESTED_BLOCKERS:
        if list(_find_top_level(re.compile(r"(?i)\b%s\b" % word.replace(" ", r"\s+")), rest)):
            return sql

    lifted = []                                      # inner call text, in order first seen
    aliases = {}
    out_items = []
    for item in _split_top_level(select_list):
        calls = _aggregate_calls(item)
        if calls is None:
            return sql
        nested = [c for c in calls
                  if any(o[0] < c[0] and c[1] <= o[1] for o in calls if o is not c)]
        # the innermost of those: an aggregate with no aggregate inside it
        innermost = [c for c in nested
                     if not any(c[0] < i[0] and i[1] <= c[1] for i in calls if i is not c)]
        if not innermost:
            out_items.append(item)
            continue
        rewritten = item
        for start, end, _name in sorted(innermost, reverse=True):
            call_text = item[start:end].strip()
            if call_text not in aliases:
                aliases[call_text] = "sqlingpl_agg%d" % (len(lifted) + 1)
                lifted.append(call_text)
            rewritten = rewritten[:start] + aliases[call_text] + rewritten[end:]
        out_items.append(rewritten)
    if not lifted:
        return sql
    inner = "SELECT %s FROM %s" % (
        ", ".join("%s AS %s" % (text, aliases[text]) for text in lifted), rest.strip())
    return "SELECT %s FROM (%s) sqlingpl_grouped" % (", ".join(
        item.strip() for item in out_items), inner)


def _quote(name):
    return '"%s"' % str(name).replace('"', '""')


def _subqueries_first(sql, word, rewrite_one):
    """Apply ``rewrite_one`` to each parenthesised part of ``sql`` that carries
    ``word``, innermost first, then to ``sql`` itself."""
    if not re.search(r"(?i)\b%s\b" % word, sql):
        return sql
    scrubbed = _strip_sql_noise(sql)
    out, position, depth, opened = [], 0, 0, None
    for index, char in enumerate(scrubbed):
        if char == "(":
            if depth == 0:
                opened = index
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0 and opened is not None:
                inner = sql[opened + 1:index]
                if re.search(r"(?i)\b%s\b" % word, _strip_sql_noise(inner)):
                    out.append(sql[position:opened + 1])
                    out.append(_subqueries_first(inner, word, rewrite_one))
                    position = index
    out.append(sql[position:])
    return rewrite_one("".join(out))


# -- set operators -----------------------------------------------------------------

_SET_OP = re.compile(r"(?i)\b(UNION\s+ALL|UNION|INTERSECT\s+ALL|INTERSECT|MINUS\s+ALL|MINUS"
                     r"|EXCEPT\s+ALL|EXCEPT)\b")
_TAIL = re.compile(r"(?i)\b(ORDER\s+BY|FETCH\s+(?:FIRST|NEXT)|OFFSET|LIMIT)\b")


def _branches(sql):
    """([branch, ...], [operator, ...], tail) of a compound query at its top
    level, the tail being an ORDER BY / FETCH that belongs to the whole."""
    ops = list(_find_top_level(_SET_OP, sql))
    if not ops:
        return None
    branches, operators, position = [], [], 0
    for start, end in ops:
        branches.append(sql[position:start].strip())
        operators.append(re.sub(r"\s+", " ", sql[start:end]).upper())
        position = end
    last = sql[position:]
    tails = list(_find_top_level(_TAIL, last))
    tail = ""
    if tails:
        tail, last = last[tails[0][0]:], last[:tails[0][0]]
    branches.append(last.strip())
    return branches, operators, tail


def rewrite_set_operators(sql, backend, columns_of):
    return _subqueries_first(sql, "(?:INTERSECT|MINUS|EXCEPT)",
                             lambda text: _set_operators(text, backend, columns_of))


def _set_operators(sql, backend, columns_of):
    parsed = _branches(sql)
    if parsed is None:
        return sql
    branches, operators, tail = parsed
    has_all = any(op in ("INTERSECT ALL", "MINUS ALL", "EXCEPT ALL") for op in operators)
    if backend in ("postgres", "pglite", "mariadb", "duckdb"):
        # The engine has INTERSECT ALL and EXCEPT ALL. MINUS is EXCEPT there. And
        # Oracle reads a chain of set operators left to right, where Postgres and
        # DuckDB give INTERSECT the higher precedence -- so a chain that mixes it
        # with the others is bracketed as Oracle reads it. (MariaDB in Oracle mode
        # reads it as Oracle does.)
        renamed = [op.replace("MINUS", "EXCEPT") for op in operators]
        bracket = backend in ("postgres", "pglite", "duckdb") and len(operators) > 1 and \
            any(op.startswith("INTERSECT") for op in operators) and \
            any(not op.startswith("INTERSECT") for op in operators)
        if not bracket:
            return sql if renamed == operators else _join(branches, renamed, tail)
        text = branches[0]
        for op, branch in zip(renamed, branches[1:]):
            text = "(%s) %s (%s)" % (text, op, branch)
        return (text + " " + tail).strip()
    if not has_all:
        return sql
    # SQLite: no ALL form of INTERSECT or EXCEPT -- number each row among its
    # duplicates (ROW_NUMBER over all the columns), so the set operator pairs
    # the copies off one for one, then drop the number
    text = branches[0]
    for op, branch in zip(operators, branches[1:]):
        if op not in ("INTERSECT ALL", "MINUS ALL", "EXCEPT ALL"):
            text = "%s %s %s" % (text, op.replace("MINUS", "EXCEPT"), branch)
            continue
        left, right = columns_of(text), columns_of(branch)
        if not left or not right or len(left) != len(right):
            return sql
        keyword = "INTERSECT" if op.startswith("INTERSECT") else "EXCEPT"
        numbered = lambda body, cols, alias: "SELECT %s, ROW_NUMBER() OVER (PARTITION BY %s) AS sqlingpl_n FROM (%s) %s" % (
            ", ".join(_quote(c) for c in cols), ", ".join(_quote(c) for c in cols), body, alias)
        text = "SELECT %s FROM (%s %s %s) sqlingpl_s" % (
            ", ".join(_quote(c) for c in left), numbered(text, left, "sqlingpl_l"), keyword,
            numbered(branch, right, "sqlingpl_r"))
    return (text + " " + tail).strip()


# -- UNION ALL in branch order (DuckDB) --------------------------------------------

_UNION_ALL = r"UNION\s+ALL"
_FROM_WORD = re.compile(r"(?i)\bFROM\b")
_CTE_HEAD = re.compile(r'(?is)("?[A-Za-z_][\w$#]*"?)\s*(?:\([^()]*\))?\s+AS\s*$')


def rewrite_union_order(sql):
    """A bracketed UNION ALL read in branch order, as Oracle reads it.  DuckDB runs
    a UNION ALL's branches in parallel, so an aggregate over one -- JSON_OBJECTAGG,
    JSON_ARRAYAGG, LISTAGG with no ORDER BY -- took its rows in any order, and the
    same query gave {"a":1,"b":2} one run and {"b":2,"a":1} the next.  Each branch
    is numbered and the union sorted on the number; the number is dropped again.
    A recursive WITH's body is left alone: its own name inside it cannot be put in
    a subquery."""
    if not re.search(r"(?i)\b%s\b" % _UNION_ALL, _strip_sql_noise(sql)):
        return sql
    scrubbed = _strip_sql_noise(sql)
    out, position, depth, opened = [], 0, 0, None
    for index, char in enumerate(scrubbed):
        if char == "(":
            if depth == 0:
                opened = index
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0 and opened is not None:
                inner = sql[opened + 1:index]
                if not re.search(r"(?i)\b%s\b" % _UNION_ALL, _strip_sql_noise(inner)):
                    continue
                head = _CTE_HEAD.search(scrubbed[:opened])
                recursive = head and re.search(r'(?i)(?<![\w$#."])%s(?![\w$#])'
                                               % re.escape(head.group(1).strip('"')),
                                               _strip_sql_noise(inner))
                out.append(sql[position:opened + 1])
                inner = rewrite_union_order(inner)
                out.append(inner if recursive else _union_in_branch_order(inner))
                position = index
    out.append(sql[position:])
    return "".join(out)


def _union_in_branch_order(text):
    parsed = _branches(text)
    if parsed is None:
        return text
    branches, operators, tail = parsed
    if any(op != "UNION ALL" for op in operators) or re.search(r"(?i)\bORDER\s+BY\b", tail):
        return text                          # a UNION that removes duplicates, or an order given
    numbered = []
    for number, branch in enumerate(branches, 1):
        item = _with_branch_number(branch, number)
        if item is None:
            return text
        numbered.append(item)
    return ("SELECT * EXCLUDE (sqlingpl_branch) FROM (%s) sqlingpl_u ORDER BY sqlingpl_branch %s"
            % (" UNION ALL ".join(numbered), tail)).strip()


def _with_branch_number(branch, number):
    """``branch`` with ``number AS sqlingpl_branch`` as its last column, or None."""
    branch = branch.strip()
    if branch.startswith("(") and branch.endswith(")"):
        inner, close = _balanced(branch, 0)
        if inner is not None and close == len(branch):
            done = _with_branch_number(inner, number)
            return None if done is None else "(%s)" % done
        return None
    if not re.match(r"(?i)SELECT\b", branch):
        return None
    froms = list(_find_top_level(_FROM_WORD, branch))
    at = froms[0][0] if froms else len(branch)
    return "%s, %d AS sqlingpl_branch %s" % (branch[:at].rstrip(), number, branch[at:])


def _join(branches, operators, tail):
    text = branches[0]
    for op, branch in zip(operators, branches[1:]):
        text = "%s %s %s" % (text, op, branch)
    return (text + " " + tail).strip()


# -- FETCH ... WITH TIES / PERCENT -------------------------------------------------

_FETCH = re.compile(
    r"(?is)(?:\bOFFSET\s+(?P<offset>\S+?)(?:\s+ROWS?)?\s+)?\bFETCH\s+(?:FIRST|NEXT)\s+(?P<count>\S+?)\s+"
    r"(?P<percent>PERCENT\s+)?ROWS?\s+(?P<mode>ONLY|WITH\s+TIES)\s*$")
_ORDER_BY = re.compile(r"(?i)\bORDER\s+BY\b")
_SELECT_HEAD = re.compile(r"(?is)^\s*SELECT\s+(?:DISTINCT\s+|ALL\s+|UNIQUE\s+)?")


def rewrite_fetch(sql, backend, columns_of):
    return _subqueries_first(sql, "FETCH", lambda text: _fetch(text, backend, columns_of))


def _fetch(sql, backend, columns_of):
    """FETCH FIRST n ROWS WITH TIES: the rows whose RANK in the query's ORDER BY
    is within the first n; FETCH FIRST n PERCENT ROWS: the first CEIL(n% of the
    rows) by ROW_NUMBER, after any OFFSET. Postgres and MariaDB have WITH TIES of
    their own; PERCENT with TIES, and TIES after an OFFSET, are left as written."""
    tails = list(_find_top_level(_FETCH, sql))
    if not tails:
        return sql
    found = _FETCH.search(sql, tails[-1][0])
    if found is None or found.start() != tails[-1][0]:
        return sql
    ties, percent = "TIES" in found.group("mode").upper(), bool(found.group("percent"))
    offset = found.group("offset")
    if not percent and backend in ("postgres", "pglite", "mariadb"):
        return sql
    if ties and (percent or offset):
        return sql
    body = sql[:found.start()].rstrip()
    orders = list(_find_top_level(_ORDER_BY, body))
    if not orders:
        return sql
    order = body[orders[-1][1]:].strip()
    base = body[:orders[-1][0]].rstrip()
    columns = columns_of(base)
    if not columns:
        return sql
    helpers = ", %s() OVER (ORDER BY %s) AS sqlingpl_rk" % ("RANK" if ties else "ROW_NUMBER", order)
    if percent:
        helpers += ", COUNT(*) OVER () AS sqlingpl_cnt"
    if _branches(base) is None and _SELECT_HEAD.match(base):
        # in the query's own select list, where its ORDER BY may name any column of its tables
        froms = list(_find_top_level(re.compile(r"(?i)\bFROM\b"), base))
        inner = (base[:froms[0][0]].rstrip() + helpers + " " + base[froms[0][0]:]) if froms else base + helpers
    else:
        inner = "SELECT sqlingpl_q.*%s FROM (%s) sqlingpl_q" % (helpers, base)
    count = found.group("count")
    if percent:
        limit = "CEIL(sqlingpl_cnt * (%s) / 100.0)" % count
        start = offset or "0"
        where = "sqlingpl_rk > %s AND sqlingpl_rk <= %s + %s" % (start, start, limit)
    else:
        where = "sqlingpl_rk <= %s" % count
    return "SELECT %s FROM (%s) sqlingpl_f WHERE %s ORDER BY sqlingpl_rk" % (
        ", ".join(_quote(c) for c in columns), inner, where)


# -- PIVOT / UNPIVOT ---------------------------------------------------------------

_PIVOT = re.compile(r"(?i)(?<![\w$#])(UNPIVOT|PIVOT)(?:\s+(INCLUDE|EXCLUDE)\s+NULLS)?\s*\(")
_ALIAS = re.compile(r'(?is)^\s*(?:AS\s+)?("[^"]+"|[A-Za-z_][\w$#]*)')
_AS_ALIAS = re.compile(r"""(?is)^(.*?)(?:\s+(?:AS\s+)?("[^"]+"|'(?:[^']|'')*'|[A-Za-z_][\w$#]*))?\s*$""")


def rewrite_pivot(sql, columns_of):
    for _ in range(10):
        rewritten = _pivot_once(sql, columns_of)
        if rewritten == sql:
            return sql
        sql = rewritten
    return sql


def _source_before(sql, position):
    """(start, text) of the FROM item ending at ``position``: a parenthesised
    query, or a table name."""
    end = position
    while end > 0 and sql[end - 1].isspace():
        end -= 1
    if end > 0 and sql[end - 1] == ")":
        depth, k = 0, end - 1
        while k >= 0:
            if sql[k] == ")":
                depth += 1
            elif sql[k] == "(":
                depth -= 1
                if depth == 0:
                    return k, sql[k:end]
            k -= 1
        return None
    found = re.search(r'([\w$#".]+)$', sql[:end])
    if not found or found.group(1).upper() in _KEYWORDS:
        return None
    return found.start(1), found.group(1)


def _split_alias(item):
    """(expression, alias or None) of 'expr [AS] alias'."""
    found = _AS_ALIAS.match(item.strip())
    expression, alias = found.group(1), found.group(2)
    if alias is None or alias.upper() in _KEYWORDS or not expression.strip() or \
            expression.rstrip()[-1:] in ".+-*/|,(=<>" and not re.search(r"(?i)\s+AS\s+\S+\s*$", item):
        return item.strip(), None
    return expression.strip(), alias


def _pivot_once(sql, columns_of):
    scrubbed = _strip_sql_noise(sql)
    for found in _PIVOT.finditer(scrubbed):
        source = _source_before(sql, found.start())
        if source is None:
            continue
        open_paren = found.end() - 1
        body, close = _balanced(sql, open_paren)
        if body is None:
            continue
        alias = _ALIAS.match(sql[close:])
        after = close
        name = None
        if alias and alias.group(1).upper() not in _KEYWORDS:
            name, after = alias.group(1), close + alias.end()
        columns = columns_of("SELECT * FROM %s" % source[1])
        if not columns:
            continue
        if found.group(1).upper() == "PIVOT":
            replacement = _pivot_query(source[1], body, columns)
        else:
            replacement = _unpivot_query(source[1], body, columns,
                                         (found.group(2) or "EXCLUDE").upper() == "INCLUDE")
        if replacement is None:
            continue
        return "%s(%s) %s%s" % (sql[:source[0]], replacement, name or "sqlingpl_pv", sql[after:])
    return sql


def _names(text):
    return {w.upper() for w in re.findall(r'"([^"]+)"|([A-Za-z_][\w$#]*)', text) for w in w if w}


def _pivot_query(source, body, columns):
    """SELECT <the other columns>, AGG(CASE WHEN for = value THEN expr END) AS name, ...
    FROM source GROUP BY <the other columns>."""
    fors = list(_find_top_level(re.compile(r"(?i)\bFOR\b"), body))
    if not fors:
        return None
    aggregates = [_split_alias(a) for a in _split_top_level(body[:fors[0][0]])]
    rest = body[fors[0][1]:]
    ins = list(_find_top_level(re.compile(r"(?i)\bIN\s*\("), rest))
    if not ins:
        return None
    for_text = rest[:ins[0][0]].strip()
    for_columns = [c.strip() for c in (for_text.strip("()").split(",") if for_text.startswith("(") else [for_text])]
    values_text, _close = _balanced(rest, ins[0][1] - 1)
    if values_text is None or re.match(r"(?is)\s*(ANY|SELECT)\b", values_text):
        return None
    used = {c.strip('"').upper() for c in for_columns}
    for expression, _alias in aggregates:
        used |= _names(expression)
    group = [c for c in columns if c.upper() not in used]
    select = [_quote(c) for c in group]
    for item in _split_top_level(values_text):
        value, label = _split_alias(item)
        values = [v.strip() for v in (value.strip()[1:-1].split(",") if value.strip().startswith("(") else [value])]
        if len(values) != len(for_columns):
            return None
        test = " AND ".join("%s = %s" % (c, v) for c, v in zip(for_columns, values))
        label = (label or value.strip()).strip('"')
        for expression, aggregate_alias in aggregates:
            call = re.match(r"(?is)^\s*([\w$#.]+)\s*\((.*)\)\s*$", expression)
            if call is None:
                return None
            function, argument = call.group(1), call.group(2).strip()
            distinct = ""
            if re.match(r"(?i)DISTINCT\s", argument):
                distinct, argument = "DISTINCT ", argument[9:].strip()
            if argument == "*":
                argument = "1"
            name = label + ("_" + aggregate_alias.strip('"') if aggregate_alias else "")
            select.append("%s(%sCASE WHEN %s THEN %s END) AS %s" % (function, distinct, test, argument, _quote(name)))
    return "SELECT %s FROM %s sqlingpl_src%s" % (
        ", ".join(select), source, (" GROUP BY " + ", ".join(_quote(c) for c in group)) if group else "")


def _unpivot_query(source, body, columns, include_nulls):
    """SELECT <the other columns>, 'name' AS key, col AS value FROM source [WHERE col IS
    NOT NULL] UNION ALL ... -- one branch per column, in the order given."""
    fors = list(_find_top_level(re.compile(r"(?i)\bFOR\b"), body))
    if not fors:
        return None
    value_column = body[:fors[0][0]].strip()
    rest = body[fors[0][1]:]
    ins = list(_find_top_level(re.compile(r"(?i)\bIN\s*\("), rest))
    if not ins or value_column.startswith("("):
        return None
    key_column = rest[:ins[0][0]].strip()
    items_text, _close = _balanced(rest, ins[0][1] - 1)
    if items_text is None:
        return None
    items = [_split_alias(i) for i in _split_top_level(items_text)]
    taken = {c.strip().strip('"').upper() for c, _ in items}
    others = [_quote(c) for c in columns if c.upper() not in taken]
    branches = []
    for column, label in items:
        if column.startswith("("):
            return None
        label = label if label else "'%s'" % column.strip('"').upper()
        select = others + ["%s AS %s" % (label, key_column), "%s AS %s" % (column, value_column)]
        branches.append("SELECT %s FROM %s sqlingpl_src%s" % (
            ", ".join(select), source, "" if include_nulls else " WHERE %s IS NOT NULL" % column))
    return " UNION ALL ".join(branches)


# -- VALUES in FROM ----------------------------------------------------------------

_VALUES_TABLE = re.compile(r"(?is)\(\s*VALUES\s*\(")


def rewrite_values_table(sql):
    """``(VALUES (1, 'a'), (2, 'b')) t (n, s)`` -> ``(SELECT 1 AS n, 'a' AS s UNION
    ALL SELECT 2, 'b') t``."""
    scrubbed = _strip_sql_noise(sql)
    for found in reversed(list(_VALUES_TABLE.finditer(scrubbed))):
        body, close = _balanced(sql, found.start())
        if body is None:
            continue
        alias = re.match(r'(?is)\s*(?:AS\s+)?("[^"]+"|[A-Za-z_][\w$#]*)\s*\(([^()]*)\)', sql[close:])
        if alias is None:
            continue
        names = [n.strip() for n in alias.group(2).split(",")]
        rows = []
        position = re.match(r"(?is)\s*VALUES\s*", body).end()
        for row in _split_top_level(body[position:]):
            row = row.strip()
            if not row.startswith("("):
                break
            values = _split_top_level(row[1:-1])
            if len(values) != len(names):
                rows = None
                break
            rows.append(values)
        if not rows:
            continue
        selects = ["SELECT " + ", ".join("%s AS %s" % (v.strip(), n) for v, n in zip(rows[0], names))]
        selects += ["SELECT " + ", ".join(v.strip() for v in r) for r in rows[1:]]
        sql = "%s(%s) %s%s" % (sql[:found.start()], " UNION ALL ".join(selects), alias.group(1),
                               sql[close + alias.end():])
    return sql


# -- functions -------------------------------------------------------------------------

_FUNCTION_NAMES = re.compile(
    r"(?i)(?<![\w$#.])(MEDIAN|APPROX_MEDIAN|APPROX_PERCENTILE|APPROX_COUNT_DISTINCT|PERCENTILE_CONT"
    r"|PERCENTILE_DISC|STATS_MODE|BIT_AND_AGG|BIT_OR_AGG|BIT_XOR_AGG|BOOLEAN_AND_AGG|BOOLEAN_OR_AGG"
    r"|SKEWNESS_POP|SKEWNESS_SAMP|KURTOSIS_POP|KURTOSIS_SAMP|ANY_VALUE|STANDARD_HASH|UUID|TO_BOOLEAN"
    r"|FLOOR|CEIL|TO_UTC_TIMESTAMP_TZ|RAWTOHEX|HEXTORAW|STDDEV|VARIANCE|DATEDIFF|DATEADD)\s*\(")
_WITHIN = re.compile(r"(?is)\s*WITHIN\s+GROUP\s*\(\s*ORDER\s+BY\s+")
_OVER = re.compile(r"(?is)\s*OVER\s*\(")
_UNITS = {"YYYY": 12, "YEAR": 12, "Y": 12, "SYYYY": 12, "IYYY": 12, "Q": 3, "MM": 1, "MONTH": 1, "MON": 1,
          "RM": 1}
_DAY_UNITS = {"DD": "1", "DDD": "1", "J": "1", "HH": "1/24", "HH24": "1/24", "HH12": "1/24",
              "MI": "1/1440", "IW": "7", "WW": "7", "W": "7", "DAY": "7", "DY": "7", "D": "7"}


def _moment_formula(x, function, backend):
    """SKEWNESS / KURTOSIS from the averages of x's powers, for an engine without them."""
    x = "((%s) * 1.0)" % x
    m1, m2, m3, m4 = ("AVG(%s)" % x, "AVG(%s * %s)" % (x, x), "AVG(%s * %s * %s)" % (x, x, x),
                      "AVG(%s * %s * %s * %s)" % (x, x, x, x))
    var = "NULLIF(%s - %s * %s, 0)" % (m2, m1, m1)
    n = "COUNT(%s)" % x
    if function.startswith("SKEWNESS"):
        pop = "((%s - 3 * %s * %s + 2 * %s * %s * %s) / POWER(%s, 1.5))" % (m3, m1, m2, m1, m1, m1, var)
        return pop if function.endswith("POP") else \
            "(CASE WHEN %s > 2 THEN %s * SQRT(%s * (%s - 1)) / (%s - 2) END)" % (n, pop, n, n, n)
    pop = "((%s - 4 * %s * %s + 6 * %s * %s * %s - 3 * %s * %s * %s * %s) / (%s * %s) - 3)" % (
        m4, m1, m3, m1, m1, m2, m1, m1, m1, m1, var, var)
    return pop if function.endswith("POP") else \
        "(CASE WHEN %s > 3 THEN ((%s + 1) * %s + 6) * (%s - 1) / ((%s - 2) * (%s - 3)) END)" % (n, n, pop, n, n, n)


def rewrite_functions(sql, backend):
    """The 12c-23ai aggregates and functions as each engine can run them: SQLite has
    them as functions of the same names (sql_functions._STATISTICS), save the
    WITHIN GROUP ones; Postgres and MariaDB get their own spellings."""
    out, position = [], 0
    scrubbed = _strip_sql_noise(sql)
    for found in _FUNCTION_NAMES.finditer(scrubbed):
        if found.start() < position:
            continue
        name = found.group(1).upper()
        inner, close = _balanced(sql, found.end() - 1)
        if inner is None:
            continue
        # the arguments first: STANDARD_HASH inside RAWTOHEX
        inner = rewrite_functions(inner, backend) if _FUNCTION_NAMES.search(inner) else inner
        args = _split_top_level(inner)
        replacement, end = _one_function(sql, name, args, inner, close, backend)
        out.append(sql[position:found.start()])
        if replacement is None:
            out.append(sql[found.start():found.end()] + inner + ")")
            position = close
            continue
        out.append(replacement)
        position = end
    out.append(sql[position:])
    return "".join(out)


def _one_function(sql, name, args, inner, close, backend):
    pg = backend in ("postgres", "pglite")
    maria = backend == "mariadb"
    within = _WITHIN.match(sql, close)
    windowed = bool(_OVER.match(sql, close))
    first = args[0].strip() if args else ""
    if name in ("PERCENTILE_CONT", "PERCENTILE_DISC", "APPROX_PERCENTILE"):
        if within is None:
            return None, close
        order, after = _balanced(sql, within.end() - len(within.group(0)) + within.group(0).rindex("("))
        if order is None:
            return None, close
        order = re.sub(r"(?is)^\s*ORDER\s+BY\s+", "", order).strip()
        descending = bool(re.search(r"(?i)\s+DESC\s*$", order))
        key = re.sub(r"(?i)\s+(?:ASC|DESC)(?:\s+NULLS\s+(?:FIRST|LAST))?\s*$", "", order)
        kind = "DISC" if name != "PERCENTILE_CONT" else "CONT"
        if backend == "sqlite":
            return "sqlingpl_percentile_%s(%s, %s, %d)" % (kind.lower(), first, key, descending), after
        if name == "APPROX_PERCENTILE" and (pg or maria):
            return "PERCENTILE_DISC(%s) WITHIN GROUP (ORDER BY %s)" % (first, order), after
        return None, close
    if name in ("STDDEV", "VARIANCE") and (pg or maria):
        # Oracle's are the sample forms, and 0 for a single row: Postgres says NULL
        # there, and MariaDB's STDDEV / VARIANCE are the population forms
        over, end = "", close
        if windowed:
            window = _OVER.match(sql, close)
            body, end = _balanced(sql, window.end() - 1)
            if body is None:
                return None, close
            over = " OVER (%s)" % body
        sample = "STDDEV_SAMP" if name == "STDDEV" else "VAR_SAMP"
        return "(CASE WHEN COUNT(%s)%s = 1 THEN 0 ELSE %s(%s)%s END)" % (inner, over, sample, inner, over), end
    if name in ("MEDIAN", "APPROX_MEDIAN"):
        if pg and not windowed:
            return "percentile_cont(0.5) WITHIN GROUP (ORDER BY %s)" % first, close
        return (None, close) if name == "MEDIAN" or backend == "sqlite" else ("MEDIAN(%s)" % first, close)
    if name == "APPROX_COUNT_DISTINCT" and backend != "sqlite":
        return "COUNT(DISTINCT %s)" % first, close
    if name == "STATS_MODE" and pg and not windowed:
        return "mode() WITHIN GROUP (ORDER BY %s)" % first, close
    if name in ("BIT_AND_AGG", "BIT_OR_AGG", "BIT_XOR_AGG"):
        bare = name[:-4]
        if pg:
            return "%s((%s)::bigint)" % (bare.lower(), first), close
        if maria:
            return "%s(%s)" % (bare, first), close
        return None, close
    if name in ("BOOLEAN_AND_AGG", "BOOLEAN_OR_AGG"):
        if pg:
            return "%s(%s)" % ("bool_and" if "AND" in name else "bool_or", first), close
        if maria:
            return "%s(%s)" % ("MIN" if "AND" in name else "MAX", first), close
        return None, close
    if name.startswith(("SKEWNESS", "KURTOSIS")) and (pg or maria) and not windowed:
        return _moment_formula(first, name, backend), close
    if name == "ANY_VALUE" and maria:
        return "MIN(%s)" % first, close
    if name == "STANDARD_HASH":
        method = (args[1].strip().strip("'").upper() if len(args) > 1 else "SHA1")
        if backend == "sqlite":
            return "sqlingpl_standard_hash(%s, '%s')" % (first, method), close
        if pg:
            if method == "MD5":
                return "decode(md5((%s)::text), 'hex')" % first, close
            if method in ("SHA224", "SHA256", "SHA384", "SHA512"):
                return "%s(convert_to((%s)::text, 'UTF8'))" % (method.lower(), first), close
            return None, close
        if maria:
            if method == "MD5":
                return "UNHEX(MD5(%s))" % first, close
            if method == "SHA1":
                return "UNHEX(SHA1(%s))" % first, close
            if method in ("SHA224", "SHA256", "SHA384", "SHA512"):
                return "UNHEX(SHA2(%s, %s))" % (first, method[3:]), close
        return None, close
    if name == "UUID" and not inner.strip():
        if backend == "sqlite":
            return "sqlingpl_uuid()", close
        if pg:
            return "uuid_send(gen_random_uuid())", close
        if maria:
            return "sqlingpl_sys.uuid_v4_raw()", close
        # DuckDB: its own UUID() is a UUID, not the RAW(16) Oracle's is
        return "unhex(replace(CAST(gen_random_uuid() AS VARCHAR), '-', ''))", close
    if name == "TO_BOOLEAN" and len(args) == 1:
        text = "UPPER(TRIM(CAST(%s AS VARCHAR(10))))" % first
        return ("(CASE WHEN %s IS NULL THEN NULL WHEN %s IN ('TRUE','T','YES','Y','ON','1') THEN 1 = 1"
                " WHEN %s IN ('FALSE','F','NO','N','OFF','0') THEN 1 = 0 END)" % (first, text, text)), close
    if name in ("FLOOR", "CEIL") and len(args) == 2:
        unit = args[1].strip().strip("'").upper()
        truncated = "TRUNC(%s, %s)" % (first, args[1].strip())
        if name == "FLOOR":
            return truncated, close
        if unit in _UNITS:
            later = "ADD_MONTHS(%s, %d)" % (truncated, _UNITS[unit])
        elif unit in _DAY_UNITS:
            later = "(%s + %s)" % (truncated, _DAY_UNITS[unit])
        else:
            return None, close
        # already on the boundary: that date itself (compared as dates, in days)
        stamp = "TO_CHAR(%s, 'YYYYMMDDHH24MISS')"
        return "(CASE WHEN %s = %s THEN %s ELSE %s END)" % (
            stamp % first, stamp % truncated, truncated, later), close
    if name in ("DATEDIFF", "DATEADD") and len(args) == 3:
        # 26ai (23.26.1).  The unit is a bare word (DAY) or a string ('DAY'); a
        # function of our own name, as MariaDB has a two-argument DATEDIFF
        unit = args[0].strip()
        if unit.upper() in ("YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND",
                            "MILLISECOND", "MICROSECOND", "NANOSECOND"):
            # a bare unit; any other bare word is a name, as Oracle reads it (ORA-00904)
            unit = "'%s'" % unit.upper()
        return "sqlingpl_%s(%s, %s, %s)" % (name.lower(), unit, args[1].strip(), args[2].strip()), close
    if name == "RAWTOHEX" and len(args) == 1 and re.fullmatch(r"(?i)SYS_GUID\s*(?:\(\s*\))?", first):
        # SYS_GUID's value is held as its hex text (so a VARCHAR2(32) DEFAULT SYS_GUID()
        # holds what Oracle's does); RAWTOHEX of that text gave 64 digits, not 32
        return "SYS_GUID()", close
    if name in ("RAWTOHEX", "HEXTORAW") and maria and len(args) == 1:
        return ("HEX(%s)" if name == "RAWTOHEX" else "UNHEX(%s)") % first, close
    if name == "TO_UTC_TIMESTAMP_TZ" and len(args) == 1 and maria:
        return "CAST(REPLACE(SUBSTR(%s, 1, 19), 'T', ' ') AS DATETIME)" % first, close
    if name == "TO_UTC_TIMESTAMP_TZ" and len(args) == 1:
        # the timestamp an ISO 8601 text names, its offset dropped
        return "TO_TIMESTAMP(REPLACE(SUBSTR(%s, 1, 19), 'T', ' '), 'YYYY-MM-DD HH24:MI:SS')" % first, close
    return None, close


# -- DELETE ... FROM (23ai) ------------------------------------------------------------

_DELETE_JOIN = re.compile(r'(?is)^\s*DELETE\s+(?:FROM\s+)?([\w$#".]+)(\s+(?!FROM\b|WHERE\b)[A-Za-z_][\w$#]*)?\s+FROM\s+')


def rewrite_delete_join(sql):
    """23ai's DELETE t [alias] FROM other ... WHERE cond -- the rows of t that the
    join finds -- as DELETE FROM t [alias] WHERE EXISTS (SELECT 1 FROM other WHERE
    cond), which every engine runs."""
    found = _DELETE_JOIN.match(sql)
    if found is None:
        return sql
    rest = sql[found.end():]
    wheres = list(_find_top_level(re.compile(r"(?i)\bWHERE\b"), rest))
    if not wheres:
        return sql
    sources, condition = rest[:wheres[0][0]].strip(), rest[wheres[0][1]:].strip()
    returning = list(_find_top_level(re.compile(r"(?i)\bRETURNING\b"), condition))
    tail = ""
    if returning:
        condition, tail = condition[:returning[0][0]].strip(), " " + condition[returning[0][0]:]
    return "DELETE FROM %s%s WHERE EXISTS (SELECT 1 FROM %s WHERE %s)%s" % (
        found.group(1), found.group(2) or "", sources, condition, tail)


# -- INVISIBLE columns (12c) -----------------------------------------------------------

_INSERT_NO_LIST = re.compile(r'(?is)^\s*INSERT\s+INTO\s+([\w$#".]+)(?:\s+[A-Za-z_][\w$#]*)?\s+(?=VALUES\b|SELECT\b|WITH\b)')
_FROM_END = re.compile(r"(?i)\b(?:WHERE|GROUP\s+BY|ORDER\s+BY|HAVING|CONNECT\s+BY|START\s+WITH|WINDOW|FETCH|OFFSET"
                       r"|LIMIT|UNION|INTERSECT|MINUS|EXCEPT|FOR\s+UPDATE|MODEL)\b")
_JOIN_WORD = re.compile(r"(?i)\b(?:NATURAL\s+)?(?:(?:LEFT|RIGHT|FULL)(?:\s+OUTER)?\s+|INNER\s+|CROSS\s+)?JOIN\b")
_STAR_ITEM = re.compile(r'(?is)^\s*(?:("?[\w$#]+"?)\s*\.\s*)?\*\s*$')


def rewrite_invisible(sql, visible_of):
    """A table's INVISIBLE columns are left out of SELECT * (and t.*) and of an
    INSERT that names no columns, as Oracle leaves them out. ``visible_of(name)``
    is the table's visible columns, in order, or None when it has no invisible
    ones."""
    head = _INSERT_NO_LIST.match(sql)
    if head is not None:
        visible = visible_of(head.group(1))
        if visible:
            sql = sql[:head.end(1)] + " (%s)" % ", ".join(_quote(c) for c in visible) + sql[head.end(1):]
    if "*" in sql:
        sql = _stars(sql, visible_of)
    return sql


def _stars(sql, visible_of):
    scrubbed = _strip_sql_noise(sql)
    out, position, depth, opened = [], 0, 0, None
    for index, char in enumerate(scrubbed):
        if char == "(":
            if depth == 0:
                opened = index
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0 and opened is not None:
                inner = sql[opened + 1:index]
                if "*" in inner and re.search(r"(?i)\bSELECT\b", inner):
                    out.append(sql[position:opened + 1])
                    out.append(_stars(inner, visible_of))
                    position = index
    out.append(sql[position:])
    sql = "".join(out)
    parsed = _branches(sql)
    if parsed is None:
        return _expand_select(sql, visible_of)
    branches, operators, tail = parsed
    branches = [_expand_select(b, visible_of) for b in branches]
    return _join(branches, operators, tail)


def _expand_select(sql, visible_of):
    head = _SELECT_HEAD.match(sql)
    if head is None or "*" not in sql:
        return sql
    froms = list(_find_top_level(re.compile(r"(?i)\bFROM\b"), sql))
    if not froms:
        return sql
    select_list = sql[head.end():froms[0][0]]
    items = _split_top_level(select_list)
    if not any(_STAR_ITEM.match(i) for i in items):
        return sql
    after = sql[froms[0][1]:]
    ends = list(_find_top_level(_FROM_END, after))
    from_text = after[:ends[0][0]] if ends else after
    sources = []
    for part in _split_top_level(from_text):
        pieces, position = [], 0
        for start, end in _find_top_level(_JOIN_WORD, part):
            pieces.append(part[position:start])
            position = end
        pieces.append(part[position:])
        for piece in pieces:
            piece = re.split(r"(?i)\b(?:ON|USING)\b", piece, 1)[0].strip()
            found = re.match(r'(?is)^([\w$#".]+)(?:\s+(?:AS\s+)?("?[A-Za-z_][\w$#]*"?))?$', piece)
            if found:
                sources.append((found.group(1), found.group(2) or found.group(1).split(".")[-1]))
            else:
                alias = re.search(r'(?is)\)\s*(?:AS\s+)?("?[A-Za-z_][\w$#]*"?)\s*$', piece)
                sources.append((None, alias.group(1) if alias else None))
    visible = {}
    for table, alias in sources:
        if table is not None:
            columns = visible_of(table)
            if columns:
                visible[(alias or "").strip('"').upper()] = columns
    if not visible:
        return sql
    expanded = []
    for item in items:
        star = _STAR_ITEM.match(item)
        if not star:
            expanded.append(item.strip())
            continue
        qualifier = star.group(1)
        if qualifier is not None:
            columns = visible.get(qualifier.strip('"').upper())
            expanded.append(", ".join("%s.%s" % (qualifier, _quote(c)) for c in columns) if columns else item.strip())
            continue
        if any(alias is None for _table, alias in sources):
            return sql                       # a subquery with no name: nothing to qualify its * by
        parts = []
        for _table, alias in sources:
            columns = visible.get(alias.strip('"').upper())
            parts.append(", ".join("%s.%s" % (alias, _quote(c)) for c in columns) if columns else "%s.*" % alias)
        expanded.append(", ".join(parts))
    return sql[:head.end()] + ", ".join(expanded) + " " + sql[froms[0][0]:]


# -- LATERAL, CROSS APPLY, OUTER APPLY (12c) -------------------------------------------

_LATERAL = re.compile(r"(?is)(,\s*LATERAL|\bCROSS\s+JOIN\s+LATERAL|\bCROSS\s+APPLY|\bOUTER\s+APPLY|\bLATERAL)\s*\(")
_AGGREGATE = re.compile(r"(?i)\b(COUNT|SUM|AVG|MIN|MAX|LISTAGG|STRING_AGG|GROUP_CONCAT|MEDIAN|STDDEV|VARIANCE)\s*\(")


def rewrite_lateral(sql, backend):
    if backend in ("postgres", "pglite", "duckdb"):
        # LATERAL itself; APPLY is Oracle's (and SQL Server's) spelling of it
        sql = re.sub(r"(?is)\bCROSS\s+APPLY\s*(?=\()", "CROSS JOIN LATERAL ", sql)
        out, position = [], 0
        for found in re.finditer(r"(?is)\bOUTER\s+APPLY\s*(?=\()", _strip_sql_noise(sql)):
            inner, close = _balanced(sql, found.end())
            if inner is None:
                continue
            alias = re.match(r'(?is)\s*(?:AS\s+)?("?[A-Za-z_][\w$#]*"?)', sql[close:])
            end = close + (alias.end() if alias and alias.group(1).upper() not in _KEYWORDS else 0)
            out.append(sql[position:found.start()])
            out.append("LEFT JOIN LATERAL %s ON TRUE" % sql[found.end():end].strip())
            position = end
        out.append(sql[position:])
        return "".join(out)
    for _ in range(10):
        rewritten = _lateral_once(sql)
        if rewritten == sql:
            return sql
        sql = rewritten
    return sql


def _outer_names(from_text):
    names = set()
    for part in _split_top_level(from_text):
        for piece in re.split(r"(?i)\b(?:NATURAL\s+)?(?:(?:LEFT|RIGHT|FULL)(?:\s+OUTER)?\s+|INNER\s+|CROSS\s+)?JOIN\b", part):
            piece = re.split(r"(?i)\b(?:ON|USING)\b", piece, 1)[0].strip()
            found = re.match(r'(?is)^([\w$#".]+)(?:\s+(?:AS\s+)?("?[A-Za-z_][\w$#]*"?))?$', piece)
            if found:
                names.add((found.group(2) or found.group(1).split(".")[-1]).strip('"').upper())
            else:
                alias = re.search(r'(?is)\)\s*(?:AS\s+)?("?[A-Za-z_][\w$#]*"?)\s*$', piece)
                if alias:
                    names.add(alias.group(1).strip('"').upper())
    return names


def _refs(text, names):
    return [m for m in re.finditer(r'(?<![\w$#."])("?[A-Za-z_][\w$#]*"?)\s*\.\s*("?[A-Za-z_][\w$#]*"?)', text)
            if m.group(1).strip('"').upper() in names]


def _lateral_once(sql):
    """One LATERAL / APPLY of ``sql`` decorrelated (SQLite, MariaDB: no LATERAL)."""
    scrubbed = _strip_sql_noise(sql)
    for found in _LATERAL.finditer(scrubbed):
        kind = re.sub(r"\s+", " ", found.group(1).strip(", \t\n")).upper()
        outer_join = kind == "OUTER APPLY"
        inner, close = _balanced(sql, found.end() - 1)
        if inner is None:
            continue
        alias = re.match(r'(?is)\s*(?:AS\s+)?("?[A-Za-z_][\w$#]*"?)', sql[close:])
        if not alias or alias.group(1).upper() in _KEYWORDS:
            continue
        name, item_end = alias.group(1), close + alias.end()
        # the SELECT this FROM item belongs to: the nearest SELECT ... FROM before it at its depth
        selects = list(_find_top_level(re.compile(r"(?i)\bSELECT\b"), sql[:found.start()]))
        froms = list(_find_top_level(re.compile(r"(?i)\bFROM\b"), sql[:found.start()]))
        if not selects or not froms or froms[-1][0] < selects[-1][0]:
            continue
        outer = _outer_names(sql[froms[-1][1]:found.start()])
        if not outer:
            continue
        lateral = _decorrelate(inner, outer, outer_join)
        if lateral is None:
            continue
        before, after = sql[:found.start()], sql[item_end:]
        joiner = "LEFT JOIN" if outer_join or lateral["left"] else "JOIN"
        if lateral["inline"] is not None:
            # computed columns, one row: the outer query names the expressions
            columns, condition = lateral["inline"]
            pattern = re.compile(r'(?<![\w$#."])%s\s*\.\s*("?[A-Za-z_][\w$#]*"?)' % re.escape(name), re.I)

            def inline(m):
                expression = columns.get(m.group(1).strip('"').upper())
                if expression is None:
                    return m.group(0)
                if outer_join and condition:
                    return "(CASE WHEN %s THEN %s END)" % (condition, expression)
                return "(%s)" % expression
            rest = _sub_outside(pattern, inline, after)
            head = _sub_outside(pattern, inline, before)
            if not outer_join and condition:
                wheres = list(_find_top_level(re.compile(r"(?i)\bWHERE\b"), rest))
                ends = list(_find_top_level(_FROM_END, rest))
                if wheres:
                    rest = rest[:wheres[0][1]] + " (%s) AND" % condition + rest[wheres[0][1]:]
                elif ends:
                    rest = rest[:ends[0][0]] + " WHERE %s " % condition + rest[ends[0][0]:]
                else:
                    rest = rest + " WHERE %s" % condition
            return head.rstrip() + " " + rest.lstrip()
        return "%s %s (%s) %s ON %s%s" % (before.rstrip(), joiner, lateral["query"], name,
                                          lateral["on"].replace("{alias}", name), after)
    return sql


def _sub_outside(pattern, replacement, text):
    out, position = [], 0
    for literal in re.finditer(r"'(?:[^']|'')*'", text):
        out.append(pattern.sub(replacement, text[position:literal.start()]))
        out.append(literal.group(0))
        position = literal.end()
    out.append(pattern.sub(replacement, text[position:]))
    return "".join(out)


def _decorrelate(query, outer, outer_join):
    """{"query", "on", "left", "inline"} for a lateral subquery whose ties to the
    outer row are equalities in its WHERE (a JOIN on them, ROW_NUMBER per tie for
    an ORDER BY ... FETCH FIRST / LIMIT n), or that computes columns from DUAL
    (inlined); None for any other shape."""
    head = _SELECT_HEAD.match(query)
    if head is None or _branches(query) is not None:
        return None
    froms = list(_find_top_level(re.compile(r"(?i)\bFROM\b"), query))
    if not froms:
        return None
    select_list = query[head.end():froms[0][0]]
    rest = query[froms[0][1]:]
    clauses = {}
    for word in ("WHERE", "GROUP BY", "HAVING", "ORDER BY", "FETCH", "LIMIT", "OFFSET", "CONNECT BY", "START WITH"):
        hits = list(_find_top_level(re.compile(r"(?i)\b%s\b" % word.replace(" ", r"\s+")), rest))
        if hits:
            clauses[word] = hits[0]
    order = sorted(clauses.items(), key=lambda kv: kv[1][0])
    source = rest[:order[0][1][0]] if order else rest
    parts = {}
    for k, (word, (start, end)) in enumerate(order):
        stop = order[k + 1][1][0] if k + 1 < len(order) else len(rest)
        parts[word] = rest[end:stop].strip()
    if any(w in parts for w in ("GROUP BY", "HAVING", "CONNECT BY", "START WITH", "OFFSET")) \
            or _AGGREGATE.search(select_list):
        return None
    items = [i.strip() for i in _split_top_level(select_list)]
    if re.fullmatch(r"(?is)\s*(?:SYS\.)?DUAL\s*", source):
        columns = {}
        for item in items:
            expression, label = _split_alias(item)
            if label is None:
                plain = re.fullmatch(r'(?is)(?:"?[\w$#]+"?\s*\.\s*)?("?[\w$#]+"?)', expression)
                if not plain:
                    return None
                label = plain.group(1)
            columns[label.strip('"').upper()] = expression
        if "ORDER BY" in parts or "FETCH" in parts or "LIMIT" in parts:
            return None
        return {"inline": (columns, parts.get("WHERE")), "query": None, "on": None, "left": False}
    if _refs(select_list, outer) or _refs(source, outer):
        return None
    keys, kept = [], []
    for conjunct in re.split(r"(?i)\s+AND\s+", parts.get("WHERE", "")) if parts.get("WHERE") else []:
        refs = _refs(conjunct, outer)
        if not refs:
            kept.append(conjunct)
            continue
        equal = re.fullmatch(r"(?is)\s*(.+?)\s*=\s*(.+?)\s*", conjunct)
        if not equal:
            return None
        left, right = equal.group(1), equal.group(2)
        if _refs(left, outer) and not _refs(right, outer):
            left, right = right, left
        if _refs(left, outer) or not re.fullmatch(r'(?is)("?[A-Za-z_][\w$#]*"?)\s*\.\s*("?[A-Za-z_][\w$#]*"?)', right):
            return None
        keys.append((left, right))
    if not keys:
        return None
    limit = None
    if "FETCH" in parts:
        got = re.match(r"(?is)(?:FIRST|NEXT)\s+(\d+)\s+ROWS?\s+ONLY\s*$", parts["FETCH"])
        if not got:
            return None
        limit = got.group(1)
    elif "LIMIT" in parts:
        if not re.fullmatch(r"\d+", parts["LIMIT"]):
            return None
        limit = parts["LIMIT"]
    tie = ", ".join("%s AS sqlingpl_k%d" % (inner, k) for k, (inner, _o) in enumerate(keys))
    select = "SELECT %s, %s" % (", ".join(items), tie)
    if limit is not None:
        select += ", ROW_NUMBER() OVER (PARTITION BY %s%s) AS sqlingpl_rn" % (
            ", ".join(inner for inner, _o in keys),
            (" ORDER BY " + parts["ORDER BY"]) if parts.get("ORDER BY") else "")
    query = "%s FROM %s%s" % (select, source.strip(), (" WHERE " + " AND ".join(kept)) if kept else "")
    on = " AND ".join("{alias}.sqlingpl_k%d = %s" % (k, outer_ref) for k, (_i, outer_ref) in enumerate(keys))
    if limit is not None:
        on += " AND {alias}.sqlingpl_rn <= %s" % limit
    return {"query": query, "on": on, "left": False, "inline": None}
