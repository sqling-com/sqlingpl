"""Oracle's multitable INSERT -- ``INSERT ALL`` and ``INSERT FIRST`` -- which no
engine underneath has:

    INSERT ALL
      INTO sales (id, amt) VALUES (id, amt)
      INTO audit VALUES (id, 'loaded')
    SELECT id, amt FROM staging;

    INSERT FIRST
      WHEN amt > 1000 THEN INTO big   VALUES (id, amt)
      WHEN amt > 100  THEN INTO mid   VALUES (id, amt)
      ELSE                 INTO small VALUES (id, amt)
    SELECT id, amt FROM staging;

The subquery is run once and its rows kept: every INTO is then an ordinary
``INSERT ... SELECT`` over those rows, filtered by the WHEN that leads to it.
ALL takes each WHEN that holds; FIRST only the first; ELSE is the rows no WHEN
took.  Run once, as Oracle runs it, so an INTO that adds to a table the
subquery reads cannot feed its own rows back in.

One difference: Oracle inserts row by row, every INTO for one source row
before the next; here it is INTO by INTO.  The rows are the same; the order
of triggers firing across two target tables is not.
"""

import re

from .errors import PlsqlError

MULTITABLE_HEAD = re.compile(r"^\s*INSERT\s+(ALL|FIRST)\b", re.IGNORECASE)

# Rows written per INSERT: SQLite takes at most 500 terms in a compound SELECT.
_CHUNK = 250


class _Into:
    __slots__ = ("table", "columns", "values", "values_binds")

    def __init__(self, table, columns, values, values_binds):
        self.table, self.columns, self.values, self.values_binds = table, columns, values, values_binds


class _Branch:
    """A WHEN (``condition``), the ELSE (``otherwise``) or, for INSERT ALL
    without WHEN, the INTOs that take every row."""
    __slots__ = ("condition", "condition_binds", "otherwise", "intos")

    def __init__(self, condition=None, condition_binds=(), otherwise=False):
        self.condition, self.condition_binds = condition, list(condition_binds)
        self.otherwise, self.intos = otherwise, []


def _scan(sql):
    """Per character: is it code, and its bracket depth."""
    code, depth = [False] * len(sql), [0] * len(sql)
    i, level = 0, 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < len(sql):
                if sql[j] == "'" and (j + 1 >= len(sql) or sql[j + 1] != "'"):
                    break
                j += 2 if sql[j] == "'" else 1
            for k in range(i, min(j + 1, len(sql))):
                depth[k] = level
            i = j + 1
            continue
        if ch == '"':
            j = sql.find('"', i + 1)
            j = len(sql) - 1 if j < 0 else j
            for k in range(i, j + 1):
                depth[k] = level
                code[k] = True
            i = j + 1
            continue
        if ch == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            i = len(sql) if j < 0 else j
            continue
        if ch == "/" and sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = len(sql) if j < 0 else j + 2
            continue
        if ch == "(":
            depth[i] = level
            level += 1
        elif ch == ")":
            level -= 1
            depth[i] = level
        else:
            depth[i] = level
        code[i] = True
        i += 1
    return code, depth


def _binds(sql, code, start, end):
    return sum(1 for k in range(start, end) if sql[k] == "?" and code[k])


def parse(sql):
    """(kind, [branch], subquery, subquery binds' first index) -- binds are
    numbered in the order the statement has them -- or None when ``sql`` is
    not a multitable INSERT."""
    head = MULTITABLE_HEAD.match(sql)
    if not head:
        return None
    code, depth = _scan(sql)
    words = []
    for m in re.finditer(r"[A-Za-z_][\w$#]*", sql):
        at = m.start()
        if code[at] and depth[at] == 0 and (at == 0 or not re.match(r"[\w$#.\"]", sql[at - 1])):
            word = m.group(0).upper()
            if word in ("WHEN", "THEN", "ELSE", "INTO", "VALUES", "SELECT", "WITH"):
                words.append((word, at, m.end()))
    subquery_at = next((at for w, at, _ in words if w in ("SELECT", "WITH")), None)
    if subquery_at is None:
        # a subquery in brackets: INSERT ALL INTO t ... (SELECT ...)
        tail = re.search(r"\(\s*(?:SELECT|WITH)\b[\s\S]*\)\s*;?\s*$", sql, re.IGNORECASE)
        if not tail:
            raise PlsqlError(-936, "missing expression: a multitable INSERT needs a subquery")
        subquery_at = tail.start()
    words = [w for w in words if w[1] < subquery_at]
    kind = head.group(1).upper()
    branches, branch, bind = [], None, 0
    k = 0
    pos = head.end()
    while k < len(words):
        word, at, end = words[k]
        bind += _binds(sql, code, pos, at)
        pos = at
        if word == "WHEN":
            then = next((w for w in words[k + 1:] if w[0] == "THEN"), None)
            if then is None:
                raise PlsqlError(-905, "missing keyword: THEN")
            first = bind
            count = _binds(sql, code, end, then[1])
            branch = _Branch(sql[end:then[1]].strip(), range(first, first + count))
            bind += count
            branches.append(branch)
            k = words.index(then) + 1
            pos = then[2]
            continue
        if word == "ELSE":
            branch = _Branch(otherwise=True)
            branches.append(branch)
            pos = end
            k += 1
            continue
        if word == "INTO":
            if branch is None:
                branch = _Branch()
                branches.append(branch)
            stop = words[k + 1][1] if k + 1 < len(words) else subquery_at
            values_word = words[k + 1] if k + 1 < len(words) and words[k + 1][0] == "VALUES" else None
            target_end = values_word[1] if values_word else stop
            target = sql[end:target_end].strip()
            found = re.match(r'^((?:"[^"]+"|[\w$#]+)(?:\s*\.\s*(?:"[^"]+"|[\w$#]+))?)\s*(?:[\w$#]+\s*)?(\((.*)\))?\s*$',
                             target, re.DOTALL)
            if not found:
                raise PlsqlError(-903, "invalid table name in INTO %s" % target)
            values, values_binds = None, []
            pos = target_end
            if values_word:
                after = words[k + 2][1] if k + 2 < len(words) else subquery_at
                text = sql[values_word[2]:after].strip()
                inner = re.match(r"^\((.*)\)$", text, re.DOTALL)
                if not inner:
                    raise PlsqlError(-907, "missing right parenthesis in VALUES")
                values = inner.group(1)
                bind += _binds(sql, code, pos, values_word[2])
                count = _binds(sql, code, values_word[2], after)
                values_binds = list(range(bind, bind + count))
                bind += count
                pos = after
                k += 1
            branch.intos.append(_Into(found.group(1), found.group(3), values, values_binds))
            k += 1
            continue
        k += 1
    bind += _binds(sql, code, pos, subquery_at)
    subquery = sql[subquery_at:].strip().rstrip(";").strip()
    if subquery.startswith("(") and subquery.endswith(")"):
        subquery = subquery[1:-1].strip()
    if kind == "FIRST" and any(b.condition is None and not b.otherwise for b in branches):
        raise PlsqlError(-905, "missing keyword: INSERT FIRST needs WHEN clauses")
    subquery = _share_sequences(branches, subquery)
    return kind, branches, subquery, bind


_SEQUENCE_CALL = re.compile(r"\b(nextval|currval)\s*\(\s*'([^']+)'\s*\)", re.IGNORECASE)


def _share_sequences(branches, subquery):
    """A sequence's NEXTVAL in the INTOs is one value per source row, the same
    in every INTO (Oracle 26ai), and CURRVAL is that value: each is taken once
    in the subquery, as a column of its own, which the INTOs then read."""
    names = []
    for branch in branches:
        texts = [branch.condition] + [i.values for i in branch.intos]
        for text in texts:
            for _, name in _SEQUENCE_CALL.findall(text or ""):
                if name.lower() not in names:
                    names.append(name.lower())
    if not names:
        return subquery
    columns = {name: "SQLINGPL_NV%d" % (k + 1) for k, name in enumerate(names)}

    def shared(text):
        return _SEQUENCE_CALL.sub(lambda m: "src.%s" % columns[m.group(2).lower()], text) if text else text

    for branch in branches:
        branch.condition = shared(branch.condition)
        for into in branch.intos:
            into.values = shared(into.values)
    return "SELECT sqlingpl_q.*, %s FROM (%s) sqlingpl_q" % (
        ", ".join("nextval('%s') AS %s" % (name, column) for name, column in columns.items()), subquery)


def _own(names):
    """The subquery's own columns: not the sequence values _share_sequences added."""
    return [n for n in names if not n.upper().startswith("SQLINGPL_NV")]


def _name(column, k):
    name = str(column or "")
    return name if re.match(r"^[A-Za-z_][\w$#]*$", name) else "C%d" % (k + 1)


def run(sql, params, fetch, insert):
    """Run a multitable INSERT: ``fetch(sql, params)`` -> (columns, rows) for
    the subquery, ``insert(sql, params)`` -> rows written for each INSERT it
    becomes.  Returns the rows written in all."""
    kind, branches, subquery, first = parse(sql)
    params = list(params or [])
    columns, rows = fetch(subquery, params[first:])
    if not rows:
        return 0
    names = [_name(c, k) for k, c in enumerate(columns)]
    conditional = [b for b in branches if b.condition is not None]

    def choice():
        """CASE giving the number of the first WHEN that holds, 0 for none."""
        parts = ["WHEN %s THEN %d" % (b.condition, n + 1) for n, b in enumerate(conditional)]
        return "CASE %s ELSE 0 END" % " ".join(parts), [params[i] for b in conditional
                                                      for i in b.condition_binds]

    total = 0
    for branch in branches:
        if branch.otherwise or (kind == "FIRST" and branch.condition is not None):
            case, case_params = choice()
            wanted = 0 if branch.otherwise else conditional.index(branch) + 1
            where, where_params = " WHERE %s = %d" % (case, wanted), case_params
        elif branch.condition is not None:
            where, where_params = " WHERE (%s)" % branch.condition, [params[i] for i in branch.condition_binds]
        else:
            where, where_params = "", []
        for into in branch.intos:
            select = into.values if into.values is not None else ", ".join("src.%s" % n for n in _own(names))
            head = "INSERT INTO %s%s SELECT %s FROM " % (
                into.table, " (%s)" % into.columns if into.columns else "", select)
            for at in range(0, len(rows), _CHUNK):
                chunk = rows[at:at + _CHUNK]
                one = "SELECT " + ", ".join("? AS %s" % n for n in names)
                source = "(" + " UNION ALL ".join([one] * len(chunk)) + ") src"
                values = [params[i] for i in into.values_binds] + \
                    [v for row in chunk for v in row] + where_params
                total += insert(head + source + where, values) or 0
    return total


def flat_intos(branches):
    """[(branch, into)] in the order the statement has them."""
    return [(branch, into) for branch in branches for into in branch.intos]


def chosen(kind, branches, flags):
    """The branches a row takes: ``flags`` holds, per WHEN in order, whether
    its condition is TRUE for the row."""
    conditional = [b for b in branches if b.condition is not None]
    truth = dict(zip(map(id, conditional), flags))
    taken = []
    if kind == "FIRST":
        first = next((b for b in conditional if truth[id(b)]), None)
        taken = [first] if first is not None else []
    else:
        taken = [b for b in branches if b.condition is None and not b.otherwise] + \
            [b for b in conditional if truth[id(b)]]
    if not any(truth.values()):
        taken += [b for b in branches if b.otherwise]
    return taken


def flags_query(branches, names, params):
    """SELECT giving, per WHEN, 1 when its condition holds for the one row
    bound in src -- and the binds its conditions need."""
    conditional = [b for b in branches if b.condition is not None]
    parts = ["CASE WHEN %s THEN 1 ELSE 0 END" % b.condition for b in conditional] or ["0"]
    source = "(SELECT " + ", ".join("? AS %s" % n for n in names) + ") src"
    return "SELECT %s FROM %s" % (", ".join(parts), source), \
        [params[i] for b in conditional for i in b.condition_binds], len(conditional)


def into_insert(into, names, params):
    """INSERT for one INTO over one source row bound in src, and the binds
    that come before the row's (its VALUES')."""
    select = into.values if into.values is not None else ", ".join("src.%s" % n for n in _own(names))
    sql = "INSERT INTO %s%s SELECT %s FROM (SELECT %s) src" % (
        into.table, " (%s)" % into.columns if into.columns else "", select,
        ", ".join("? AS %s" % n for n in names))
    return sql, [params[i] for i in into.values_binds]

