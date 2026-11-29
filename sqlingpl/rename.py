"""Renaming: Oracle's ``RENAME old TO new`` and ``ALTER TABLE ... RENAME``.

Three statements, one job -- give an object a new name and leave everything
that knew it by the old one still working:

    RENAME old TO new                          -- table, view or sequence
    ALTER TABLE [schema.]old RENAME TO new
    ALTER TABLE [schema.]t RENAME COLUMN old TO new

Oracle invalidates a view whose table is renamed.  Here the views come with
the rename instead: SQLite rewrites the views and triggers that read a
renamed table or column (provided ``legacy_alter_table`` is off, which the
macOS build of Python's sqlite3 turns on), and sqlingpl's own records --
constraints, comments, grants, PL/SQL triggers, the Oracle text kept for
every view -- are updated to match.  SQLite has no RENAME for a view at all,
so a view is re-created under its new name, and so are the views that read
it.

One SQLite trait is worked around: any rename is refused while *any* view in
the database is broken ("error in view X: no such table"), even one that has
nothing to do with the object being renamed.  Oracle would let the rename
through, so the broken views are set aside for the rename and put back as
they were.
"""
import re
import sqlite3

from . import errors

_NAME = r'"[^"]+"|[A-Za-z_][\w$#]*'
# Oracle's RENAME takes no schema.  One is allowed on the old name here so a
# view or sequence in another schema of a bundle can be renamed at all;
# the new name always stays in the same schema.
RENAME_STATEMENT = re.compile(
    r"^\s*RENAME\s+(?:(%s)\s*\.\s*)?(%s)\s+TO\s+(%s)\s*;?\s*$" % (_NAME, _NAME, _NAME),
    re.I)
ALTER_RENAME_TABLE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?:(%s)\s*\.\s*)?(%s)\s+RENAME\s+TO\s+(%s)\s*;?\s*$"
    % (_NAME, _NAME, _NAME), re.I)
ALTER_RENAME_COLUMN = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?:(%s)\s*\.\s*)?(%s)\s+RENAME\s+COLUMN\s+(%s)\s+TO\s+(%s)\s*;?\s*$"
    % (_NAME, _NAME, _NAME, _NAME), re.I)


def matches(sql):
    return bool(RENAME_STATEMENT.match(sql) or ALTER_RENAME_TABLE.match(sql)
                or ALTER_RENAME_COLUMN.match(sql))


def _bare(name):
    """A name as Oracle stores it: quoted keeps its case, unquoted is upper."""
    if name is None:
        return None
    return name[1:-1] if name.startswith('"') else name.upper()


def execute(engine, sql):
    """Carry out a rename statement.  Returns True when ``sql`` was one."""
    m = ALTER_RENAME_COLUMN.match(sql)
    if m:
        schema, table, old, new = (_bare(g) for g in m.groups())
        # the table gets the new name as it is written -- dept_code, not
        # DEPT_CODE -- like the columns CREATE TABLE gave it; a quoted one exactly
        spelled = m.group(4)[1:-1] if m.group(4).startswith('"') else m.group(4)
        rename_column(engine, schema, table, old, new, spelled)
        return True
    m = ALTER_RENAME_TABLE.match(sql)
    if m:
        schema, old, new = (_bare(g) for g in m.groups())
        rename_object(engine, schema, old, new, expect="TABLE")
        return True
    m = RENAME_STATEMENT.match(sql)
    if m:
        schema, old, new = (_bare(g) for g in m.groups())
        rename_object(engine, schema, old, new)
        return True
    return False


# -- the object ------------------------------------------------------------

def rename_object(engine, schema, old, new, expect=None):
    qualified = "%s.%s" % (schema, old) if schema else old
    kind = engine.object_kind(qualified)
    if kind is None and _sequence_exists(engine, qualified):
        kind = "SEQUENCE"
    if kind is None and engine.adapter.name != "sqlite" and not schema:
        # DuckDB and Postgres keep real sequences: theirs to rename.
        _commit(engine)
        if engine.adapter.name == "duckdb" and _duckdb_rename_sequence(engine, old, new):
            _after(engine)
            return
        try:
            _native(engine, "ALTER SEQUENCE %s RENAME TO %s" % (_quote(old.lower()),
                                                                 _quote(new.lower())))
            _after(engine)
            return
        except Exception:
            pass
    if kind is None:
        raise errors.PlsqlError(-942, "table or view does not exist (%s)" % qualified)
    if expect and kind != expect:
        raise errors.PlsqlError(-942, "%s is a %s, not a %s" % (qualified, kind.lower(),
                                                                 expect.lower()))
    target = "%s.%s" % (schema, new) if schema else new
    if kind != "SEQUENCE" and engine.object_kind(target) is not None:
        raise errors.PlsqlError(-955, "name is already used by an existing object (%s)"
                                % target)
    _commit(engine)
    if kind == "SEQUENCE":
        # A sequence's stored name carries its schema: FA.SEQ becomes FA.NEW.
        _rename_sequence(engine, qualified, target)
    elif engine.adapter.name != "sqlite":
        _native(engine, 'ALTER %s %s RENAME TO %s' % (
            "VIEW" if kind == "VIEW" else "TABLE", _quote_path(schema, old, engine),
            _quote(new)))
    elif kind == "TABLE":
        _sqlite_rename_table(engine, schema, old, new)
    elif schema and (schema.upper(), old.upper()) in getattr(engine, "temp_views", {}):
        pass        # a cross-schema view: only its stored text has a name (below)
    else:
        _sqlite_rename_view(engine, schema, old, new)
    if kind != "SEQUENCE":
        _rename_in_catalog(engine, schema, old, new)
    _after(engine)


def rename_column(engine, schema, table, old, new, spelled=None):
    qualified = "%s.%s" % (schema, table) if schema else table
    if engine.object_kind(qualified) != "TABLE":
        raise errors.PlsqlError(-942, "table or view does not exist (%s)" % qualified)
    _commit(engine)
    statement = "ALTER TABLE %s RENAME COLUMN %s TO %s" % (
        _quote_path(schema, _actual_name(engine, schema, table), engine), _quote(old),
        _quote(spelled if spelled and engine.adapter.name == "sqlite" else new))
    if engine.adapter.name == "sqlite":
        before = _view_columns(engine.connection)
        _sqlite_alter(engine, statement)
        _pin_view_columns(engine, before)
    else:
        _native(engine, statement)
        before = {}
    _rename_column_in_catalog(engine, schema, table, old, new, before)
    _after(engine)


# -- SQLite ----------------------------------------------------------------

def _sqlite_rename_table(engine, schema, old, new):
    actual = _actual_name(engine, schema, old)
    _sqlite_alter(engine, "ALTER TABLE %s RENAME TO %s"
                  % (_quote_path(schema, actual, engine), _quote(new)))


def _sqlite_rename_view(engine, schema, old, new):
    """SQLite cannot rename a view: make it again under the new name."""
    conn = engine.connection
    master = "%s.sqlite_master" % _quote(_db(engine, schema)) if schema else "sqlite_master"
    row = conn.execute("SELECT name, sql FROM %s WHERE type = 'view' AND upper(name) = ?"
                       % master, (old.upper(),)).fetchone()
    if row is None:
        raise errors.PlsqlError(-942, "view does not exist (%s)" % old)
    actual, sql = row
    head = re.match(r'\s*CREATE\s+(?:TEMP(?:ORARY)?\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?'
                    r'(?:(?:"[^"]+"|[\w$#]+)\s*\.\s*)?("[^"]+"|[\w$#]+)', sql, re.I)
    body = sql[head.end():]
    conn.execute("DROP VIEW %s" % _quote_path(schema, actual, engine))
    conn.execute("CREATE VIEW %s%s" % (_quote_path(schema, new, engine), body))
    # The views that read this one, re-made reading the new name.
    for vschema, vname, vsql in _views(conn):
        if vname.upper() == new.upper():
            continue
        changed = replace_identifier(vsql, old, new, schema)
        if changed != vsql:
            conn.execute("DROP VIEW %s" % _quote_path(vschema, vname))
            conn.execute(changed if vschema in (None, "main")
                         else _qualify_create(changed, vschema))
    conn.commit()


def _sqlite_alter(engine, statement):
    """Run an ALTER with views rewritten along with it, getting past views
    that are already broken."""
    conn = engine.connection
    legacy = conn.execute("PRAGMA legacy_alter_table").fetchone()[0]
    conn.execute("PRAGMA legacy_alter_table = OFF")
    try:
        try:
            conn.execute(statement)
        except sqlite3.Error as exc:
            if "error in view" not in str(exc) and "error in trigger" not in str(exc):
                raise errors.PlsqlError(-6512, str(exc)) from None
            broken = _broken_views(conn)
            if not broken:
                raise errors.PlsqlError(-6512, str(exc)) from None
            for vschema, vname, _ in broken:
                conn.execute("DROP VIEW %s" % _quote_path(vschema, vname))
            try:
                conn.execute(statement)
            finally:
                # Back exactly as they were, still broken: they did not
                # depend on what was renamed, or they would have worked.
                for vschema, vname, vsql in broken:
                    conn.execute(vsql if vschema in (None, "main")
                                 else _qualify_create(vsql, vschema))
        conn.commit()
    finally:
        conn.execute("PRAGMA legacy_alter_table = %s" % ("ON" if legacy else "OFF"))


def _views(conn, temp=False):
    out = []
    for _, db, _ in conn.execute("PRAGMA database_list").fetchall():
        if db == "temp" and not temp:
            continue
        for name, sql in conn.execute(
                "SELECT name, sql FROM %s.sqlite_master WHERE type = 'view'"
                % _quote(db)).fetchall():
            out.append((db, name, sql))
    return out


def _broken_views(conn):
    broken = []
    for db, name, sql in _views(conn):
        try:
            conn.execute("SELECT * FROM %s.%s LIMIT 0" % (_quote(db), _quote(name)))
        except sqlite3.Error:
            broken.append((db, name, sql))
    return broken


def _qualify_create(sql, schema):
    """CREATE VIEW v ... made in an attached schema: CREATE VIEW schema.v."""
    return re.sub(r'^(\s*CREATE\s+VIEW\s+)', r'\1%s.' % _quote(schema), sql, count=1,
                  flags=re.I)


# -- sqlingpl's own records ------------------------------------------------

def _owner(schema):
    if schema:
        return schema.upper()
    from .sql_functions import session_user
    return (session_user() or "").upper()


def _update(engine, table, sql, params):
    """One catalog update; a catalog table nobody has created yet has
    nothing in it to rename."""
    try:
        engine.execute(sql % engine.system_table(table), list(params), internal=True)
    except Exception:
        pass


def _rows(engine, table, sql, params=()):
    try:
        result = engine.execute(sql % engine.system_table(table), list(params),
                                fetch=True, internal=True)
        return result.rows if result else []
    except Exception:
        return []


def _rewrite_view_text(engine, change):
    """Apply ``change(text, where)`` to the Oracle text kept for every view;
    ``where`` is the (db, name) the view lives under on the engine."""
    temp = getattr(engine, "temp_views", {}) or {}
    for owner, name, text in _rows(engine, "sqlingpl_xview",
                                   "SELECT owner, view_name, text FROM %s"):
        where = ("temp", temp[(owner, name)]) if (owner, name) in temp \
            else (_db(engine, owner), name)
        changed = change(text, where)
        if changed != text:
            _update(engine, "sqlingpl_xview",
                    "UPDATE %s SET text = ? WHERE owner = ? AND view_name = ?",
                    (changed, owner, name))
    for name, text in _rows(engine, "sqlingpl_view", "SELECT view_name, text FROM %s"):
        changed = change(text, ("main", name))
        if changed != text:
            _update(engine, "sqlingpl_view",
                    "UPDATE %s SET text = ? WHERE view_name = ?", (changed, name))


def _rename_in_catalog(engine, schema, old, new):
    owner, O, N = _owner(schema), old.upper(), new.upper()
    _update(engine, "sqlingpl_constraint",
            "UPDATE %s SET table_name = ? WHERE owner = ? AND table_name = ?", (N, owner, O))
    # A foreign key's referenced table: "DEPT(DEPTNO)", maybe "HR.DEPT(DEPTNO)".
    for c_owner, c_table, c_name, refs in _rows(
            engine, "sqlingpl_constraint",
            "SELECT owner, table_name, constraint_name, references_what FROM %s "
            "WHERE references_what IS NOT NULL AND references_what <> ''"):
        m = re.match(r'^(?:([\w$#]+)\.)?([\w$#]+)(\(.*)$', refs or "")
        if not m or m.group(2).upper() != O or (m.group(1) or c_owner).upper() != owner:
            continue
        fixed = (m.group(1) + "." if m.group(1) else "") + N + m.group(3)
        _update(engine, "sqlingpl_constraint",
                "UPDATE %s SET references_what = ? WHERE owner = ? AND table_name = ? "
                "AND constraint_name = ?", (fixed, c_owner, c_table, c_name))
    for prefix in ([schema.upper() + "."] if schema else []) + [""]:
        _update(engine, "sqlingpl_comment",
                "UPDATE %s SET object_name = ? WHERE object_name = ?",
                (prefix + N, prefix + O))
    _update(engine, "sqlingpl_grant",
            "UPDATE %s SET object_name = ? WHERE owner = ? AND object_name = ?", (N, owner, O))
    _update(engine, "sqlingpl_trigger",
            "UPDATE %s SET table_name = ? WHERE table_owner = ? AND table_name = ?",
            (N, owner, O))
    _update(engine, "sqlingpl_temp_table",
            "UPDATE %s SET name = ? WHERE name = ?", (N, O))
    _update(engine, "sqlingpl_view",
            "UPDATE %s SET view_name = ? WHERE view_name = ?", (N, O))
    _update(engine, "sqlingpl_xview",
            "UPDATE %s SET view_name = ? WHERE owner = ? AND view_name = ?", (N, owner, O))
    # Every view's Oracle text that names it.
    _rewrite_view_text(engine, lambda t, _: replace_identifier(t, old, new, schema))


def _view_columns(conn):
    """{(db, view): [column names]} for every working view, temp ones too."""
    out = {}
    for db, name, _ in _views(conn, temp=True):
        try:
            out[(db, name)] = [r[1] for r in conn.execute(
                "PRAGMA %s.table_info(%s)" % (_quote(db), _quote(name))).fetchall()]
        except sqlite3.Error:
            pass
    return out


_VIEW_HEAD = re.compile(
    r'^(\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NO)?FORCE\s+)?VIEW\s+'
    r'(?:IF\s+NOT\s+EXISTS\s+)?(?:(?:"[^"]+"|[\w$#]+)\s*\.\s*)?(?:"[^"]+"|[\w$#]+))'
    r'(\s*\([^)]*\))?', re.I)


def _with_columns(sql, columns):
    """CREATE VIEW v (c1, c2) AS ...: the view's columns named outright."""
    m = _VIEW_HEAD.match(sql)
    if not m:
        return sql
    # Unquoted where the name allows: in Oracle a quoted "pk" is a different
    # column from PK.
    names = ", ".join(c.upper() if re.fullmatch(r"[A-Za-z][\w$#]*", c) else _quote(c)
                      for c in columns)
    return m.group(1) + " (" + names + ")" + sql[m.end():]


def _pin_view_columns(engine, before):
    """Keep each view's column names through a column rename.

    SQLite rewrites ``SELECT d.dname`` to ``SELECT d.division_name``, which
    renames the view's column too -- and every query and form that reads
    the view by its old column breaks.  The view is made again with its
    columns named as they were.  Returns {VIEW_NAME: columns} it pinned.
    """
    conn = engine.connection
    after = _view_columns(conn)
    pinned = {}
    for db, name, sql in _views(conn):          # temp views: rebuilt from text
        cols = before.get((db, name))
        if not cols or after.get((db, name)) == cols:
            continue
        conn.execute("DROP VIEW %s.%s" % (_quote(db), _quote(name)))
        remade = _with_columns(sql, cols)
        conn.execute(remade if db == "main" else _qualify_create(remade, db))
        pinned[name.upper()] = cols
    conn.commit()
    return pinned


def _rename_column_in_catalog(engine, schema, table, old, new, before=None):
    owner, T, O, N = _owner(schema), table.upper(), old.upper(), new.upper()
    for c_name, cols in _rows(engine, "sqlingpl_constraint",
                              "SELECT constraint_name, columns FROM %s "
                              "WHERE owner = ? AND table_name = ?", (owner, T)):
        parts = [p.strip() for p in (cols or "").split(",")]
        if O in (p.upper() for p in parts):
            fixed = ",".join(N if p.upper() == O else p for p in parts)
            _update(engine, "sqlingpl_constraint",
                    "UPDATE %s SET columns = ? WHERE owner = ? AND table_name = ? "
                    "AND constraint_name = ?", (fixed, owner, T, c_name))
    for prefix in ([schema.upper() + "."] if schema else []) + [""]:
        _update(engine, "sqlingpl_comment",
                "UPDATE %s SET column_name = ? WHERE object_name = ? AND column_name = ?",
                (N, prefix + T, O))
    _update(engine, "sqlingpl_grant",
            "UPDATE %s SET column_name = ? WHERE owner = ? AND object_name = ? "
            "AND column_name = ?", (N, owner, T, O))
    # The Oracle text of the views that read the table: their references to
    # the column follow it, as SQLite's own copy of each view already has.
    def change(text, where):
        if replace_identifier(text, table, table + "\0", schema) == text:
            return text                 # does not read this table
        changed = replace_identifier(text, old, new, None, columns=True)
        # Named outright, as the view's columns were before: a view's own
        # column must not change name because a column under it did.
        cols = (before or {}).get(where) or next(
            (v for (db, n), v in (before or {}).items()
             if db == where[0] and n.upper() == str(where[1]).upper()), None)
        m = _VIEW_HEAD.match(changed)
        if changed != text and cols and m and not m.group(2):
            changed = _with_columns(changed, cols)
        return changed
    _rewrite_view_text(engine, change)


def _duckdb_rename_sequence(engine, old, new):
    """DuckDB has no ALTER SEQUENCE ... RENAME: make the new one carry on
    from where the old one got to, then drop the old one."""
    result = engine.execute(
        "SELECT sequence_name, start_value, increment_by, min_value, max_value, cycle, "
        "last_value FROM duckdb_sequences() WHERE upper(sequence_name) = ?",
        [old.upper()], fetch=True, internal=True)
    rows = result.rows if result else []
    if not rows:
        return False
    actual, start, step, low, high, cycle, last = rows[0]
    following = start if last is None else last + step
    _native(engine, "CREATE SEQUENCE %s START WITH %d INCREMENT BY %d MINVALUE %d "
                    "MAXVALUE %d %s" % (_quote(new.lower()), following, step, low, high,
                                        "CYCLE" if cycle else "NO CYCLE"))
    _native(engine, "DROP SEQUENCE %s" % _quote(actual))
    return True


def _store(engine):
    return getattr(engine, "sequences", None)


def _sequence_exists(engine, name):
    store = _store(engine)
    if store is not None:
        try:
            return store.exists(name)
        except Exception:
            pass
    return bool(_rows(engine, "sqlingpl_sequence", "SELECT 1 FROM %s WHERE name = ?",
                      (name.upper(),)))


def _rename_sequence(engine, old, new):
    store = _store(engine)
    if store is not None:
        store.rename(old, new)
        return
    if _sequence_exists(engine, new):
        raise errors.PlsqlError(-955, "name is already used by an existing object (%s)" % new)
    _update(engine, "sqlingpl_sequence", "UPDATE %s SET name = ? WHERE name = ?",
            (new.upper(), old.upper()))


def _after(engine):
    engine.invalidate_schema_cache()
    plsql = getattr(engine, "plsql", None)
    if plsql is not None:
        for hook in ("_invalidate_trigger_index",):
            fn = getattr(plsql, hook, None)
            if fn:
                try:
                    fn()
                except Exception:
                    pass
    # Cross-schema views live as temp views built from their Oracle text,
    # which was just brought up to date: build them again from it.
    if engine.adapter.name == "sqlite" and getattr(engine, "temp_views", None):
        conn = engine.connection
        for tname in list(engine.temp_views.values()):
            try:
                conn.execute("DROP VIEW IF EXISTS temp.%s" % _quote(tname))
            except sqlite3.Error:
                pass
        engine.temp_views.clear()
        engine._temp_views_restored = None
        engine.restore_temp_views()


def _native(engine, statement):
    """An engine that renames for itself: pass the statement through, past
    the hook in SqlEngine.execute that brought it here."""
    engine.rename_bypass = True
    try:
        engine.execute(statement, internal=True)
    finally:
        engine.rename_bypass = False


def _commit(engine):
    """DDL commits whatever was pending first, as Oracle's does."""
    try:
        engine.commit()
    except Exception:
        pass


# -- names and text --------------------------------------------------------

def _quote(name):
    return '"%s"' % str(name).replace('"', '""')


_DB_NAMES = {}


def _db(engine, schema):
    """The attached database's own spelling of a schema (fa, but EIS)."""
    if engine.adapter.name != "sqlite":
        return schema.lower()
    for _, name, _ in engine.connection.execute("PRAGMA database_list").fetchall():
        if name.upper() == schema.upper():
            return name
    return schema.lower()


def _quote_path(schema, name, engine=None):
    if not schema:
        return _quote(name)
    db = _db(engine, schema) if engine is not None else schema.lower()
    return "%s.%s" % (_quote(db), _quote(name))


def _actual_name(engine, schema, name):
    """The name as the engine spelt it -- SQLite keeps the case it was given."""
    if engine.adapter.name != "sqlite":
        return name
    master = "%s.sqlite_master" % _quote(_db(engine, schema)) if schema else "sqlite_master"
    try:
        row = engine.connection.execute(
            "SELECT name FROM %s WHERE upper(name) = ? AND type IN ('table', 'view')"
            % master, (name.upper(),)).fetchone()
    except sqlite3.Error:
        row = None
    return row[0] if row else name


_TOKEN = re.compile(
    r"""('(?:[^']|'')*')                # string literal
      | (--[^\n]*)                      # line comment
      | (/\*.*?\*/)                     # block comment
      | ("[^"]*"|[A-Za-z_][\w$#]*)      # identifier, quoted or not
      | (.)""", re.S | re.X)


def replace_identifier(text, old, new, schema=None, columns=False):
    """``text`` with the identifier ``old`` read as ``new``.

    Strings and comments are left alone.  ``schema.old`` is renamed only for
    the schema the object is in; any other qualifier means a different
    object, except with ``columns`` (an alias or table in front of a column
    name is the column's own qualifier, not a schema).
    """
    if not text:
        return text
    out = []
    tokens = list(_TOKEN.finditer(text))
    target = old.upper()
    for i, m in enumerate(tokens):
        word = m.group(4)
        if word is None:
            out.append(m.group(0))
            continue
        bare = word[1:-1] if word.startswith('"') else word.upper()
        if bare.upper() != target if not word.startswith('"') else bare != old:
            out.append(word)
            continue
        # What precedes it, skipping spaces: "qualifier ." or nothing.
        j = i - 1
        while j >= 0 and m.string[tokens[j].start():tokens[j].end()].isspace():
            j -= 1
        qualifier = None
        if j >= 0 and tokens[j].group(0) == ".":
            k = j - 1
            while k >= 0 and tokens[k].group(0).isspace():
                k -= 1
            if k >= 0 and tokens[k].group(4):
                q = tokens[k].group(4)
                qualifier = q[1:-1] if q.startswith('"') else q.upper()
        # Followed by "." means it is itself a qualifier (table.column).
        n = i + 1
        while n < len(tokens) and tokens[n].group(0).isspace():
            n += 1
        followed_by_dot = n < len(tokens) and tokens[n].group(0) == "."
        if qualifier is not None and not columns and not followed_by_dot:
            if schema is None or qualifier.upper() != schema.upper():
                out.append(word)
                continue
        out.append('"%s"' % new if word.startswith('"') else new)
    return "".join(out)
