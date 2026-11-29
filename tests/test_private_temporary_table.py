"""Oracle 18c ``CREATE PRIVATE TEMPORARY TABLE``.

PTTs are the first Oracle shape where the *definition* itself is
session- or transaction-scoped (``ON COMMIT PRESERVE / DROP
DEFINITION``) instead of just the rows (the GTT model).  The name
has to start with the ``ORA$PTT_`` prefix the server's init
parameter dictates -- Oracle raises ORA-14451 otherwise, and so
does sqlingpl.
"""

from __future__ import annotations

import io
import pytest

from sqlingpl.interpreter import Interpreter
from sqlingpl.errors import PlsqlError


def _session():
    stream = io.StringIO()
    db = Interpreter(database=":memory:", db_engine="sqlite", stream=stream)
    return db, stream


# ---------------------------------------------------------------------------
# ON COMMIT DROP DEFINITION
# ---------------------------------------------------------------------------

def test_private_temp_drops_definition_at_commit():
    """``ON COMMIT DROP DEFINITION`` is the 18c PRIVATE default --
    the entire table disappears at the next COMMIT."""
    db, _s = _session()
    db.run_source("""
        CREATE PRIVATE TEMPORARY TABLE ora$ptt_scratch (
            id   NUMBER,
            note VARCHAR2(40)
        ) ON COMMIT DROP DEFINITION;
        INSERT INTO ora$ptt_scratch VALUES (1, 'in-tx');
        INSERT INTO ora$ptt_scratch VALUES (2, 'in-tx-again');
    """)
    # Rows are visible before commit.
    rewritten, _ = db.engine.prepare(
        "SELECT COUNT(*) FROM ora$ptt_scratch", lambda _n: (False, None))
    rows = db.engine.execute(rewritten, fetch=True).rows
    assert rows[0][0] == 2
    db.run_source("COMMIT;")
    # Table itself is gone -- querying it now raises ORA-00942.
    with pytest.raises(PlsqlError) as exc:
        rewritten, _ = db.engine.prepare(
            "SELECT COUNT(*) FROM ora$ptt_scratch",
            lambda _n: (False, None))
        db.engine.execute(rewritten, fetch=True)
    assert "ora$ptt_scratch" in str(exc.value).lower() \
        or "no such table" in str(exc.value).lower()


# ---------------------------------------------------------------------------
# ON COMMIT PRESERVE DEFINITION
# ---------------------------------------------------------------------------

def test_private_temp_preserve_definition_keeps_rows_and_table():
    """``ON COMMIT PRESERVE DEFINITION`` on a PRIVATE temporary
    table keeps the definition AND the rows across the commit --
    the opposite of PRESERVE ROWS on a GLOBAL temp (which keeps
    rows but the definition was always permanent anyway)."""
    db, _s = _session()
    db.run_source("""
        CREATE PRIVATE TEMPORARY TABLE ora$ptt_sticky (
            id NUMBER
        ) ON COMMIT PRESERVE DEFINITION;
        INSERT INTO ora$ptt_sticky VALUES (1);
        INSERT INTO ora$ptt_sticky VALUES (2);
        COMMIT;
    """)
    rewritten, _ = db.engine.prepare(
        "SELECT COUNT(*) FROM ora$ptt_sticky", lambda _n: (False, None))
    rows = db.engine.execute(rewritten, fetch=True).rows
    assert rows[0][0] == 2


# ---------------------------------------------------------------------------
# ORA$PTT_ prefix enforcement
# ---------------------------------------------------------------------------

def test_private_temp_rejects_name_without_prefix():
    """Oracle refuses a PRIVATE temporary table whose name does not
    start with the ``PRIVATE_TEMP_TABLE_PREFIX`` init parameter;
    the default is ``ORA$PTT_``, and sqlingpl raises ORA-14451 to
    match."""
    db, _s = _session()
    with pytest.raises(PlsqlError) as exc:
        db.run_source("""
            CREATE PRIVATE TEMPORARY TABLE scratch (id NUMBER);
        """)
    assert "14451" in str(exc.value)
    assert "ORA$PTT_" in str(exc.value) or "ora$ptt_" in str(exc.value)


def test_private_temp_prefix_check_is_case_insensitive():
    """Oracle folds unquoted identifiers to upper, but the prefix
    check should accept either case so a casual script using
    ``ora$ptt_scratch`` isn't rejected."""
    db, _s = _session()
    db.run_source("""
        CREATE PRIVATE TEMPORARY TABLE OrA$PtT_mixed (id NUMBER);
    """)
    # No raise is the whole assertion.


# ---------------------------------------------------------------------------
# Executes inside PL/SQL
# ---------------------------------------------------------------------------

def test_private_temp_inside_execute_immediate():
    """The whole point of PTTs over GTTs: you can create one mid-
    PL/SQL via EXECUTE IMMEDIATE, use it, and have it disappear at
    the commit -- no permanent schema object left behind."""
    db, stream = _session()
    db.run_source("""
        BEGIN
            EXECUTE IMMEDIATE '
                CREATE PRIVATE TEMPORARY TABLE ora$ptt_mid (n NUMBER)
                    ON COMMIT DROP DEFINITION
            ';
            EXECUTE IMMEDIATE 'INSERT INTO ora$ptt_mid VALUES (42)';
        END;
        /
    """)
    rewritten, _ = db.engine.prepare(
        "SELECT n FROM ora$ptt_mid", lambda _n: (False, None))
    rows = db.engine.execute(rewritten, fetch=True).rows
    assert rows == [(42,)]
    db.run_source("COMMIT;")
    # Gone.
    with pytest.raises(PlsqlError):
        rewritten, _ = db.engine.prepare(
            "SELECT COUNT(*) FROM ora$ptt_mid", lambda _n: (False, None))
        db.engine.execute(rewritten, fetch=True)
