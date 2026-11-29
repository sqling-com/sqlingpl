"""Problems in a loaded schema, each with the Oracle SQL that would fix it.

The Workbench's Schema check tab runs this over the open database.  It reads
structure only -- tables, columns, primary and foreign keys (sqlingpl's
catalog, as subset.load_keys gathers them), SQLite's NOT NULL flags and
indexes -- so a bundle with no rows (an export's DDL) is checked as well as
a full one.  Findings:

  * no_primary_key   -- with ADD CONSTRAINT ... PRIMARY KEY on the obvious
                        column (a unique index's, or PK / ID / EID /
                        <TABLE>_PK ...), or a note to choose one;
  * missing_fk       -- a column that names another table's key, or a key
                        declared elsewhere (subset.suggest_fks), as
                        ADD CONSTRAINT ... FOREIGN KEY;
  * all_nullable     -- no NOT NULL on any column, and no primary key to
                        imply one: MODIFY ... NOT NULL for the key, foreign
                        key and audit columns, to review;
  * unindexed_fk     -- a foreign key whose columns lead no index: in Oracle
                        a parent update or delete then locks the child table;
  * copy_table       -- backup copies (_BK, _BKUP, _OLD, 2011, ...), listed
                        only: dropping one is a person's decision.  History
                        tables (_HIST ...) are design, and not checked.

The SQL is written for the Oracle database the export came from, and names
are cut to Oracle's 30 characters.
"""

import re

from . import subset

KEY_NAMES = ("PK", "ID", "EID")
# A backup left behind -- _BK, _BKUP, _OLD, a date in the name -- is listed
# as one.  History, temp and deleted-row tables (_HIST, _T, _DELETED ...) are
# part of the design, not clutter, and are left out of the check entirely.
BACKUP_TABLE = re.compile(r"(_BK(U?P)?|_BAK|_OLD|_?\d{4,})$", re.I)
AUDIT_COLUMNS = ("CRE_DATE", "CRE_USER", "CREATED", "CREATED_BY", "CREATE_DATE")


def _ident(base, suffix, limit=30):
    """An Oracle identifier: base + suffix, base cut so the whole fits."""
    base = re.sub(r"[^A-Z0-9_$#]", "_", base.upper())
    return (base[:max(1, limit - len(suffix))].rstrip("_") + suffix) if suffix else base[:limit]


def _q(name):
    return '"%s"' % name.upper()


def check(catalog, fks, skip=(), exclude=()):
    """[{'check', 'table', 'detail', 'sql'}], tables in name order."""
    conn = catalog.conn
    skip_u = {x.upper() for x in skip}
    exclude_u = [x.upper() for x in exclude]
    pks = getattr(catalog, "pks", {})

    def oname(located):
        return subset.oracle_name(catalog, located)

    def plain(located):
        return oname(located).replace('"', "")

    def info(located):
        db, name = located
        return conn.execute('PRAGMA "%s".table_info("%s")' % (db, name)).fetchall()

    def indexes(located):
        db, name = located
        out = []
        try:
            for row in conn.execute('PRAGMA "%s".index_list("%s")' % (db, name)).fetchall():
                cols = [r[2] for r in conn.execute(
                    'PRAGMA "%s".index_info("%s")' % (db, row[1])).fetchall()]
                out.append((row[1], bool(row[2]), [c.upper() for c in cols if c]))
        except Exception:
            pass
        return out

    tables = []
    for (schema, table), located in sorted(catalog.tables.items(),
                                            key=lambda kv: (kv[0][0] or "", kv[0][1])):
        if not subset.excluded(schema, table, skip_u, exclude_u):
            tables.append(located)
    wanted = set(tables)

    # Declared foreign keys, located, for the index and NOT NULL checks.
    declared = []
    for child, ccols, parent, pcols in fks:
        c, p = catalog.find(*child), catalog.find(*parent)
        if c is not None and p is not None:
            declared.append((c, [x.upper() for x in ccols], p, [x.upper() for x in pcols]))

    findings = []

    def add(kind, located, detail, sql):
        findings.append({"check": kind, "table": plain(located), "detail": detail, "sql": sql})

    for located in tables:
        db, name = located
        table = name.upper()
        cols = info(located)
        colnames = [c[1].upper() for c in cols]
        key = [c.upper() for c in pks.get(located) or []]
        idx = indexes(located)

        if BACKUP_TABLE.search(table):
            add("copy_table", located, "looks like a backup copy",
                "-- DROP TABLE %s;   -- only if nothing uses it" % oname(located))
            continue
        if subset.COPY_TABLE.search(table):
            continue

        notnull = {c[1].upper() for c in cols if c[3]}
        # A unique index or unique constraint on NOT NULL columns names every
        # row as a primary key does (Oracle enforces a primary key with just
        # such an index), so it is taken as the table's key.  On a column
        # that allows NULL it is not one: several rows may share the NULL.
        uniques = [c for _, uniq, c in idx if uniq and c] + \
            [[x.upper() for x in u] for u in getattr(catalog, "uniques", {}).get(located, [])]
        if not key:
            key = next((u for u in uniques if all(c in notnull for c in u)), [])
        if not key:
            unique = next(iter(uniques), None)
            guess = unique or next(([c] for c in list(KEY_NAMES) + [
                table + "_PK", table + "_ID", table + "_EID"] if c in colnames), None)
            if unique:
                nullable = [c for c in unique if c not in notnull]
                add("no_primary_key", located,
                    "no primary key; the unique key on %s allows NULL in %s" % (
                        ", ".join(unique), ", ".join(nullable)),
                    "\n".join(["ALTER TABLE %s MODIFY (%s NOT NULL);" % (oname(located), _q(c))
                               for c in nullable] +
                              ["ALTER TABLE %s ADD CONSTRAINT %s PRIMARY KEY (%s);" % (
                                  oname(located), _q(_ident(table, "_PK")),
                                  ", ".join(map(_q, unique)))]))
            elif guess:
                add("no_primary_key", located,
                    "no primary key; %s looks like one" % ", ".join(guess),
                    "ALTER TABLE %s ADD CONSTRAINT %s PRIMARY KEY (%s);" % (
                        oname(located), _q(_ident(table, "_PK")), ", ".join(map(_q, guess))))
            else:
                add("no_primary_key", located, "no primary key, and no obvious column",
                    "-- ALTER TABLE %s ADD CONSTRAINT %s PRIMARY KEY (<column>);" % (
                        oname(located), _q(_ident(table, "_PK"))))

        if not key and not notnull and cols:
            fk_cols = {x for c, cc, _, _ in declared if c == located for x in cc}
            review = [c for c in colnames
                      if c in KEY_NAMES or c in fk_cols or c in AUDIT_COLUMNS
                      or c in (table + "_PK", table + "_ID")]
            sql = "\n".join("ALTER TABLE %s MODIFY (%s NOT NULL);" % (oname(located), _q(c))
                            for c in review) or "-- no key, foreign key or audit column to suggest"
            add("all_nullable", located,
                "every column allows NULL%s" % ("; review: " + ", ".join(review) if review else ""),
                sql)

        for child, ccols, parent, pcols in declared:
            if child != located:
                continue
            leads = any(cols_[:len(ccols)] == ccols for _, _, cols_ in idx) or \
                key[:len(ccols)] == ccols
            if not leads:
                ix = _ident(table + "_" + "_".join(ccols), "_IX")
                add("unindexed_fk", located,
                    "foreign key (%s) -> %s has no index" % (", ".join(ccols), plain(parent)),
                    "CREATE INDEX %s ON %s (%s);" % (
                        ("%s.%s" % (_q(db), _q(ix))) if db != "main" else _q(ix),
                        oname(located), ", ".join(map(_q, ccols))))

    for line in subset.suggest_fks(catalog, fks, skip, exclude):
        (cs, ct), ccols, (ps, pt), pcols = subset.declared_fks([line[len('--fk "'):-1]])[0]
        child, parent = catalog.find(cs, ct), catalog.find(ps, pt)
        if child not in wanted or parent is None:
            continue
        add("missing_fk", child,
            "%s looks like a foreign key to %s(%s)" % (", ".join(ccols), plain(parent),
                                                       ", ".join(pcols)),
            "ALTER TABLE %s ADD CONSTRAINT %s FOREIGN KEY (%s) REFERENCES %s (%s);" % (
                oname(child), _q(_ident(ct + "_" + "_".join(ccols), "_FK")),
                ", ".join(map(_q, ccols)), oname(parent), ", ".join(map(_q, pcols))))

    order = {"no_primary_key": 0, "missing_fk": 1, "unindexed_fk": 2, "all_nullable": 3,
             "copy_table": 4}
    findings.sort(key=lambda f: (order[f["check"]], f["table"]))
    return findings
