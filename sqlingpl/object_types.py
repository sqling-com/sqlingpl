"""Schema-level object types: the part of them that can be honoured here.

``CREATE TYPE addr_t AS OBJECT (street VARCHAR2(40), city VARCHAR2(20))`` is
recorded rather than compiled -- nothing here can hold an object value, and
that is said plainly when the type is created.  What that left failing was
the table built on one:

    CREATE TABLE addresses OF addr_t OID '8A9B1C2D3E4F5061728394A5B6C7D8E9'

which is how an export script writes an object table, and which no engine
underneath parses at all -- it stops at ``OF``.

A table of an object type is expanded into the plain table its attributes
describe:

    CREATE TABLE addresses ("STREET" VARCHAR2(40), "CITY" VARCHAR2(20))

The rows are then ordinary columns rather than object instances.  That is the
same trade the rest of the type support makes, and it is the one that lets a
schema script run: a table whose columns are right is useful, and a statement
that stops the script is not.

Two things about the original are deliberately dropped, because they describe
storage rather than meaning: ``OID`` fixes the type's identifier so two
databases can share object references, and ``OIDINDEX`` names the index over
it.  Neither has anything to index here -- there are no object identifiers --
and both are reported rather than passed over in silence.
"""

import re

from .errors import PlsqlError


# CREATE TABLE <name> OF <type> ... -- the whole shape, so the tail can be
# looked at rather than assumed.
OBJECT_TABLE = re.compile(
    r"^\s*CREATE\s+(?:GLOBAL\s+TEMPORARY\s+)?TABLE\s+"
    r"(?P<name>(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)"
    r"(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$#]*))?)\s+"
    r"OF\s+(?P<type>(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)"
    r"(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$#]*))?)"
    r"(?P<tail>.*)$", re.I | re.S)

# CREATE TYPE ... AS OBJECT ( ... ) -- the attribute list is what is wanted.
_OBJECT_BODY = re.compile(
    r"\b(?:AS|IS)\s+OBJECT\s*\((?P<attrs>.*)\)\s*(?:NOT\s+)?(?:FINAL|INSTANTIABLE|;)?\s*$",
    re.I | re.S)

# One attribute: a name and the rest of its declaration.
_ATTRIBUTE = re.compile(
    r"^\s*(?P<name>\"[^\"]+\"|[A-Za-z_][\w$#]*)\s+(?P<type>.+?)\s*$", re.S)

# What may follow the type name and is not a column list.
_STORAGE_TAIL = re.compile(
    r"\b(?:OID\b|OIDINDEX\b|OBJECT\s+IDENTIFIER\b|TABLESPACE\b|PCTFREE\b"
    r"|PCTUSED\b|INITRANS\b|MAXTRANS\b|STORAGE\b|LOGGING\b|NOLOGGING\b"
    r"|NESTED\s+TABLE\b|LOB\b|ORGANIZATION\b|MONITORING\b|CACHE\b|NOCACHE\b)",
    re.I)


# Oracle Spatial's types, which a schema's script uses and never creates: a
# geometry is its type, SRID, point and two number arrays (the arrays as JSON).
BUILTIN_TYPES = {
    "SDO_GEOMETRY": "CREATE TYPE SDO_GEOMETRY AS OBJECT (SDO_GTYPE NUMBER, SDO_SRID NUMBER,"
                    " SDO_POINT SDO_POINT_TYPE, SDO_ELEM_INFO SDO_ELEM_INFO_ARRAY,"
                    " SDO_ORDINATES SDO_ORDINATE_ARRAY)",
    "SDO_POINT_TYPE": "CREATE TYPE SDO_POINT_TYPE AS OBJECT (X NUMBER, Y NUMBER, Z NUMBER)",
    "SDO_ELEM_INFO_ARRAY": "CREATE TYPE SDO_ELEM_INFO_ARRAY AS VARRAY(1048576) OF NUMBER",
    "SDO_ORDINATE_ARRAY": "CREATE TYPE SDO_ORDINATE_ARRAY AS VARRAY(1048576) OF NUMBER",
}


def builtin_source(name):
    """The source of one of the types above (MDSYS.SDO_GEOMETRY or bare), or None."""
    key = str(name).upper().replace('"', "").strip()
    if key.startswith("MDSYS."):
        key = key[6:]
    return BUILTIN_TYPES.get(key)


def _split_top_level(text):
    """A comma-separated list, split on its own commas.

    An attribute's type can carry commas of its own -- NUMBER(10,2) -- and a
    value list has them inside its strings ('Southlake, Texas'), so depth and
    quotes decide, not the comma.
    """
    parts, depth, piece, quote = [], 0, [], None
    for char in text:
        if quote:
            if char == quote:
                quote = None                 # a doubled '' closes and reopens: the same result
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append("".join(piece))
            piece = []
            continue
        piece.append(char)
    parts.append("".join(piece))
    return [p.strip() for p in parts if p.strip()]


def attributes(source):
    """The attributes of an object type, or None if it is not one.

    A collection type -- ``AS TABLE OF`` / ``AS VARRAY`` -- has no attribute
    list and no table shape to expand into, so None is the answer for those
    as much as for a name that was never a type at all.
    """
    if not source:
        return None
    match = _OBJECT_BODY.search(source)
    if not match:
        return None
    found = []
    for piece in _split_top_level(match.group("attrs")):
        # A method on the type is not an attribute and has no column.
        # Also skip ``PRAGMA`` -- an Oracle method-level directive, often
        # ``pragma restrict_references(...)``, split out by the top-level
        # comma walker and otherwise read as an attribute named ``pragma``
        # which then takes the pragma call text as its type.
        if re.match(r"\s*(?:MEMBER|STATIC|MAP|ORDER|CONSTRUCTOR"
                    r"|FINAL|NOT|OVERRIDING|PRAGMA)\b",
                    piece, re.I):
            continue
        attribute = _ATTRIBUTE.match(piece)
        if attribute is None:
            return None
        found.append((attribute.group("name").strip('"').upper(),
                      " ".join(attribute.group("type").split())))
    return found or None


def expand(sql, source_of):
    """`(sql, note)` -- an object table as the plain table it describes.

    `source_of` is asked for a type's recorded source; returns None for a
    name it has never seen. Anything this cannot expand with confidence is
    handed back untouched, so it fails where it did before rather than
    becoming a table with the wrong shape.
    """
    match = OBJECT_TABLE.match(sql)
    if not match:
        return sql, None

    # Oracle exports qualify the type name: ``OF "OWNER"."TYPE_NAME"``.
    # The naive ``.strip('"')`` leaves the inner ``"."`` sitting in
    # the middle (``OWNER"."TYPE_NAME``) so the catalog miss is
    # inevitable.  Split on dot *before* stripping, then rejoin, so
    # both ``"OWNER"."T"`` and bare ``T`` resolve.  Case-folded to
    # match how the catalog stores unquoted identifiers.
    type_name = ".".join(part.strip().strip('"').upper()
                         for part in match.group("type").split("."))
    attrs = attributes(source_of(type_name))
    if attrs is None:
        # Either no such type, or one with no attribute list. Left alone: an
        # invented shape is worse than the error the engine already gives.
        return sql, None

    tail = match.group("tail").strip().rstrip(";").strip()
    dropped = []
    constraints = ""
    if tail.startswith("("):
        # A constraint list belongs to the table and is carried over; what
        # follows it is storage.
        depth = 0
        for index, char in enumerate(tail):
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    constraints = tail[1:index].strip()
                    tail = tail[index + 1:].strip()
                    break
    for word in _STORAGE_TAIL.finditer(tail):
        name = " ".join(word.group(0).upper().split())
        if name not in dropped:
            dropped.append(name)

    # ``REF <type>`` -- a 128-bit object identifier pointing at a row
    # of that type -- has no composite equivalent; the target engines
    # take a plain scalar.  Rewrite each ``REF x`` attribute to
    # ``VARCHAR2(64)`` here, before ``flatten_columns`` runs over the
    # resulting SQL (it would otherwise see ``MGR ref o_emp_type``
    # and try to resolve ``ref`` as a type name).  Attributes whose
    # type is itself a user-defined object type are left literal --
    # the downstream ``flatten_columns`` pass picks them up and
    # unpacks them (and also records the INSERT-rewrite mapping that
    # ``_expand_object_insert`` needs).
    columns = []
    for name, kind in attrs:
        ref_match = _REF_TYPE.match(kind or "")
        columns.append((name, "clob" if ref_match else kind))
    column_lines = ['  "%s" %s' % (name, kind) for name, kind in columns]
    if constraints:
        column_lines.append("  " + constraints)
    statement = "CREATE TABLE %s (\n%s\n)" % (match.group("name"),
                                              ",\n".join(column_lines))
    note = ("Table %s built from the attributes of type %s: %s."
            % (match.group("name").upper(), type_name.upper(),
               ", ".join(name for name, _ in attrs)))
    if dropped:
        note += " %s ignored -- there are no object identifiers here." \
                % ", ".join(dropped)
    return statement, note


_REF_TYPE = re.compile(r"^\s*REF\s+(?P<target>[A-Za-z_][\w$#]*)\s*$", re.I)


_COLLECTION_BODY = re.compile(
    r"\b(?:AS|IS)\s+(?:(?P<varray>VARRAY|VARYING\s+ARRAY)\s*\(\s*(?P<limit>\d+)\s*\)"
    r"|(?P<nt>TABLE))\s+OF\s+(?P<element>[A-Za-z_][\w$#]*(?:\s*\(\s*\d+(?:\s*,\s*\d+)?\s*\))?)",
    re.I)


def collection_shape(source):
    """Parse a CREATE TYPE source as a collection, or None.

    Returns ``{'kind': 'TABLE'|'VARRAY', 'element': 'VARCHAR2(40)' | ...,
    'limit': N or None}``, or None when the source isn't a VARRAY /
    nested-table declaration.
    """
    if not source:
        return None
    match = _COLLECTION_BODY.search(source)
    if not match:
        return None
    kind = "VARRAY" if match.group("varray") else "TABLE"
    limit = int(match.group("limit")) if match.group("limit") else None
    return {"kind": kind, "element": match.group("element").strip(),
            "limit": limit}


def refuse(name):
    """The error for a schema-level type used where a value is needed.

    The same thing CREATE TYPE says on the way in, raised at the line that
    tries to use it rather than two errors further on: reading an attribute
    gave ORA-06530 and the constructor gave "must be declared", neither of
    which mentions that schema-level object types are not supported.
    """
    return PlsqlError(
        -6550,
        "type '%s' is a schema-level type, which cannot hold a value here"
        % str(name).upper())


# A CREATE TABLE's column list, and the words that start a table constraint
# rather than a column.
_CREATE_TABLE = re.compile(
    r"^\s*CREATE\s+(?:GLOBAL\s+TEMPORARY\s+)?TABLE\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$#]*))?"
    r"\s*\((?P<body>.*)\)", re.I | re.S)
_CONSTRAINT_WORD = re.compile(
    r"^\s*(?:CONSTRAINT|PRIMARY|UNIQUE|FOREIGN|CHECK|KEY)\b", re.I)


_CREATE_TABLE_WHOLE = re.compile(
    r"^(?P<head>\s*CREATE\s+(?:GLOBAL\s+TEMPORARY\s+)?TABLE\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?P<table>(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)"
    r"(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$#]*))?)"
    r"\s*)\((?P<body>.*)\)(?P<tail>[^)]*)$", re.I | re.S)


def _type_name(kind):
    """``"OWNER"."ADDR_T"`` / ``addr_t`` / ``VARCHAR2(10)`` -> the name a type
    is recorded under (the last part, unquoted, in capitals unless quoted)."""
    last = kind.split("(")[0].strip().split(".")[-1].strip()
    return last[1:-1] if last.startswith('"') and last.endswith('"') else last.upper()


def _leaves(tree, attr_types, prefix):
    """The flat columns an object's shape becomes: (column suffix, type)."""
    out = []
    for (attr, sub), (_name, attr_type) in zip(tree[2], attr_types):
        name = prefix + attr
        if sub is None:
            out.append((name, attr_type))
        elif sub[0] == "collection":
            out.append((name, "CLOB"))
        else:
            out.extend(_leaves(sub, attr_types_of(sub), name + "_"))
    return out


def attr_types_of(tree):
    return tree[3] if len(tree) > 3 else []


def _with_types(kind, source_of, seen=()):
    """shape() with each object's attribute types kept alongside (index 3)."""
    name = _type_name(kind)
    source = source_of(name) if name not in seen else None
    if source is None:
        return None
    attrs = attributes(source)
    if attrs is None:
        return ("collection", name) if collection_shape(source) else None
    return ("object", name, [(attr, _with_types(attr_type, source_of, seen + (name,)))
                             for attr, attr_type in attrs], list(attrs))


_SYS_XMLTYPE = re.compile(r'^(?:"?SYS"?\s*\.\s*)?"?XMLTYPE"?$', re.I)


def flatten_columns(sql, source_of):
    """Expand each column of an object type into its attribute columns.

    ``CREATE TABLE t (id NUMBER, addr addr_t)`` becomes
    ``CREATE TABLE t (id NUMBER, addr_street VARCHAR2(40),
    addr_city VARCHAR2(20), addr_zip NUMBER(5))`` so the row carries
    the attributes directly rather than one opaque CLOB.  An attribute of
    an object type is flattened in turn (``p_addr_street``); a column or
    attribute of a collection type (VARRAY, nested table) is a CLOB that
    holds the collection as JSON.

    Returns ``(sql, info)`` where ``info`` is a dict shaped
    ``{'logical_columns': ['ID', 'ADDR', ...],``
    ``'attrs': {'ADDR': [('STREET', 'VARCHAR2(40)'), ...]},``
    ``'shapes': {'ADDR': <shape>}, 'collections': {'TAGS': 'TAGS_T'}}``.
    ``logical_columns`` is the pre-flatten column list -- INSERT
    rewriting needs it to resolve a positional VALUES list against
    the physical table.  ``attrs`` carries the attribute list per
    object column, so each constructor call can be unpacked.  Returns
    ``(sql, {})`` when nothing qualifies.
    """
    text = sql.rstrip().rstrip(";")
    match = _CREATE_TABLE_WHOLE.match(text)
    if not match:
        return sql, {}
    # the column list is the first group's balanced parens: the tail after
    # it may hold parens of its own (STORAGE (...), NESTED TABLE ... (...))
    opened = match.start("body") - 1
    body, after = _balanced_parens(text, opened)
    if body is None:
        return sql, {}
    tail = text[after:]

    pieces = _split_top_level(body)
    out_pieces = []
    attrs_map, shapes, collections = {}, {}, {}
    logical_columns = []
    changed = False
    for piece in pieces:
        if _CONSTRAINT_WORD.match(piece):
            out_pieces.append(piece)
            continue
        words = piece.split(None, 2)
        if len(words) < 2:
            out_pieces.append(piece)
            continue
        col_name = words[0].strip('"').upper()
        kind = words[1].split("(")[0].strip()
        rest = " ".join(words[2:]) if len(words) > 2 else ""
        if kind.upper() == "REF":
            # a REF: what it points at, as text (REF(t) gives a row's identity)
            out_pieces.append('"%s" VARCHAR2(64)' % col_name)
            logical_columns.append(col_name)
            changed = True
            continue
        if _SYS_XMLTYPE.match(kind):
            out_pieces.append('"%s" XMLTYPE %s' % (col_name, rest) if rest else '"%s" XMLTYPE' % col_name)
            logical_columns.append(col_name)
            changed = True
            continue
        tree = _with_types(kind, source_of)
        if tree is None:
            out_pieces.append(piece)
            logical_columns.append(col_name)
            continue
        if tree[0] == "collection":
            # a VARRAY or a nested TABLE OF: the column holds it as JSON text
            trailer = " NOT NULL" if "NOT NULL" in rest.upper() else ""
            out_pieces.append('"%s" CLOB%s' % (col_name, trailer))
            logical_columns.append(col_name)
            collections[col_name] = tree[1]
            changed = True
            continue
        # Carry any trailing clauses (NOT NULL etc.) onto every flattened
        # column -- an object column marked NOT NULL means each attribute
        # is too, which is the only honest translation.
        trailer = ""
        rest_upper = rest.upper()
        for key in ("NOT NULL", "NULL"):
            if key in rest_upper:
                trailer = " NOT NULL" if key == "NOT NULL" else ""
                break
        for suffix, attr_type in _leaves(tree, attr_types_of(tree), ""):
            out_pieces.append('"%s_%s" %s%s' % (col_name, suffix, attr_type, trailer))
        attrs_map[col_name] = list(attr_types_of(tree))
        shapes[col_name] = tree
        logical_columns.append(col_name)
        changed = True

    if not changed:
        return sql, {}

    new_body = ",\n  ".join(out_pieces)
    new_sql = "%s(\n  %s\n)%s" % (match.group("head"), new_body, tail)
    return new_sql, {"logical_columns": logical_columns, "attrs": attrs_map,
                     "shapes": shapes, "collections": collections}


_INSERT_HEAD = re.compile(
    r"^\s*INSERT\s+INTO\s+"
    r"(?P<table>(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)"
    r"(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$#]*))?)"
    r"\s*(?P<rest>.*)$", re.I | re.S)


def _balanced_parens(text, start):
    """Return the ``[start:end]`` body and ``end`` after the paren at ``start``.

    Walks char by char, honouring single-quoted strings and nested parens.
    Returns ``(body, end_exclusive)`` where ``body`` is the inside of the
    outermost parens, excluding both.  ``start`` must point at ``(``.
    """
    assert text[start] == "("
    depth = 1
    i = start + 1
    n = len(text)
    in_string = False
    while i < n:
        c = text[i]
        if in_string:
            if c == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_string = False
        elif c == "'":
            in_string = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start + 1:i], i + 1
        i += 1
    return None, len(text)


class Json:
    """A collection value as the engine's own JSON: an array of its elements
    (an object element as an object of its attributes).  SQLite and Postgres
    take only so many arguments to a call (127; 100), so a long array is
    built in parts."""

    def __init__(self, dialect, source_of):
        self.dialect, self.source_of = dialect, source_of

    def array(self, items):
        if self.dialect == "postgres":
            if not items:
                return "jsonb_build_array()"
            parts = ["jsonb_build_array(%s)" % ", ".join(items[k:k + 90]) for k in range(0, len(items), 90)]
            return parts[0] if len(parts) == 1 else "(%s)" % " || ".join(parts)
        if self.dialect == "mariadb":
            parts = ["JSON_ARRAY(%s)" % ", ".join(items[k:k + 100]) for k in range(0, max(len(items), 1), 100)]
            return parts[0] if len(parts) == 1 else "JSON_MERGE_PRESERVE(%s)" % ", ".join(parts)
        if self.dialect == "duckdb" or len(items) <= 100:
            return "json_array(%s)" % ", ".join(items)
        out = "json_array(%s)" % ", ".join(items[:100])
        for k in range(100, len(items), 60):
            out = "json_insert(%s, %s)" % (out, ", ".join("'$[#]', " + x for x in items[k:k + 60]))
        return out

    def object(self, pairs):
        args = ", ".join("'%s', %s" % (k, v) for k, v in pairs)
        if self.dialect == "postgres":
            return "jsonb_build_object(%s)" % args
        if self.dialect == "mariadb":
            return "JSON_OBJECT(%s)" % args
        return "json_object(%s)" % args

    def top(self, expr):
        """The value as the column takes it: Postgres's jsonb as text."""
        # CAST, not ::text -- read before the binds are, "::text" is a bind :text.
        return "CAST(%s AS TEXT)" % expr if self.dialect == "postgres" and expr != "NULL" else expr

    def collection(self, value, type_name):
        """A collection's constructor (or NULL) -> its JSON expression."""
        args = _constructor_args(value)
        if args is None:
            return value.strip()                  # NULL, a bind, an expression: as it is
        source = self.source_of(type_name)
        coll = collection_shape(source) if source else None
        elem = coll["element"] if coll else ""
        tree = _with_types(elem, self.source_of) if elem else None
        return self.array([self.element(a, tree) for a in args])

    def element(self, value, tree):
        if tree is None:
            return value
        if tree[0] == "collection":
            return self.collection(value, tree[1])
        args = _constructor_args(value)
        if args is None:
            return value.strip()
        args += ["NULL"] * (len(tree[2]) - len(args))
        return self.object([(attr, self.element(arg, sub)) for (attr, sub), arg in zip(tree[2], args)])


def _constructor_args(value):
    """The arguments of a constructor call ``TYPE(a, b)``, or None for any
    other value (NULL among them)."""
    stripped = value.strip()
    match = _CONSTRUCTOR_HEAD.match(stripped)
    if match is None or stripped.upper() == "NULL":
        return None
    body, end = _balanced_parens(stripped, match.end() - 1)
    if body is None or stripped[end:].strip():
        return None
    return [piece.strip() for piece in _split_top_level(body)]


def _object_values(value, tree, json):
    """An object column's constructor -> the values of its flat columns."""
    args = _constructor_args(value)
    count = len(_leaves(tree, attr_types_of(tree), ""))
    if args is None:
        return ["NULL"] * count
    args += ["NULL"] * (len(tree[2]) - len(args))
    out = []
    for (attr, sub), arg in zip(tree[2], args):
        if sub is None:
            out.append(arg)
        elif sub[0] == "collection":
            out.append(json.top(json.collection(arg, sub[1])))
        else:
            out.extend(_object_values(arg, sub, json))
    return out


def expand_insert(sql, info, json=None):
    """Expand object-type constructors in an INSERT VALUES clause.

    ``info`` is the dict ``flatten_columns`` recorded for the target
    table: ``{'logical_columns': [...], 'attrs': {col: [(attr, type)]},
    'shapes': {col: shape}, 'collections': {col: type}}``.  Each logical
    column is either an ordinary column (one value in, one column out), an
    object column (one constructor-call value in, a value for each of its
    flattened columns out, an object inside it unpacked in turn) or a
    collection (its constructor in, JSON out, built by ``json``).  An
    object table (``object_table`` set) takes ``VALUES (TYPE(...))``: the
    constructor's arguments are its columns.

    Only the ``INSERT INTO t ... VALUES (...)`` shape is covered;
    ``INSERT INTO t SELECT ...`` is handed back untouched and still
    works, modulo the user-written SELECT having the right shape.
    Returns the rewritten SQL (unchanged if nothing matched).
    """
    shapes = info.get("shapes") or {}
    collections = info.get("collections") or {}
    logical = info.get("logical_columns") or []
    if not (shapes or collections or info.get("object_table")):
        return sql
    json = json or Json("sqlite", lambda name: None)
    head = _INSERT_HEAD.match(sql)
    if head is None:
        return sql
    rest = head.group("rest")
    rest_stripped = rest.lstrip()
    offset_rest = head.end("rest") - len(rest)
    offset = offset_rest + (len(rest) - len(rest_stripped))

    # Optional column list immediately after the table name.
    explicit_cols = None
    cursor = offset
    if cursor < len(sql) and sql[cursor] == "(":
        body, after = _balanced_parens(sql, cursor)
        if body is None:
            return sql
        pieces = [p.strip().strip('"').upper()
                  for p in _split_top_level(body) if p.strip()]
        explicit_cols = pieces
        cursor = after
        while cursor < len(sql) and sql[cursor].isspace():
            cursor += 1

    if sql[cursor:cursor + 6].upper() != "VALUES":
        return sql
    cursor += 6
    while cursor < len(sql) and sql[cursor].isspace():
        cursor += 1
    if cursor >= len(sql) or sql[cursor] != "(":
        return sql
    values_body, values_end = _balanced_parens(sql, cursor)
    if values_body is None:
        return sql

    values = _split_top_level(values_body)
    cols = explicit_cols if explicit_cols is not None else list(logical)
    if info.get("object_table") and explicit_cols is None and len(values) == 1:
        # an object table's row given as its object: the attributes are the columns
        made = _CONSTRUCTOR_HEAD.match(values[0].strip())
        args = _constructor_args(values[0])
        if args is not None and made and _type_name(made.group(0)[:-1]) == str(info["object_table"]).upper():
            values = args + ["NULL"] * (len(logical) - len(args))
    if len(values) != len(cols):
        return sql

    new_cols = []
    new_values = []
    for col_name, value in zip(cols, values):
        tree = shapes.get(col_name)
        if tree is not None:
            for (suffix, _type), piece in zip(_leaves(tree, attr_types_of(tree), ""),
                                              _object_values(value, tree, json)):
                new_cols.append("%s_%s" % (col_name, suffix))
                new_values.append(piece)
            continue
        if col_name in collections:
            new_cols.append(col_name)
            new_values.append(json.top(json.collection(value, collections[col_name])))
            continue
        # Bare identifier -- strip_oracle_quotes earlier in the
        # pipeline already stripped these from the stored column
        # name on engines that fold.  Quoting here would turn an
        # Oracle-upper identifier into a case-sensitive lookup
        # that misses the lowercase-folded column.
        new_cols.append(col_name)
        new_values.append(value.strip())

    rebuilt = ("INSERT INTO %s (%s) VALUES (%s)"
               % (head.group("table"), ", ".join(new_cols),
                  ", ".join(new_values)))
    tail = sql[values_end:].strip()
    if tail:
        rebuilt += " " + tail
    return rebuilt


_CONSTRUCTOR_HEAD = re.compile(
    r"^(?:(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)\s*\.\s*)?(?:\"[^\"]+\"|[A-Za-z_][\w$#]*)\s*\(", re.S)


def _unpack_constructor(value, arity):
    """Split a constructor call ``TYPE(a, b, c)`` into its argument list.

    Returns a list of length ``arity``.  A NULL / missing / non-constructor
    value is turned into ``['NULL'] * arity`` -- which matches Oracle's
    behaviour of ``INSERT INTO t VALUES (..., NULL, ...)`` setting every
    attribute of the object column to NULL.
    """
    stripped = value.strip()
    if stripped.upper() == "NULL" or not stripped:
        return ["NULL"] * arity
    match = _CONSTRUCTOR_HEAD.match(stripped)
    if match is None:
        return ["NULL"] * arity
    open_paren = match.end() - 1
    body, _ = _balanced_parens(stripped, open_paren)
    if body is None:
        return ["NULL"] * arity
    pieces = [piece.strip() for piece in _split_top_level(body)]
    while len(pieces) < arity:
        pieces.append("NULL")
    return pieces[:arity]


def check_columns(sql, source_of):
    """Refuse a column declared with a schema-level type.

    SQLite accepts any word as a type name, so `home addr_t` created a column
    of a type nothing can read or write and said nothing about it -- the
    dictionary then reported ADDR_T as its data type, which reads like
    support. There is no value of that type here, so the column is refused
    where it is written.
    """
    match = _CREATE_TABLE.match(sql)
    if not match:
        return
    for piece in _split_top_level(match.group("body")):
        if _CONSTRAINT_WORD.match(piece):
            continue
        words = piece.split(None, 2)
        if len(words) < 2:
            continue
        kind = words[1].split("(")[0].strip().strip('"')
        if source_of(kind) is not None:
            raise refuse(kind)


# ---------------------------------------------------------------------------
# References to an object column, in Oracle's form, as the flat columns hold it
# ---------------------------------------------------------------------------
#
# A column of an object type is stored one column per attribute (see
# flatten_columns): people.home addr_t is HOME_STREET and HOME_CITY.  Oracle
# code names it the other way -- p.home.city, p.home, SET p.home.city = ...,
# SET home = addr_t(...).  rewrite_references turns those into the flat
# columns before the statement reaches the database; a whole object read in a
# select list comes back as tagged JSON, which to_object makes an object again.

OBJECT_TAG = "__type__"

_REF_CLAUSE = re.compile(r"\b(FROM|JOIN|UPDATE|INTO)\b", re.IGNORECASE)
_LIST_END = re.compile(
    r"\b(WHERE|GROUP|ORDER|HAVING|CONNECT|START|UNION|MINUS|INTERSECT|EXCEPT|"
    r"FETCH|OFFSET|LIMIT|FOR|WINDOW|SET|VALUES|SELECT|ON|USING|JOIN|INNER|LEFT|"
    r"RIGHT|FULL|CROSS|NATURAL|RETURNING|WHEN|MODEL)\b", re.IGNORECASE)
_NAME = r'(?:"[^"]+"|[A-Za-z_][\w$#]*)'
_ITEM = re.compile(r"\s*(%s(?:\s*\.\s*%s)?)(?:\s+(?:AS\s+)?(%s))?\s*$" % (_NAME, _NAME, _NAME),
                   re.IGNORECASE)
_CHAIN = re.compile(r'(?<![\w$#."])(%s(?:\s*\.\s*%s)+)(?![\w$#"]|\s*\()' % (_NAME, _NAME))
_NOT_ALIAS = {"WHERE", "GROUP", "ORDER", "HAVING", "CONNECT", "START", "UNION", "MINUS",
              "INTERSECT", "EXCEPT", "FETCH", "OFFSET", "LIMIT", "FOR", "WINDOW", "SET",
              "ON", "USING", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL",
              "RETURNING", "VALUES", "SELECT", "WHEN"}


def _bare(name):
    name = name.strip()
    return name[1:-1] if name.startswith('"') and name.endswith('"') else name.upper()


def _blank(sql):
    """``sql`` with every string literal's inside blanked, same length --
    positions found in it are positions in ``sql``."""
    return re.sub(r"'(?:[^']|'')*'", lambda m: "'" + " " * (len(m.group(0)) - 2) + "'", sql)


def _depths(code):
    depth, out = 0, []
    for ch in code:
        if ch == ")":
            depth -= 1
        out.append(depth)
        if ch == "(":
            depth += 1
    return out


def _table_refs(code):
    """``[(table, alias or None)]`` named in FROM / JOIN lists, UPDATE and
    DELETE FROM / INSERT INTO targets, at any depth."""
    refs = []
    depth = _depths(code)
    for m in _REF_CLAUSE.finditer(code):
        start, level = m.end(), depth[m.start()]
        end = start
        while end < len(code):
            if depth[end] < level:
                break
            if depth[end] == level and code[end] == ";":
                break
            stop = _LIST_END.match(code, end) if depth[end] == level and (
                end == 0 or not (code[end - 1].isalnum() or code[end - 1] in "_$#")) else None
            if stop and end > start:
                break
            end += 1
        segment = code[start:end]
        items, piece, d = [], [], 0
        for ch in segment:
            if ch == "(":
                d += 1
            elif ch == ")":
                d -= 1
            if ch == "," and d == 0:
                items.append("".join(piece))
                piece = []
            else:
                piece.append(ch)
        items.append("".join(piece))
        for item in items:
            if "(" in item:
                continue
            found = _ITEM.match(item)
            if not found:
                continue
            alias = found.group(2)
            if alias and _bare(alias) in _NOT_ALIAS:
                alias = None
            refs.append((".".join(_bare(p) for p in found.group(1).split(".")),
                         _bare(alias) if alias else None))
    return refs


def _leaf_map(info):
    """``{COLUMN: {LEAF: flat column suffix}}`` for each object column: a
    dotted path past the column, joined with ``_``, is the leaf's name."""
    out = {}
    for column, tree in (info.get("shapes") or {}).items():
        if tree and tree[0] == "object":
            out[column] = {name.upper(): name.upper()
                           for name, _type in _leaves(tree, attr_types_of(tree), "")}
    return out


def _object_json(qualifier, column, tree):
    """A whole object column as tagged JSON over its flat columns.

    Written in Oracle's own SQL/JSON (``'k' VALUE v``), which each engine's
    JSON rewriting translates as it does a user's query: this runs before
    those rewrites, and MariaDB's took a native JSON_OBJECT('k', v) for
    Oracle's shorthand.  The attributes go as [name, value] pairs in a list,
    not as an object's keys: Postgres reorders keys, and an object shows its
    attributes in the order the type declares them.
    """
    def build(node, prefix):
        pairs = []
        for attr, sub in node[2]:
            name = prefix + attr.upper()
            if sub is None or sub[0] == "collection":
                value = (qualifier + "." if qualifier else "") + name
            else:
                value = build(sub, name + "_")
            pairs.append("JSON_ARRAY('%s', %s)" % (attr.upper(), value))
        return "JSON_OBJECT('%s' VALUE '%s', 'attrs' VALUE JSON_ARRAY(%s))" % (
            OBJECT_TAG, node[1].upper(), ", ".join(pairs))
    return build(tree, column + "_")


def rewrite_references(sql, object_columns):
    """Oracle's ways of naming an object column, as the flat columns.

    ``object_columns`` is the interpreter's record (TABLE -> flatten info).
    Returns ``sql`` unchanged when no table it names has an object column.
    """
    code = _blank(sql)
    tables = {}                     # qualifier (alias or table) -> info
    unqualified = []
    for table, alias in _table_refs(code):
        info = object_columns.get(table) or object_columns.get(table.rpartition(".")[2])
        if not info or not info.get("attrs"):
            continue
        for q in filter(None, {alias, table, table.rpartition(".")[2]} if not alias else {alias}):
            tables[q] = info
        unqualified.append(info)
    if not tables:
        return sql

    sql = _rewrite_assignments(sql, tables, unqualified)
    code = _blank(sql)
    sql = _rewrite_whole_objects(sql, code, tables, unqualified)
    code = _blank(sql)

    def flat(text):
        """``p.home.city`` -> ``p.home_city``, ``home.city`` -> ``home_city``;
        anything else as it was."""
        parts = [_bare(p) for p in re.split(r"\s*\.\s*", text)]
        if parts[0] in tables and len(parts) >= 3:
            leaves = _leaf_map(tables[parts[0]]).get(parts[1])
            leaf = "_".join(parts[2:])
            if leaves and leaf in leaves:
                return "%s.%s_%s" % (text.split(".")[0].strip(), parts[1], leaf)
        if parts[0] not in tables:
            for info in unqualified:
                leaves = _leaf_map(info).get(parts[0])
                leaf = "_".join(parts[1:])
                if leaves and leaf in leaves:
                    return "%s_%s" % (parts[0], leaf)
        return text

    out, at = [], 0
    for m in _CHAIN.finditer(code):
        out.append(sql[at:m.start(1)])
        out.append(flat(sql[m.start(1):m.end(1)]))
        at = m.end(1)
    out.append(sql[at:])
    return "".join(out)


def _rewrite_whole_objects(sql, code, tables, unqualified):
    """A select-list item that is a whole object column -- ``p.home`` or bare
    ``home`` -- as tagged JSON over its flat columns, keeping its name."""
    depth = _depths(code)
    edits = []
    for m in re.finditer(r"\bSELECT\b", code, re.IGNORECASE):
        level, start = depth[m.start()], m.end()
        distinct = re.match(r"\s+(DISTINCT|ALL|UNIQUE)\b", code[start:], re.IGNORECASE)
        if distinct:
            start += distinct.end()
        end = start
        while end < len(code) and not (depth[end] == level and re.match(r"\bFROM\b", code[end:end + 5], re.IGNORECASE)
                                       and not (code[end - 1].isalnum() or code[end - 1] in "_$#")):
            if depth[end] < level:
                break
            end += 1
        pos, d = start, 0
        for i in range(start, end + 1):
            ch = code[i] if i < end else ","
            if ch == "(":
                d += 1
            elif ch == ")":
                d -= 1
            if ch == "," and d == 0:
                item = sql[pos:i]
                found = re.match(r"(\s*)(%s(?:\s*\.\s*%s)?)(\s+(?:AS\s+)?%s)?(\s*)$" % (_NAME, _NAME, _NAME),
                                 item, re.IGNORECASE)
                if found:
                    parts = [_bare(p) for p in re.split(r"\s*\.\s*", found.group(2))]
                    info, qualifier, column = None, None, None
                    if len(parts) == 2 and parts[0] in tables:
                        info, qualifier, column = tables[parts[0]], found.group(2).split(".")[0].strip(), parts[1]
                    elif len(parts) == 1:
                        for candidate in unqualified:
                            if parts[0] in (candidate.get("shapes") or {}):
                                info, column = candidate, parts[0]
                                break
                    tree = (info.get("shapes") or {}).get(column) if info else None
                    if tree is not None and tree[0] == "object":
                        alias = found.group(3) or " AS %s" % column
                        edits.append((pos, i, found.group(1) + _object_json(qualifier, column, tree)
                                      + alias + found.group(4)))
                pos = i + 1
    for start, end, text in sorted(edits, reverse=True):
        sql = sql[:start] + text + sql[end:]
    return sql


_SET_LIST = re.compile(r"^\s*UPDATE\b.*?\bSET\b", re.IGNORECASE | re.DOTALL)


def _rewrite_assignments(sql, tables, unqualified):
    """``SET home = addr_t('Oak', 'Tampa')`` / ``SET p.home = NULL`` as one
    assignment per flat column."""
    code = _blank(sql)
    head = _SET_LIST.match(code)
    if not head:
        return sql
    depth = _depths(code)
    start = head.end()
    end = start
    while end < len(code) and not (depth[end] == depth[start] and re.match(r"\b(WHERE|RETURNING)\b", code[end:end + 9], re.IGNORECASE)
                                   and not (code[end - 1].isalnum() or code[end - 1] in "_$#")):
        end += 1
    items, pos, d = [], start, 0
    for i in range(start, end + 1):
        ch = code[i] if i < end else ","
        if ch == "(":
            d += 1
        elif ch == ")":
            d -= 1
        if ch == "," and d == 0:
            items.append((pos, i))
            pos = i + 1
    edits = []
    for a, b in items:
        item = sql[a:b]
        left, eq, right = item.partition("=")
        if not eq:
            continue
        parts = [_bare(p) for p in re.split(r"\s*\.\s*", left.strip())]
        info, qualifier = None, ""
        if len(parts) == 2 and parts[0] in tables:
            info, qualifier, column = tables[parts[0]], left.strip().split(".")[0].strip() + ".", parts[1]
        elif len(parts) == 1:
            column = parts[0]
            info = next((c for c in unqualified if column in (c.get("shapes") or {})), None)
        tree = (info.get("shapes") or {}).get(column) if info else None
        if tree is None or tree[0] != "object":
            continue
        pairs = _assign_leaves(right.strip(), tree, column + "_")
        if pairs is None:
            continue
        edits.append((a, b, " " + ", ".join("%s%s = %s" % (qualifier, c, v) for c, v in pairs) + " "))
    for a, b, text in sorted(edits, reverse=True):
        sql = sql[:a] + text + sql[b:]
    return sql


def _assign_leaves(value, tree, prefix):
    """[(flat column, value)] for an object value -- a constructor (nested
    constructors in turn) or NULL; None for anything else."""
    if value.upper() == "NULL":
        out = []
        for attr, sub in tree[2]:
            if sub is None or sub[0] == "collection":
                out.append((prefix + attr.upper(), "NULL"))
            else:
                out.extend(_assign_leaves("NULL", sub, prefix + attr.upper() + "_"))
        return out
    args = _constructor_args(value)
    if args is None:
        return None
    args += ["NULL"] * (len(tree[2]) - len(args))
    out = []
    for (attr, sub), arg in zip(tree[2], args):
        if sub is None or sub[0] == "collection":
            out.append((prefix + attr.upper(), arg.strip()))
        else:
            nested = _assign_leaves(arg.strip(), sub, prefix + attr.upper() + "_")
            if nested is None:
                return None
            out.extend(nested)
    return out


def to_object(value):
    """A whole object read back from a query (tagged JSON) as an ObjectValue."""
    import json as _json
    from decimal import Decimal
    from .object_methods import ObjectValue

    def build(node):
        if isinstance(node, dict) and OBJECT_TAG in node:
            return ObjectValue(node[OBJECT_TAG], [(str(k).upper(), build(v))
                                                  for k, v in node.get("attrs") or []])
        if isinstance(node, (int, float)) and not isinstance(node, bool):
            return Decimal(str(node))
        return node
    try:
        return build(_json.loads(value, parse_float=Decimal))
    except (ValueError, TypeError):
        return value
