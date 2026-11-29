"""Sync-facing bridge to pgLite.

pgLite is a WASM build of PostgreSQL that runs in browsers and Node.
Its JavaScript API is asynchronous:

    const db = new PGlite()
    const result = await db.query('SELECT * FROM emp WHERE id = $1', [1])
    // result = {rows: [[1, 'Smith']], fields: [{name: 'id'}, {name: 'ename'}]}

sqlingpl's engine surface is synchronous -- ``execute_statement`` returns
rows, it does not ``await`` them. To bridge these worlds, every call
into pgLite goes through a bridge object whose contract is:

    class Bridge:
        def query(self, sql: str, params: list) -> dict: ...
        def exec(self, sql: str) -> list[dict]: ...
        def close(self) -> None: ...

Two implementations live here.

``MockBridge`` is an in-Python fake for the unit tests. A test primes it
with canned results, drives the adapter, and asserts on what the adapter
sent. No JavaScript, no Pyodide, no browser -- the adapter's code paths
are exercised end-to-end from ordinary Python.

``PyodideBridge`` is the real thing. It wraps a live JS ``PGlite``
instance via ``pyodide.ffi.run_sync``, which can block on JS Promises
when Python is running inside a Pyodide Web Worker configured for
synchronous JS interop. Instantiated from a Pyodide script that already
holds a reference to the JS pgLite object; passed to
``SqlEngine(database=bridge, engine='pglite')``.

``PsycopgBridge`` stands in for pgLite on a real Postgres reached through
psycopg, in autocommit as pgLite runs.  pgLite is that same Postgres compiled
to WASM, so a script run through ``engine='pglite'`` over it takes the
browser's code path -- the PgLiteAdapter, its placeholders and its
transactions -- without a browser.  sqling's deploy gate runs the
Playground's examples through it.

None of the implementations is imported at module load time. The Pyodide one
is only reachable inside a Pyodide runtime; importing it in a plain
CPython process would fail. Users construct whichever fits their
environment.
"""

from __future__ import annotations

from typing import Any, Dict, List


# ---------------------------------------------------------------------------
# Placeholder translation
# ---------------------------------------------------------------------------

def to_dollar_placeholders(sql: str) -> str:
    """Rewrite ``?`` and ``%s`` positional placeholders to Postgres native
    ``$1, $2, ...`` syntax, stepping over string and identifier literals.

    Two placeholder styles reach the bridge from two different paths:

    - sqlingpl builds SQL with ``?`` (SQLite/DuckDB style). ``PgLiteAdapter``
      already rewrites it, but the DB-API facade below re-runs the pass so
      anything that reaches ``connection.execute()`` gets it too.
    - ``PostgresAdapter``'s introspection helpers (which ``PgLiteAdapter``
      inherits) use ``%s`` -- psycopg's placeholder. pgLite is Postgres
      and only accepts ``$N``.

    Handling both here means a bridge user doesn't have to think about
    which path a given call took; whatever placeholder style shows up
    in the SQL, the same numbering rule applies.
    """
    if "?" not in sql and "%s" not in sql:
        return sql
    out = []
    i = 0
    n = len(sql)
    position = 0
    while i < n:
        ch = sql[i]
        if ch == "'" or ch == '"':
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                if sql[i] == quote:
                    # Doubled quote inside the literal escapes it.
                    if i + 1 < n and sql[i + 1] == quote:
                        out.append(sql[i]); out.append(sql[i + 1])
                        i += 2
                        continue
                    out.append(sql[i])
                    i += 1
                    break
                out.append(sql[i])
                i += 1
            continue
        if ch == "?":
            position += 1
            out.append("$%d" % position)
            i += 1
            continue
        if ch == "%" and i + 1 < n and sql[i + 1] == "s":
            position += 1
            out.append("$%d" % position)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


# ---------------------------------------------------------------------------
# JS value unwrapping
# ---------------------------------------------------------------------------

def _unwrap_js_values(value):
    """Normalise the JS-shaped values ``to_py()`` leaves behind.

    Two kinds need handling:

    * JS ``null`` comes back as ``pyodide.ffi.JsNull`` (a sentinel object,
      not Python ``None``), so the grid's ``v is None`` check misses and
      the cell renders as the string "JsNull".  Coerced to ``None`` here.
    * JS ``Date`` values come back as JsProxy (not ``datetime.datetime``)
      in some Pyodide builds.  Converted to a naive UTC ``datetime`` via
      ``toISOString()``.

    Everything else is returned unchanged.  Runs in place on dicts / lists
    so the shape ``PyodideBridge.query`` promises is preserved.
    """
    if isinstance(value, dict):
        for key, item in list(value.items()):
            value[key] = _unwrap_js_values(item)
        return value
    if isinstance(value, list):
        for i, item in enumerate(value):
            value[i] = _unwrap_js_values(item)
        return value
    if _is_js_null(value):
        return None
    return _unwrap_js_date(value)


def _is_js_null(value):
    """Detect ``pyodide.ffi.JsNull`` without importing pyodide.

    Duck-typed by class name so this module stays importable in plain
    CPython.  ``pyodide.ffi.null`` is a singleton whose class is ``JsNull``;
    ``pyodide.ffi.undefined`` uses ``JsUndefined``.  Both mean "no value"
    at the Postgres wire, so both collapse to Python None here.
    """
    return type(value).__name__ in ("JsNull", "JsUndefined")


def _unwrap_js_date(value):
    """Convert one JsProxy JS Date to ``datetime.datetime``; leave the rest.

    Detected by duck-typing on ``toISOString`` -- the JS Date method that
    ``datetime.datetime`` does not have.  A JsProxy that carries the
    method but is not a Date (rare) is still safely converted via ISO 8601,
    which is the string representation sqlingpl already handles.
    """
    if hasattr(value, "toISOString"):
        try:
            import datetime as _dt
            iso = value.toISOString()
            # JS toISOString always ends in "Z" (UTC).  Strip and parse; if
            # the string ever loses the Z (a future pgLite change), fall
            # through to fromisoformat on the raw text.
            if iso.endswith("Z"):
                iso = iso[:-1]
            return _dt.datetime.fromisoformat(iso)
        except Exception:
            return value
    return value


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------

class Bridge:
    """The sync contract every bridge implements.

    Two shapes are offered because SqlEngine uses both. ``query`` and
    ``exec`` match pgLite's own JS API and are what the adapter calls
    directly. ``execute`` mimics a Python DB-API driver connection --
    ``self.connection.execute(sql).fetchone()`` -- which is what the rest
    of ``sql_engine.py`` calls (``_create_dual``, ``attach_system``,
    schema helpers). One bridge implementation, two entry points that
    reach the same underlying pgLite call.
    """

    def query(self, sql: str, params: List[Any]) -> Dict[str, Any]:
        """Run one SQL statement, blocking until pgLite answers.

        Returns a dict with the same shape pgLite emits:
            {
              "rows": [[value, ...], ...],
              "fields": [{"name": ..., "dataTypeID": ...}, ...],
              "affectedRows": <int>,
            }

        Missing keys default to empty -- a statement that returns no rows
        may leave ``rows`` unset; an INSERT may leave ``fields`` unset.
        """
        raise NotImplementedError

    def exec(self, sql: str) -> List[Dict[str, Any]]:
        """Run one or more statements separated by ``;``, without params.

        Used for setup DDL where the driver's positional-parameter parsing
        would trip over a ``,`` or a ``)`` in the SQL text. Returns a list
        of result dicts, one per statement.
        """
        raise NotImplementedError

    def execute(self, sql: str, params=None) -> "_BridgeCursor":
        """DB-API-shaped facade over ``query``. Returns a cursor-like
        object with ``fetchone``, ``fetchall``, ``fetchmany``. Used by
        the SqlEngine helpers that predate the adapter split."""
        result = self.query(sql, list(params or []))
        return _BridgeCursor(result)

    def close(self) -> None:
        """Release the underlying pgLite instance. On the mock this is a
        no-op; the Pyodide bridge frees the JS object handle."""
        pass


class _BridgeCursor:
    """A minimal cursor over a pgLite query result. Exposes the subset
    of the DB-API cursor interface that SqlEngine actually calls:
    ``fetchone``, ``fetchall``, ``description``, ``rowcount``."""

    def __init__(self, result: Dict[str, Any]):
        self._rows = list(result.get("rows") or [])
        self._pos = 0
        fields = result.get("fields") or []
        self.description = [(f.get("name"),) if isinstance(f, dict) else (str(f),)
                            for f in fields] or None
        self.rowcount = int(result.get("affectedRows") or len(self._rows))

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return tuple(row)

    def fetchall(self):
        rest = [tuple(row) for row in self._rows[self._pos:]]
        self._pos = len(self._rows)
        return rest

    def fetchmany(self, size=None):
        if size is None:
            return self.fetchall()
        chunk = [tuple(row)
                 for row in self._rows[self._pos:self._pos + size]]
        self._pos += len(chunk)
        return chunk

    def __iter__(self):
        return iter(tuple(row) for row in self._rows[self._pos:])


# ---------------------------------------------------------------------------
# MockBridge -- for unit tests
# ---------------------------------------------------------------------------

class MockBridge(Bridge):
    """An in-Python fake that records what was asked and returns canned
    results.

    A test primes ``on_query(pattern, result)`` for a substring match
    (case-insensitive) on the SQL. When ``query()`` runs, the first
    matching entry is returned; the ``queries`` list keeps every call
    for later assertions. An SQL that matches nothing returns an empty
    result -- a statement can be observed without needing an answer.

    ``exec`` calls land in ``execs`` and return an empty list of
    results; tests that care can prime ``on_exec`` the same way.
    """

    def __init__(self):
        self.queries: List[Dict[str, Any]] = []
        self.execs: List[str] = []
        self._query_answers: List = []
        self._exec_answers: List = []

    def on_query(self, pattern: str, result: Dict[str, Any]) -> "MockBridge":
        """Prime the next ``query()`` whose SQL contains ``pattern``
        (case-insensitive) to return ``result``. Chainable."""
        self._query_answers.append((pattern.lower(), result))
        return self

    def on_exec(self, pattern: str,
                result: List[Dict[str, Any]]) -> "MockBridge":
        self._exec_answers.append((pattern.lower(), result))
        return self

    def query(self, sql, params):
        self.queries.append({"sql": sql, "params": list(params or [])})
        lowered = sql.lower()
        for i, (pattern, result) in enumerate(self._query_answers):
            if pattern in lowered:
                # Once-only by default so a test can prime the same
                # pattern twice with different answers.
                self._query_answers.pop(i)
                return dict(result)
        return {"rows": [], "fields": [], "affectedRows": 0}

    def exec(self, sql):
        self.execs.append(sql)
        lowered = sql.lower()
        for i, (pattern, result) in enumerate(self._exec_answers):
            if pattern in lowered:
                self._exec_answers.pop(i)
                return list(result)
        return []


# ---------------------------------------------------------------------------
# PsycopgBridge -- pgLite's code path over a real Postgres
# ---------------------------------------------------------------------------

class PsycopgBridge(Bridge):
    """pgLite's ``query`` / ``exec`` over a psycopg connection (``dsn``), in
    autocommit like pgLite: transactions are the BEGIN / COMMIT the adapter
    sends.  ``$N`` placeholders go to the server as they are (RawCursor)."""

    def __init__(self, dsn):
        import psycopg
        self._psycopg = psycopg
        self._conn = psycopg.connect(dsn, autocommit=True)

    def query(self, sql, params):
        cur = self._psycopg.RawCursor(self._conn)
        params = list(params or [])
        cur.execute(to_dollar_placeholders(sql), params or None)
        rows = cur.fetchall() if cur.description else []
        # As pgLite does: NUMERIC arrives as text, not a Decimal. Without this
        # the stand-in hid a bug the browser had (TO_CHAR of a NUMBER field).
        numeric = [i for i, d in enumerate(cur.description or []) if d.type_code == 1700]
        rows = [[str(v) if i in numeric and v is not None else v
                 for i, v in enumerate(r)] for r in rows]
        return {"rows": [list(r) for r in rows],
                "fields": [{"name": d.name, "dataTypeID": d.type_code}
                           for d in (cur.description or [])],
                "affectedRows": max(cur.rowcount, 0)}

    def exec(self, sql):
        self._conn.execute(sql)
        return [{}]

    def close(self):
        self._conn.close()


# ---------------------------------------------------------------------------
# PyodideBridge -- the real thing
# ---------------------------------------------------------------------------

class PyodideBridge(Bridge):
    """Wraps a live JS pgLite instance for use from Pyodide.

    Constructed from a Pyodide runtime that already holds a JS handle:

        // JS side
        import { PGlite } from '<pglite-url>'
        globalThis.__pglite = new PGlite()

        # Python side (inside Pyodide)
        import js
        from sqlingpl.pglite_bridge import PyodideBridge
        bridge = PyodideBridge(js.__pglite)

    ``query`` and ``exec`` block on the JS Promise via
    ``pyodide.ffi.run_sync``. That call is only sync when Python runs
    inside a Pyodide Web Worker set up for synchronous JS interop --
    ``pyodide.js.setStdin`` / ``pyodide.setInterruptBuffer`` style. In
    the plain page (main thread), ``run_sync`` raises; the caller must
    then wrap sqlingpl calls in an async task.

    The result the JS side returns is a JsProxy of a plain object. Its
    fields (``rows``, ``fields``, ``affectedRows``) are converted to
    Python via ``to_py()`` before being handed to the adapter.
    """

    def __init__(self, pglite_js):
        # Late import: this module must be importable in plain CPython
        # for tests, so ``js`` and ``pyodide`` are only touched here.
        try:
            from pyodide.ffi import run_sync   # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "PyodideBridge requires pyodide.ffi.run_sync -- import "
                "this module inside a Pyodide runtime, not plain CPython"
            ) from exc
        self._pglite = pglite_js
        self._run_sync = run_sync

    def query(self, sql, params):
        # pgLite's JS: db.query(sql, params) -> Promise<{rows, fields, ...}>
        # Translate ? / %s to $N so callers that arrive via any of the
        # inherited PostgresAdapter paths reach pgLite with valid SQL.
        translated = to_dollar_placeholders(sql)
        promise = self._pglite.query(translated, list(params or []))
        js_result = self._run_sync(promise)
        # JsProxy -> plain dict/list, then walk to unwrap JS Date values that
        # to_py() leaves as JsProxy (sqlingpl's DateType.coerce needs a Python
        # datetime, a string, or None -- not a JsProxy).
        result = js_result.to_py() if hasattr(js_result, "to_py") else js_result
        return _unwrap_js_values(result)

    def exec(self, sql):
        promise = self._pglite.exec(sql)
        js_result = self._run_sync(promise)
        result = js_result.to_py() if hasattr(js_result, "to_py") else js_result
        return _unwrap_js_values(result)

    def close(self):
        # pgLite has close() as async too; we don't strictly need to
        # await it -- the process is going away.
        try:
            self._pglite.close()
        except Exception:
            pass
