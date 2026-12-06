"""Oracle's data dictionary, over whichever engine is underneath.

A PL/SQL script asks the database about itself in one language -- ``SELECT
table_name FROM user_tables`` -- and both engines answer in their own:
``sqlite_master`` and ``pragma_table_info`` on one side, ``information_schema``
and ``duckdb_indexes()`` on the other.  These views translate, so the script
does not have to know which it is talking to.

Two rules make them behave like Oracle's rather than like a thin alias:

* **Names are uppercase.**  Oracle stores unquoted identifiers folded up, and
  scripts are written to match -- ``WHERE table_name = 'EMP'`` is the idiom,
  and it would silently return nothing against a lowercased name.
* **The dictionary hides itself.**  Neither these views nor the interpreter's
  own tables appear in ``USER_TABLES`` or ``USER_OBJECTS``, any more than
  Oracle's dictionary lists itself there.

``USER_`` and ``ALL_`` are the same view under both names: with one schema and
one user there is nothing for the distinction to mean.  They are created at
connect time, cheaply and idempotently, so a query never has to remember to
ask for them first.
"""

from __future__ import annotations

import re

from .catalog import COMMENT_TABLE, TABLE as SOURCE_TABLE
from .catalog import CONSTRAINT_TABLE
from .catalog import CONTEXT_TABLE, OBJECT_COLUMN_TABLE
from .catalog import GRANT_TABLE
from .catalog import LINK_TABLE
from .catalog import ROLE_TABLE
from .catalog import TRIGGER_TABLE
from .catalog import USER_TABLE
from .sequences import TABLE as SEQUENCE_TABLE

# Objects belonging to the interpreter rather than to the user.  Listing them
# would answer a question nobody asked.
STAMP_TABLE = "sqlingpl_dictionary"

HIDDEN = (SOURCE_TABLE.upper(), COMMENT_TABLE.upper(),
          SEQUENCE_TABLE.upper(), CONSTRAINT_TABLE.upper(),
          TRIGGER_TABLE.upper(), STAMP_TABLE.upper(),
          LINK_TABLE.upper(), USER_TABLE.upper(),
          ROLE_TABLE.upper(), GRANT_TABLE.upper(),
          CONTEXT_TABLE.upper(), OBJECT_COLUMN_TABLE.upper(),
          # The schema register, named in sql_engine; spelt out here rather
          # than imported, which would be a cycle.
          "SQLINGPL_SCHEMA", "DUAL",
          "SQLITE_SEQUENCE", "SQLITE_STAT1")

# Every view defined here, so SHOW TABLES and USER_TABLES can filter them
# out.  Filled in below, from the definitions themselves: keeping the list by
# hand meant it drifted the moment a view was added, and the new one then
# showed up in the dictionary it belongs to.
VIEW_NAMES = ()


def _hidden_test(column):
    """SQL excluding the interpreter's own objects from a listing."""
    names = ", ".join("'%s'" % name for name in HIDDEN + VIEW_NAMES)
    return "UPPER(%s) NOT IN (%s)" % (column, names)


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------

_SQLITE = {
    "USER_TABLES": """
        SELECT UPPER(name) AS table_name, NULL AS tablespace_name,
               NULL AS num_rows
          FROM pragma_table_list
         WHERE type = 'table'
           AND (schema = 'main'
                OR UPPER(schema) = sqlingpl_session_user())
           AND %(hidden)s
           AND name NOT LIKE 'sqlite_%%'
    """,
    "ALL_TABLES": """
        SELECT %(schema_owner)s AS owner, UPPER(name) AS table_name,
               NULL AS tablespace_name, NULL AS num_rows
          FROM pragma_table_list
         WHERE type = 'table' AND schema <> 'sqlingpl_sys' AND %(hidden)s
           AND name NOT LIKE 'sqlite_%%'
    """,
    "USER_VIEWS": """
        SELECT UPPER(tl.name) AS view_name,
               COALESCE(vt.text, sqlingpl_view_sql(tl.schema, tl.name)) AS text
          FROM pragma_table_list tl
          LEFT JOIN sqlingpl_view vt ON vt.view_name = UPPER(tl.name)
         WHERE tl.type = 'view'
           AND (tl.schema = 'main'
                OR UPPER(tl.schema) = sqlingpl_session_user())
           AND %(hidden)s
    """,
    # A view in temp is a cross-schema view: named for the schema and view
    # it was created as (sqlingpl_temp_view), not TEMP and OWNER$VIEW.
    "ALL_VIEWS": """
        SELECT CASE WHEN tl.schema = 'temp'
                    THEN COALESCE(sqlingpl_temp_view(tl.name, 0), 'TEMP')
                    ELSE %(schema_owner)s END AS owner,
               CASE WHEN tl.schema = 'temp'
                    THEN COALESCE(sqlingpl_temp_view(tl.name, 1), UPPER(tl.name))
                    ELSE UPPER(tl.name) END AS view_name,
               COALESCE(vt.text, sqlingpl_view_sql(tl.schema, tl.name)) AS text
          FROM pragma_table_list tl
          LEFT JOIN sqlingpl_view vt ON vt.view_name = UPPER(tl.name)
         WHERE tl.type = 'view' AND tl.schema <> 'sqlingpl_sys' AND %(hidden)s
    """,
    # The type SQLite stored (``ti.type``) carries the whole CREATE TABLE
    # column spelling -- ``NUMBER(10,2)``, ``VARCHAR2(30)`` -- as one blob.
    # Oracle's USER_TAB_COLUMNS splits that into (data_type, data_length,
    # data_precision, data_scale), with data_type the bare keyword and the
    # numbers in their own columns.  Parse here so a form that reads a
    # column's precision gets a number back rather than having to tokenise
    # the raw spelling itself.  %(sqlite_oracle_type)s names the parsed
    # base type, mapping SQLite / ANSI aliases (TEXT -> CLOB, INTEGER ->
    # NUMBER, BOOLEAN -> NUMBER) onto their Oracle equivalents so the
    # dictionary looks like Oracle's regardless of what spelling the
    # author actually wrote.
    "USER_TAB_COLUMNS": """
        SELECT UPPER(tl.name) AS table_name, UPPER(ti.name) AS column_name,
               %(sqlite_oracle_type)s AS data_type,
               %(sqlite_tab_length)s AS data_length,
               %(sqlite_tab_precision)s AS data_precision,
               %(sqlite_tab_scale)s AS data_scale,
               CASE ti."notnull" WHEN 0 THEN 'Y' ELSE 'N' END AS nullable,
               ti.cid + 1 AS column_id, ti.dflt_value AS data_default
          FROM pragma_table_list tl
          JOIN pragma_table_info(tl.name, tl.schema) ti
         WHERE tl.schema = 'main' AND tl.type IN ('table', 'view')
           AND UPPER(tl.name) NOT IN (%(hidden_names)s)
           AND tl.name NOT LIKE 'sqlite_%%'
    """,
    "ALL_TAB_COLUMNS": """
        SELECT %(schema_owner_tl)s AS owner, UPPER(tl.name) AS table_name,
               UPPER(ti.name) AS column_name,
               %(sqlite_oracle_type)s AS data_type,
               %(sqlite_tab_length)s AS data_length,
               %(sqlite_tab_precision)s AS data_precision,
               %(sqlite_tab_scale)s AS data_scale,
               CASE ti."notnull" WHEN 0 THEN 'Y' ELSE 'N' END AS nullable,
               ti.cid + 1 AS column_id, ti.dflt_value AS data_default
          FROM pragma_table_list tl
          JOIN pragma_table_info(tl.name, tl.schema) ti
         WHERE tl.type IN ('table', 'view') AND tl.schema <> 'sqlingpl_sys'
           AND UPPER(tl.name) NOT IN (%(hidden_names)s)
           AND tl.name NOT LIKE 'sqlite_%%'
    """,
    "USER_INDEXES": """
        SELECT UPPER(il.name) AS index_name, UPPER(tl.name) AS table_name,
               CASE il."unique" WHEN 1 THEN 'UNIQUE' ELSE 'NONUNIQUE' END
                   AS uniqueness,
               CAST(NULL AS VARCHAR) AS tablespace_name,
               'VALID' AS status,
               'NORMAL' AS index_type
          FROM pragma_table_list tl
          JOIN pragma_index_list(tl.name, tl.schema) il
         WHERE tl.schema = 'main' AND tl.type = 'table'
           AND il.name NOT LIKE 'sqlite_%%'
        UNION ALL
        -- a key declared in CREATE TABLE: SQLite's own index, under the
        -- name of the constraint it backs, as Oracle names it
        SELECT %(sqlite_key_index)s, UPPER(tl.name), 'UNIQUE',
               CAST(NULL AS VARCHAR), 'VALID', 'NORMAL'
          FROM pragma_table_list tl
          JOIN pragma_index_list(tl.name, tl.schema) il
         WHERE tl.schema = 'main' AND tl.type = 'table'
           AND il.name LIKE 'sqlite_autoindex_%%' AND tl.name NOT LIKE 'sqlite_%%'
    """,
    "USER_IND_COLUMNS": """
        SELECT UPPER(il.name) AS index_name, UPPER(tl.name) AS table_name,
               UPPER(ii.name) AS column_name, ii.seqno + 1 AS column_position
          FROM pragma_table_list tl
          JOIN pragma_index_list(tl.name, tl.schema) il
          JOIN pragma_index_info(il.name, tl.schema) ii
         WHERE tl.schema = 'main' AND tl.type = 'table'
           AND il.name NOT LIKE 'sqlite_%%'
        UNION ALL
        SELECT %(sqlite_key_index)s, UPPER(tl.name),
               UPPER(ii.name), ii.seqno + 1
          FROM pragma_table_list tl
          JOIN pragma_index_list(tl.name, tl.schema) il
          JOIN pragma_index_info(il.name, tl.schema) ii
         WHERE tl.schema = 'main' AND tl.type = 'table'
           AND il.name LIKE 'sqlite_autoindex_%%' AND tl.name NOT LIKE 'sqlite_%%'
    """,
    # The session's own: ALL_CONSTRAINTS (below) narrowed to its owner, so
    # R_OWNER / R_CONSTRAINT_NAME read the same in both.
    "USER_CONSTRAINTS": """
        SELECT owner, constraint_name, table_name, constraint_type, status,
               columns, references_what, r_owner, r_constraint_name
          FROM all_constraints WHERE owner = %(owner)s
    """,
    # A constraint's columns, one row per column in position order.  The
    # constraints recorded from Oracle DDL (the catalog) are split from their
    # column list -- '"A","B"' -- and keys SQLite holds natively are added for
    # tables the catalog says nothing about, in every schema.  A CHECK
    # constraint's catalog text is its condition, not columns, so it lists
    # none (Oracle lists the columns the condition names; that needs a
    # parser this view does not have).
    "ALL_CONS_COLUMNS": """
        WITH RECURSIVE cat(owner, constraint_name, table_name, rest, pos, col) AS (
            SELECT owner, constraint_name, table_name,
                   REPLACE(columns, '"', '') || ',', 0, NULL
              FROM %(constraint)s
             WHERE constraint_type IN ('P', 'U', 'R')
               AND columns IS NOT NULL AND TRIM(columns) <> ''
            UNION ALL
            SELECT owner, constraint_name, table_name,
                   SUBSTR(rest, INSTR(rest, ',') + 1), pos + 1,
                   TRIM(SUBSTR(rest, 1, INSTR(rest, ',') - 1))
              FROM cat WHERE rest <> ''
        ),
        native AS (
            SELECT CASE WHEN tl.schema = 'main' THEN %(owner)s
                        ELSE UPPER(tl.schema) END AS owner,
                   tl.schema AS sch, tl.name AS name
              FROM pragma_table_list tl
             WHERE tl.type = 'table' AND tl.schema NOT IN ('temp', 'sqlingpl_sys')
               AND tl.name NOT LIKE 'sqlite_%%'
               AND UPPER(tl.name) NOT IN (%(hidden_names)s)
        )
        SELECT owner, constraint_name, table_name, UPPER(col) AS column_name,
               pos AS position
          FROM cat WHERE pos > 0 AND col <> ''
        UNION ALL
        SELECT n.owner, UPPER(n.name) || '_PK', UPPER(n.name), UPPER(ti.name), ti.pk
          FROM native n JOIN pragma_table_info(n.name, n.sch) ti
         WHERE ti.pk > 0
           AND NOT EXISTS (SELECT 1 FROM %(constraint)s c WHERE c.owner = n.owner
                              AND c.table_name = UPPER(n.name) AND c.constraint_type = 'P')
        UNION ALL
        SELECT n.owner, UPPER(n.name) || '_FK' || fk.id, UPPER(n.name),
               UPPER(fk."from"), fk.seq + 1
          FROM native n JOIN pragma_foreign_key_list(n.name, n.sch) fk
         WHERE NOT EXISTS (SELECT 1 FROM %(constraint)s c WHERE c.owner = n.owner
                              AND c.table_name = UPPER(n.name) AND c.constraint_type = 'R')
    """,
    "USER_CONS_COLUMNS": """
        SELECT owner, constraint_name, table_name, column_name, position
          FROM all_cons_columns WHERE owner = %(owner)s
    """,
    # One OWNER column (the generic ALL_ wrapper doubled it) and native keys
    # from every schema, beside the constraints recorded from Oracle DDL.
    "ALL_CONSTRAINTS": """
        WITH native AS (
            SELECT CASE WHEN tl.schema = 'main' THEN %(owner)s
                        ELSE UPPER(tl.schema) END AS owner,
                   tl.schema AS sch, tl.name AS name
              FROM pragma_table_list tl
             WHERE tl.type = 'table' AND tl.schema NOT IN ('temp', 'sqlingpl_sys')
               AND tl.name NOT LIKE 'sqlite_%%'
               AND UPPER(tl.name) NOT IN (%(hidden_names)s)
        )
        SELECT n.owner AS owner, UPPER(n.name) || '_PK' AS constraint_name,
               UPPER(n.name) AS table_name, 'P' AS constraint_type,
               'ENABLED' AS status, NULL AS columns, NULL AS references_what,
               CAST(NULL AS VARCHAR) AS r_owner,
               CAST(NULL AS VARCHAR) AS r_constraint_name
          FROM native n
         WHERE EXISTS (SELECT 1 FROM pragma_table_info(n.name, n.sch) ti WHERE ti.pk > 0)
           AND NOT EXISTS (SELECT 1 FROM %(constraint)s c WHERE c.owner = n.owner
                              AND c.table_name = UPPER(n.name) AND c.constraint_type = 'P')
        UNION ALL
        SELECT n.owner, UPPER(n.name) || '_FK' || fk.id, UPPER(n.name),
               'R', 'ENABLED', NULL, UPPER(fk."table"),
               n.owner, UPPER(fk."table") || '_PK'
          FROM native n JOIN pragma_foreign_key_list(n.name, n.sch) fk
         WHERE fk.seq = 0
           AND NOT EXISTS (SELECT 1 FROM %(constraint)s c WHERE c.owner = n.owner
                              AND c.table_name = UPPER(n.name) AND c.constraint_type = 'R')
        UNION ALL
        SELECT r.owner, r.constraint_name, r.table_name, r.constraint_type,
               COALESCE(r.status, 'DISABLED'), r.columns, r.references_what,
               CASE WHEN r.constraint_type = 'R' THEN r.ref_owner END,
               CASE WHEN r.constraint_type = 'R' THEN
                   (SELECT k.constraint_name FROM %(constraint)s k
                     WHERE k.owner = r.ref_owner AND k.table_name = r.ref_table
                       AND k.constraint_type IN ('P', 'U')
                     ORDER BY k.constraint_type LIMIT 1) END
          FROM (
            -- references_what is OWNER.TABLE("COL",...) or TABLE("COL",...):
            -- R_OWNER / R_CONSTRAINT_NAME are the parent's schema and the
            -- name of its primary (else unique) key, as Oracle reports them,
            -- so a foreign key can be joined to its parent's columns.
            SELECT c.*,
                   CASE WHEN INSTR(c.base, '.') > 0
                        THEN UPPER(SUBSTR(c.base, 1, INSTR(c.base, '.') - 1))
                        ELSE c.owner END AS ref_owner,
                   UPPER(SUBSTR(c.base, INSTR(c.base, '.') + 1)) AS ref_table
              FROM (SELECT x.*, REPLACE(TRIM(CASE WHEN INSTR(COALESCE(x.references_what, ''), '(') > 0
                        THEN SUBSTR(x.references_what, 1, INSTR(x.references_what, '(') - 1)
                        ELSE COALESCE(x.references_what, '') END), '"', '') AS base
                      FROM %(constraint)s x) c
          ) r
    """,
    # Neither engine has synonyms. Answering empty rather than absent means
    # a form or a report that lists them shows "none" instead of failing on
    # a missing table.
    "USER_SYNONYMS": """
        SELECT CAST(NULL AS VARCHAR) AS synonym_name,
               CAST(NULL AS VARCHAR) AS table_owner,
               CAST(NULL AS VARCHAR) AS table_name,
               CAST(NULL AS VARCHAR) AS db_link
         WHERE 0
    """,
    "USER_SOURCE": """
        WITH RECURSIVE split(name, type, rest, line, text, owner) AS (
            SELECT %(unit_name)s, type, source || char(10), 0, '',
                   %(unit_owner)s
              FROM %(source)s
            UNION ALL
            SELECT name, type, substr(rest, instr(rest, char(10)) + 1),
                   line + 1, substr(rest, 1, instr(rest, char(10)) - 1), owner
              FROM split WHERE rest <> ''
        )
        SELECT name, type, line, text, owner FROM split WHERE line > 0
    """,
    # Oracle's columns, in Oracle's order.  The store keys a sequence by
    # OWNER.NAME (or NAME, the session's own); LAST_NUMBER is the next value
    # NEXTVAL will hand out, as Oracle shows it -- START WITH before first
    # use, never NULL.  Unset bounds and cache take Oracle's defaults
    # (MAXVALUE 28 nines, CACHE 20); the store's bound is clamped to what the
    # engine can count to, which reads back as Oracle's default too.
    "USER_SEQUENCES": """
        SELECT sequence_name, min_value, max_value, increment_by,
               cycle_flag, order_flag, cache_size, last_number,
               scale_flag, extend_flag, sharded_flag, session_flag,
               keep_value
          FROM all_sequences
         WHERE sequence_owner = sqlingpl_session_user()
    """,
    "ALL_SEQUENCES": """
        SELECT CASE WHEN INSTR(name, '.') > 0
                    THEN UPPER(SUBSTR(name, 1, INSTR(name, '.') - 1))
                    ELSE sqlingpl_session_user() END AS sequence_owner,
               CASE WHEN INSTR(name, '.') > 0
                    THEN UPPER(SUBSTR(name, INSTR(name, '.') + 1))
                    ELSE UPPER(name) END AS sequence_name,
               CASE WHEN min_value IS NOT NULL
                         AND min_value > -9223372036854775807 THEN min_value
                    WHEN increment_by > 0 THEN 1
                    ELSE '-999999999999999999999999999' END AS min_value,
               CASE WHEN max_value IS NOT NULL
                         AND max_value < 9223372036854775807 THEN max_value
                    WHEN increment_by > 0 THEN '9999999999999999999999999999'
                    ELSE -1 END AS max_value,
               increment_by, cycle_flag, 'N' AS order_flag,
               COALESCE(cache_size, 20) AS cache_size,
               COALESCE(last_number + increment_by, start_with) AS last_number,
               'N' AS scale_flag, 'N' AS extend_flag, 'N' AS sharded_flag,
               'N' AS session_flag, 'N' AS keep_value
          FROM %(sequence)s
    """,
}

# ---------------------------------------------------------------------------
# DuckDB
# ---------------------------------------------------------------------------

_DUCKDB = {
    "USER_TABLES": """
        SELECT UPPER(table_name) AS table_name, NULL AS tablespace_name,
               NULL AS num_rows
          FROM information_schema.tables
         WHERE table_type = 'BASE TABLE' AND %(hidden_t)s
           AND table_schema = 'main' AND table_catalog = current_database()
    """,
    "ALL_TABLES": """
        SELECT %(duck_owner)s AS owner, UPPER(table_name) AS table_name,
               NULL AS tablespace_name, NULL AS num_rows
          FROM information_schema.tables
         WHERE table_type = 'BASE TABLE' AND %(hidden_t)s
           AND table_schema <> 'sqlingpl_sys'
    """,
    "ALL_VIEWS": """
        SELECT %(duck_owner)s AS owner, UPPER(table_name) AS view_name,
               NULL AS text
          FROM information_schema.tables
         WHERE table_type = 'VIEW' AND %(hidden_t)s
           AND table_schema <> 'sqlingpl_sys'
    """,
    "ALL_TAB_COLUMNS": """
        SELECT %(duck_owner)s AS owner, UPPER(table_name) AS table_name,
               UPPER(column_name) AS column_name,
               UPPER(data_type) AS data_type, NULL AS data_length,
               numeric_precision AS data_precision,
               numeric_scale AS data_scale,
               CASE is_nullable WHEN 'YES' THEN 'Y' ELSE 'N' END AS nullable,
               ordinal_position AS column_id, column_default AS data_default
          FROM information_schema.columns
         WHERE %(hidden_t)s AND table_schema <> 'sqlingpl_sys'
    """,
    "USER_TAB_COLUMNS": """
        SELECT UPPER(table_name) AS table_name,
               UPPER(column_name) AS column_name,
               UPPER(data_type) AS data_type, NULL AS data_length,
               numeric_precision AS data_precision,
               numeric_scale AS data_scale,
               CASE is_nullable WHEN 'YES' THEN 'Y' ELSE 'N' END AS nullable,
               ordinal_position AS column_id, column_default AS data_default
          FROM information_schema.columns
         WHERE %(hidden_t)s AND table_schema <> 'sqlingpl_sys'
    """,
    "USER_VIEWS": """
        SELECT UPPER(view_name) AS view_name, sql AS text
          FROM duckdb_views() WHERE NOT internal AND %(hidden_v)s
    """,
    "USER_INDEXES": """
        SELECT UPPER(index_name) AS index_name,
               UPPER(table_name) AS table_name,
               CASE WHEN is_unique THEN 'UNIQUE' ELSE 'NONUNIQUE' END
                   AS uniqueness,
               CAST(NULL AS VARCHAR) AS tablespace_name,
               'VALID' AS status,
               'NORMAL' AS index_type
          FROM duckdb_indexes()
    """,
    "USER_IND_COLUMNS": """
        SELECT UPPER(index_name) AS index_name,
               UPPER(table_name) AS table_name,
               NULL AS column_name, NULL AS column_position
          FROM duckdb_indexes()
    """,
    "USER_CONSTRAINTS": """
        SELECT %(owner)s AS owner,
               UPPER(table_name) || '_' ||
               CASE constraint_type WHEN 'PRIMARY KEY' THEN 'PK'
                                    WHEN 'FOREIGN KEY' THEN 'FK'
                                    WHEN 'UNIQUE' THEN 'UK'
                                    ELSE 'C' END AS constraint_name,
               UPPER(table_name) AS table_name,
               CASE constraint_type WHEN 'PRIMARY KEY' THEN 'P'
                                    WHEN 'FOREIGN KEY' THEN 'R'
                                    WHEN 'UNIQUE' THEN 'U'
                                    ELSE 'C' END AS constraint_type,
               'ENABLED' AS status, NULL AS columns,
               UPPER(referenced_table) AS references_what,
               CASE WHEN referenced_table IS NULL THEN NULL ELSE %(owner)s END
                   AS r_owner,
               CASE WHEN referenced_table IS NULL THEN NULL
                    ELSE UPPER(referenced_table) || '_PK' END
                   AS r_constraint_name
          FROM duckdb_constraints()
         WHERE %(hidden_t)s AND schema_name <> 'sqlingpl_sys'
        UNION ALL
        SELECT owner, constraint_name, table_name, constraint_type,
               COALESCE(status, 'DISABLED'), columns, references_what,
               owner, references_what
          FROM %(constraint)s
    """,
    # DuckDB gives constraint_column_names as a list; UNNEST it to one row
    # per column so USER_CONS_COLUMNS matches the shape a form or report
    # expects -- one column per row with a position number.
    "USER_CONS_COLUMNS": """
        SELECT %(owner)s AS owner,
               UPPER(table_name) || '_' ||
               CASE constraint_type WHEN 'PRIMARY KEY' THEN 'PK'
                                    WHEN 'FOREIGN KEY' THEN 'FK'
                                    WHEN 'UNIQUE' THEN 'UK'
                                    ELSE 'C' END AS constraint_name,
               UPPER(table_name) AS table_name,
               UPPER(cn) AS column_name,
               generate_subscripts(constraint_column_names, 1) AS position
          FROM (SELECT table_name, constraint_type, constraint_column_names,
                       UNNEST(constraint_column_names) AS cn
                  FROM duckdb_constraints()
                 WHERE %(hidden_t)s AND schema_name <> 'sqlingpl_sys'
                   AND constraint_type IN ('PRIMARY KEY','FOREIGN KEY','UNIQUE'))
    """,
    "USER_SYNONYMS": """
        SELECT CAST(NULL AS VARCHAR) AS synonym_name,
               CAST(NULL AS VARCHAR) AS table_owner,
               CAST(NULL AS VARCHAR) AS table_name,
               CAST(NULL AS VARCHAR) AS db_link
         WHERE 0
    """,
    "USER_SEQUENCES": """
        SELECT CASE WHEN schema_name = 'main' THEN UPPER(sequence_name)
                    ELSE UPPER(schema_name) || '.' || UPPER(sequence_name) END
                   AS sequence_name,
               min_value, max_value,
               increment_by, CASE WHEN cycle THEN 'Y' ELSE 'N' END AS cycle_flag,
               'N' AS order_flag, NULL AS cache_size,
               last_value AS last_number
          FROM duckdb_sequences()
    """,
    "USER_SOURCE": """
        SELECT %(unit_name)s AS name, type,
               generate_subscripts(string_split(source, chr(10)), 1) AS line,
               UNNEST(string_split(source, chr(10))) AS text,
               %(unit_owner)s AS owner
          FROM %(source)s
    """,
}

# ---------------------------------------------------------------------------
# Postgres / pgLite
#
# Where SQLite uses pragma_table_list / pragma_table_info / pragma_index_list,
# Postgres has information_schema (SQL-standard) and pg_catalog (its own
# system tables).  Information_schema is enough for the shapes USER_TABLES
# and friends expose; pg_indexes covers USER_INDEXES because
# information_schema has no view for them.
#
# ``current_schema`` is used in place of the SQLite "schema = 'main'"
# check: for an application that has not SET search_path, that is 'public'.
# ``sqlingpl_sys`` is always excluded so the interpreter's own catalog
# tables don't show up in user queries.
# ---------------------------------------------------------------------------
_POSTGRES_SYSTEM_SCHEMAS = \
    "('pg_catalog', 'information_schema', 'sqlingpl_sys')"

# Postgres (information_schema) names ``data_type`` reads back as the
# SQL-standard spelling: ``numeric``, ``character varying``, ``timestamp
# without time zone``.  Oracle hands back ``NUMBER`` / ``VARCHAR2`` /
# ``DATE``, which is what every Forms-era script compares against.
# USER_TAB_COLUMNS / ALL_TAB_COLUMNS reproject through this CASE so the
# names a form sees match what the application was written for.
_PG_TO_ORACLE_TYPE = """
    CASE LOWER(c.data_type)
         WHEN 'numeric'                     THEN 'NUMBER'
         WHEN 'integer'                     THEN 'NUMBER'
         WHEN 'bigint'                      THEN 'NUMBER'
         WHEN 'smallint'                    THEN 'NUMBER'
         WHEN 'real'                        THEN 'BINARY_FLOAT'
         WHEN 'double precision'            THEN 'BINARY_DOUBLE'
         WHEN 'decimal'                     THEN 'NUMBER'
         WHEN 'character varying'           THEN 'VARCHAR2'
         WHEN 'character'                   THEN 'CHAR'
         -- As with SQLite's TEXT: Postgres's text is the ordinary unbounded string
         -- type people reach for, not a large object. json and jsonb below stay
         -- CLOB, which is what they are.
         WHEN 'text'                        THEN 'VARCHAR2'
         WHEN 'bytea'                       THEN 'BLOB'
         WHEN 'date'                        THEN 'DATE'
         WHEN 'timestamp without time zone' THEN 'DATE'
         WHEN 'timestamp with time zone'    THEN 'TIMESTAMP WITH TIME ZONE'
         WHEN 'time without time zone'      THEN 'DATE'
         WHEN 'boolean'                     THEN 'NUMBER'
         WHEN 'uuid'                        THEN 'VARCHAR2'
         WHEN 'json'                        THEN 'CLOB'
         WHEN 'jsonb'                       THEN 'CLOB'
         ELSE UPPER(c.data_type)
    END
"""

# SQLite USER_TAB_COLUMNS reprojection.  ``ti.type`` is whatever was in
# the CREATE TABLE column spelling (SQLite stores it verbatim), so a
# column declared ``price NUMBER(10,2)`` lands here as the literal
# string ``'NUMBER(10,2)'``.  Oracle's dictionary splits that into
# (data_type, data_length, data_precision, data_scale); these four
# fragments do that split in SQL -- INSTR + SUBSTR + CAST to pull the
# numbers out, a CASE on the base keyword to decide which column each
# number belongs in, and a final map onto the Oracle keyword set so
# TEXT -> CLOB / INTEGER -> NUMBER / BOOLEAN -> NUMBER regardless of
# which spelling the author actually used.
_SQLITE_BASE_TYPE = """
    UPPER(TRIM(
        SUBSTR(ti.type, 1,
               CASE WHEN INSTR(ti.type, '(') > 0
                    THEN INSTR(ti.type, '(') - 1
                    ELSE LENGTH(ti.type) END)))
"""

_SQLITE_PARAMS = """
    CASE WHEN INSTR(ti.type, '(') > 0 THEN
         TRIM(SUBSTR(ti.type,
              INSTR(ti.type, '(') + 1,
              INSTR(ti.type, ')') - INSTR(ti.type, '(') - 1))
    ELSE NULL END
"""

_SQLITE_FIRST_PARAM = """
    CASE WHEN INSTR({params}, ',') > 0
         THEN TRIM(SUBSTR({params}, 1, INSTR({params}, ',') - 1))
         ELSE {params} END
""".format(params=_SQLITE_PARAMS.strip())

_SQLITE_SECOND_PARAM = """
    CASE WHEN INSTR({params}, ',') > 0
         THEN TRIM(SUBSTR({params}, INSTR({params}, ',') + 1))
         ELSE NULL END
""".format(params=_SQLITE_PARAMS.strip())

_SQLITE_ORACLE_TYPE = """
    -- A view column SQLite cannot type -- a literal, an expression -- comes back
    -- with no type at all, and a CASE on it matches no branch and stays null.
    -- Every Oracle column has a type; text is the only honest guess for one that
    -- was never declared.
    CASE WHEN {base} IS NULL OR {base} = '' THEN 'VARCHAR2' ELSE
    CASE {base}
         -- SQLite's TEXT is its ordinary string type, not a large object: a city
         -- name is declared TEXT because there is nothing else to declare it. CLOB
         -- said otherwise and said it about every text column in the database --
         -- and Oracle cannot UNION a CLOB, so Northwind's "Customer and Suppliers
         -- by City" came back described as a view Oracle could not have created.
         WHEN 'TEXT'           THEN 'VARCHAR2'
         WHEN 'INTEGER'        THEN 'NUMBER'
         WHEN 'BIGINT'         THEN 'NUMBER'
         WHEN 'SMALLINT'       THEN 'NUMBER'
         WHEN 'INT'            THEN 'NUMBER'
         WHEN 'REAL'           THEN 'NUMBER'
         WHEN 'DOUBLE'         THEN 'NUMBER'
         WHEN 'FLOAT'          THEN 'NUMBER'
         WHEN 'BOOLEAN'        THEN 'NUMBER'
         WHEN 'DECIMAL'        THEN 'NUMBER'
         WHEN 'NUMERIC'        THEN 'NUMBER'
         WHEN 'VARCHAR'        THEN 'VARCHAR2'
         WHEN 'STRING'         THEN 'VARCHAR2'
         WHEN 'DATETIME'       THEN 'DATE'
         WHEN 'TIMESTAMP'      THEN 'DATE'
         WHEN 'BYTEA'          THEN 'BLOB'
         ELSE {base}
    END END
""".format(base=_SQLITE_BASE_TYPE.strip())

_SQLITE_LENGTH = """
    CASE WHEN {base} IN ('CHAR', 'VARCHAR', 'VARCHAR2', 'NCHAR', 'NVARCHAR',
                         'NVARCHAR2', 'RAW', 'STRING')
         THEN CAST({first} AS INTEGER)
         ELSE NULL END
""".format(base=_SQLITE_BASE_TYPE.strip(), first=_SQLITE_FIRST_PARAM.strip())

_SQLITE_PRECISION = """
    CASE WHEN {base} IN ('NUMBER', 'DECIMAL', 'NUMERIC', 'FLOAT')
         THEN CAST({first} AS INTEGER)
         ELSE NULL END
""".format(base=_SQLITE_BASE_TYPE.strip(), first=_SQLITE_FIRST_PARAM.strip())

_SQLITE_SCALE = """
    CASE WHEN {base} IN ('NUMBER', 'DECIMAL', 'NUMERIC')
         THEN COALESCE(CAST({second} AS INTEGER), 0)
         ELSE NULL END
""".format(base=_SQLITE_BASE_TYPE.strip(), second=_SQLITE_SECOND_PARAM.strip())


_POSTGRES = {
    "USER_TABLES": """
        SELECT UPPER(table_name) AS table_name,
               CAST(NULL AS VARCHAR) AS tablespace_name,
               CAST(NULL AS INTEGER) AS num_rows
          FROM information_schema.tables
         WHERE table_type = 'BASE TABLE'
           AND table_schema = current_schema()
    """,
    "ALL_TABLES": """
        SELECT UPPER(table_schema) AS owner,
               UPPER(table_name) AS table_name,
               CAST(NULL AS VARCHAR) AS tablespace_name,
               CAST(NULL AS INTEGER) AS num_rows
          FROM information_schema.tables
         WHERE table_type = 'BASE TABLE'
           AND table_schema NOT IN %(sys_schemas)s
    """,
    "USER_VIEWS": """
        SELECT UPPER(v.table_name) AS view_name,
               v.view_definition AS text
          FROM information_schema.views v
         WHERE v.table_schema = current_schema()
    """,
    "ALL_VIEWS": """
        SELECT UPPER(v.table_schema) AS owner,
               UPPER(v.table_name) AS view_name,
               v.view_definition AS text
          FROM information_schema.views v
         WHERE v.table_schema NOT IN %(sys_schemas)s
    """,
    "USER_TAB_COLUMNS": """
        SELECT UPPER(c.table_name) AS table_name,
               UPPER(c.column_name) AS column_name,
               %(pg_oracle_type)s AS data_type,
               c.character_maximum_length AS data_length,
               c.numeric_precision AS data_precision,
               c.numeric_scale AS data_scale,
               CASE c.is_nullable WHEN 'YES' THEN 'Y' ELSE 'N' END
                   AS nullable,
               c.ordinal_position AS column_id,
               c.column_default AS data_default
          FROM information_schema.columns c
         WHERE c.table_schema = current_schema()
    """,
    "ALL_TAB_COLUMNS": """
        SELECT UPPER(c.table_schema) AS owner,
               UPPER(c.table_name) AS table_name,
               UPPER(c.column_name) AS column_name,
               %(pg_oracle_type)s AS data_type,
               c.character_maximum_length AS data_length,
               c.numeric_precision AS data_precision,
               c.numeric_scale AS data_scale,
               CASE c.is_nullable WHEN 'YES' THEN 'Y' ELSE 'N' END
                   AS nullable,
               c.ordinal_position AS column_id,
               c.column_default AS data_default
          FROM information_schema.columns c
         WHERE c.table_schema NOT IN %(sys_schemas)s
    """,
    # pg_indexes is Postgres's own index catalogue; information_schema has
    # no equivalent.  schemaname = current_schema() scopes to the user.
    "USER_INDEXES": """
        SELECT UPPER(i.indexname) AS index_name,
               UPPER(i.tablename) AS table_name,
               CASE WHEN i.indexdef LIKE 'CREATE UNIQUE%%'
                    THEN 'UNIQUE' ELSE 'NONUNIQUE' END AS uniqueness,
               CAST(NULL AS VARCHAR) AS tablespace_name,
               'VALID' AS status,
               'NORMAL' AS index_type
          FROM pg_indexes i
         WHERE i.schemaname = current_schema()
    """,
    # pg_catalog.pg_index is Postgres's lowest-level index record: its
    # ``indkey`` is an int2vector of column attnums in index order.
    # ``WITH ORDINALITY`` turns the unnested vector into (attnum, pos)
    # pairs with pos as Oracle's 1-based column_position; pgLite's
    # array_position on an int2vector returns a 0-based result and
    # cannot be relied on here.
    "USER_IND_COLUMNS": """
        SELECT UPPER(i.relname) AS index_name,
               UPPER(t.relname) AS table_name,
               UPPER(a.attname) AS column_name,
               keys.ord AS column_position
          FROM pg_catalog.pg_class t
          JOIN pg_catalog.pg_index ix ON t.oid = ix.indrelid
          JOIN pg_catalog.pg_class i  ON i.oid = ix.indexrelid
          JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
          JOIN LATERAL unnest(ix.indkey::int[])
               WITH ORDINALITY AS keys(attnum, ord) ON TRUE
          JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid
                                        AND a.attnum = keys.attnum
         WHERE n.nspname = current_schema()
    """,
    # Primary keys and foreign keys from information_schema.
    "USER_CONSTRAINTS": """
        SELECT UPPER(tc.constraint_schema) AS owner,
               UPPER(tc.constraint_name) AS constraint_name,
               UPPER(tc.table_name) AS table_name,
               CASE tc.constraint_type
                    WHEN 'PRIMARY KEY' THEN 'P'
                    WHEN 'FOREIGN KEY' THEN 'R'
                    WHEN 'UNIQUE'      THEN 'U'
                    WHEN 'CHECK'       THEN 'C'
                    ELSE tc.constraint_type END AS constraint_type,
               'ENABLED' AS status,
               CAST(NULL AS VARCHAR) AS columns,
               CAST(NULL AS VARCHAR) AS references_what,
               CAST(NULL AS VARCHAR) AS r_owner,
               CAST(NULL AS VARCHAR) AS r_constraint_name
          FROM information_schema.table_constraints tc
         WHERE tc.table_schema = current_schema()
    """,
    "USER_CONS_COLUMNS": """
        SELECT UPPER(kcu.constraint_schema) AS owner,
               UPPER(kcu.constraint_name) AS constraint_name,
               UPPER(kcu.table_name) AS table_name,
               UPPER(kcu.column_name) AS column_name,
               kcu.ordinal_position AS position
          FROM information_schema.key_column_usage kcu
         WHERE kcu.table_schema = current_schema()
    """,
    # Shipped explicitly so the _ALSO_ALL wrapper does not double the
    # owner column -- USER_CONSTRAINTS above already has one.
    "ALL_CONSTRAINTS": """
        SELECT UPPER(tc.constraint_schema) AS owner,
               UPPER(tc.constraint_name) AS constraint_name,
               UPPER(tc.table_name) AS table_name,
               CASE tc.constraint_type
                    WHEN 'PRIMARY KEY' THEN 'P'
                    WHEN 'FOREIGN KEY' THEN 'R'
                    WHEN 'UNIQUE'      THEN 'U'
                    WHEN 'CHECK'       THEN 'C'
                    ELSE tc.constraint_type END AS constraint_type,
               'ENABLED' AS status,
               CAST(NULL AS VARCHAR) AS columns,
               CAST(NULL AS VARCHAR) AS references_what,
               CAST(NULL AS VARCHAR) AS r_owner,
               CAST(NULL AS VARCHAR) AS r_constraint_name
          FROM information_schema.table_constraints tc
         WHERE tc.table_schema NOT IN %(sys_schemas)s
    """,
    "USER_SYNONYMS": """
        SELECT CAST(NULL AS VARCHAR) AS synonym_name,
               CAST(NULL AS VARCHAR) AS table_owner,
               CAST(NULL AS VARCHAR) AS table_name,
               CAST(NULL AS VARCHAR) AS db_link
         WHERE false
    """,
    # Walks sqlingpl_source line by line.  Postgres has
    # regexp_split_to_table for turning a text block into rows.
    # Walks sqlingpl_source line by line.  WITH ORDINALITY on the array
    # unnest numbers the rows in source order; a ROW_NUMBER over an
    # ``ORDER BY 1`` would sort alphabetically and renumber the lines
    # of each unit by text rather than by position.
    "USER_SOURCE": """
        SELECT UPPER(s.name) AS name, s.type,
               lines.ord AS line,
               lines.text AS text,
               %(unit_owner)s AS owner
          FROM %(source)s s,
               LATERAL unnest(regexp_split_to_array(s.source, E'\\n'))
                   WITH ORDINALITY AS lines(text, ord)
    """,
    "USER_SEQUENCES": """
        SELECT sequence_name, min_value, max_value, increment_by,
               cycle_flag, order_flag, cache_size, last_number,
               scale_flag, extend_flag, sharded_flag, session_flag,
               keep_value
          FROM all_sequences
         WHERE sequence_owner = UPPER(current_schema())
    """,
    # Oracle's columns and order; LAST_NUMBER is the next value NEXTVAL
    # hands out (pg_sequences.last_value is the last one handed out).
    "ALL_SEQUENCES": """
        SELECT UPPER(schemaname) AS sequence_owner,
               UPPER(sequencename) AS sequence_name,
               min_value, max_value, increment_by,
               CASE WHEN cycle THEN 'Y' ELSE 'N' END AS cycle_flag,
               'N' AS order_flag, cache_size,
               COALESCE(last_value + increment_by, start_value)
                   AS last_number,
               'N' AS scale_flag, 'N' AS extend_flag, 'N' AS sharded_flag,
               'N' AS session_flag, 'N' AS keep_value
          FROM pg_sequences
         WHERE schemaname NOT IN %(sys_schemas)s
    """,
}


# ---------------------------------------------------------------------------
# MariaDB
#
# information_schema, as on Postgres.  A MariaDB "database" is an Oracle
# schema, and DATABASE() -- the session's current one, even inside a view --
# plays current_schema()'s part.  The interpreter's own databases
# (sqlingpl_sys, sqlingpl_sys_<db>) and the server's are left out of the ALL_
# views, and so is every database the session neither is in nor made: on a
# shared server those are other applications' -- other formsrt workspaces'.  Every name a view reads is qualified when it is installed (see
# definitions): MariaDB binds an unqualified name in a view to the database
# that was current when the view was made.  The session's own database is
# owned by the session user, as SQLite's main is: OWNER then agrees with what
# the catalog records for comments, grants and stored units.
# ---------------------------------------------------------------------------
_MARIADB_SYSTEM_SCHEMAS = (
    "('information_schema', 'mysql', 'performance_schema', 'sys')"
    " AND (%s = DATABASE() OR UPPER(%s) IN (SELECT name FROM sqlingpl_schema))")

# MariaDB's column types as Oracle names them -- the reverse of the type
# rewrite in sqlingpl.mariadb (bare NUMBER is DECIMAL(65,30) there).
_MARIADB_TO_ORACLE_TYPE = """
    CASE LOWER(c.data_type)
         WHEN 'decimal'    THEN 'NUMBER'
         WHEN 'int'        THEN 'NUMBER'
         WHEN 'bigint'     THEN 'NUMBER'
         WHEN 'smallint'   THEN 'NUMBER'
         WHEN 'mediumint'  THEN 'NUMBER'
         WHEN 'tinyint'    THEN 'NUMBER'
         WHEN 'double'     THEN 'BINARY_DOUBLE'
         WHEN 'float'      THEN 'BINARY_FLOAT'
         WHEN 'varchar'    THEN 'VARCHAR2'
         WHEN 'char'       THEN 'CHAR'
         WHEN 'longtext'   THEN 'CLOB'
         WHEN 'mediumtext' THEN 'LONG'
         WHEN 'text'       THEN 'CLOB'
         WHEN 'tinytext'   THEN 'CLOB'
         WHEN 'longblob'   THEN 'BLOB'
         WHEN 'mediumblob' THEN 'BLOB'
         WHEN 'blob'       THEN 'BLOB'
         WHEN 'varbinary'  THEN 'RAW'
         WHEN 'binary'     THEN 'RAW'
         WHEN 'date'       THEN 'DATE'
         WHEN 'datetime'   THEN CASE WHEN c.datetime_precision > 0
                                     THEN CONCAT('TIMESTAMP(', c.datetime_precision, ')')
                                     ELSE 'DATE' END
         WHEN 'timestamp'  THEN CONCAT('TIMESTAMP(', c.datetime_precision, ')')
         ELSE UPPER(c.data_type)
    END
"""

# Bare NUMBER (DECIMAL(65,30)) has no precision or scale in Oracle's
# dictionary; a sized one keeps both.
_MARIADB_PRECISION = """
    CASE WHEN c.data_type = 'decimal' AND c.numeric_precision = 65
              AND c.numeric_scale = 30 THEN NULL
         WHEN c.data_type IN ('decimal', 'int', 'bigint', 'smallint', 'mediumint',
                              'tinyint') THEN c.numeric_precision END
"""
_MARIADB_SCALE = """
    CASE WHEN c.data_type = 'decimal' AND c.numeric_precision = 65
              AND c.numeric_scale = 30 THEN NULL
         WHEN c.data_type IN ('decimal', 'int', 'bigint', 'smallint', 'mediumint',
                              'tinyint') THEN c.numeric_scale END
"""
# Oracle's DATA_LENGTH: characters for text, 22 for a NUMBER, 7 for a DATE.
_MARIADB_LENGTH = """
    CASE WHEN c.data_type IN ('varchar', 'char', 'varbinary', 'binary')
              THEN c.character_maximum_length
         WHEN c.data_type IN ('decimal', 'int', 'bigint', 'smallint', 'mediumint',
                              'tinyint') THEN 22
         WHEN c.data_type IN ('datetime', 'date') THEN 7
         ELSE c.character_maximum_length END
"""

_MARIADB_CONSTRAINT_TYPE = """
    CASE tc.constraint_type
         WHEN 'PRIMARY KEY' THEN 'P'
         WHEN 'FOREIGN KEY' THEN 'R'
         WHEN 'UNIQUE'      THEN 'U'
         WHEN 'CHECK'       THEN 'C'
         ELSE tc.constraint_type END
"""

_MARIADB = {
    "USER_TABLES": """
        SELECT UPPER(table_name) AS table_name,
               CAST(NULL AS CHAR) AS tablespace_name,
               CAST(table_rows AS INTEGER) AS num_rows
          FROM information_schema.tables
         WHERE table_type = 'BASE TABLE'
           AND table_schema = DATABASE()
           AND %(hidden_t)s
    """,
    "ALL_TABLES": """
        SELECT CASE WHEN table_schema = DATABASE() THEN sqlingpl_session_user() ELSE UPPER(table_schema) END AS owner,
               UPPER(table_name) AS table_name,
               CAST(NULL AS CHAR) AS tablespace_name,
               CAST(table_rows AS INTEGER) AS num_rows
          FROM information_schema.tables
         WHERE table_type = 'BASE TABLE'
           AND table_schema NOT IN %(maria_sys_schemas_t)s
           AND %(hidden_t)s
    """,
    "USER_VIEWS": """
        SELECT UPPER(v.table_name) AS view_name,
               v.view_definition AS text
          FROM information_schema.views v
         WHERE v.table_schema = DATABASE()
    """,
    "ALL_VIEWS": """
        SELECT CASE WHEN v.table_schema = DATABASE() THEN sqlingpl_session_user() ELSE UPPER(v.table_schema) END AS owner,
               UPPER(v.table_name) AS view_name,
               v.view_definition AS text
          FROM information_schema.views v
         WHERE v.table_schema NOT IN %(maria_sys_schemas_v)s
    """,
    "USER_TAB_COLUMNS": """
        SELECT UPPER(c.table_name) AS table_name,
               UPPER(c.column_name) AS column_name,
               %(maria_oracle_type)s AS data_type,
               %(maria_length)s AS data_length,
               %(maria_precision)s AS data_precision,
               %(maria_scale)s AS data_scale,
               CASE c.is_nullable WHEN 'YES' THEN 'Y' ELSE 'N' END AS nullable,
               c.ordinal_position AS column_id,
               NULLIF(c.column_default, 'NULL') AS data_default
          FROM information_schema.columns c
         WHERE c.table_schema = DATABASE()
    """,
    "ALL_TAB_COLUMNS": """
        SELECT CASE WHEN c.table_schema = DATABASE() THEN sqlingpl_session_user() ELSE UPPER(c.table_schema) END AS owner,
               UPPER(c.table_name) AS table_name,
               UPPER(c.column_name) AS column_name,
               %(maria_oracle_type)s AS data_type,
               %(maria_length)s AS data_length,
               %(maria_precision)s AS data_precision,
               %(maria_scale)s AS data_scale,
               CASE c.is_nullable WHEN 'YES' THEN 'Y' ELSE 'N' END AS nullable,
               c.ordinal_position AS column_id,
               NULLIF(c.column_default, 'NULL') AS data_default
          FROM information_schema.columns c
         WHERE c.table_schema NOT IN %(maria_sys_schemas_c)s
    """,
    # MariaDB names every primary key's index PRIMARY: here it is the
    # table's <TABLE>_PK, one name per object as Oracle's are
    "USER_INDEXES": """
        SELECT CASE WHEN s.index_name = 'PRIMARY' THEN CONCAT(UPPER(s.table_name), '_PK')
                    ELSE UPPER(s.index_name) END AS index_name,
               UPPER(s.table_name) AS table_name,
               CASE WHEN MIN(s.non_unique) = 0 THEN 'UNIQUE' ELSE 'NONUNIQUE' END
                   AS uniqueness,
               CAST(NULL AS CHAR) AS tablespace_name,
               'VALID' AS status,
               'NORMAL' AS index_type
          FROM information_schema.statistics s
         WHERE s.table_schema = DATABASE()
         GROUP BY s.index_name, s.table_name
    """,
    "USER_IND_COLUMNS": """
        SELECT CASE WHEN s.index_name = 'PRIMARY' THEN CONCAT(UPPER(s.table_name), '_PK')
                    ELSE UPPER(s.index_name) END AS index_name,
               UPPER(s.table_name) AS table_name,
               UPPER(s.column_name) AS column_name,
               s.seq_in_index AS column_position
          FROM information_schema.statistics s
         WHERE s.table_schema = DATABASE()
    """,
    "USER_CONSTRAINTS": """
        SELECT CASE WHEN tc.constraint_schema = DATABASE() THEN sqlingpl_session_user() ELSE UPPER(tc.constraint_schema) END AS owner,
               UPPER(tc.constraint_name) AS constraint_name,
               UPPER(tc.table_name) AS table_name,
               %(maria_constraint_type)s AS constraint_type,
               'ENABLED' AS status,
               CAST(NULL AS CHAR) AS columns,
               CAST(NULL AS CHAR) AS references_what,
               UPPER(rc.unique_constraint_schema) AS r_owner,
               UPPER(rc.unique_constraint_name) AS r_constraint_name
          FROM information_schema.table_constraints tc
          LEFT JOIN information_schema.referential_constraints rc
            ON rc.constraint_schema = tc.constraint_schema
           AND rc.constraint_name = tc.constraint_name
           AND rc.table_name = tc.table_name
         WHERE tc.table_schema = DATABASE()
    """,
    "ALL_CONSTRAINTS": """
        SELECT CASE WHEN tc.constraint_schema = DATABASE() THEN sqlingpl_session_user() ELSE UPPER(tc.constraint_schema) END AS owner,
               UPPER(tc.constraint_name) AS constraint_name,
               UPPER(tc.table_name) AS table_name,
               %(maria_constraint_type)s AS constraint_type,
               'ENABLED' AS status,
               CAST(NULL AS CHAR) AS columns,
               CAST(NULL AS CHAR) AS references_what,
               UPPER(rc.unique_constraint_schema) AS r_owner,
               UPPER(rc.unique_constraint_name) AS r_constraint_name
          FROM information_schema.table_constraints tc
          LEFT JOIN information_schema.referential_constraints rc
            ON rc.constraint_schema = tc.constraint_schema
           AND rc.constraint_name = tc.constraint_name
           AND rc.table_name = tc.table_name
         WHERE tc.table_schema NOT IN %(maria_sys_schemas_tc)s
    """,
    "USER_CONS_COLUMNS": """
        SELECT CASE WHEN kcu.constraint_schema = DATABASE() THEN sqlingpl_session_user() ELSE UPPER(kcu.constraint_schema) END AS owner,
               UPPER(kcu.constraint_name) AS constraint_name,
               UPPER(kcu.table_name) AS table_name,
               UPPER(kcu.column_name) AS column_name,
               kcu.ordinal_position AS position
          FROM information_schema.key_column_usage kcu
         WHERE kcu.table_schema = DATABASE()
    """,
    "USER_SYNONYMS": """
        SELECT CAST(NULL AS CHAR) AS synonym_name,
               CAST(NULL AS CHAR) AS table_owner,
               CAST(NULL AS CHAR) AS table_name,
               CAST(NULL AS CHAR) AS db_link
          FROM dual WHERE 1 = 0
    """,
    # One row per line of each stored unit: MariaDB's seq_1_to_N table (the
    # SEQUENCE engine, built in) numbers them, SUBSTRING_INDEX cuts them out.
    "USER_SOURCE": """
        SELECT UPPER(s.name) AS name, s.type,
               l.seq AS line,
               SUBSTRING_INDEX(SUBSTRING_INDEX(s.source, CHAR(10), l.seq),
                               CHAR(10), -1) AS text,
               %(unit_owner)s AS owner
          FROM %(source)s s
          JOIN seq_1_to_1000000 l
            ON l.seq <= 1 + LENGTH(s.source) - LENGTH(REPLACE(s.source, CHAR(10), ''))
    """,
    "USER_SEQUENCES": """
        SELECT sequence_name, min_value, max_value, increment_by,
               cycle_flag, order_flag, cache_size, last_number,
               scale_flag, extend_flag, sharded_flag, session_flag,
               keep_value
          FROM all_sequences
         WHERE sequence_owner = sqlingpl_session_user()
    """,
    # LAST_NUMBER is not in information_schema; NULL rather than a guess.
    "ALL_SEQUENCES": """
        SELECT CASE WHEN sequence_schema = DATABASE() THEN sqlingpl_session_user() ELSE UPPER(sequence_schema) END AS sequence_owner,
               UPPER(sequence_name) AS sequence_name,
               minimum_value AS min_value, maximum_value AS max_value,
               increment AS increment_by,
               CASE WHEN cycle_option = 'YES' THEN 'Y' ELSE 'N' END AS cycle_flag,
               'N' AS order_flag, CAST(NULL AS INTEGER) AS cache_size,
               CAST(NULL AS INTEGER) AS last_number,
               'N' AS scale_flag, 'N' AS extend_flag, 'N' AS sharded_flag,
               'N' AS session_flag, 'N' AS keep_value
          FROM information_schema.sequences
         WHERE sequence_schema NOT IN %(maria_sys_schemas_s)s
    """,
}


# Views built the same way on both engines, from the interpreter's own tables.
_SHARED = {
    # Oracle's one-row GLOBAL_NAME: the database's global name.  Code reads it
    # to tell which database it is on (PURCH's BUILD_REPORT_URL picks a
    # connect string by it).  There is one database here, with no domain.
    "GLOBAL_NAME": """
        SELECT 'SQLINGPL' AS global_name
    """,
    "USER_DB_LINKS": """
        SELECT name AS db_link, userid AS username, host AS host,
               created AS created
          FROM %(link)s
    """,
    # Users on this session: whoever is running the interpreter, plus anyone
    # ``CREATE USER`` has declared. Session-local -- close the interpreter and
    # the declared users are gone, matching every other declared-and-recorded
    # object here.
    "ALL_USERS": """
        SELECT %(owner)s AS username, 100 AS user_id,
               CAST(NULL AS VARCHAR) AS created
         WHERE %(owner)s NOT IN (SELECT username FROM %(user)s)
        UNION ALL
        SELECT username, user_id, created FROM %(user)s
    """,
    # DBA_USERS is the fuller record, with account status and tablespaces. In
    # Oracle it needs DBA privileges; here everything is one connection with
    # every right, so the same view is offered under both names.
    "DBA_USERS": """
        SELECT %(owner)s AS username, 100 AS user_id,
               CAST(NULL AS VARCHAR) AS default_tablespace,
               CAST(NULL AS VARCHAR) AS temporary_tablespace,
               'OPEN' AS account_status,
               CAST(NULL AS VARCHAR) AS created,
               CAST(NULL AS VARCHAR) AS lock_date,
               CAST(NULL AS VARCHAR) AS expiry_date
         WHERE %(owner)s NOT IN (SELECT username FROM %(user)s)
        UNION ALL
        SELECT username, user_id, default_tablespace, temporary_tablespace,
               account_status, created,
               CAST(NULL AS VARCHAR) AS lock_date,
               CAST(NULL AS VARCHAR) AS expiry_date
          FROM %(user)s
    """,
    # USER_USERS is the running user alone -- a single row. Reports code
    # queries this to know its own username.
    "USER_USERS": """
        SELECT %(owner)s AS username, 100 AS user_id,
               CAST(NULL AS VARCHAR) AS default_tablespace,
               CAST(NULL AS VARCHAR) AS temporary_tablespace,
               'OPEN' AS account_status,
               CAST(NULL AS VARCHAR) AS created,
               CAST(NULL AS VARCHAR) AS lock_date,
               CAST(NULL AS VARCHAR) AS expiry_date
    """,
    # ------------------------------------------------------------------
    # Roles and grants -- backed by sqlingpl_role and sqlingpl_grant, split
    # into Oracle's dictionary views. A form or script that reads
    # USER_ROLE_PRIVS to gate a block sees the same shape it sees on
    # Oracle; the difference is these views answer with what CREATE ROLE /
    # GRANT actually did in this session.
    # Application-context namespaces, as CREATE CONTEXT declared them.
    # Oracle's ALL_CONTEXT lists the active namespaces and DBA_CONTEXT adds
    # the sharing clause; the values a session has set are not here but in
    # SYS_CONTEXT, which reads them straight out of the session rather than
    # from a table.
    "DBA_CONTEXT": """
        SELECT namespace, schema_name AS "schema", "package", context_type AS type
          FROM %(context)s
    """,
    "ALL_CONTEXT": """
        SELECT namespace, schema_name AS "schema", "package"
          FROM %(context)s
    """,
    "DBA_ROLES": """
        SELECT role AS role, authentication_type, 'NO' AS password_required,
               common, 'NO' AS oracle_maintained, created
          FROM %(role)s
    """,
    "SESSION_ROLES": """
        SELECT DISTINCT privilege AS role
          FROM %(grant)s
         WHERE grant_type = 'ROLE'
           AND grantee_type = 'USER'
           AND grantee = %(owner)s
           AND default_role = 'YES'
        UNION
        SELECT DISTINCT privilege AS role
          FROM %(grant)s
         WHERE grant_type = 'ROLE'
           AND grantee_type = 'ROLE'
           AND grantee IN (
             SELECT privilege FROM %(grant)s
              WHERE grant_type = 'ROLE'
                AND grantee_type = 'USER'
                AND grantee = %(owner)s
                AND default_role = 'YES')
    """,
    # DBA_ROLE_PRIVS: every role granted to a user or role. USER_ROLE_PRIVS
    # is the same view scoped to the current user plus the PUBLIC grants.
    "DBA_ROLE_PRIVS": """
        SELECT grantee, privilege AS granted_role,
               admin_option, default_role,
               'NO' AS os_granted, 'NO' AS common
          FROM %(grant)s
         WHERE grant_type = 'ROLE'
    """,
    "USER_ROLE_PRIVS": """
        SELECT grantee AS username, privilege AS granted_role,
               admin_option, default_role, 'NO' AS os_granted,
               'NO' AS common
          FROM %(grant)s
         WHERE grant_type = 'ROLE'
           AND grantee_type = 'USER'
           AND (grantee = %(owner)s OR grantee = 'PUBLIC')
    """,
    # ROLE_ROLE_PRIVS: which roles hold which roles -- a role can be
    # granted to another role for hierarchical roles.
    "ROLE_ROLE_PRIVS": """
        SELECT grantee AS role, privilege AS granted_role,
               admin_option, 'NO' AS common
          FROM %(grant)s
         WHERE grant_type = 'ROLE'
           AND grantee_type = 'ROLE'
    """,
    # System privileges (CREATE TABLE, SELECT ANY TABLE, ...) granted to
    # users, roles, or PUBLIC. DBA_SYS_PRIVS spans all grantees;
    # USER_SYS_PRIVS is the current user's set; ROLE_SYS_PRIVS is per-role.
    "DBA_SYS_PRIVS": """
        SELECT grantee, privilege, admin_option, 'NO' AS common,
               'NO' AS inherited
          FROM %(grant)s
         WHERE grant_type = 'SYSTEM'
    """,
    "USER_SYS_PRIVS": """
        SELECT grantee AS username, privilege, admin_option
          FROM %(grant)s
         WHERE grant_type = 'SYSTEM'
           AND grantee_type = 'USER'
           AND (grantee = %(owner)s OR grantee = 'PUBLIC')
    """,
    "ROLE_SYS_PRIVS": """
        SELECT grantee AS role, privilege, admin_option, 'NO' AS common,
               'NO' AS inherited
          FROM %(grant)s
         WHERE grant_type = 'SYSTEM'
           AND grantee_type = 'ROLE'
    """,
    # Object privileges (SELECT on emp, EXECUTE on pkg, ...). Oracle keeps
    # USER_TAB_PRIVS as "grants against the running user's objects and
    # grants the running user was given"; sqlingpl collapses to the second
    # side because there is only one user in play for most sessions here.
    "DBA_TAB_PRIVS": """
        SELECT grantee, owner, object_name AS table_name,
               granted_by AS grantor, privilege, grantable,
               'NO' AS hierarchy, 'NO' AS common, 'NO' AS type,
               'NO' AS inherited
          FROM %(grant)s
         WHERE grant_type = 'OBJECT'
    """,
    "USER_TAB_PRIVS": """
        SELECT grantee, owner, object_name AS table_name,
               granted_by AS grantor, privilege, grantable, 'NO' AS hierarchy
          FROM %(grant)s
         WHERE grant_type = 'OBJECT'
           AND (grantee = %(owner)s OR grantee = 'PUBLIC'
                OR owner = %(owner)s)
    """,
    "ROLE_TAB_PRIVS": """
        SELECT grantee AS role, owner, object_name AS table_name,
               column_name, privilege, grantable, 'NO' AS common,
               'NO' AS inherited
          FROM %(grant)s
         WHERE grant_type = 'OBJECT'
           AND grantee_type = 'ROLE'
    """,
    "USER_TAB_PRIVS_MADE": """
        SELECT owner AS grantor, grantee, object_name AS table_name,
               privilege, grantable, 'NO' AS hierarchy
          FROM %(grant)s
         WHERE grant_type = 'OBJECT'
           AND owner = %(owner)s
    """,
    "USER_TAB_PRIVS_RECD": """
        SELECT owner, granted_by AS grantor, object_name AS table_name,
               privilege, grantable, 'NO' AS hierarchy
          FROM %(grant)s
         WHERE grant_type = 'OBJECT'
           AND grantee_type = 'USER'
           AND (grantee = %(owner)s OR grantee = 'PUBLIC')
    """,
    "USER_OBJECTS": """
        SELECT table_name AS object_name, 'TABLE' AS object_type,
               NULL AS created, NULL AS last_ddl_time FROM user_tables
        UNION ALL
        SELECT view_name, 'VIEW', NULL, NULL FROM user_views
        UNION ALL
        SELECT index_name, 'INDEX', NULL, NULL FROM user_indexes
        UNION ALL
        SELECT sequence_name, 'SEQUENCE', NULL, NULL FROM user_sequences
        UNION ALL
        SELECT %(unit_name)s, type, created, last_ddl FROM %(source)s
    """,
    # CREATE TYPE lands in sqlingpl_source as type='TYPE'; USER_TYPES
    # pulls those out as a dedicated view the way Oracle's own
    # dictionary does.  typecode is derived from the source text --
    # ``AS OBJECT`` / ``AS VARRAY`` / ``AS TABLE OF`` -- so a form
    # that distinguishes them reads the same here as in Oracle.
    "USER_TYPES": """
        SELECT %(unit_name)s AS type_name,
               CASE
                   WHEN UPPER(source) LIKE '%%AS OBJECT%%' THEN 'OBJECT'
                   WHEN UPPER(source) LIKE '%%AS VARRAY%%' THEN 'COLLECTION'
                   WHEN UPPER(source) LIKE '%%AS TABLE OF%%' THEN 'COLLECTION'
                   ELSE 'OBJECT'
               END AS typecode,
               'NO' AS predefined,
               'YES' AS incomplete_type,
               'YES' AS final,
               'YES' AS instantiable,
               created, last_ddl AS last_ddl_time
          FROM %(source)s
         WHERE type = 'TYPE'
    """,
    "ALL_TYPES": """
        SELECT %(unit_owner)s AS owner,
               %(unit_name)s AS type_name,
               CASE
                   WHEN UPPER(source) LIKE '%%AS OBJECT%%' THEN 'OBJECT'
                   WHEN UPPER(source) LIKE '%%AS VARRAY%%' THEN 'COLLECTION'
                   WHEN UPPER(source) LIKE '%%AS TABLE OF%%' THEN 'COLLECTION'
                   ELSE 'OBJECT'
               END AS typecode,
               'NO' AS predefined,
               'YES' AS incomplete_type,
               'YES' AS final,
               'YES' AS instantiable,
               created, last_ddl AS last_ddl_time
          FROM %(source)s
         WHERE type = 'TYPE'
    """,
    # Tables and views from ALL_TABLES / ALL_VIEWS, each with the schema it
    # lives in.  USER_TABLES / USER_VIEWS saw only the session's own schema,
    # so a database of STOCKS, PURCH, ... listed none of them, and Forms code
    # that checks its objects exist (SELECT 1 FROM all_objects WHERE
    # object_type = 'VIEW' AND object_name = ...) stopped the form.
    "ALL_OBJECTS": """
        SELECT owner, table_name AS object_name,
               'TABLE' AS object_type, NULL AS created,
               NULL AS last_ddl_time FROM all_tables
        UNION ALL
        SELECT owner, view_name, 'VIEW', NULL, NULL FROM all_views
        UNION ALL
        SELECT %(owner)s, index_name, 'INDEX', NULL, NULL FROM user_indexes
        UNION ALL
        SELECT %(owner)s, sequence_name, 'SEQUENCE', NULL, NULL FROM user_sequences
        UNION ALL
        SELECT %(unit_owner)s, %(unit_name)s, type, created, last_ddl
          FROM %(source)s
    """,
    # STATUS is real state now: triggers fire, and ALTER TRIGGER ENABLE /
    # DISABLE writes the column.  Legacy rows from a database that predates
    # the column are backfilled to 'ENABLED' by ensure_triggers.
    "USER_TRIGGERS": """
        SELECT trigger_name, trigger_type, triggering_event, table_owner,
               base_object_type, table_name, column_name, referencing_names,
               when_clause, status, description, action_type,
               trigger_body
          FROM %(trigger)s
    """,
    "ALL_TRIGGERS": """
        SELECT owner, trigger_name, trigger_type, triggering_event,
               table_owner, base_object_type, table_name, column_name,
               referencing_names, when_clause, status,
               description, action_type, trigger_body
          FROM %(trigger)s
    """,
    "ALL_SOURCE": """
        SELECT owner, name, type, line, text FROM user_source
    """,
    "USER_PROCEDURES": """
        SELECT %(unit_name)s AS object_name,
               %(unit_name)s AS procedure_name,
               %(unit_owner)s AS owner, type AS object_type
          FROM %(source)s WHERE type IN ('PROCEDURE', 'FUNCTION', 'PACKAGE')
    """,
    # These list objects, not comments.  Oracle's row exists for every table
    # and every column, with COMMENTS null until someone writes one -- which
    # is what makes them usable as the driving query of a comment editor:
    # you cannot add the first comment to a table you cannot see.  Selecting
    # from the comment store instead would show only what is already done.
    "USER_TAB_COMMENTS": """
        SELECT t.table_name AS table_name, 'TABLE' AS table_type,
               c.comments AS comments
          FROM user_tables t
          LEFT JOIN %(comment)s c
            ON %(comment_name)s = t.table_name AND c.column_name = ''
           AND %(comment_owner)s = %(owner)s
        UNION ALL
        SELECT v.view_name, 'VIEW', c.comments
          FROM user_views v
          LEFT JOIN %(comment)s c
            ON %(comment_name)s = v.view_name AND c.column_name = ''
           AND %(comment_owner)s = %(owner)s
    """,
    "ALL_TAB_COMMENTS": """
        SELECT t.owner AS owner, t.table_name AS table_name,
               'TABLE' AS table_type, c.comments AS comments
          FROM all_tables t
          LEFT JOIN %(comment)s c
            ON %(comment_name)s = t.table_name AND c.column_name = ''
           AND %(comment_owner)s = t.owner
        UNION ALL
        SELECT v.owner, v.view_name, 'VIEW', c.comments
          FROM all_views v
          LEFT JOIN %(comment)s c
            ON %(comment_name)s = v.view_name AND c.column_name = ''
           AND %(comment_owner)s = v.owner
    """,
    "USER_COL_COMMENTS": """
        SELECT tc.table_name AS table_name, tc.column_name AS column_name,
               c.comments AS comments
          FROM user_tab_columns tc
          LEFT JOIN %(comment)s c
            ON %(comment_name)s = tc.table_name
           AND c.column_name = tc.column_name
           AND %(comment_owner)s = %(owner)s
    """,
    "ALL_COL_COMMENTS": """
        SELECT tc.owner AS owner, tc.table_name AS table_name,
               tc.column_name AS column_name, c.comments AS comments
          FROM all_tab_columns tc
          LEFT JOIN %(comment)s c
            ON %(comment_name)s = tc.table_name
           AND c.column_name = tc.column_name
           AND %(comment_owner)s = tc.owner
    """,
}

# USER_ views that are also published under Oracle's ALL_ name.
# ALL_OBJECTS and ALL_SOURCE are written out in full above, because their
# OWNER is the unit's own schema rather than the session's.
# ALL_TABLES, ALL_VIEWS and ALL_TAB_COLUMNS are written out per engine too:
# their OWNER is the schema the object actually lives in.
# USER_INDEXES / USER_IND_COLUMNS are here rather than written out per
# engine: like ALL_SEQUENCES, the wrapper's OWNER is the session's, and the
# rows are the session's own schema -- which in a single-schema database is
# what Oracle's "accessible to me" means anyway. A form that reports on a
# schema asks for ALL_INDEXES (TABRPT of a 1992 legacy application does) and got
# ORA-00942.
_ALSO_ALL = ("USER_SEQUENCES", "USER_CONSTRAINTS", "USER_DB_LINKS",
             "USER_INDEXES", "USER_IND_COLUMNS")


def _schema_of(expression, default_owner):
    """The part before the dot of a stored unit's name, else the session's."""
    return ("CASE WHEN INSTR(%s, '.') > 0 "
            "THEN SUBSTR(%s, 1, INSTR(%s, '.') - 1) ELSE %s END"
            % (expression, expression, expression, default_owner))


def _name_after_schema(expression):
    return ("CASE WHEN INSTR(%s, '.') > 0 "
            "THEN SUBSTR(%s, INSTR(%s, '.') + 1) ELSE %s END"
            % (expression, expression, expression, expression))


def _stripped_name(engine_name):
    """The stored name with the package-body marker removed, uppercased.

    The marker is catalog.BODY_SUFFIX, character 1 then BODY.  It was NUL
    once, and these views still stripped NUL after the catalog moved: a
    package body listed as PKG\x01BODY, and on Postgres -- which allows no
    NUL in text at all -- every view using this failed outright."""
    marker = "char(1)" if engine_name == "sqlite" else "chr(1)"
    return "UPPER(REPLACE(REPLACE(name, %s || 'BODY', ''), %s || 'TRIGGER', ''))" % (marker, marker)


def _owner_literal():
    """The schema name ALL_ views report -- the same name USER returns.

    Emitted as a function call so the answer follows CONNECT / ALTER
    SESSION SET CURRENT_SCHEMA at query time.  Baking the value in as
    a literal at view-build time left the visible owner stuck on
    whichever OS user launched the runtime -- a browser session saw
    ``WEB_USER`` on every ALL_TABLES.owner read even after the script
    switched schemas.
    """
    return "sqlingpl_session_user()"


VIEW_NAMES = tuple(sorted(
    set(_SQLITE) | set(_DUCKDB) | set(_POSTGRES) | set(_MARIADB) | set(_SHARED)
    | {"ALL" + name[4:] for name in _ALSO_ALL}))


def definitions(engine_name, system="", schema_map=None):
    """``{view_name: SELECT}`` for one engine, ALL_ aliases included.

    ``schema_map`` is an application instance's ``{LOGICAL: physical}``
    schema names (MariaDB): OWNER then reads PURCH, not appco_test__purch."""
    if engine_name in ("postgres", "pglite"):
        per_engine = _POSTGRES
    elif engine_name == "mariadb":
        per_engine = _MARIADB
    elif engine_name == "duckdb":
        per_engine = _DUCKDB
    else:
        per_engine = _SQLITE
    substitutions = {
        "source": SOURCE_TABLE,
        "comment": COMMENT_TABLE,
        "sequence": SEQUENCE_TABLE,
        "constraint": CONSTRAINT_TABLE,
        "trigger": TRIGGER_TABLE,
        "link": LINK_TABLE,
        "user": USER_TABLE,
        "role": ROLE_TABLE,
        "context": CONTEXT_TABLE,
        "grant": GRANT_TABLE,
        # SQLite has char(code) returning the Unicode character for code;
        # Postgres and DuckDB spell it chr(code) and reject char(0) as an
        # attempt to cast to a zero-length CHAR type.  _stripped_name
        # concatenates this with 'BODY' to peel the package-body suffix
        # off stored unit names, which is what every USER_OBJECTS /
        # USER_PROCEDURES / unit_name-using view does.
        "nul": "char(1)" if engine_name == "sqlite" else "chr(1)",
        "owner": _owner_literal(),
        # SQLite calls the default database "main"; anything else is a schema
        # the session attached, and its name is the owner.
        "schema_owner": ("CASE WHEN schema = 'main' THEN %s ELSE UPPER(schema) "
                         "END" % _owner_literal()),
        # DuckDB has both: a named schema inside a catalog, and a catalog of
        # its own for each attached file.  Either can be the owner.
        "duck_owner": (
            "CASE WHEN table_schema <> 'main' THEN UPPER(table_schema) "
            "WHEN table_catalog <> current_database() THEN UPPER(table_catalog) "
            "ELSE %s END" % _owner_literal()),
        # Qualified, for the view that joins two pragmas both exposing it.
        "schema_owner_tl": (
            "CASE WHEN tl.schema = 'main' THEN %s ELSE UPPER(tl.schema) END"
            % _owner_literal()),
        "hidden_names": ", ".join("'%s'" % n for n in HIDDEN + VIEW_NAMES),
        # SQLite's index for a key declared in CREATE TABLE, named for its
        # constraint as Oracle names the index
        "sqlite_key_index": (
            "CASE il.origin WHEN 'pk' THEN COALESCE((SELECT MIN(c.constraint_name) FROM %s c"
            " WHERE c.table_name = UPPER(tl.name) AND c.constraint_type = 'P'),"
            " UPPER(tl.name) || '_PK') ELSE UPPER(tl.name) || '_UK' || il.seq END" % CONSTRAINT_TABLE),
        "sys_schemas": _POSTGRES_SYSTEM_SCHEMAS,
        "maria_sys_schemas_t": _MARIADB_SYSTEM_SCHEMAS % ("table_schema", "table_schema"),
        "maria_sys_schemas_v": _MARIADB_SYSTEM_SCHEMAS % ("v.table_schema", "v.table_schema"),
        "maria_sys_schemas_c": _MARIADB_SYSTEM_SCHEMAS % ("c.table_schema", "c.table_schema"),
        "maria_sys_schemas_tc": _MARIADB_SYSTEM_SCHEMAS % ("tc.table_schema", "tc.table_schema"),
        "maria_sys_schemas_s": _MARIADB_SYSTEM_SCHEMAS % ("sequence_schema", "sequence_schema"),
        "maria_oracle_type": _MARIADB_TO_ORACLE_TYPE.strip(),
        "maria_precision": _MARIADB_PRECISION.strip(),
        "maria_scale": _MARIADB_SCALE.strip(),
        "maria_length": _MARIADB_LENGTH.strip(),
        "maria_constraint_type": _MARIADB_CONSTRAINT_TYPE.strip(),
        "pg_oracle_type": _PG_TO_ORACLE_TYPE.strip(),
        "sqlite_oracle_type": _SQLITE_ORACLE_TYPE.strip(),
        "sqlite_tab_length": _SQLITE_LENGTH.strip(),
        "sqlite_tab_precision": _SQLITE_PRECISION.strip(),
        "sqlite_tab_scale": _SQLITE_SCALE.strip(),
        "comment_name": _name_after_schema("c.object_name"),
        "comment_owner": _schema_of("c.object_name", _owner_literal()),
        "unit_name": _name_after_schema(_stripped_name(engine_name)),
        # A stored unit's owner: the schema in its name, else the one the
        # catalog recorded when it was made (CREATE f under ALTER SESSION SET
        # CURRENT_SCHEMA = HR is HR's), else the session's.
        "unit_owner": _schema_of(_stripped_name(engine_name),
                                 "COALESCE(NULLIF(UPPER(owner), ''), %s)"
                                 % _owner_literal()),
        "hidden": _hidden_test("name"),
        "hidden_m": _hidden_test("m.name"),
        "hidden_t": _hidden_test("table_name"),
        "hidden_v": _hidden_test("view_name"),
    }
    built = {}
    for name, select in list(per_engine.items()) + list(_SHARED.items()):
        built[name] = select % substitutions
    # Oracle's ALL_ views carry an OWNER column that the USER_ ones do not:
    # they span schemas, so a row has to say whose object it is. There is only
    # one schema here, but a form joining a master and detail on OWNER --
    # which the generated master-detail code does -- needs the column to
    # exist and to match.
    for name in _ALSO_ALL:
        all_name = "ALL" + name[4:]
        # Skip the generic wrapper when the engine-specific block already
        # ships its own ALL_ view: USER_CONSTRAINTS on Postgres already
        # has an owner column of its own, and SELECT owner, _all.* FROM
        # ... _all would then be rejected as a duplicate column name.
        if all_name in per_engine:
            continue
        if name in built:
            # Oracle calls the column SEQUENCE_OWNER on ALL_SEQUENCES.
            column = "sequence_owner" if name == "USER_SEQUENCES" else "owner"
            built[all_name] = (
                "SELECT %s AS %s, _all.* FROM (%s) _all"
                % (_owner_literal(), column, built[name]))
    if engine_name == "mariadb" and schema_map:
        # The databases of an application instance by the code's names for
        # them: OWNER is PURCH, not appco_test__purch.
        def named(match):
            column = match.group(1)
            cases = " ".join("WHEN '%s' THEN '%s'" % (physical.lower(), logical.upper())
                             for logical, physical in sorted(schema_map.items()))
            return "ELSE CASE %s %s ELSE UPPER(%s) END END" % (column, cases, column)
        built = {name: re.sub(r"ELSE UPPER\(([\w.]+)\) END", named, select)
                 for name, select in built.items()}
    if engine_name == "mariadb" and system:
        # MariaDB binds an unqualified name in a view to the database current
        # when the view is made, not the view's own: every catalog table and
        # every dictionary view one view reads is named with its database.
        from .mariadb import qualify_names
        names = set(built) | {t.upper() for t in (
            SOURCE_TABLE, COMMENT_TABLE, SEQUENCE_TABLE, CONSTRAINT_TABLE,
            TRIGGER_TABLE, LINK_TABLE, USER_TABLE, ROLE_TABLE, GRANT_TABLE,
            CONTEXT_TABLE, "SQLINGPL_SCHEMA")}
        built = {name: qualify_names(select, names, system.rstrip("."))
                 for name, select in built.items()}
    return built


def install(engine_name, execute, fetch, system="", schema_map=None):
    """Bring the dictionary views up to date, writing only when they differ.

    Two constraints pull against each other.  A database made by an older
    build holds the *previous* definitions, and CREATE VIEW IF NOT EXISTS
    would keep them forever -- so the views have to be replaced.  But
    replacing them is DDL, and doing that on every connect would take a write
    lock every time a session opened, which blocks behind any other session's
    open transaction: for a pooled application, every checkout would stall on
    whoever is mid-write.

    So the definitions are stamped.  A session whose stamp matches does no
    writing at all, and one that finds a different stamp -- a new build --
    rebuilds them once.

    Failures are per-view and silent: a view that cannot be built, on an
    engine missing some metadata function or on a read-only file, should cost
    the session that view rather than the connection.
    """
    if engine_name == "oracle":
        # Oracle has the real dictionary. definitions() has no Oracle shapes
        # and falls back to SQLite's, so every CREATE VIEW here failed
        # against pragma_table_list and install() quietly gave up -- fifty-one
        # failed statements on every connect, and with the stamp table never
        # written, again on the next one. Worse if one ever did compile: a
        # view named USER_TABLES in a customer's schema shadows Oracle's own.
        return
    wanted = definitions(engine_name, system, schema_map)
    stamp = _stamp(wanted)
    stamp_table = system + STAMP_TABLE
    try:
        execute("CREATE TABLE IF NOT EXISTS %s (version VARCHAR)" % stamp_table)
        rows = fetch("SELECT version FROM %s" % stamp_table)
    except Exception:
        rows = []
    if rows and rows[0][0] == stamp:
        return                       # already current: no DDL, no lock

    # A view built on another (USER_SEQUENCES on ALL_SEQUENCES) cannot be
    # made before it where the engine checks a view's body at CREATE --
    # MariaDB, Postgres, DuckDB.  Each pass makes what it can; what failed is
    # tried again while a pass still makes progress.
    pending = list(wanted.items())
    while pending:
        failed = []
        for name, select in pending:
            try:
                execute("DROP VIEW IF EXISTS %s%s" % (system, name))
                execute("CREATE VIEW %s%s AS %s" % (system, name, select))
            except Exception:
                # A failed CREATE on an autocommit-aborts-on-error engine
                # (Postgres, pgLite) leaves the transaction in an aborted
                # state that rejects every later statement in the same
                # transaction. Clear it so the next view -- and the rest of
                # session setup afterwards -- can run. SQLite and DuckDB do
                # statement-level rollback and treat this ROLLBACK as a
                # harmless no-op.
                try:
                    execute("ROLLBACK")
                except Exception:
                    pass
                failed.append((name, select))
        if len(failed) == len(pending):
            break
        pending = failed
    try:
        execute("DELETE FROM %s" % stamp_table)
        execute("INSERT INTO %s (version) VALUES ('%s')" % (stamp_table, stamp))
    except Exception:
        try:
            execute("ROLLBACK")
        except Exception:
            pass


def _stamp(wanted):
    """A short fingerprint of the definitions this build would install."""
    import hashlib
    joined = "\n".join("%s=%s" % (name, sql) for name, sql in sorted(wanted.items()))
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()[:16]
