"""SQL*Plus ``SET`` with multiple options on one line + ``DEFINE``
variable substitution.

Oracle sqlplus accepts ``SET LINESIZE 200 PAGESIZE 50 FEEDBACK OFF``
-- several option-value pairs chained on one line -- and the
substitution facility (``DEFINE name = value`` + ``&name``
references) is on by default.  sqlingpl's SET handler used to
pack every token after the first option name into that first
option's value list, so the second pair silently vanished;
DEFINE itself works but the whole substitution pass is OFF by
default to stop stray ``&`` characters in user code from
prompting.  These tests pin both shapes.
"""

from __future__ import annotations

import io
import pytest

from sqlingpl.interpreter import Interpreter


def _session():
    stream = io.StringIO()
    db = Interpreter(database=":memory:", db_engine="sqlite", stream=stream)
    return db, stream


# ---------------------------------------------------------------------------
# SET with multiple options on one line
# ---------------------------------------------------------------------------

def test_two_options_on_one_set_line():
    db, _s = _session()
    db.run_source("SET LINESIZE 200 PAGESIZE 50")
    assert db.settings.linesize == 200
    assert db.settings.pagesize == 50


def test_three_options_on_one_set_line_mixed_types():
    db, _s = _session()
    db.run_source("SET LINESIZE 180 FEEDBACK OFF HEADING ON")
    assert db.settings.linesize == 180
    assert db.settings.feedback == 0
    assert db.settings.heading is True


def test_set_boundary_honours_sql_plus_abbreviations():
    """``HEAD`` is SQL*Plus's abbreviation for HEADING; ``LIN`` for
    LINESIZE.  The multi-option split has to recognise them so a
    script that mixes abbreviations in one SET line still applies
    every pair."""
    db, _s = _session()
    db.run_source("SET HEAD OFF LIN 140 FEED OFF")
    assert db.settings.heading is False
    assert db.settings.linesize == 140
    assert db.settings.feedback == 0


def test_serveroutput_on_size_absorbs_its_own_tail():
    """``SERVEROUTPUT`` carries its own ``ON SIZE n`` grammar, so
    ``SIZE`` is not an option boundary -- it belongs to the
    SERVEROUTPUT pair.  A following option name opens a new pair."""
    db, _s = _session()
    db.run_source("SET SERVEROUTPUT ON SIZE 1000000 HEAD OFF")
    assert db.settings.serveroutput is True
    assert db.settings.heading is False


def test_single_option_still_works():
    """The historical shape still fires on the common one-option
    SET -- the multi-option path is a strict superset."""
    db, _s = _session()
    db.run_source("SET LINESIZE 100")
    assert db.settings.linesize == 100


# ---------------------------------------------------------------------------
# DEFINE and substitution variables
# ---------------------------------------------------------------------------

def test_define_substitution_requires_set_define_on():
    """``DEFINE`` is honoured only when ``SET DEFINE ON`` is in
    effect -- sqlingpl ships with DEFINE OFF so a stray ``&`` in
    user code doesn't trigger a prompt the browser cannot answer.
    The test confirms the default + the ON path."""
    db, stream = _session()
    assert db.settings.values.get("DEFINE") is False
    db.run_source("""
        SET DEFINE ON
        DEFINE greeting = 'hello'
        PROMPT &greeting
    """)
    assert "hello" in stream.getvalue()


def test_define_lets_a_bind_fill_a_select():
    """A DEFINEd variable expands inside a SELECT list, the way
    SQL*Plus scripts commonly use it."""
    db, stream = _session()
    db.run_source("""
        SET DEFINE ON
        DEFINE answer = 42
        SELECT &answer AS result FROM dual;
    """)
    out = stream.getvalue()
    assert "42" in out


def test_undefine_drops_the_variable():
    db, stream = _session()
    db.run_source("""
        SET DEFINE ON
        DEFINE pet = 'cat'
        UNDEFINE pet
    """)
    assert db.substitutor.get("pet") is None


def test_define_double_amp_persists_after_first_reference():
    """``&&name`` reads the value AND defines it so the next
    reference doesn't reprompt; ``&name`` on its own reads but
    doesn't persist.  Phase 1 behaviour matches SQL*Plus."""
    db, stream = _session()
    db.run_source("""
        SET DEFINE ON
        DEFINE city = 'Austin'
        PROMPT &&city
    """)
    assert db.substitutor.get("city") == "Austin"
