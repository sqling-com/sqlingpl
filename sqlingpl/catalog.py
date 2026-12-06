"""Persistent store for stored program units.

``CREATE OR REPLACE PROCEDURE`` writes its source into a table inside the
SQLite/DuckDB database, so a procedure created in one session is callable from
the next -- and the .db file carries its own code, as an Oracle schema does.

Source text is stored, not a pickled AST: an AST would break the moment a node
class changed, whereas source survives upgrades and can be listed back to the
user (``SELECT text FROM user_source``).  Re-parsing on first use is cheap and
the result is cached for the session.

The table mirrors Oracle's ``USER_OBJECTS`` / ``USER_SOURCE`` closely enough to
be familiar:

    sqlingpl_source(name, type, source, created, last_ddl)
"""

from __future__ import annotations

import datetime

from . import errors

TABLE = "sqlingpl_source"

# The unit kinds that share one name with each other (and with tables and
# views) in Oracle; a trigger's name is in a namespace of its own.
_ONE_NAMESPACE = {"PACKAGE", "PROCEDURE", "FUNCTION", "TYPE", "SYNONYM"}

_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    name      VARCHAR PRIMARY KEY,
    type      VARCHAR NOT NULL,
    source    TEXT NOT NULL,
    created   VARCHAR,
    last_ddl  VARCHAR,
    owner     VARCHAR
)
"""

TEMP_TABLE = "sqlingpl_temp_table"

# Which tables hold session data rather than stored data, and when their rows
# are discarded.  The definition is permanent, as Oracle's is; only the rows
# come and go.
_TEMP_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    name       VARCHAR PRIMARY KEY,
    on_commit  VARCHAR NOT NULL
)
"""

SYNONYM_TABLE = "sqlingpl_synonym"

# Every synonym CREATE SYNONYM made, as USER_SYNONYMS / ALL_SYNONYMS list
# them. A synonym is not one thing here -- a view for a table, a catalog
# entry for a package, nothing at all when the name already answers -- so
# this is the one place all of them are named. OWNER is PUBLIC for a public one.
_SYNONYM_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    owner         VARCHAR NOT NULL,
    synonym_name  VARCHAR NOT NULL,
    table_owner   VARCHAR,
    table_name    VARCHAR NOT NULL,
    db_link       VARCHAR
)
"""

OBJECT_COLUMN_TABLE = "sqlingpl_object_column"

# Tables with a column of an object type, by the CREATE TABLE that made them.
# Such a column is stored as one column per attribute; which ones, and of what
# type, is worked out again from this text when a session opens -- without it
# a later session knew nothing of the split, and addr_t('Elm', 'Miami') in an
# INSERT, or p.home.city in a query, met columns it could not account for.
_OBJECT_COLUMN_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    name  VARCHAR PRIMARY KEY,
    ddl   VARCHAR NOT NULL
)
"""

LINK_TABLE = "sqlingpl_db_link"

# Database links, which this interpreter cannot follow and keeps anyway. A
# reference through one is read as the local table of that name, so the link
# itself would otherwise vanish from the schema entirely -- and it is real
# information about how the application is put together, the same way an
# unenforceable foreign key is. Kept here, USER_DB_LINKS answers as Oracle's
# does, and a backend that can follow a link has the name and the service it
# needs.
#
# No password column. Nothing here can use one, Oracle's own USER_DB_LINKS does
# not hand it back either, and a credential written to a file for no reader is a
# liability rather than a record.
_LINK_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    name     VARCHAR PRIMARY KEY,
    userid   VARCHAR,
    host     VARCHAR,
    created  VARCHAR
)
"""

USER_TABLE = "sqlingpl_user"

# Users declared by ``CREATE USER``. In Oracle a user is a schema, and sqlingpl
# treats it the same way: the schema is attached, the row here records who
# owns it. Oracle's ALL_USERS / DBA_USERS / USER_USERS read this back.
#
# No password column, for the same reason USER_DB_LINKS has none: nothing here
# can validate a credential and Oracle's own views hide it too. IDENTIFIED BY
# is parsed and thrown away.
#
# ``user_id`` is a monotonically assigned integer, matching what Oracle hands
# back so a form or a report that joins on it gets a stable number.
#
# Session vs global: users live for the session, as database links do. A
# fresh interpreter starts with only the running user; anything ``CREATE USER``
# declared is gone. That matches every other declared-and-recorded object here.
_USER_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    username             VARCHAR PRIMARY KEY,
    user_id              INTEGER NOT NULL,
    default_tablespace   VARCHAR,
    temporary_tablespace VARCHAR,
    account_status       VARCHAR DEFAULT 'OPEN' NOT NULL,
    created              VARCHAR
)
"""

VIEW_TABLE = "sqlingpl_view"

# View definitions recorded by CREATE VIEW. SQLite's own sqlite_master carries
# this text in the ``main`` schema, but a dictionary view sitting in
# ``sqlingpl_sys`` cannot cross-schema-reference it -- SQLite refuses that with
# "view <x> cannot reference objects in database main". So sqlingpl keeps its
# own copy here, in the same schema the dictionary lives in, and USER_VIEWS
# reads the text from this table.
_VIEW_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    view_name VARCHAR PRIMARY KEY,
    text      TEXT NOT NULL,
    created   VARCHAR
)
"""

CONSTRAINT_TABLE = "sqlingpl_constraint"

# Constraints declared by ALTER TABLE, which is how an Oracle export declares
# them all.  A unique or primary key becomes a real unique index and is
# enforced; a foreign key or check cannot be, and is kept here anyway -- an
# application reads this to know how its tables relate, Forms builds
# master-detail blocks from exactly this, and losing it silently would leave a
# migrated schema looking as though it had no keys at all.
#
# STATUS says which of the two happened, in Oracle's own vocabulary.
_CONSTRAINT_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    owner            VARCHAR NOT NULL,
    table_name       VARCHAR NOT NULL,
    constraint_name  VARCHAR NOT NULL,
    constraint_type  VARCHAR NOT NULL,
    columns          VARCHAR,
    references_what  VARCHAR,
    status           VARCHAR,
    PRIMARY KEY (owner, table_name, constraint_name)
)
"""

TRIGGER_TABLE = "sqlingpl_trigger"

# Triggers, pulled apart into the columns USER_TRIGGERS publishes.  The source
# is already in sqlingpl_source, so this is not where a trigger is kept -- it is
# what makes the header *queryable*: "which triggers fire on EMP, and when".
# Forms generates master-detail code from questions like that, and a schema
# whose triggers are invisible looks like a schema that has none.
#
# STATUS *is* a column: triggers now fire, and ALTER TRIGGER ENABLE / DISABLE
# has to be able to say which ones do.  Older databases that predate this
# column get it filled in by an idempotent ALTER TABLE in ensure_triggers.
_TRIGGER_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    owner             VARCHAR NOT NULL,
    trigger_name      VARCHAR NOT NULL,
    trigger_type      VARCHAR,
    triggering_event  VARCHAR,
    table_owner       VARCHAR,
    base_object_type  VARCHAR,
    table_name        VARCHAR,
    column_name       VARCHAR,
    referencing_names VARCHAR,
    when_clause       TEXT,
    action_type       VARCHAR,
    description       VARCHAR,
    trigger_body      TEXT,
    status            VARCHAR DEFAULT 'ENABLED' NOT NULL,
    PRIMARY KEY (owner, trigger_name)
)
"""

COMMENT_TABLE = "sqlingpl_comment"

# Object comments.  A table comment has an empty column_name, which keeps one
# primary key over both kinds.
_COMMENT_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    object_name  VARCHAR NOT NULL,
    column_name  VARCHAR NOT NULL,
    object_type  VARCHAR NOT NULL,
    comments     VARCHAR,
    PRIMARY KEY (object_name, column_name)
)
"""

ROLE_TABLE = "sqlingpl_role"

# Roles declared by CREATE ROLE. Session-scoped, same as users and links: a
# fresh interpreter starts empty and the roles a script declares live only for
# that session.  ``authentication_type`` mirrors Oracle's column: sqlingpl
# never authenticates, so every row records ``NONE``.
_ROLE_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    role                 VARCHAR PRIMARY KEY,
    authentication_type  VARCHAR DEFAULT 'NONE' NOT NULL,
    common               VARCHAR DEFAULT 'NO' NOT NULL,
    created              VARCHAR
)
"""

CONTEXT_TABLE = "sqlingpl_context"

# Application-context namespaces declared by CREATE CONTEXT. Session-scoped,
# like users and roles. Oracle binds a namespace to a package -- only that
# package may SET_CONTEXT on it -- and records the pair in DBA_CONTEXT; we
# record the same pair, which is what a script reads back and what a dump
# writes out. ``context_type`` mirrors Oracle's column: ACCESSED LOCALLY is the
# default, ACCESSED GLOBALLY and INITIALIZED EXTERNALLY / GLOBALLY the clauses
# a declaration may carry.
# "package" is quoted: PACKAGE is a reserved word in MariaDB's Oracle mode, and
# the CREATE failing there took every dictionary view with it (install stops at
# the first catalog table it cannot make).
_CONTEXT_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    namespace     VARCHAR PRIMARY KEY,
    schema_name   VARCHAR,
    "package"     VARCHAR NOT NULL,
    context_type  VARCHAR DEFAULT 'ACCESSED LOCALLY' NOT NULL,
    created       VARCHAR
)
"""

GRANT_TABLE = "sqlingpl_grant"

# All grants sit in one table with a ``grant_type`` discriminator; the
# dictionary views split them back apart into ROLE_ROLE_PRIVS, ROLE_SYS_PRIVS,
# ROLE_TAB_PRIVS, DBA_SYS_PRIVS, DBA_TAB_PRIVS, USER_ROLE_PRIVS, and friends.
# ``grantee_type`` says whether the grantee is a user or a role -- a name
# alone cannot answer that, and each dictionary view wants the answer.
#
# For ROLE grants (giving a role to a user or another role):
#     grant_type='ROLE', privilege=<role_name>, owner=NULL,
#     object_name=NULL, column_name=''
# For SYSTEM grants (CREATE TABLE, SELECT ANY TABLE, ...):
#     grant_type='SYSTEM', privilege=<sys_priv>, owner=NULL,
#     object_name=NULL, column_name=''
# For OBJECT grants (SELECT on emp, INSERT on dept.emp):
#     grant_type='OBJECT', privilege=<obj_priv>, owner=<schema>,
#     object_name=<table>, column_name=''  (or column name)
#
# ``admin_option`` applies to ROLE and SYSTEM grants (WITH ADMIN OPTION);
# ``grantable`` applies to OBJECT grants (WITH GRANT OPTION); the two are kept
# separate so a dictionary view can serve the right column without translating.
_GRANT_DDL = """
CREATE TABLE IF NOT EXISTS %s (
    grantee        VARCHAR NOT NULL,
    grantee_type   VARCHAR NOT NULL,
    grant_type     VARCHAR NOT NULL,
    privilege      VARCHAR NOT NULL,
    owner          VARCHAR DEFAULT '' NOT NULL,
    object_name    VARCHAR DEFAULT '' NOT NULL,
    column_name    VARCHAR DEFAULT '' NOT NULL,
    admin_option   VARCHAR DEFAULT 'NO' NOT NULL,
    grantable      VARCHAR DEFAULT 'NO' NOT NULL,
    default_role   VARCHAR DEFAULT 'YES' NOT NULL,
    granted_by     VARCHAR,
    created        VARCHAR,
    PRIMARY KEY (grantee, grant_type, privilege, owner, object_name, column_name)
)
"""

def _split(name, default_owner):
    """``("HR", "EMP")`` from "hr.emp", or the default owner from "emp".

    Oracle convention: unquoted identifiers fold to uppercase; quoted
    identifiers keep their case AND the quotes come off.  A SQL*Plus
    export writes every identifier in quoted form (``"STOCKS"."FOO"``),
    so without the unquoting pass the catalog stores ``"STOCKS"`` as
    the owner and ``"FOO"`` as the name -- the quotes then surface
    in USER_TRIGGERS and other dictionary views as literal
    characters in the row value, and the owner never matches
    SESSION_USER so USER_* filters return nothing.
    """
    if not name:
        return default_owner.upper(), None

    def unquote(part):
        part = part.strip()
        if len(part) >= 2 and part.startswith('"') and part.endswith('"'):
            # Doubled "" inside a quoted identifier is one literal ".
            return part[1:-1].replace('""', '"')
        return part.upper()

    owner_part, dot, rest_part = name.strip().partition(".")
    if dot:
        return unquote(owner_part), unquote(rest_part)
    return default_owner.upper(), unquote(owner_part)


# A package's spec and body are separate objects, keyed apart by this suffix.
# The character has to be one no valid Oracle identifier can hold. NUL used to
# work everywhere, but Postgres (and pgLite in the browser) refuse NUL bytes
# in TEXT columns; SOH (\x01) survives every driver we support and still
# cannot appear in an identifier.
BODY_SUFFIX = "\x01BODY"
# A trigger with the name of a procedure or package (Oracle keeps triggers in a
# namespace of their own) is stored under its name and this.
TRIGGER_SUFFIX = "\x01TRIGGER"


class Catalog:
    """Reads and writes stored program source in the attached database."""

    def __init__(self, engine):
        self.engine = engine
        self._ready = False
        self._comments_ready = False
        self._constraints_ready = False
        self._temp_ready = False
        self._object_columns_ready = False
        self._synonyms_ready = False
        self._triggers_ready = False
        self._links_ready = False
        self._users_ready = False
        self._views_ready = False
        self._roles_ready = False
        self._grants_ready = False

    def _exec(self, sql, params=None, **kwargs):
        """Every catalog read/write is bookkeeping -- never a user
        statement.  Default ``internal=True`` so trace_hook listeners
        (the Playground's Translate pane, formsrt's SQL log) don't
        see our catalog probes alongside the operator's SQL.  Earlier
        sites spelled ``internal=True`` by hand; this helper makes it
        the default and lets a caller still override by passing
        ``internal=False`` explicitly (nothing in catalog does).
        """
        kwargs.setdefault("internal", True)
        return self.engine.execute(sql, params, **kwargs)

    def table(self, name):
        """Where this table lives -- the system database, when there is one."""
        return self.engine.system_table(name)

    # The session may not create a table here, and the catalog is the
    # runtime's own bookkeeping rather than anything the application asked
    # for. An Oracle application user with no DDL right is the ordinary case,
    # not a broken one: NORTHWIND could not open a single form, because every
    # name lookup went through a CREATE TABLE and came back ORA-01031 --
    # which says nothing about what was attempted. The database holds its own
    # PL/SQL and resolves it natively, so an unavailable catalog is an empty
    # one: reads answer nothing, and only a write that needed it complains.
    _NO_PRIVILEGE = (-1031, -1950, -1536)

    def unavailable_reason(self):
        """Why there is no catalog, or None when there is one."""
        return getattr(self, "_unavailable", None)

    def ensure(self):
        if self._ready:
            return
        if getattr(self, "_unavailable", None):
            return
        try:
            # internal: creating the catalog table must not disturb whatever
            # transaction the user has open.  Under the usual DDL rule this
            # would commit their pending work as a side effect of a name
            # lookup that happened to miss.
            self._exec(_DDL % self.table(TABLE), internal=True)
            self._ensure_owner_column()
            self.engine.invalidate_schema_cache()
            self._ready = True
        except errors.PlsqlError as condition:
            if condition.code in self._NO_PRIVILEGE:
                self._unavailable = str(condition).split("\n")[0]
                return
            # Already a diagnosed condition -- typically a bad path or a file
            # belonging to the other engine.  Wrapping it would bury the point.
            raise
        except Exception as exc:
            raise errors.PlsqlError(
                -1031, "cannot create the program catalog: %s" % exc) from exc

    def _no_catalog_to_write(self, what):
        return errors.PlsqlError(
            -1031, "cannot record %s: the program catalog could not be "
                   "created in this schema (%s). Grant CREATE TABLE, or "
                   "create the unit in the database itself."
                   % (what, self._unavailable))

    def ensure_comments(self):
        """The table comments live in.  The views over it are the dictionary's."""
        if self._comments_ready:
            return
        self._exec(_COMMENT_DDL % self.table(COMMENT_TABLE),
                            internal=True)
        self.engine.invalidate_schema_cache()
        self._comments_ready = True

    def set_comment(self, object_type, name, column, text):
        """Record one comment.  ``text`` of None removes it, as in Oracle."""
        self.ensure_comments()
        key, column_key = name.upper(), (column or "").upper()
        self._exec(
            "DELETE FROM %s WHERE object_name = ? AND column_name = ?"
            % self.table(COMMENT_TABLE), [key, column_key])
        if text is not None:
            self._exec(
                "INSERT INTO %s (object_name, column_name, object_type, "
                "comments) VALUES (?, ?, ?, ?)" % self.table(COMMENT_TABLE),
                [key, column_key, object_type, text])

    def comments_for(self, name):
        """``{column_name_or_"": comment}`` for one table."""
        self.ensure_comments()
        result = self._exec(
            "SELECT column_name, comments FROM %s WHERE object_name = ?"
            % self.table(COMMENT_TABLE), [name.upper()], fetch=True)
        return {row[0]: row[1] for row in result.rows}

    def drop_comments(self, name):
        """Dropping an object drops what was said about it."""
        self.ensure_comments()
        self._exec(
            "DELETE FROM %s WHERE object_name = ?" % self.table(COMMENT_TABLE),
            [name.upper()])

    def record_temp_table(self, name, on_commit):
        self.ensure_temp_tables()
        self._exec(
            "DELETE FROM %s WHERE name = ?" % self.table(TEMP_TABLE),
            [name.upper()])
        self._exec(
            "INSERT INTO %s (name, on_commit) VALUES (?, ?)"
            % self.table(TEMP_TABLE), [name.upper(), on_commit])

    def forget_temp_table(self, name):
        """Remove the catalog row for a temp table whose definition
        was dropped (Oracle 18c PRIVATE ``ON COMMIT DROP DEFINITION``).
        """
        self.ensure_temp_tables()
        self._exec(
            "DELETE FROM %s WHERE name = ?" % self.table(TEMP_TABLE),
            [name.upper()])

    def temp_tables(self, on_commit=None):
        """``[name]`` -- the session-data tables, optionally by discard rule."""
        self.ensure_temp_tables()
        sql = "SELECT name FROM %s" % self.table(TEMP_TABLE)
        params = []
        if on_commit is not None:
            sql += " WHERE on_commit = ?"
            params.append(on_commit)
        try:
            result = self._exec(sql, params, fetch=True, internal=True)
            return [row[0] for row in result.rows]
        except errors.PlsqlError:
            return []

    def ensure_synonyms(self):
        if self._synonyms_ready:
            return
        self._exec(_SYNONYM_DDL % self.table(SYNONYM_TABLE), internal=True)
        self.engine.invalidate_schema_cache()
        self._synonyms_ready = True

    def record_synonym(self, owner, name, table_owner, table_name, db_link=None):
        """One synonym, replacing any of the same owner and name (OR REPLACE)."""
        self.ensure_synonyms()
        table = self.table(SYNONYM_TABLE)
        self._exec("DELETE FROM %s WHERE owner = ? AND synonym_name = ?" % table,
                   [owner.upper(), name.upper()], internal=True)
        self._exec("INSERT INTO %s (owner, synonym_name, table_owner, table_name, db_link)"
                   " VALUES (?, ?, ?, ?, ?)" % table,
                   [owner.upper(), name.upper(), table_owner and table_owner.upper(),
                    table_name.upper(), db_link and db_link.upper()], internal=True)

    def forget_synonym(self, owner, name):
        self.ensure_synonyms()
        self._exec("DELETE FROM %s WHERE owner = ? AND synonym_name = ?"
                   % self.table(SYNONYM_TABLE), [owner.upper(), name.upper()], internal=True)

    def ensure_object_columns(self):
        if self._object_columns_ready:
            return
        self._exec(_OBJECT_COLUMN_DDL % self.table(OBJECT_COLUMN_TABLE), internal=True)
        self.engine.invalidate_schema_cache()
        self._object_columns_ready = True

    def record_object_table(self, name, ddl):
        self.ensure_object_columns()
        table = self.table(OBJECT_COLUMN_TABLE)
        self._exec("DELETE FROM %s WHERE name = ?" % table, [name.upper()], internal=True)
        self._exec("INSERT INTO %s (name, ddl) VALUES (?, ?)" % table, [name.upper(), ddl],
                   internal=True)

    def forget_object_table(self, name):
        self.ensure_object_columns()
        self._exec("DELETE FROM %s WHERE name = ?" % self.table(OBJECT_COLUMN_TABLE),
                   [name.upper()], internal=True)

    def object_tables(self):
        """``[(name, ddl)]`` -- every table with an object-type column."""
        try:
            self.ensure_object_columns()
            result = self._exec("SELECT name, ddl FROM %s ORDER BY name"
                                % self.table(OBJECT_COLUMN_TABLE), fetch=True, internal=True)
            return [(row[0], row[1]) for row in result.rows]
        except errors.PlsqlError:
            return []

    def ensure_temp_tables(self):
        if self._temp_ready:
            return
        self._exec(_TEMP_DDL % self.table(TEMP_TABLE), internal=True)
        self.engine.invalidate_schema_cache()
        self._temp_ready = True

    def ensure_triggers(self):
        if self._triggers_ready:
            return
        self._exec(_TRIGGER_DDL % self.table(TRIGGER_TABLE),
                            internal=True)
        # A database written before triggers could fire has no status column.
        self._add_missing_column(TRIGGER_TABLE, "status",
                                 "VARCHAR DEFAULT 'ENABLED' NOT NULL")
        self.engine.invalidate_schema_cache()
        self._triggers_ready = True

    def record_trigger(self, header, default_owner, status="ENABLED"):
        """Store one parsed trigger header, replacing any of the same name.

        A ``CREATE OR REPLACE`` resets the enablement to ``ENABLED`` -- same
        rule Oracle applies. Callers that want a specific state (backfill
        preserving legacy rows, tests staging DISABLED triggers) can override.
        """
        self.ensure_triggers()
        owner, name = _split(header.name, default_owner)
        table_owner, table = _split(header.table_name, owner)
        self._exec(
            "DELETE FROM %s WHERE owner = ? AND trigger_name = ?"
            % self.table(TRIGGER_TABLE), [owner, name])
        self._exec(
            "INSERT INTO %s (owner, trigger_name, trigger_type, "
            "triggering_event, table_owner, base_object_type, table_name, "
            "column_name, referencing_names, when_clause, action_type, "
            "description, trigger_body, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            % self.table(TRIGGER_TABLE),
            [owner, name, header.trigger_type, header.triggering_event,
             table_owner if table else None, header.base_object_type, table,
             header.column_name, header.referencing_names,
             header.when_clause, header.action_type, header.description,
             header.body, status])

    def set_trigger_status(self, name, enabled, default_owner):
        """``ALTER TRIGGER ... ENABLE|DISABLE``.  True if a row was updated.

        A trigger the session never declared is not an error here: Oracle's
        ALTER TRIGGER against a missing name is, but that check belongs at
        the interpreter (with a line number) rather than a silent SQL update
        against an empty rowset.
        """
        self.ensure_triggers()
        owner, key = _split(name, default_owner)
        status = "ENABLED" if enabled else "DISABLED"
        existing = self._exec(
            "SELECT COUNT(*) FROM %s WHERE owner = ? AND trigger_name = ?"
            % self.table(TRIGGER_TABLE), [owner, key], fetch=True)
        self._exec(
            "UPDATE %s SET status = ? WHERE owner = ? AND trigger_name = ?"
            % self.table(TRIGGER_TABLE), [status, owner, key])
        return bool(existing.rows and existing.rows[0][0])

    def set_table_triggers_status(self, table, enabled, default_owner):
        """``ALTER TABLE t DISABLE|ENABLE ALL TRIGGERS``.  Returns the
        number of rows updated.

        A seed script loading pre-numbered rows disables triggers so the
        row-level audit code doesn't rewrite CREATED_BY / CREATED_DATE,
        and so sequence-driven surrogate keys stay as given.  The
        enabling call afterwards reverts for live sessions.
        """
        self.ensure_triggers()
        owner, key = _split(table, default_owner)
        status = "ENABLED" if enabled else "DISABLED"
        result = self._exec(
            "SELECT COUNT(*) FROM %s WHERE table_owner = ? AND table_name = ?"
            % self.table(TRIGGER_TABLE), [owner, key], fetch=True)
        self._exec(
            "UPDATE %s SET status = ? WHERE table_owner = ? AND table_name = ?"
            % self.table(TRIGGER_TABLE), [status, owner, key])
        return int(result.rows[0][0]) if result.rows else 0

    def all_triggers(self):
        """Every recorded trigger, in the shape the interpreter's in-memory
        index wants: ``(owner, name, trigger_type, event, table_owner,
        base_object_type, table_name, when_clause, referencing_names, body,
        status)``.  One query loads the whole set; the index parses each body
        once and caches the AST alongside."""
        self.ensure_triggers()
        result = self._exec(
            "SELECT owner, trigger_name, trigger_type, triggering_event, "
            "table_owner, base_object_type, table_name, when_clause, "
            "referencing_names, trigger_body, status "
            "FROM %s" % self.table(TRIGGER_TABLE), fetch=True, internal=True)
        return result.rows

    def backfill_triggers(self, parse, default_owner):
        """Give a pre-existing database the trigger rows it never had.

        A database written by an earlier build holds the trigger *source* but
        no header rows, which would leave USER_OBJECTS listing triggers that
        USER_TRIGGERS says do not exist -- the kind of disagreement nobody
        thinks to check.  Two counts decide it, so the usual case costs one
        query and no writing at all.
        """
        self.ensure()
        if self.unavailable_reason():
            return                  # nothing stored here to backfill from
        self.ensure_triggers()
        counts = self._exec(
            "SELECT (SELECT COUNT(*) FROM %s WHERE type = 'TRIGGER'), "
            "(SELECT COUNT(*) FROM %s)"
            % (self.table(TABLE), self.table(TRIGGER_TABLE)),
            fetch=True, internal=True)
        if not counts.rows or counts.rows[0][0] <= counts.rows[0][1]:
            return
        result = self._exec(
            "SELECT name, source FROM %s WHERE type = 'TRIGGER'"
            % self.table(TABLE), fetch=True, internal=True)
        for name, source in result.rows:
            header = parse(source)
            # The stored key is authoritative: a header whose name could not
            # be read would otherwise land under an empty one.
            header.name = str(name).replace(TRIGGER_SUFFIX, "")
            self.record_trigger(header, default_owner)

    def drop_trigger(self, name, default_owner):
        """Forget one trigger's header.  True if there was one."""
        self.ensure_triggers()
        owner, key = _split(name, default_owner)
        existing = self._exec(
            "SELECT COUNT(*) FROM %s WHERE owner = ? AND trigger_name = ?"
            % self.table(TRIGGER_TABLE), [owner, key], fetch=True)
        self._exec(
            "DELETE FROM %s WHERE owner = ? AND trigger_name = ?"
            % self.table(TRIGGER_TABLE), [owner, key])
        return bool(existing.rows and existing.rows[0][0])

    def record_constraint(self, owner, table, name, kind, columns, references,
                          status="DISABLED"):
        """Remember one declared constraint, enforced or not."""
        self.ensure_constraints()
        self._exec(
            "DELETE FROM %s WHERE owner = ? AND table_name = ? "
            "AND constraint_name = ?" % self.table(CONSTRAINT_TABLE),
            [owner.upper(), table.upper(), name.upper()])
        self._exec(
            "INSERT INTO %s (owner, table_name, constraint_name, "
            "constraint_type, columns, references_what, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)" % self.table(CONSTRAINT_TABLE),
            [owner.upper(), table.upper(), name.upper(), kind,
             columns.upper(), references.upper(), status])

    def drop_constraint(self, owner, table, name):
        """Forget one declared constraint.  True if there was one."""
        self.ensure_constraints()
        found = self._exec(
            "SELECT constraint_type FROM %s WHERE owner = ? "
            "AND table_name = ? AND constraint_name = ?"
            % self.table(CONSTRAINT_TABLE),
            [owner.upper(), table.upper(), name.upper()], fetch=True)
        self._exec(
            "DELETE FROM %s WHERE owner = ? AND table_name = ? "
            "AND constraint_name = ?" % self.table(CONSTRAINT_TABLE),
            [owner.upper(), table.upper(), name.upper()])
        return bool(found.rows)

    def ensure_constraints(self):
        if self._constraints_ready:
            return
        self._exec(
            _CONSTRAINT_DDL % self.table(CONSTRAINT_TABLE), internal=True)
        # A table written before constraints could be enforced has no STATUS
        # column.  Every row in one is an unenforced constraint, which is what
        # a null reads as in the view.
        self._add_missing_column(CONSTRAINT_TABLE, "status", "VARCHAR")
        self.engine.invalidate_schema_cache()
        self._constraints_ready = True

    def ensure_links(self):
        if self._links_ready:
            return
        self._exec(_LINK_DDL % self.table(LINK_TABLE), internal=True)
        self.engine.invalidate_schema_cache()
        self._links_ready = True

    def record_link(self, name, userid=None, host=None):
        """Remember one database link, replacing any of the same name."""
        self.ensure_links()
        table = self.table(LINK_TABLE)
        self._exec("DELETE FROM %s WHERE name = ?" % table,
                            [name.upper()])
        self._exec(
            "INSERT INTO %s (name, userid, host, created) VALUES (?, ?, ?, ?)"
            % table,
            [name.upper(), userid, host,
             datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")])

    def drop_link(self, name):
        """Forget one database link.  True if there was one."""
        self.ensure_links()
        table = self.table(LINK_TABLE)
        found = self._exec(
            "SELECT name FROM %s WHERE name = ?" % table, [name.upper()],
            fetch=True)
        self._exec("DELETE FROM %s WHERE name = ?" % table,
                            [name.upper()])
        return bool(found.rows)

    def links(self):
        """Every recorded link, newest name order, as (name, userid, host)."""
        self.ensure_links()
        found = self._exec(
            "SELECT name, userid, host FROM %s ORDER BY name"
            % self.table(LINK_TABLE), fetch=True)
        return [tuple(row) for row in found.rows]

    def ensure_users(self):
        if self._users_ready:
            return
        self._exec(_USER_DDL % self.table(USER_TABLE), internal=True)
        self.engine.invalidate_schema_cache()
        self._users_ready = True

    def record_user(self, username, default_tablespace=None,
                    temporary_tablespace=None):
        """Remember one user, replacing any of the same name.

        Oracle's user IDs are integers; a new one gets the next number, and a
        replacement keeps the id it had -- reports that joined on it stay
        consistent across a DROP + re-CREATE.
        """
        self.ensure_users()
        table = self.table(USER_TABLE)
        upper = username.upper()
        existing = self._exec(
            "SELECT user_id FROM %s WHERE username = ?" % table,
            [upper], fetch=True)
        if existing.rows:
            user_id = int(existing.rows[0][0])
            self._exec("DELETE FROM %s WHERE username = ?" % table,
                                [upper])
        else:
            next_id = self._exec(
                "SELECT COALESCE(MAX(user_id), 100) + 1 FROM %s" % table,
                fetch=True)
            user_id = int(next_id.rows[0][0]) if next_id.rows else 101
        self._exec(
            "INSERT INTO %s (username, user_id, default_tablespace,"
            " temporary_tablespace, account_status, created)"
            " VALUES (?, ?, ?, ?, 'OPEN', ?)" % table,
            [upper, user_id, default_tablespace, temporary_tablespace,
             datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")])

    def drop_user(self, username):
        """Forget one user. True if there was one."""
        self.ensure_users()
        table = self.table(USER_TABLE)
        found = self._exec(
            "SELECT username FROM %s WHERE username = ?" % table,
            [username.upper()], fetch=True)
        self._exec("DELETE FROM %s WHERE username = ?" % table,
                            [username.upper()])
        return bool(found.rows)

    def users(self):
        """Every recorded user, in name order."""
        self.ensure_users()
        found = self._exec(
            "SELECT username, user_id, default_tablespace,"
            " temporary_tablespace, account_status, created FROM %s"
            " ORDER BY username" % self.table(USER_TABLE), fetch=True)
        return [tuple(row) for row in found.rows]

    def user_exists(self, username):
        """True when the name is a declared user. Grants against unknown users
        would leave orphans -- the interpreter checks with this first."""
        self.ensure_users()
        found = self._exec(
            "SELECT 1 FROM %s WHERE username = ?" % self.table(USER_TABLE),
            [username.upper()], fetch=True)
        return bool(found.rows)

    # -- roles ----------------------------------------------------------

    def ensure_roles(self):
        if self._roles_ready:
            return
        self._exec(_ROLE_DDL % self.table(ROLE_TABLE), internal=True)
        self.engine.invalidate_schema_cache()
        self._roles_ready = True

    def record_role(self, role_name):
        """Remember one role. Replaces any of the same name -- CREATE OR
        REPLACE ROLE isn't Oracle syntax, but DROP + CREATE within one
        script is common and the recording should not fight it."""
        self.ensure_roles()
        table = self.table(ROLE_TABLE)
        upper = role_name.upper()
        self._exec("DELETE FROM %s WHERE role = ?" % table, [upper])
        self._exec(
            "INSERT INTO %s (role, authentication_type, common, created)"
            " VALUES (?, 'NONE', 'NO', ?)" % table,
            [upper, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
        # Grants already made to this name belong to the role now.  An
        # export grants to roles it never creates (PURCH: 1,540 grants, no
        # CREATE ROLE), so they were recorded against a grantee of no known
        # kind and filed as a user -- and a later CREATE ROLE left the role
        # with no privileges at all.  Oracle would have refused those
        # grants (ORA-01917); here they wait for the role.  A real user of
        # the same name keeps its own.
        self.ensure_grants()
        try:
            is_user = self._exec("SELECT 1 FROM %s WHERE username = ?"
                                 % self.table(USER_TABLE), [upper], fetch=True).rows
        except Exception:
            is_user = []
        if not is_user:
            self._exec("UPDATE %s SET grantee_type = 'ROLE' WHERE grantee = ?"
                       " AND grantee_type = 'USER'" % self.table(GRANT_TABLE), [upper])

    def drop_role(self, role_name):
        """Forget one role, plus every grant it participates in on either
        side (grants the role received, and grants of the role to anyone).
        Returns True when there was a role to drop."""
        self.ensure_roles()
        self.ensure_grants()
        table = self.table(ROLE_TABLE)
        upper = role_name.upper()
        found = self._exec(
            "SELECT 1 FROM %s WHERE role = ?" % table, [upper], fetch=True)
        if not found.rows:
            return False
        self._exec("DELETE FROM %s WHERE role = ?" % table, [upper])
        # Grants of privileges TO this role, and grants OF this role to others.
        grants = self.table(GRANT_TABLE)
        self._exec(
            "DELETE FROM %s WHERE grantee = ?" % grants, [upper])
        self._exec(
            "DELETE FROM %s WHERE grant_type = 'ROLE' AND privilege = ?"
            % grants, [upper])
        return True

    # ---- application contexts -------------------------------------
    def ensure_contexts(self):
        if getattr(self, "_contexts_ready", False):
            return
        self._exec(_CONTEXT_DDL % self.table(CONTEXT_TABLE), internal=True)
        self.engine.invalidate_schema_cache()
        self._contexts_ready = True

    def add_context(self, namespace, package, schema=None,
                    context_type="ACCESSED LOCALLY", replace=False):
        """Record a CREATE CONTEXT. With ``replace`` an existing namespace is
        rebound to the new package, which is what OR REPLACE means; without it
        a second declaration of the same namespace is the caller's to refuse."""
        self.ensure_contexts()
        ns = str(namespace).upper()
        table = self.table(CONTEXT_TABLE)
        if replace:
            self._exec("DELETE FROM %s WHERE namespace = ?" % table, [ns])
        self._exec(
            'INSERT INTO %s (namespace, schema_name, "package", context_type, created)'
            " VALUES (?, ?, ?, ?, ?)" % table,
            [ns, (schema or None) and str(schema).upper(), str(package).upper(),
             context_type,
             datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")])

    def drop_context(self, namespace):
        """Forget one namespace. Returns True when there was one to drop."""
        self.ensure_contexts()
        ns = str(namespace).upper()
        table = self.table(CONTEXT_TABLE)
        found = self._exec("SELECT 1 FROM %s WHERE namespace = ?" % table,
                           [ns], fetch=True)
        if not found.rows:
            return False
        self._exec("DELETE FROM %s WHERE namespace = ?" % table, [ns])
        return True

    def context_exists(self, namespace):
        self.ensure_contexts()
        found = self._exec(
            "SELECT 1 FROM %s WHERE namespace = ?" % self.table(CONTEXT_TABLE),
            [str(namespace).upper()], fetch=True)
        return bool(found.rows)

    def context_package(self, namespace):
        """The package a namespace is bound to, or None when undeclared."""
        self.ensure_contexts()
        found = self._exec(
            'SELECT "package" FROM %s WHERE namespace = ?' % self.table(CONTEXT_TABLE),
            [str(namespace).upper()], fetch=True)
        return found.rows[0][0] if found.rows else None

    def role_exists(self, role_name):
        self.ensure_roles()
        found = self._exec(
            "SELECT 1 FROM %s WHERE role = ?" % self.table(ROLE_TABLE),
            [role_name.upper()], fetch=True)
        return bool(found.rows)

    def roles(self):
        """Every recorded role, in name order."""
        self.ensure_roles()
        found = self._exec(
            "SELECT role, authentication_type, common, created FROM %s"
            " ORDER BY role" % self.table(ROLE_TABLE), fetch=True)
        return [tuple(row) for row in found.rows]

    # -- grants ---------------------------------------------------------

    def ensure_grants(self):
        if self._grants_ready:
            return
        self._exec(_GRANT_DDL % self.table(GRANT_TABLE), internal=True)
        self.engine.invalidate_schema_cache()
        self._grants_ready = True

    def record_grant(self, *, grantee, grantee_type, grant_type, privilege,
                     owner=None, object_name=None, column_name="",
                     admin_option=False, grantable=False,
                     default_role=True, granted_by=None):
        """Store one grant. Upserts on the primary key so re-granting the
        same privilege updates admin/grantable/default flags rather than
        stacking."""
        self.ensure_grants()
        table = self.table(GRANT_TABLE)
        row = (
            grantee.upper(), grantee_type.upper(), grant_type.upper(),
            (privilege or "").upper(),
            (owner or "").upper(),
            (object_name or "").upper(),
            (column_name or "").upper(),
            "YES" if admin_option else "NO",
            "YES" if grantable else "NO",
            "YES" if default_role else "NO",
            (granted_by or "").upper() or None,
            datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        self._exec(
            "DELETE FROM %s WHERE grantee = ? AND grant_type = ?"
            " AND privilege = ? AND COALESCE(owner, '') = COALESCE(?, '')"
            " AND COALESCE(object_name, '') = COALESCE(?, '')"
            " AND column_name = ?" % table,
            [row[0], row[2], row[3], row[4], row[5], row[6]])
        self._exec(
            "INSERT INTO %s (grantee, grantee_type, grant_type, privilege,"
            " owner, object_name, column_name, admin_option, grantable,"
            " default_role, granted_by, created) VALUES"
            " (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)" % table, list(row))

    def revoke_grant(self, *, grantee, grant_type, privilege,
                     owner=None, object_name=None, column_name=""):
        """Remove one grant. Returns True if there was one. Missing grants
        on REVOKE mirror Oracle's forgiving no-op for role revokes; the
        interpreter still surfaces the "there was nothing to revoke" line
        when it wants to."""
        self.ensure_grants()
        table = self.table(GRANT_TABLE)
        found = self._exec(
            "SELECT 1 FROM %s WHERE grantee = ? AND grant_type = ?"
            " AND privilege = ? AND COALESCE(owner, '') = COALESCE(?, '')"
            " AND COALESCE(object_name, '') = COALESCE(?, '')"
            " AND column_name = ?" % table,
            [grantee.upper(), grant_type.upper(), (privilege or "").upper(),
             (owner or "").upper() or None,
             (object_name or "").upper() or None,
             (column_name or "").upper()], fetch=True)
        if not found.rows:
            return False
        self._exec(
            "DELETE FROM %s WHERE grantee = ? AND grant_type = ?"
            " AND privilege = ? AND COALESCE(owner, '') = COALESCE(?, '')"
            " AND COALESCE(object_name, '') = COALESCE(?, '')"
            " AND column_name = ?" % table,
            [grantee.upper(), grant_type.upper(), (privilege or "").upper(),
             (owner or "").upper() or None,
             (object_name or "").upper() or None,
             (column_name or "").upper()])
        return True

    def revoke_all_object(self, owner, object_name):
        """Drop every object grant for a schema.table -- called when the
        underlying object is dropped."""
        self.ensure_grants()
        self._exec(
            "DELETE FROM %s WHERE grant_type = 'OBJECT' AND owner = ?"
            " AND object_name = ?" % self.table(GRANT_TABLE),
            [(owner or "").upper(), (object_name or "").upper()])

    def grants(self):
        """Every recorded grant, in a stable order."""
        self.ensure_grants()
        found = self._exec(
            "SELECT grantee, grantee_type, grant_type, privilege, owner,"
            " object_name, column_name, admin_option, grantable,"
            " default_role, granted_by, created FROM %s"
            " ORDER BY grantee, grant_type, privilege, owner, object_name,"
            " column_name" % self.table(GRANT_TABLE), fetch=True)
        return [tuple(row) for row in found.rows]

    def ensure_views(self):
        if self._views_ready:
            return
        self._exec(_VIEW_DDL % self.table(VIEW_TABLE), internal=True)
        self.engine.invalidate_schema_cache()
        self._views_ready = True

    def record_view(self, view_name, sql):
        """Save the CREATE VIEW text so USER_VIEWS.text can serve it back.
        Any prior definition of the same name is replaced."""
        self.ensure_views()
        upper = view_name.upper()
        table = self.table(VIEW_TABLE)
        self._exec("DELETE FROM %s WHERE view_name = ?" % table,
                            [upper])
        self._exec(
            "INSERT INTO %s (view_name, text, created) VALUES (?, ?, ?)"
            % table,
            [upper, sql,
             datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")])

    def drop_view_text(self, view_name):
        """Forget one recorded view. Idempotent."""
        self.ensure_views()
        self._exec(
            "DELETE FROM %s WHERE view_name = ?" % self.table(VIEW_TABLE),
            [view_name.upper()])

    def reset(self):
        """Called after reconnecting to a different database."""
        self._ready = False
        self._comments_ready = False
        self._triggers_ready = False
        self._links_ready = False
        self._users_ready = False
        self._views_ready = False
        self._roles_ready = False
        self._grants_ready = False

    def _ensure_owner_column(self):
        """The owner column, added to a catalog written before it existed.

        A unit created without a schema in its name, after ALTER SESSION SET
        CURRENT_SCHEMA = APP, belongs to APP -- as in Oracle -- but is stored
        under its bare name (that is how every bundle already holds it).  The
        owner is what lets APP.F find it from another schema and run it as APP.
        Older catalogs have no column, and their units no owner (NULL).
        """
        self._add_missing_column(TABLE, "owner", "VARCHAR")

    def _add_missing_column(self, name, column, declaration):
        """Give a catalog table written by an older sqlingpl a column it lacks.

        The columns are read first and a plain ADD COLUMN issued only when this
        one is missing.  SQLite has no ADD COLUMN IF NOT EXISTS -- the clause is
        a syntax error there, which these retro-fits once swallowed, leaving old
        bundles without the column ("has no column named status"/"owner") --
        and a failed ADD would abort an in-flight transaction on Postgres.
        """
        table = self.table(name)
        try:
            columns = self.engine.adapter.table_columns(self.engine, table)
        except Exception:
            columns = set()
        if columns and column.upper() not in columns:
            self._exec("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, declaration),
                       internal=True)
            cache = getattr(self.engine, "_column_cache", None)
            if cache is not None:
                cache.clear()

    # -- writing --------------------------------------------------------

    def save(self, name, object_type, source, owner=None):
        self.ensure()
        if self.unavailable_reason():
            raise self._no_catalog_to_write("%s %s" % (object_type, name.upper()))
        key = self._key(name, object_type)
        now = datetime.datetime.now().isoformat(" ", "seconds")
        owner = owner.upper() if owner else None
        existing = self.load(name, object_type)
        if existing is not None and object_type == "TRIGGER":
            key = self._stored_key(name, object_type)
        if existing is None:
            held = self._exec("SELECT type FROM %s WHERE name = ?" % self.table(TABLE), [key], fetch=True)
            other = str(held.rows[0][0]).upper() if held and held.rows else None
            if other in _ONE_NAMESPACE and object_type in _ONE_NAMESPACE:
                # a procedure and a package (or function, type, synonym) of
                # one name: Oracle's single namespace refuses the second
                raise errors.PlsqlError(-955, "name is already used by an existing object")
            if other is not None and "TRIGGER" in (other, object_type):
                # a trigger's name is in a namespace of its own: the trigger
                # is kept under a marked key beside the unit of that name
                if other == "TRIGGER":
                    self._exec("UPDATE %s SET name = ? WHERE name = ?" % self.table(TABLE),
                               [key + TRIGGER_SUFFIX, key])
                else:
                    key = key + TRIGGER_SUFFIX
        if existing is not None:
            self._exec(
                "UPDATE %s SET source = ?, last_ddl = ?, type = ?, owner = ? WHERE name = ?"
                % self.table(TABLE), [source, now, object_type, owner, key])
        else:
            self._exec(
                "INSERT INTO %s (name, type, source, created, last_ddl, owner) "
                "VALUES (?, ?, ?, ?, ?, ?)" % self.table(TABLE),
                [key, object_type, source, now, now, owner])

    def drop(self, name, object_type):
        self.ensure()
        if self.unavailable_reason():
            return False            # nothing was ever recorded to drop
        key = self._stored_key(name, object_type)
        before = self.load(name, object_type)
        self._exec("DELETE FROM %s WHERE name = ? AND type = ?" % self.table(TABLE), [key, object_type])
        if object_type == "PACKAGE":
            # Dropping a package spec drops its body too, as in Oracle.
            self._exec("DELETE FROM %s WHERE name = ?" % self.table(TABLE),
                                [self._key(name, "PACKAGE BODY")])
        return before is not None

    # -- reading --------------------------------------------------------

    def load(self, name, object_type):
        """Source of one stored unit, or None.

        The type is part of the match, not just the key: a PROCEDURE and a
        PACKAGE of the same name share a key, so matching on name alone would
        hand back a procedure to something asking for a package.
        """
        self.ensure()
        if self.unavailable_reason():
            return None
        key = self._key(name, object_type)
        if object_type == "TRIGGER":
            result = self._exec(
                "SELECT source FROM %s WHERE name IN (?, ?) AND type = ?" % self.table(TABLE),
                [key, key + TRIGGER_SUFFIX, object_type], fetch=True)
        else:
            result = self._exec(
                "SELECT source FROM %s WHERE name = ? AND type = ?" % self.table(TABLE),
                [key, object_type], fetch=True)
        if result and result.rows:
            return result.rows[0][0]
        return None

    def owner_of(self, name, object_type):
        """The schema a unit stored under its bare name belongs to, or None."""
        self.ensure()
        if self.unavailable_reason():
            return None
        result = self._exec(
            "SELECT owner FROM %s WHERE name = ? AND type = ?" % self.table(TABLE),
            [self._stored_key(name, object_type), object_type], fetch=True)
        if result and result.rows and result.rows[0][0]:
            return str(result.rows[0][0]).upper()
        return None

    def owners(self):
        """{(NAME, TYPE): OWNER} for every unit that records one."""
        self.ensure()
        if self.unavailable_reason():
            return {}
        result = self._exec("SELECT name, type, owner FROM %s WHERE owner IS NOT NULL"
                            % self.table(TABLE), fetch=True)
        return {(str(n).upper(), str(t).upper()): str(o).upper()
                for n, t, o in (result.rows if result else [])}

    def load_any(self, name):
        """Find a stored unit by name when the kind is not known in advance.

        Returns ``(object_type, source)`` or ``(None, None)``.  A package spec
        wins over a standalone subprogram of the same name, matching Oracle's
        resolution order.
        """
        self.ensure()
        if self.unavailable_reason():
            return (None, None)
        for object_type in ("PACKAGE", "PROCEDURE", "FUNCTION"):
            source = self.load(name, object_type)
            if source is not None:
                return object_type, source
        return None, None

    def trigger_orders(self):
        """NAME -> (follows, precedes) for each stored trigger whose header has
        a FOLLOWS or PRECEDES clause."""
        from . import triggers
        self.ensure()
        if self.unavailable_reason():
            return {}
        result = self._exec(
            "SELECT name, source FROM %s WHERE type = 'TRIGGER' AND "
            "(UPPER(source) LIKE '%%FOLLOWS%%' OR UPPER(source) LIKE '%%PRECEDES%%')"
            % self.table(TABLE), fetch=True)
        orders = {}
        for name, source in (result.rows if result else []):
            header = triggers.parse(source or "")
            if header.follows or header.precedes:
                orders[str(name).replace(TRIGGER_SUFFIX, "").upper()] = (header.follows, header.precedes)
        return orders

    def list_objects(self):
        self.ensure()
        if self.unavailable_reason():
            return []
        result = self._exec(
            "SELECT name, type, last_ddl FROM %s ORDER BY type, name" % self.table(TABLE),
            fetch=True)
        rows = []
        for name, object_type, last_ddl in (result.rows if result else []):
            rows.append((name.replace(BODY_SUFFIX, "").replace(TRIGGER_SUFFIX, ""), object_type, last_ddl))
        return rows

    def _stored_key(self, name, object_type):
        """The key a stored unit is under: a trigger's may carry the marker."""
        key = self._key(name, object_type)
        if object_type != "TRIGGER":
            return key
        result = self._exec("SELECT name FROM %s WHERE name IN (?, ?) AND type = 'TRIGGER'"
                            % self.table(TABLE), [key, key + TRIGGER_SUFFIX], fetch=True)
        return result.rows[0][0] if result and result.rows else key

    def _key(self, name, object_type):
        key = name.upper()
        if object_type in ("PACKAGE BODY", "TYPE BODY"):
            return key + BODY_SUFFIX
        return key
