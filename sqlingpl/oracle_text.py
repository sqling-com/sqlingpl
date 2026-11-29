"""Oracle Text: CONTAINS, SCORE, CONTEXT indexes and CTX_DDL.

    SELECT SCORE(1), title FROM docs
     WHERE CONTAINS(body, 'oracle AND (forms OR reports) NOT 6i', 1) > 0
     ORDER BY SCORE(1) DESC

CONTAINS(column, query[, label]) returns a relevance score, 0 when the text
does not match; SCORE(label) is the score of the CONTAINS with that label in
the same statement.  Neither engine underneath has either, so the statement is
rewritten: CONTAINS(...) becomes SQLINGPL_CONTAINS(column, query) -- a function
registered on the connection (Python on SQLite and DuckDB, PL/pgSQL over
Postgres full-text search) -- and SCORE(n) becomes the same call as the
CONTAINS labelled n.  The rename also keeps clear of DuckDB's own contains().

The query language covered (case-insensitive throughout):

    word  two words           a word; consecutive words are a phrase
    a AND b   a & b           both                    (score: the lower)
    a OR b    a | b           either                  (score: the higher)
    a ACCUM b a , b           either, scores added
    a NOT b   a ~ b           a, but not where b is
    a MINUS b a - b           a, its score less b's
    a EQUIV b a = b           either, as one term
    a NEAR b  a ; b           both, within 100 words
    NEAR((a, b, c), 10[, TRUE])   all within 10 words (TRUE: in that order)
    ( ... )                   grouping
    %  _                      wildcards: any run of characters / one character
    $word                     stem: forms finds form, forming, formed
    ?word                     fuzzy: one or two letters different
    !word                     soundex
    ABOUT(text)               the words of text, any of them
    {text}                    text taken literally, operators and all

Not covered, and refused with Oracle's own parser error rather than silently
matching something else: WITHIN (sections), weights / thresholds (* > :),
the thesaurus operators (SYN, BT, NT, ...), SQE, and the theme index ABOUT
builds in Oracle (here ABOUT is a plain word search).

Scores follow Oracle's shape, not its numbers: more occurrences score higher,
1 to 100, so ORDER BY SCORE(n) DESC ranks as it does on Oracle.  There is no
text index: each row's text is read as the query runs.  CREATE INDEX ...
INDEXTYPE IS CTXSYS.CONTEXT is accepted (a plain index on SQLite and DuckDB, a
GIN full-text index on Postgres), and CTX_DDL's procedures are accepted and do
nothing, so an application's setup scripts run.
"""
import re

from .errors import PlsqlError

# ---------------------------------------------------------------------------
# The query language
# ---------------------------------------------------------------------------

_KEYWORDS = {"AND", "OR", "NOT", "ACCUM", "MINUS", "EQUIV", "NEAR", "ABOUT", "WITHIN",
             "SYN", "BT", "NT", "BTG", "NTG", "BTP", "NTP", "BTI", "NTI", "RT", "TT",
             "PT", "TR", "TRSYN", "SQE", "FUZZY"}
_UNSUPPORTED = {"WITHIN": "WITHIN (sections)", "SQE": "SQE (stored query expressions)",
                "FUZZY": "FUZZY(); use ?word"}
_THESAURUS = {"SYN", "BT", "NT", "BTG", "NTG", "BTP", "NTP", "BTI", "NTI", "RT", "TT",
              "PT", "TR", "TRSYN"}
_SINGLE = "()&|~,-=;"
_WORD = re.compile(r"[^\W_]+")


class TextQueryError(PlsqlError):
    """ORA-29902 / DRG-50901, as Oracle reports a query it cannot parse."""

    def __init__(self, message, column=None):
        where = " on line 1, column %d" % column if column else ""
        super().__init__(-29902, "error in executing ODCIIndexStart() routine\n"
                                 "DRG-50901: text query parser syntax error%s: %s" % (where, message))


def _tokens(query):
    """(kind, value, column) -- kinds: op, word, num, braces."""
    out, i, n = [], 0, len(query)
    while i < n:
        c = query[i]
        if c.isspace():
            i += 1
            continue
        if c == "{":
            end = query.find("}", i + 1)
            if end < 0:
                raise TextQueryError("{ is not closed", i + 1)
            out.append(("braces", query[i + 1:end], i + 1))
            i = end + 1
            continue
        if c in _SINGLE:
            out.append(("op", c, i + 1))
            i += 1
            continue
        if c in "*>:":
            raise TextQueryError("weights and thresholds (%s) are not supported" % c, i + 1)
        start = i
        while i < n and not query[i].isspace() and query[i] not in _SINGLE + "{*>:":
            i += 1
        text = query[start:i].strip('"')
        if not text:
            continue
        if re.fullmatch(r"\d+", text):
            out.append(("num", text, start + 1))
        elif text.upper() in _KEYWORDS:
            out.append(("op", text.upper(), start + 1))
        else:
            out.append(("word", text, start + 1))
    return out


class _Parser:
    def __init__(self, query):
        self.query = query
        self.tokens = _tokens(query)
        self.at = 0

    def peek(self, offset=0):
        k = self.at + offset
        return self.tokens[k] if k < len(self.tokens) else (None, None, len(self.query) + 1)

    def take(self):
        token = self.peek()
        self.at += 1
        return token

    def expect(self, value):
        kind, got, column = self.take()
        if got != value:
            raise TextQueryError("expected %s" % value, column)

    def parse(self):
        if not self.tokens:
            raise TextQueryError("the query is empty", 1)
        node = self.accum()
        kind, value, column = self.peek()
        if kind is not None:
            if kind == "op" and value in _UNSUPPORTED:
                raise TextQueryError("%s is not supported" % _UNSUPPORTED[value], column)
            raise TextQueryError("unexpected %s" % value, column)
        return node

    def _binary(self, operand, operators, name_of):
        node = operand()
        while self.peek()[0] == "op" and self.peek()[1] in operators:
            op = name_of[self.take()[1]]
            node = (op, node, operand())
        return node

    def accum(self):
        return self._binary(self.or_, {",", "ACCUM"}, {",": "ACCUM", "ACCUM": "ACCUM"})

    def or_(self):
        return self._binary(self.and_, {"|", "OR"}, {"|": "OR", "OR": "OR"})

    def and_(self):
        return self._binary(self.not_, {"&", "AND"}, {"&": "AND", "AND": "AND"})

    def not_(self):
        return self._binary(self.near, {"~", "NOT", "-", "MINUS"},
                            {"~": "NOT", "NOT": "NOT", "-": "MINUS", "MINUS": "MINUS"})

    def near(self):
        node = self.equiv()
        while self.peek()[0] == "op" and (self.peek()[1] == ";" or
                                         (self.peek()[1] == "NEAR" and self.peek(1)[1] != "(")):
            self.take()
            node = ("NEAR", [node, self.equiv()], 100, False)
        return node

    def equiv(self):
        return self._binary(self.primary, {"=", "EQUIV"}, {"=": "EQUIV", "EQUIV": "EQUIV"})

    def primary(self):
        kind, value, column = self.peek()
        if kind is None:
            raise TextQueryError("the query ends where a term is expected", column)
        if kind == "op" and value == "(":
            self.take()
            node = self.accum()
            self.expect(")")
            return node
        if kind == "op" and value == "NEAR":
            return self.near_function()
        if kind == "op" and value == "ABOUT":
            self.take()
            self.expect("(")
            words = []
            while self.peek()[0] in ("word", "num", "braces"):
                words.extend(_words_of(self.take()[1]))
            self.expect(")")
            if not words:
                raise TextQueryError("ABOUT needs some text", column)
            node = ("TERM", [words[0]])
            for word in words[1:]:
                node = ("OR", node, ("TERM", [word]))
            return node
        if kind == "op" and value in _UNSUPPORTED:
            raise TextQueryError("%s is not supported" % _UNSUPPORTED[value], column)
        if kind == "op" and value in _THESAURUS:
            raise TextQueryError("the thesaurus operator %s is not supported" % value, column)
        if kind in ("word", "num", "braces"):
            words = []
            while self.peek()[0] in ("word", "num", "braces"):
                words.extend(_words_of(self.take()[1]))
            if not words:
                raise TextQueryError("a term has no letters or digits", column)
            return ("TERM", words)
        raise TextQueryError("unexpected %s" % value, column)

    def near_function(self):
        """NEAR((a, b, c), max_span[, TRUE|FALSE])."""
        column = self.take()[2]
        self.expect("(")
        self.expect("(")
        terms = [self.equiv()]
        while self.peek()[1] == ",":
            self.take()
            terms.append(self.equiv())
        self.expect(")")
        span, ordered = 100, False
        if self.peek()[1] == ",":
            self.take()
            kind, value, col = self.take()
            if kind != "num":
                raise TextQueryError("NEAR's distance must be a number", col)
            span = int(value)
            if self.peek()[1] == ",":
                self.take()
                flag = self.take()[1] or ""
                ordered = str(flag).upper() == "TRUE"
        self.expect(")")
        if len(terms) < 2:
            raise TextQueryError("NEAR needs two or more terms", column)
        return ("NEAR", terms, span, ordered)


def _words_of(text):
    """A query word -> the document words it stands for: 'PL/SQL' is the phrase
    pl sql, as the lexer splits the text; % and _ stay, as wildcards; a leading
    $ ? ! marks the first word as stem / fuzzy / soundex."""
    mode = ""
    text = text.strip()
    if text[:1] in "$?!":
        mode, text = text[0], text[1:]
    words = [w.lower() for w in re.findall(r"[^\W_]+|[%_]+", text)]
    joined, current = [], ""
    for piece in words:
        if re.fullmatch(r"[%_]+", piece) or (current and re.fullmatch(r"[%_]+", current[-1:])):
            current += piece
        else:
            if current:
                joined.append(current)
            current = piece
    if current:
        joined.append(current)
    if joined and mode:
        joined[0] = mode + joined[0]
    return joined


def parse(query):
    """The parsed query; TextQueryError when Oracle Text would refuse it."""
    if query is None:
        raise TextQueryError("the query is NULL", 1)
    return _Parser(str(query)).parse()


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

_SUFFIXES = ("ational", "ization", "fulness", "ousness", "iveness", "ations", "ation",
             "ments", "ment", "ings", "ing", "edly", "ed", "ies", "es", "ers", "er",
             "ly", "s")


def _stem(word):
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[:-len(suffix)]
            break
    if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "aeiouls":
        word = word[:-1]            # running -> runn -> run
    return word


def _distance(a, b, limit):
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1,
                               previous[j - 1] + (ca != cb)))
        if min(current) > limit:
            return limit + 1
        previous = current
    return previous[-1]


def _soundex(word):
    codes = {**dict.fromkeys("bfpv", "1"), **dict.fromkeys("cgjkqsxz", "2"),
             **dict.fromkeys("dt", "3"), "l": "4", **dict.fromkeys("mn", "5"), "r": "6"}
    word = re.sub(r"[^a-z]", "", word.lower())
    if not word:
        return ""
    out, last = word[0].upper(), codes.get(word[0])
    for ch in word[1:]:
        code = codes.get(ch)
        if code and code != last:
            out += code
        if ch not in "hw":
            last = code
    return (out + "000")[:4]


def _matcher(word):
    if word[:1] == "$":
        stem = _stem(word[1:])
        return lambda w: _stem(w) == stem
    if word[:1] == "?":
        target = word[1:]
        limit = 1 if len(target) <= 5 else 2
        return lambda w: _distance(w, target, limit) <= limit
    if word[:1] == "!":
        code = _soundex(word[1:])
        return lambda w: _soundex(w) == code
    if "%" in word or "_" in word:
        pattern = re.compile("".join(".*" if c == "%" else "." if c == "_" else re.escape(c)
                                     for c in word) + r"\Z")
        return lambda w: pattern.match(w) is not None
    return lambda w: w == word


def _score_of(count):
    return 0 if count <= 0 else min(100, 20 * count)


def _positions(node, words, cache):
    """Start positions of a TERM / EQUIV in the document's words (for NEAR)."""
    if node[0] == "TERM":
        key = tuple(node[1])
        if key not in cache:
            matchers = [_matcher(w) for w in node[1]]
            k = len(matchers)
            cache[key] = [i for i in range(len(words) - k + 1)
                          if all(m(words[i + j]) for j, m in enumerate(matchers))]
        return cache[key]
    if node[0] == "EQUIV":
        return sorted(set(_positions(node[1], words, cache)) | set(_positions(node[2], words, cache)))
    if node[0] == "NEAR":
        return [start for start, _ in _clumps(node, words, cache)]
    raise TextQueryError("NEAR takes words and phrases")


def _clumps(node, words, cache):
    _, terms, span, ordered = node
    lists = [_positions(t, words, cache) for t in terms]
    if not all(lists):
        return []
    found = []
    for first in lists[0]:
        chosen, ok = [first], True
        for others in lists[1:]:
            if ordered:
                after = [p for p in others if p > chosen[-1]]
                if not after:
                    ok = False
                    break
                chosen.append(after[0])
            else:
                chosen.append(min(others, key=lambda p: abs(p - first)))
        if ok and max(chosen) - min(chosen) <= span:
            found.append((min(chosen), max(chosen)))
    return found


def _evaluate(node, words, cache):
    op = node[0]
    if op in ("TERM", "EQUIV"):
        return _score_of(len(_positions(node, words, cache)))
    if op == "NEAR":
        return _score_of(len(_clumps(node, words, cache)))
    left = _evaluate(node[1], words, cache)
    right = _evaluate(node[2], words, cache)
    if op == "AND":
        return min(left, right)
    if op == "OR":
        return max(left, right)
    if op == "ACCUM":
        return min(100, left + right)
    if op == "NOT":
        return left if right == 0 else 0
    if op == "MINUS":
        return max(0, left - right) if left else 0
    raise TextQueryError("unknown operator %s" % op)


_PARSED = {}


def contains(document, query):
    """The score of query against document: 0 for no match, else 1-100."""
    if document is None or query is None:
        return 0
    if isinstance(document, (bytes, bytearray)):
        document = bytes(document).decode("utf-8", "replace")
    tree = _PARSED.get(query)
    if tree is None:
        tree = _PARSED[query] = parse(query)
        if len(_PARSED) > 500:
            _PARSED.clear()
    words = [w.lower() for w in _WORD.findall(str(document))]
    return _evaluate(tree, words, {})


# ---------------------------------------------------------------------------
# Rewriting the SQL
# ---------------------------------------------------------------------------

_CALL = re.compile(r"(?<![\w$#.\"])(CONTAINS|SCORE)\s*\(", re.IGNORECASE)
_TEXT_INDEX = re.compile(
    r"^\s*CREATE\s+INDEX\s+(?P<name>[\w$#.\"]+)\s+ON\s+(?P<table>[\w$#.\"]+)\s*"
    r"\(\s*(?P<column>[\w$#\"]+)\s*\)\s*INDEXTYPE\s+IS\s+(?:CTXSYS\s*\.\s*)?"
    r"(?:CONTEXT|CTXCAT|CTXRULE|CTXXPATH)\b(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)


def _code_mask(sql):
    """True for each character outside string literals and comments."""
    mask, i, n = [True] * len(sql), 0, len(sql)
    while i < n:
        if sql[i] == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'" and j + 1 < n and sql[j + 1] == "'":
                    j += 2
                    continue
                if sql[j] == "'":
                    break
                j += 1
            for k in range(i, min(j + 1, n)):
                mask[k] = False
            i = j + 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                mask[k] = False
            i = j
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                mask[k] = False
            i = j
        else:
            i += 1
    return mask


def _arguments(sql, mask, open_at):
    """The top-level arguments of the call whose ( is at open_at, and the index
    of its closing )."""
    depth, start, args = 0, open_at + 1, []
    for i in range(open_at, len(sql)):
        if not mask[i]:
            continue
        if sql[i] == "(":
            depth += 1
        elif sql[i] == ")":
            depth -= 1
            if depth == 0:
                args.append(sql[start:i].strip())
                return args, i
        elif sql[i] == "," and depth == 1:
            args.append(sql[start:i].strip())
            start = i + 1
    return None, None


def _literal(text):
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1].replace("''", "'")
    return None


def rewrite_contains(sql):
    """CONTAINS(col, q[, label]) -> SQLINGPL_CONTAINS(col, q); SCORE(label) -> the
    same call as that CONTAINS (0 when there is none).  A literal query that
    Oracle Text would refuse raises its parser error here."""
    if "CONTAINS" not in sql.upper():
        return sql
    mask = _code_mask(sql)
    calls = []
    for match in _CALL.finditer(sql):
        if not mask[match.start()]:
            continue
        args, close = _arguments(sql, mask, match.end() - 1)
        if args is None:
            continue
        calls.append((match.start(), close + 1, match.group(1).upper(), args))
    if not any(c[2] == "CONTAINS" for c in calls):
        return sql
    labelled = {}
    for start, end, name, args in calls:
        if name == "CONTAINS" and len(args) in (2, 3):
            query = _literal(args[1])
            if query is not None:
                parse(query)
            if len(args) == 3:
                labelled[args[2].strip()] = "SQLINGPL_CONTAINS(%s, %s)" % (args[0], args[1])
    out, last = [], 0
    for start, end, name, args in calls:
        if start < last:
            continue                    # inside a call already rewritten
        if name == "CONTAINS" and len(args) in (2, 3):
            # Arguments may hold CONTAINS / SCORE themselves (rare): rewrite them too.
            inner = [rewrite_contains(a) for a in args[:2]]
            replacement = "SQLINGPL_CONTAINS(%s, %s)" % (inner[0], inner[1])
        elif name == "SCORE" and len(args) == 1 and re.fullmatch(r"\d+", args[0].strip()):
            replacement = labelled.get(args[0].strip(), "0")
        else:
            continue
        out.append(sql[last:start])
        out.append(replacement)
        last = end
    out.append(sql[last:])
    return "".join(out)


def rewrite_text_index(sql, backend):
    """CREATE INDEX ... INDEXTYPE IS CTXSYS.CONTEXT [PARAMETERS ('...')] -> an index
    the engine can build: GIN full-text on Postgres, a plain one elsewhere."""
    match = _TEXT_INDEX.match(sql)
    if not match:
        return sql
    rest = match.group("rest").strip().rstrip(";").strip()
    if rest and not re.fullmatch(r"(?is)PARAMETERS\s*\(\s*'(?:[^']|'')*'\s*\)(\s*PARALLEL\s*\d*)?", rest):
        return sql
    name, table, column = match.group("name"), match.group("table"), match.group("column")
    if backend in ("postgres", "pglite"):
        return ("CREATE INDEX %s ON %s USING gin (to_tsvector('simple', "
                "regexp_replace(coalesce(%s::text, ''), '[^[:alnum:]]+', ' ', 'g')))" % (
            name, table, column))
    return "CREATE INDEX %s ON %s (%s)" % (name, table, column)


# PL/pgSQL for Postgres (installed by PostgresAdapter._install_functions as
# sqlingpl_contains(doc text, q text) -> integer): the query translated to a
# tsquery over the 'simple' dictionary -- no stemming or stop words, as Oracle's
# default lexer -- and scored by ts_rank.  Coarser than the Python matcher: %
# only as a trailing wildcard, NEAR read as AND, $ ? ! ignored.
POSTGRES_BODY = r"""
DECLARE
  tok text; out text := ''; prev_operand boolean := false; part text; parts text[];
  tsq tsquery; rank real;
BEGIN
  IF doc IS NULL OR q IS NULL THEN RETURN 0; END IF;
  FOR tok IN SELECT m[1] FROM regexp_matches(lower(regexp_replace(q, '[{}]', ' ', 'g')),
      '(\(|\)|&|\||~|,|-|=|;|[^\s()&|~,=;-]+)', 'g') AS m LOOP
    IF tok IN ('&', 'and') THEN out := out || ' & '; prev_operand := false;
    ELSIF tok IN ('|', 'or', ',', 'accum', '=', 'equiv') THEN out := out || ' | '; prev_operand := false;
    ELSIF tok IN ('~', 'not', '-', 'minus') THEN out := out || ' & !'; prev_operand := false;
    ELSIF tok IN (';', 'near') THEN out := out || ' & '; prev_operand := false;
    ELSIF tok = '(' THEN
      IF prev_operand THEN out := out || ' <-> '; END IF;
      out := out || '('; prev_operand := false;
    ELSIF tok = ')' THEN out := out || ')'; prev_operand := true;
    ELSE
      parts := regexp_split_to_array(regexp_replace(tok, '^[$?!]', ''), '[^[:alnum:]%_]+');
      FOREACH part IN ARRAY parts LOOP
        CONTINUE WHEN part = '' OR part ~ '^[%_]+$';
        IF prev_operand THEN out := out || ' <-> '; END IF;
        IF part ~ '%$' THEN
          out := out || regexp_replace(regexp_replace(part, '[%_]', '', 'g'), '$', ':*');
        ELSE
          out := out || regexp_replace(part, '[%_]', '', 'g');
        END IF;
        prev_operand := true;
      END LOOP;
    END IF;
  END LOOP;
  BEGIN
    tsq := to_tsquery('simple', out);
  EXCEPTION WHEN OTHERS THEN
    RAISE EXCEPTION 'DRG-50901: text query parser syntax error: %', q;
  END;
  -- Words as Oracle's lexer splits them: Postgres's own parser keeps PL/SQL and
  -- htp.p whole (a path, a host name), so punctuation becomes space first.
  doc := regexp_replace(doc, '[^[:alnum:]]+', ' ', 'g');
  IF NOT (to_tsvector('simple', doc) @@ tsq) THEN RETURN 0; END IF;
  rank := ts_rank(to_tsvector('simple', doc), tsq);
  RETURN greatest(1, least(100, round(rank * 1000)::integer));
END
"""
