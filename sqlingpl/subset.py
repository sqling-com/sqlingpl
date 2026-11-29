"""Cutting a database down to a consistent sample -- the shared core.

Two tools use it: formsrt's ``bin/subset-db`` on the command line, and the
Workbench's Sample data dialog in the browser.  Everything here works on a
SQLite connection holding a loaded database -- one attached database per
Oracle schema, as Save database's bundles are -- and needs none of its rows:

  * ``Model``: the tables, their columns, primary keys and foreign keys,
    read from sqlingpl's constraint catalog (a bundle remembers them) and/or
    from export DDL text;
  * ``resolve_edges`` / ``suggest_fks`` / ``declared_fks``: the key graph,
    keys a person adds, and the ones a column name suggests;
  * ``oracle_script``: a SQLcl script that pulls the sample out of the real
    Oracle database as INSERT statements.

The local cut (deleting rows from a loaded copy) stays in subset-db.
"""

import fnmatch
import re
import sys
import time

NAME = r'(?:"[^"]+"|[A-Za-z_][\w$#]*)'
QNAME = r'(%s(?:\s*\.\s*%s)?)' % (NAME, NAME)
FK_RE = re.compile(
    r'ALTER\s+TABLE\s+' + QNAME + r'\s+ADD\s+CONSTRAINT\s+' + NAME +
    r'\s+FOREIGN\s+KEY\s*\(([^)]*)\)\s*REFERENCES\s+' + QNAME +
    r'\s*\(([^)]*)\)', re.I)
PK_RE = re.compile(
    r'ALTER\s+TABLE\s+' + QNAME + r'\s+ADD\s+CONSTRAINT\s+' + NAME +
    r'\s+PRIMARY\s+KEY\s*\(([^)]*)\)', re.I)
SKIP_DBS = ("temp", "sqlingpl_sys", "information_schema")
DEFAULT_LIMIT = 20       # a seed with no LIMIT: the newest 20, by primary key



def say(*parts):
    print(*parts, file=sys.stderr, flush=True)


def q(ident):
    return '"' + ident.replace('"', '""') + '"'


def split_qname(text):
    """'"STOCKS"."CONTRACTS"' -> ('STOCKS', 'CONTRACTS'); bare -> (None, NAME)."""
    parts = [p.strip().strip('"') for p in re.findall(NAME, text)]
    if len(parts) == 1:
        return None, parts[0].upper()
    return parts[0].upper(), parts[1].upper()


def cols(text):
    return [c.strip().strip('"').upper() for c in text.split(",") if c.strip()]


FK_ARG = re.compile(r'^\s*' + QNAME + r'\s*\(([^)]*)\)\s*=\s*' + QNAME + r'\s*\(([^)]*)\)\s*$')
# Key names too common to mean anything when two tables share them.
GENERIC_KEYS = {"PK", "ID", "EID", "CODE", "NAME", "DESCRIPTION", "STATUS",
                "SEQ", "SEQ_NUM", "CRE_DATE", "CRE_USER", "MOD_DATE", "MOD_USER"}
# History and backup copies: they carry the live table's columns, not links.
COPY_TABLE = re.compile(
    r"(_HISTS?|_BK(U?P)?|_BAK|_OLD|_T|_M|_DELETED|_?\d{4,})$", re.I)


def declared_fks(specs):
    """--fk "S.CHILD(COL[,COL])=S.PARENT(COL[,COL])" -- a key the export
    never declared (LEDGER.DISBURSEMENTS.DISB_STATUS -> LU_DISB_STATUS)."""
    out = []
    for spec in specs:
        m = FK_ARG.match(spec)
        if not m:
            raise ValueError('--fk %r: expected SCHEMA.TABLE(COLS)=SCHEMA.TABLE(COLS)' % spec)
        child, ccols, parent, pcols = m.groups()
        if len(cols(ccols)) != len(cols(pcols)):
            raise ValueError("--fk %r: the two column lists differ in length" % spec)
        out.append((split_qname(child), cols(ccols), split_qname(parent), cols(pcols)))
    return out


def suggest_fks(catalog, fks, skip=(), exclude=()):
    """Undeclared keys, found by name, for a person to choose from -- never
    followed on their own (PURCH's CSA/IRR tables match each other by name
    and mean nothing by it).  Two clues, same schema only, history and
    backup copies left out:

      * the column has the name of another table's single-column primary
        key (LEDGER.DISBURSEMENTS.DISB_STATUS -> LU_DISB_STATUS.DISB_STATUS);
      * the column has the name of a foreign key the schema declares
        elsewhere -- DISB_FK points at DISBURSEMENTS from DETAILS and
        SUPPLIERS, so it does from DISBURSEMENTS_COMMENTS too.  This is the
        one that finds children of a table whose key is just PK or ID.

    A candidate with either end in a ``skip`` schema or an ``exclude``d
    table is not offered -- it would not be followed anyway.
    """
    skip = {x.upper() for x in skip}
    exclude = [x.upper() for x in exclude]
    declared = {(c, tuple(cc)) for c, cc, _, _ in fks}
    owners = {}
    for located, key in catalog.pks.items():
        if len(key) == 1 and key[0].upper() not in GENERIC_KEYS:
            owners.setdefault(key[0].upper(), []).append((located, key[0].upper()))
    # (schema, column) -> the parents a declared single-column key of that
    # name points at.
    by_fk_name = {}
    for child, ccols, parent, pcols in fks:
        if len(ccols) == 1 and len(pcols) == 1 and ccols[0].upper() not in GENERIC_KEYS:
            located = catalog.find(*parent)
            if located is not None:
                by_fk_name.setdefault(((child[0] or "").upper(), ccols[0].upper()), set()).add(
                    (located, pcols[0].upper()))
    lines, seen = [], set()
    for (schema, table), located in sorted(catalog.tables.items(),
                                            key=lambda kv: (kv[0][0] or "", kv[0][1])):
        if COPY_TABLE.search(table) or excluded(schema, table, skip, exclude):
            continue
        for column in sorted(catalog.columns(located)):
            if ((schema, table), (column,)) in declared:
                continue
            targets = list(owners.get(column, [])) + sorted(
                by_fk_name.get(((schema or "").upper(), column), set()))
            for parent, pcol in targets:
                if parent == located or parent[0] != located[0]:
                    continue
                pname = oracle_name(catalog, parent).replace('"', "").split(".")
                if excluded(pname[0] if len(pname) > 1 else None, pname[-1], skip, exclude):
                    continue
                line = '--fk "%s(%s)=%s(%s)"' % (
                    oracle_name(catalog, located).replace('"', ""), column,
                    oracle_name(catalog, parent).replace('"', ""), pcol)
                if line not in seen:
                    seen.add(line)
                    lines.append(line)
    return lines


def foreign_keys(texts):
    out = []
    for text in texts:
        for child, ccols, parent, pcols in FK_RE.findall(text):
            out.append((split_qname(child), cols(ccols),
                        split_qname(parent), cols(pcols)))
    return out


def primary_keys(catalog, texts):
    """Each table's primary key columns, from the export's constraints
    (falling back to what SQLite knows) -- what a seed is ordered by."""
    pks = getattr(catalog, "pks", None)
    if pks is None:
        pks = {}
    for text in texts:
        for table, columns in PK_RE.findall(text):
            located = catalog.find(*split_qname(table))
            if located is not None:
                names = catalog.columns(located)
                if located not in pks and all(c in names for c in cols(columns)):
                    pks[located] = [names[c] for c in cols(columns)]
    for located in catalog.tables.values():
        if located not in pks:
            db, name = located
            rows = catalog.conn.execute(
                "PRAGMA %s.table_info(%s)" % (q(db), q(name))).fetchall()
            key = [r[1] for r in sorted(rows, key=lambda r: r[5]) if r[5]]
            if key:
                pks[located] = key
    catalog.pks = pks
    return pks


class Catalog:
    """(SCHEMA or None, TABLE) -> (attached db name, real table name)."""

    def __init__(self, conn):
        self.conn = conn
        self.tables = {}
        for _, db, _ in conn.execute("PRAGMA database_list").fetchall():
            if db in SKIP_DBS:
                continue
            for (name,) in conn.execute(
                    "SELECT name FROM %s.sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%%'" % q(db)).fetchall():
                if name.lower() == "dual":
                    continue
                key = (None if db == "main" else db.upper(), name.upper())
                self.tables[key] = (db, name)

    def find(self, schema, table):
        return self.tables.get((schema, table))

    def ref(self, located):
        db, name = located
        return "%s.%s" % (q(db), q(name))

    def columns(self, located):
        db, name = located
        rows = self.conn.execute(
            "PRAGMA %s.table_info(%s)" % (q(db), q(name))).fetchall()
        return {r[1].upper(): r[1] for r in rows}


def _like(name, pattern):
    """``name`` matches ``pattern``: ``*`` or SQL's ``%`` for any run of
    characters.  ``_`` is left literal -- table names are full of them."""
    return fnmatch.fnmatchcase(name, pattern.replace("%", "*"))


def excluded(schema, table, skip, exclude):
    """A table left out of the cascade: its schema is in ``skip`` (loaded in
    full elsewhere -- the big vendor table is in the bundle already) or it
    matches an ``exclude`` pattern (SCHEMA.TABLE, wildcards allowed)."""
    name = "%s.%s" % ((schema or "").upper(), table.upper())
    return ((schema or "").upper() in skip
            or any(_like(name, pattern) for pattern in exclude))


def resolve_edges(catalog, fks, skip=(), exclude=()):
    """The export's foreign keys, against what was loaded:
    [(child, child columns, parent, parent columns)] with located tables.
    A key into or out of a skipped schema or an excluded table is not
    followed."""
    edges, unresolved = [], set()
    skip = {s.upper() for s in skip}
    exclude = [e.upper() for e in exclude]
    for (cs, ct), ccols, (ps, pt), pcols in fks:
        if excluded(cs, ct, skip, exclude) or excluded(ps, pt, skip, exclude):
            continue
        child = catalog.find(cs, ct)
        parent = catalog.find(ps, pt)
        if child is None or parent is None:
            unresolved.add("%s -> %s" % (".".join(filter(None, (cs, ct))),
                                         ".".join(filter(None, (ps, pt)))))
            continue
        cmap, pmap = catalog.columns(child), catalog.columns(parent)
        if not all(c in cmap for c in ccols) or not all(c in pmap for c in pcols):
            unresolved.add("%s.%s columns" % (ct, ",".join(ccols)))
            continue
        edges.append((child, [cmap[c] for c in ccols],
                      parent, [pmap[c] for c in pcols]))
    say("foreign keys: %d followed, %d skipped (a side was not loaded)"
        % (len(edges), len(unresolved)))
    return edges


def split_order_by(text):
    """'COND ORDER BY COLS' -> ('COND', 'COLS'): the last ORDER BY outside
    quotes and brackets, so one inside a subquery or a string stays put."""
    depth, quote, cut = 0, None, None
    upper = text.upper()
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and re.match(r"ORDER\s+BY\b", upper[i:]) and \
                (i == 0 or not (upper[i - 1].isalnum() or upper[i - 1] == "_")):
            cut = i
        i += 1
    if cut is None:
        return text.strip(), ""
    order = re.sub(r"^ORDER\s+BY\s+", "", text[cut:].strip(), flags=re.I)
    return text[:cut].strip(), order.strip()


def parse_seed(spec, catalog):
    """SCHEMA.TABLE[:LIMIT[:WHERE [ORDER BY ...]]] -> (located table, limit,
    where, order).  No LIMIT means DEFAULT_LIMIT; 0 means every matching
    row.  ORDER BY picks which rows are "first" -- the default is the
    primary key descending, the newest."""
    parts = spec.split(":", 2)
    schema, table = split_qname(parts[0])
    located = catalog.find(schema, table)
    if located is None:
        raise ValueError("seed table %s is not in the database" % parts[0])
    limit = (int(parts[1]) if len(parts) > 1 and parts[1].strip()
             else DEFAULT_LIMIT)
    where, order = split_order_by(parts[2] if len(parts) > 2 else "")
    return located, limit, where, order


def oracle_name(catalog, located):
    db, name = located
    return ('"%s"."%s"' % (db.upper(), name.upper()) if db != "main"
            else '"%s"' % name.upper())


def oracle_script(catalog, edges, seeds, spool, testing=False,
                  source="formsrt bin/subset-db --oracle-script", full=()):
    """A SQLcl script that pulls the same subset out of the real database.

    The closure subset() works out over local rows is written instead as
    SQL, so Oracle evaluates it against its own data: per table, a set of
    primary keys (ROWID for a table that has none) -- d_n for seed rows and
    their descendants, k_n for everything kept (those, plus every parent a
    kept row references).  A seed is its newest rows: ORDER BY the primary
    key DESC, FETCH FIRST n ROWS ONLY.  Each table's
    SELECT carries the WITH clauses its set needs, inside its IN subquery,
    so the statement itself names one table and SQLcl's INSERT format
    writes ``Insert into SCHEMA.TABLE``.  Tables come out parents first, so
    the spooled file loads without foreign-key errors.

    A self-reference (S_EMP.MANAGER_ID, a contract's parent contract) is
    followed all the way with a recursive WITH -- CYCLE-guarded, so bad
    data cannot loop it.  A cycle through two or more tables is cut at one
    edge, listed in the script's header.

    ``full`` tables (code tables, as resolve_full finds them) are copied
    whole -- a list of values needs every code, not the ones the sample
    happens to use -- first, and the cascade neither goes through them nor
    subsets them.

    ``testing`` swaps FETCH FIRST for LIMIT so the script can be checked locally.
    """
    full = list(dict.fromkeys(full))
    full_set = set(full)
    edges = [e for e in edges if e[0] not in full_set and e[2] not in full_set]
    seed_specs = [parse_seed(spec, catalog) for spec in seeds
                  if parse_seed(spec, catalog)[0] not in full_set]
    seeds_by_table = {}
    for located, limit, where, order in seed_specs:
        seeds_by_table.setdefault(located, []).append((limit, where, order))

    # Which tables have descendant rows, and which are kept at all.
    down = set(seeds_by_table)
    while True:
        more = {c for c, _, p, _ in edges if p in down} - down
        if not more:
            break
        down |= more
    keep = set(down)
    while True:
        more = {p for c, _, p, _ in edges if c in keep} - keep
        if not more:
            break
        keep |= more

    # Nodes: ("d", T) and ("k", T).  deps[node] = the nodes it reads.
    # A table's foreign key to itself is not a dependency but a recursion,
    # kept apart in selfref.
    deps, selfref = {}, {}
    for c, ccols, p, pcols in edges:
        if c == p:
            if c in down:
                selfref.setdefault(("d", c), []).append((ccols, pcols))
            if c in keep:
                selfref.setdefault(("k", c), []).append((ccols, pcols))
    for t in down:
        deps[("d", t)] = [("d", p) for c, _, p, _ in edges
                          if c == t and p in down and p != t]
    for t in keep:
        deps[("k", t)] = ([("d", t)] if t in down else []) + \
            [("k", c) for c, _, p, _ in edges if p == t and c in keep and c != t]
    # Order them, dropping the edges that would close a cycle.
    order, state, cut = [], {}, []

    def visit(node, path):
        state[node] = "open"
        for dep in list(deps[node]):
            if state.get(dep) == "open":
                deps[node].remove(dep)
                cut.append((node, dep))
            elif dep not in state:
                visit(dep, path)
        state[node] = "done"
        order.append(node)

    for node in sorted(deps, key=lambda n: (n[0], n[1])):
        if node not in state:
            visit(node, [])
    names = {}
    for node in order:
        names[node] = "%s%d" % (node[0], len([n for n in names if n[0] == node[0]]) + 1)

    def tup(alias, cols):
        inner = ", ".join('%s."%s"' % (alias, c.upper()) for c in cols)
        return "(%s)" % inner if len(cols) > 1 else inner

    # A row is named by its primary key: readable, and the same SQL on any
    # engine.  A table without one falls back to Oracle's ROWID -- the only
    # handle such a row has -- and the script's header says which those are.
    pks = getattr(catalog, "pks", {})

    def key(t):
        return [c.upper() for c in pks.get(t) or []]

    def keysel(alias, t):
        """The key columns of ``alias`` (a row of ``t``), as a CTE yields them."""
        k = key(t)
        if not k:
            return "%s.rowid AS rid" % alias
        return ", ".join('%s."%s"' % (alias, c) for c in k)

    def keycols(t):
        k = key(t)
        return ", ".join('"%s"' % c for c in k) if k else "rid"

    def member(alias, t, cte):
        """``alias`` (a row of ``t``) is one of the rows named in ``cte``."""
        k = key(t)
        if not k:
            return "%s.rowid IN (SELECT rid FROM %s)" % (alias, cte)
        return "%s IN (SELECT %s FROM %s)" % (tup(alias, k), keycols(t), cte)

    def top(limit):
        """The first ``limit`` rows of an ordered query."""
        return (" LIMIT %d" % limit if testing
                else " FETCH FIRST %d ROWS ONLY" % limit)

    def body(node):
        kind, t = node
        parts = []
        if kind == "d":
            for limit, where, chosen in seeds_by_table.get(t, []):
                cond = " WHERE %s" % where if where else ""
                k = key(t)
                order = chosen or (", ".join('t."%s" DESC' % c for c in k)
                                   if k else "t.rowid DESC")
                parts.append("SELECT %s FROM %s t%s%s" % (
                    keysel("t", t), oracle_name(catalog, t), cond,
                    " ORDER BY %s%s" % (order, top(limit)) if limit else ""))
            for c, ccols, p, pcols in edges:
                if c == t and p != t and ("d", p) in deps[node]:
                    parts.append(
                        "SELECT %s FROM %s c WHERE %s IN (SELECT %s FROM %s p WHERE %s)"
                        % (keysel("c", c), oracle_name(catalog, c), tup("c", ccols),
                           tup("p", pcols), oracle_name(catalog, p),
                           member("p", p, names[("d", p)])))
        else:
            if ("d", t) in deps[node]:
                parts.append("SELECT %s FROM %s" % (keycols(t), names[("d", t)]))
            for c, ccols, p, pcols in edges:
                if p == t and c != t and ("k", c) in deps[node]:
                    parts.append(
                        "SELECT %s FROM %s p WHERE %s IN (SELECT %s FROM %s c WHERE %s)"
                        % (keysel("p", p), oracle_name(catalog, p), tup("p", pcols),
                           tup("c", ccols), oracle_name(catalog, c),
                           member("c", c, names[("k", c)])))
        if not parts:
            parts.append("SELECT %s FROM %s t WHERE 1 = 0" % (keysel("t", t),
                                                              oracle_name(catalog, t)))
        # A seed's ORDER BY ... FETCH FIRST binds to its own branch only
        # when the branch is bracketed.
        if len(parts) > 1:
            parts = ["SELECT * FROM (%s)" % x if " ORDER BY " in x else x for x in parts]
        return "\n      UNION\n      ".join(parts)

    def definitions(node):
        """The WITH entries for one node: one, or for a table that refers
        to itself, its base rows and the recursion over them."""
        name = names[node]
        if node not in selfref:
            return ["%s AS (\n      %s)" % (name, body(node))]
        kind, t = node
        table = oracle_name(catalog, t)
        k = key(t)
        steps = []
        for ccols, pcols in selfref[node]:
            if kind == "d":      # children of rows already in the set
                new, old, ncols, ocols = "c", "p", ccols, pcols
            else:                # parents of rows already in the set
                new, old, ncols, ocols = "p", "c", pcols, ccols
            match = " AND ".join('%s."%s" = %s."%s"' % (new, n.upper(), old, o.upper())
                                 for n, o in zip(ncols, ocols))
            in_set = (" AND ".join('%s."%s" = r."%s"' % (old, c, c) for c in k)
                      if k else "%s.rowid = r.rid" % old)
            steps.append("SELECT %s FROM %s %s, %s %s, %s r WHERE %s AND %s"
                         % (keysel(new, t).replace(" AS rid", ""), table, new, table, old,
                            name, in_set, match))
        columns = keycols(t)
        if testing:              # SQLite: UNION stops a cycle, no CYCLE clause
            recursion = "%s (%s) AS (\n      SELECT %s FROM %sb\n      UNION\n      %s)" % (
                name, columns, columns, name, "\n      UNION\n      ".join(steps))
        else:
            recursion = ("%s (%s) AS (\n      SELECT %s FROM %sb\n      UNION ALL\n      %s)"
                         "\n      CYCLE %s SET is_cycle TO 'Y' DEFAULT 'N'"
                         % (name, columns, columns, name,
                            "\n      UNION ALL\n      ".join(steps), columns))
        return ["%sb AS (\n      %s)" % (name, body(node)), recursion]

    def needed(node, acc):
        if node in acc:
            return acc
        for dep in deps[node]:
            needed(dep, acc)
        acc[node] = True
        return acc

    # Parents before children: a table's rows go after those it points at.
    table_order, placed = [], set()
    pending = sorted(keep, key=lambda t: oracle_name(catalog, t))
    while pending:
        progress = False
        for t in list(pending):
            parents = {p for c, _, p, _ in edges if c == t and p in keep and p != t}
            if parents <= placed:
                table_order.append(t); placed.add(t); pending.remove(t); progress = True
        if not progress:                       # a cycle: take the next one as is
            t = pending.pop(0); table_order.append(t); placed.add(t)

    out = []
    if testing:
        out.append("-- testing")
    out.append("-- Generated by %s, %s" % (source, time.strftime("%Y-%m-%d %H:%M")))
    for spec in seeds:
        out.append("-- seed: %s" % spec)
    for spec in getattr(catalog, "extra_fk_specs", []):
        out.append("-- --fk %s" % spec)
    for spec in getattr(catalog, "exclude_specs", []):
        out.append("-- --exclude-table %s" % spec)
    if full:
        out.append("-- copied whole (code tables): %s"
                   % ", ".join(oracle_name(catalog, t).replace('"', "") for t in full))
    out.append("-- %d table(s), parents first.  Run in SQLcl (sql user/pw@db @this_file);"
               % (len(table_order) + len(full)))
    out.append("-- the INSERT statements are spooled to %s." % spool)
    no_key = [t for t in table_order if not key(t)]
    if no_key:
        out.append("-- no primary key, so rows are named by ROWID: %s"
                   % ", ".join(oracle_name(catalog, t).replace('"', "") for t in no_key))
    for node, dep in cut:
        out.append("-- not followed (closes a cycle): %s %s <- %s %s"
                   % (node[0], oracle_name(catalog, node[1]),
                      dep[0], oracle_name(catalog, dep[1])))
    out += ["", "SET SQLFORMAT INSERT", "SET FEEDBACK OFF", "SET ECHO OFF",
            "SPOOL %s" % spool, ""]
    for t in full:
        out.append("PROMPT -- %s (all rows)" % oracle_name(catalog, t).replace('"', ""))
        out.append("SELECT * FROM %s;" % oracle_name(catalog, t))
        out.append("")
    for t in table_order:
        chain = list(needed(("k", t), {}))
        with_sql = ",\n    ".join(d for n in chain for d in definitions(n))
        out.append("PROMPT -- %s" % oracle_name(catalog, t).replace('"', ""))
        k = key(t)
        target = tup("t", k) if k else "t.rowid"
        out.append("SELECT * FROM %s t WHERE %s IN (\n  WITH %s\n  SELECT %s FROM %s);"
                   % (oracle_name(catalog, t), target, with_sql, keycols(t), names[("k", t)]))
        out.append("")
    out += ["SPOOL OFF", "SET SQLFORMAT DEFAULT", ""]
    return "\n".join(out), full + table_order


# A code table by its name: LU_X, X_TYPE(S), X_STATUS(ES), X_CODE(S)...
CODE_TABLE = re.compile(r"(^LU_|^LKP_|^REF_|_LU$|_LOOKUPS?$|_TYPES?$|_STATUS(ES)?$|"
                        r"_STATUS_TYPES?$|_CODES?$|_CATEGOR(Y|IES)$)", re.I)


def resolve_full(catalog, patterns, skip=(), exclude=()):
    """The tables ``patterns`` (SCHEMA.TABLE, wildcards) name, in a stable
    order, less any a skip or an exclusion leaves out."""
    skip = {x.upper() for x in skip}
    exclude = [x.upper() for x in exclude]
    pats = [x.strip().upper() for x in patterns if x and x.strip()]
    out = []
    for located in sorted(catalog.tables.values(), key=lambda t: oracle_name(catalog, t)):
        name = oracle_name(catalog, located).replace('"', "").upper()
        schema, _, table = name.rpartition(".")
        if excluded(schema or None, table, skip, exclude):
            continue
        if any(_like(name, p) for p in pats):
            out.append(located)
    return out


def suggest_code_tables(catalog, fks, skip=(), exclude=()):
    """Tables that look like code tables, for a person to tick: a code-table
    name (LU_..., ..._TYPES, ..._STATUS, ..._CODES), or a table other tables
    point at that points at nothing itself.  [(name, reason)]."""
    skip = {x.upper() for x in skip}
    exclude = [x.upper() for x in exclude]
    outgoing, incoming = {}, {}
    for child, _, parent, _ in fks:
        c, p = catalog.find(*child), catalog.find(*parent)
        if c is None or p is None or c == p:
            continue
        outgoing.setdefault(c, set()).add(p)
        incoming.setdefault(p, set()).add(c)
    out = []
    for (schema, table), located in sorted(catalog.tables.items(),
                                            key=lambda kv: (kv[0][0] or "", kv[0][1])):
        if COPY_TABLE.search(table) or excluded(schema, table, skip, exclude):
            continue
        by_name = bool(CODE_TABLE.search(table))
        leaf = located in incoming and located not in outgoing
        if not (by_name or leaf):
            continue
        reason = ("name" if by_name else "") + \
            (("; " if by_name else "") + "referenced by %d, refers to none"
             % len(incoming[located]) if leaf else "")
        out.append((oracle_name(catalog, located).replace('"', ""), reason))
    return out


# Sample data settings live in the database they describe -- full tables,
# what to leave out, the keys chosen -- so a saved bundle remembers them.
SETTINGS_TABLE = "sqlingpl_sample_settings"


def load_settings(conn, table):
    """The saved settings (a dict), or {} when there are none."""
    import json
    try:
        row = conn.execute("SELECT value FROM %s WHERE name = 'sample'" % table).fetchone()
    except Exception:
        return {}
    try:
        return json.loads(row[0]) if row else {}
    except ValueError:
        return {}


def save_settings(conn, table, settings):
    import json
    conn.execute("CREATE TABLE IF NOT EXISTS %s (name TEXT PRIMARY KEY, value TEXT)" % table)
    conn.execute("INSERT OR REPLACE INTO %s (name, value) VALUES ('sample', ?)" % table,
                 (json.dumps(settings, sort_keys=True),))


def catalog_keys(catalog, constraint_table):
    """Primary and foreign keys from sqlingpl's constraint catalog -- what a
    loaded bundle remembers of the export (appco-db.zip: 189 primary keys, 95
    foreign keys), so no DDL file is needed.  Returns the foreign keys in
    foreign_keys()'s shape and adds the primary keys to ``catalog.pks``."""
    try:
        rows = catalog.conn.execute(
            "SELECT owner, table_name, constraint_type, columns, references_what "
            "FROM %s WHERE constraint_type IN ('P', 'R', 'U')" % constraint_table).fetchall()
    except Exception:
        return []
    pks = getattr(catalog, "pks", None)
    if pks is None:
        pks = catalog.pks = {}
    # Unique constraints, kept apart: a unique key on NOT NULL columns
    # identifies a row as well as a primary key (schema_check accepts it).
    uniques = catalog.uniques = {}
    fks = []
    for owner, table, kind, columns, references in rows:
        if kind == "U":
            located = catalog.find((owner or "").upper() or None, table.upper())
            if located is not None:
                names = catalog.columns(located)
                if all(c in names for c in cols(columns or "")):
                    uniques.setdefault(located, []).append(
                        [names[c] for c in cols(columns or "")])
            continue
        if kind == "P":
            located = catalog.find((owner or "").upper() or None, table.upper())
            if located is not None and located not in pks:
                names = catalog.columns(located)
                if all(c in names for c in cols(columns or "")):
                    pks[located] = [names[c] for c in cols(columns or "")]
            continue
        m = re.match(r'\s*' + QNAME + r'\s*\(([^)]*)\)', references or "")
        if not m:
            continue
        fks.append((((owner or "").upper() or None, table.upper()), cols(columns or ""),
                    split_qname(m.group(1)), cols(m.group(2))))
    return fks


def load_keys(catalog, constraint_table=None, texts=()):
    """Every primary and foreign key known: the catalog's, then any export
    DDL's, then SQLite's own primary keys for tables neither names.
    Returns the foreign keys, de-duplicated."""
    catalog.pks = {}
    fks = catalog_keys(catalog, constraint_table) if constraint_table else []
    primary_keys(catalog, texts)          # adds DDL + SQLite keys it lacks
    seen, out = set(), []
    for fk in fks + foreign_keys(texts):
        key = (fk[0], tuple(fk[1]), fk[2], tuple(fk[3]))
        if key not in seen:
            seen.add(key)
            out.append(fk)
    return out
