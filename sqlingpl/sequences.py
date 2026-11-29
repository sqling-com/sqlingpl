"""``CREATE SEQUENCE``, ``NEXTVAL`` and ``CURRVAL``.

Oracle Forms leans on sequences for every generated key, so they have to work
the same on both engines even though only one of them has any.

DuckDB has real sequences, and they behave the way Oracle's do in the respect
that matters: ``nextval`` is not undone by a rollback, so two sessions can
never be handed the same number.  Its are used directly, with only the option
spelling translated.

SQLite has none, so they are emulated: a row per sequence in a catalog table,
and ``nextval``/``currval`` registered as functions on the connection.  Being
real functions rather than a value substituted into the text is what makes
``INSERT INTO t SELECT seq.NEXTVAL, ... FROM many_rows`` give each row its own
number, and what lets a sequence stand as a column DEFAULT.

The counter advances in memory and is written back after each statement.  A
process killed mid-statement therefore loses the numbers it had issued, which
shows up as a gap -- the same thing Oracle's CACHE does, and harmless where
gaps are: a sequence promises uniqueness, not consecutiveness.
"""

from __future__ import annotations

from . import errors

TABLE = "sqlingpl_sequence"

_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    name         VARCHAR PRIMARY KEY,
    increment_by INTEGER NOT NULL,
    min_value    INTEGER,
    max_value    INTEGER,
    cycle_flag   VARCHAR NOT NULL,
    cache_size   INTEGER,
    start_with   INTEGER NOT NULL,
    last_number  INTEGER
)
"""


# Oracle's NOMAXVALUE is 10^28, which no 64-bit column will hold.  A limit
# past this one is not a limit at all -- a sequence cannot reach it -- so it
# is clamped rather than refused.
_LIMIT = 2 ** 63 - 1


def _whole(value):
    """An integer within the engines' range, or None."""
    if value is None:
        return None
    number = int(value)
    if number > _LIMIT:
        return _LIMIT
    if number < -_LIMIT:
        return -_LIMIT
    return number


class Sequence:
    """One sequence's definition and where it has got to."""

    __slots__ = ("name", "increment_by", "min_value", "max_value", "cycle",
                 "cache", "start_with", "last_number")

    def __init__(self, name, increment_by=1, min_value=None, max_value=None,
                 cycle=False, cache=None, start_with=None, last_number=None):
        # Whole numbers throughout: a sequence value is an integer, and one
        # read back from the database arrives as a Decimal, which SQLite will
        # not take back from a function.
        self.name = name.upper()
        self.increment_by = _whole(increment_by) or 1
        self.start_with = (_whole(start_with) if start_with is not None
                           else (1 if self.increment_by > 0 else -1))
        self.min_value = _whole(min_value)
        self.max_value = _whole(max_value)
        self.cycle = cycle
        self.cache = _whole(cache)
        self.last_number = _whole(last_number)   # None until first NEXTVAL

    def advance(self):
        """The next value, or a PL/SQL error when the sequence is spent."""
        if self.last_number is None:
            value = self.start_with
        else:
            value = self.last_number + self.increment_by
        limit = self.max_value if self.increment_by > 0 else self.min_value
        if limit is not None and (
                (self.increment_by > 0 and value > limit)
                or (self.increment_by < 0 and value < limit)):
            if not self.cycle:
                raise errors.PlsqlError(
                    -8004, "sequence %s.NEXTVAL exceeds %s and cannot be "
                           "instantiated" % (self.name,
                                             "MAXVALUE" if self.increment_by > 0
                                             else "MINVALUE"))
            wrap = self.min_value if self.increment_by > 0 else self.max_value
            value = wrap if wrap is not None else self.start_with
        self.last_number = int(value)
        return self.last_number


class SequenceStore:
    """The emulated sequences of one SQLite connection."""

    def __init__(self, engine):
        self.engine = engine
        self.sequences = {}                  # UPPER name -> Sequence
        self.current = {}                    # this session's CURRVALs
        self.loaded = False
        self.dirty = set()
        self.pending_error = None
        # NAME -> the schema that made it, this session: a second schema's
        # sequence of the same name is then kept as SCHEMA.NAME (create)
        self.owners = {}

    def table(self):
        """Where the sequence table lives -- the system database."""
        return self.engine.system_table(TABLE)

    # -- storage ----------------------------------------------------------

    def ensure(self):
        if self.loaded:
            return
        self.engine.execute(_DDL % self.table(), internal=True)
        result = self.engine.execute(
            "SELECT name, increment_by, min_value, max_value, cycle_flag, "
            "cache_size, start_with, last_number FROM %s" % self.table(),
            fetch=True, internal=True)
        for row in result.rows:
            self.sequences[row[0].upper()] = Sequence(
                row[0], increment_by=row[1], min_value=row[2], max_value=row[3],
                cycle=(row[4] == "Y"), cache=row[5], start_with=row[6],
                last_number=row[7])
        self.loaded = True

    def flush(self):
        """Write back the counters this statement moved."""
        if not self.dirty:
            return
        for name in sorted(self.dirty):
            sequence = self.sequences.get(name)
            if sequence is not None:
                self.engine.execute(
                    "UPDATE %s SET last_number = ? WHERE name = ?" % self.table(),
                    [sequence.last_number, sequence.name], internal=True)
        self.dirty.clear()

    # -- the statements ---------------------------------------------------

    def create(self, node, replace=False, schema=None):
        """``schema``: the current schema the CREATE runs in.  Sequences are
        kept by bare name -- found from every schema, as an application's
        schemas share theirs through synonyms -- unless another schema made
        one of the same name: Oracle lets each have its own, and this one is
        then kept as SCHEMA.NAME, which that schema's code finds first."""
        self.ensure()
        key = node.name.upper()
        schema = schema.upper() if schema else None
        if "." not in key and key in self.sequences and schema \
                and self.owners.get(key) not in (None, schema):
            key = "%s.%s" % (schema, key)
        if key in self.sequences and not replace:
            raise errors.PlsqlError(
                -955, "name is already used by an existing object")
        sequence = Sequence(
            key if "." in key and "." not in node.name else node.name,
            increment_by=node.increment_by,
            min_value=node.min_value, max_value=node.max_value,
            cycle=node.cycle, cache=node.cache, start_with=node.start_with)
        self.sequences[key] = sequence
        self.owners[key] = schema
        self.engine.execute("DELETE FROM %s WHERE name = ?" % self.table(), [key],
                            internal=True)
        self.engine.execute(
            "INSERT INTO %s (name, increment_by, min_value, max_value, "
            "cycle_flag, cache_size, start_with, last_number) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)" % self.table(),
            [key, sequence.increment_by, sequence.min_value,
             sequence.max_value, "Y" if sequence.cycle else "N",
             sequence.cache, sequence.start_with, None], internal=True)
        self.current.pop(key, None)

    def drop(self, name):
        self.ensure()
        key = self._key(name)
        existed = self.sequences.pop(key, None) is not None
        self.engine.execute("DELETE FROM %s WHERE name = ?" % self.table(), [key],
                            internal=True)
        self.current.pop(key, None)
        self.dirty.discard(key)
        return existed

    def alter(self, node):
        """Apply ``ALTER SEQUENCE`` to the emulated store.

        Only the fields set on ``node`` change -- a bare ``ALTER
        SEQUENCE s MINVALUE 10;`` leaves the counter, start_with and
        everything else alone.  RESTART clears ``last_number`` so the
        next NEXTVAL hands back ``start_with``; ``RESTART START WITH
        n`` first sets start_with to n.  The row in the catalog is
        updated to match.
        """
        self.ensure()
        key = self._key(node.name)
        sequence = self.sequences.get(key)
        if sequence is None:
            raise errors.PlsqlError(
                -2289, "sequence %s does not exist" % key)
        if node.start_with is not None:
            sequence.start_with = _whole(node.start_with)
        if node.increment_by is not None:
            sequence.increment_by = _whole(node.increment_by) or 1
        if node.min_value is not None:
            sequence.min_value = _whole(node.min_value)
        if node.max_value is not None:
            sequence.max_value = _whole(node.max_value)
        if node.cycle is not None:
            sequence.cycle = node.cycle
        if node.cache is not None:
            sequence.cache = _whole(node.cache)
        if node.restart:
            # The next NEXTVAL hands back start_with -- which may have
            # just been set by RESTART START WITH n in the same node.
            sequence.last_number = None
            self.current.pop(key, None)
        self.engine.execute(
            "UPDATE %s SET increment_by = ?, min_value = ?, "
            "max_value = ?, cycle_flag = ?, cache_size = ?, "
            "start_with = ?, last_number = ? WHERE name = ?"
            % self.table(),
            [sequence.increment_by, sequence.min_value,
             sequence.max_value, "Y" if sequence.cycle else "N",
             sequence.cache, sequence.start_with,
             sequence.last_number, key],
            internal=True)
        self.dirty.discard(key)

    def rename(self, old, new):
        """``RENAME old TO new`` for a sequence: the counter goes with it."""
        self.ensure()
        self.flush()
        source, target = old.upper(), new.upper()
        if source not in self.sequences:
            raise errors.PlsqlError(-2289, "sequence %s does not exist" % source)
        if target in self.sequences:
            raise errors.PlsqlError(-955, "name is already used by an existing object")
        sequence = self.sequences.pop(source)
        sequence.name = target
        self.sequences[target] = sequence
        if source in self.current:
            self.current[target] = self.current.pop(source)
        self.engine.execute("UPDATE %s SET name = ? WHERE name = ?" % self.table(),
                            [target, source], internal=True)

    def _schema(self):
        """The schema names resolve in now: the running stored unit's owner,
        else the session's current schema."""
        plsql = getattr(self.engine, "plsql", None)
        stack = getattr(plsql, "_definer_schemas", None) or []
        if stack and stack[-1]:
            return str(stack[-1]).upper()
        current = getattr(plsql, "_explicit_schema", None)
        return str(current).upper() if current else None

    def exists(self, name):
        self.ensure()
        return self._key(name) in self.sequences

    def _key(self, name):
        """The stored name for ``name``.  Sequences are kept by bare name, so
        SCHEMA.SEQ -- app_www.app_student_seq.nextval, legal Oracle --
        is the sequence SEQ when no sequence is stored under the full name."""
        key = (name or "").upper()
        if "." not in key:
            schema = self._schema()
            if schema and "%s.%s" % (schema, key) in self.sequences:
                return "%s.%s" % (schema, key)     # this schema's own of that name
            return key
        if key not in self.sequences and "." in key:
            bare = key.rsplit(".", 1)[1]
            if bare in self.sequences:
                return bare
        return key

    # -- the functions ----------------------------------------------------

    def nextval(self, name):
        try:
            return self._nextval(name)
        except errors.PlsqlError as exc:
            # SQLite reports any exception from a function as one opaque
            # message.  Keep the real one so the engine can put it back.
            self.pending_error = exc
            raise

    def currval(self, name):
        try:
            return self._currval(name)
        except errors.PlsqlError as exc:
            self.pending_error = exc
            raise

    def _nextval(self, name):
        self.ensure()
        key = self._key(name)
        sequence = self.sequences.get(key)
        if sequence is None:
            raise errors.PlsqlError(-2289, "sequence %s does not exist" % key)
        value = sequence.advance()
        self.current[key] = value
        self.dirty.add(key)
        return value

    def _currval(self, name):
        self.ensure()
        key = self._key(name)
        if key not in self.sequences:
            raise errors.PlsqlError(-2289, "sequence %s does not exist" % key)
        if key not in self.current:
            # Oracle's own wording, and its own rule: CURRVAL means "what this
            # session last took", so before a NEXTVAL there is nothing to say.
            raise errors.PlsqlError(
                -8002, "sequence %s.CURRVAL is not yet defined in this session"
                % key)
        return self.current[key]


# ---------------------------------------------------------------------------
# DuckDB: translate the option list and let the engine do the rest
# ---------------------------------------------------------------------------

def native_alter_statements(node, dialect=None):
    """``ALTER SEQUENCE`` as the native-sequence engines spell it.

    Returns a list because the standard splits what Oracle writes as
    one statement across several: Postgres takes most options in one
    ``ALTER SEQUENCE`` but spells ``RESTART`` as a separate clause
    (``RESTART`` with no value, or ``RESTART WITH n``); DuckDB only
    accepts a small subset here (no RESTART, no CYCLE change), so the
    unsupported pieces are silently dropped on that engine's path --
    the ones the test suite actually exercises are RESTART and
    INCREMENT BY.
    """
    parts = ["ALTER SEQUENCE %s" % node.name]
    if node.increment_by is not None:
        parts.append("INCREMENT BY %d" % node.increment_by)
    if node.min_value is not None:
        parts.append("MINVALUE %d" % _whole(node.min_value))
    if node.max_value is not None:
        parts.append("MAXVALUE %d" % _whole(node.max_value))
    if node.cycle is True:
        parts.append("CYCLE")
    elif node.cycle is False:
        parts.append("NO CYCLE")
    if node.restart:
        # ``RESTART`` resets to start_with; ``RESTART WITH n`` to n.
        # Postgres's ``START WITH`` option also exists as an ALTER
        # SEQUENCE clause -- when the author wrote plain
        # ``START WITH n`` (no RESTART), update start_with but don't
        # reset the counter.
        if node.start_with is not None:
            # Oracle writes RESTART START WITH n and rejects Postgres's
            # RESTART WITH n outright (ORA-03048 on the WITH). The input
            # here was Oracle's spelling in the first place -- the book's
            # data.sql ends with a resync per sequence -- so re-emitting it
            # in another dialect took the whole seed down on the engine that
            # needs nothing rewritten at all.
            parts.append("RESTART START WITH %d" % node.start_with
                         if dialect == "oracle"
                         else "RESTART WITH %d" % node.start_with)
        else:
            parts.append("RESTART")
    elif node.start_with is not None:
        parts.append("START WITH %d" % node.start_with)
    return [" ".join(parts)]


def oracle_create(node):
    """Oracle's CREATE SEQUENCE, as Oracle spells it.

    Not the same text as DuckDB's: Oracle writes NOCYCLE as one word and takes
    CACHE / NOCACHE, which DuckDB has no equivalent for. The node is what the
    parser kept of the statement, so this is the one place the original
    spelling has to be put back together.
    """
    parts = ["CREATE"]
    if node.or_replace:
        parts.append("OR REPLACE")
    parts.append("SEQUENCE %s" % node.name)
    if node.start_with is not None:
        parts.append("START WITH %d" % node.start_with)
    parts.append("INCREMENT BY %d" % node.increment_by)
    parts.append("MINVALUE %d" % _whole(node.min_value) if node.min_value is not None
                 else "NOMINVALUE")
    parts.append("MAXVALUE %d" % _whole(node.max_value) if node.max_value is not None
                 else "NOMAXVALUE")
    parts.append("CYCLE" if node.cycle else "NOCYCLE")
    if node.cache is not None:
        # Oracle refuses CACHE 1; it means "do not cache", which is NOCACHE.
        parts.append("CACHE %d" % node.cache if node.cache > 1 else "NOCACHE")
    return " ".join(parts)


def duckdb_create(node):
    """Oracle's CREATE SEQUENCE as DuckDB spells it."""
    parts = ["CREATE"]
    if node.or_replace:
        parts.append("OR REPLACE")
    parts.append("SEQUENCE %s" % node.name)
    if node.start_with is not None:
        parts.append("START WITH %d" % node.start_with)
    parts.append("INCREMENT BY %d" % node.increment_by)
    if node.min_value is not None:
        parts.append("MINVALUE %d" % _whole(node.min_value))
    if node.max_value is not None:
        parts.append("MAXVALUE %d" % _whole(node.max_value))
    # CACHE has no DuckDB equivalent, and none is needed: it is a performance
    # hint about how many numbers to reserve, not a promise about the values.
    parts.append("CYCLE" if node.cycle else "NO CYCLE")
    return " ".join(parts)
