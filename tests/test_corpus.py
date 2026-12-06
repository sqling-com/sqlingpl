"""Run each corpus script through the interpreter and watch the error count.

The corpus (``samples/corpus/*/``) is public Oracle-dialect SQL scripts
pulled in on purpose so the suite can keep sqlingpl honest against real
schemas rather than only the hand-written edge-case tests.

Shape per corpus:

* its folder contains one or more ``.sql`` files; the runner concatenates
  them in alphabetical order (``hr_create.sql`` then ``hr_populate.sql``
  then ``hr_code.sql``) with ``WHENEVER SQLERROR CONTINUE`` prepended, so
  the full script survives a single bad statement and we see every
  failure in one pass;
* ``samples/corpus/baselines.json`` holds the expected error count per
  corpus;  a regression (count went up) fails;  an improvement (count
  went down) also fails with instructions to update the baseline, so a
  change that fixes one idiom stays honest about any it breaks.

Marked ``slow`` because each run touches hundreds of statements against
pyodide's bootstrapped sqlite -- plain ``pytest -q`` skips it.  Run with
``pytest -q -m slow -k corpus``.
"""

from __future__ import annotations

import io
import json
import os
import pathlib

import pytest

from sqlingpl import Interpreter, PlsqlError


CORPUS_ROOT = pathlib.Path(__file__).resolve().parent.parent / "samples" / "corpus"
BASELINES_PATH = CORPUS_ROOT / "baselines.json"


def _discover_corpora():
    """List the corpus folders -- any directory with .sql files inside."""
    if not CORPUS_ROOT.exists():
        return []
    out = []
    for entry in sorted(CORPUS_ROOT.iterdir()):
        if not entry.is_dir():
            continue
        # Not a *.resubmit.sql: the runner writes one beside a script whose
        # statements waited (sqlingpl's retry list), and read back as part of
        # the corpus it added its own errors to the count.
        sql_files = sorted(f for f in entry.glob("*.sql")
                           if not f.name.endswith(".resubmit.sql"))
        if sql_files:
            out.append((entry.name, sql_files))
    return out


def _load_baselines():
    if BASELINES_PATH.exists():
        return json.loads(BASELINES_PATH.read_text())
    return {}


CORPORA = _discover_corpora()
BASELINES = _load_baselines()


@pytest.mark.slow
@pytest.mark.parametrize("name,files",
                         CORPORA,
                         ids=[c[0] for c in CORPORA] or ["none"])
def test_corpus_error_count_matches_baseline(name, files):
    """The corpus runs; the error count matches the recorded baseline."""
    if not files:
        pytest.skip("no corpus files")

    buf = io.StringIO()
    stream = io.StringIO()
    source = ""
    # Optional per-corpus prolog -- SQL*Plus directives that have to run
    # before the real scripts (e.g. ``DEFINE 1 = v3`` so Oracle's OE
    # ``DEFINE vrs = &1`` resolves without a positional argument).
    prolog_path = files[0].parent / "prolog.sql"
    if prolog_path.exists():
        source += prolog_path.read_text(encoding="utf-8", errors="replace")
        if not source.endswith("\n"):
            source += "\n"
    source += "WHENEVER SQLERROR CONTINUE\n"
    for path in files:
        if path.name == "prolog.sql":
            continue
        source += "\n-- -------- " + path.name + " --------\n"
        source += path.read_text(encoding="utf-8", errors="replace")

    errors = []

    # ``LOAD 'file.csv' INTO table`` looks for the file relative to the
    # current working directory; chdir'ing to the corpus folder keeps
    # the install.sql scripts filesystem-portable without having to
    # bake absolute paths into them.
    saved_cwd = os.getcwd()
    os.chdir(files[0].parent)

    # The ``db`` stays open past run_source so the row-count expectations
    # (below) can query it; closed in the outer finally.
    db = Interpreter(database=":memory:", capture_output=True, stream=stream)
    try:
        db.run_source(source)
    except PlsqlError as exc:
        errors.append(str(exc))
    finally:
        os.chdir(saved_cwd)

    # sqlingpl prints an ``ORA-nnnnn:`` line per failing statement with
    # WHENEVER SQLERROR CONTINUE in effect; any PlsqlError that still
    # propagated (e.g. a parse error before CONTINUE took effect) adds
    # its own.
    output = stream.getvalue()
    actual = output.count("ORA-") + len(errors)
    baseline = BASELINES.get(name)

    if baseline is None:
        pytest.fail(
            "no baseline for %s -- add ``\"%s\": %d`` to %s and re-run"
            % (name, name, actual, BASELINES_PATH.name))
    if actual > baseline:
        pytest.fail(
            "%s regressed: %d errors now, baseline is %d.  "
            "First ORA lines:\n%s"
            % (name, actual, baseline, _first_oras(output, 10)))
    if actual < baseline:
        pytest.fail(
            "%s improved: %d errors now, baseline is %d.  "
            "Update %s so the lower count becomes the new baseline."
            % (name, actual, baseline, BASELINES_PATH.name))

    # Row-count expectations.  Catches the "0 errors, silently empty
    # tables" case the error counter cannot see on its own -- a
    # function the dialect rewriter doesn't understand breaks the
    # INSERT but WHENEVER SQLERROR CONTINUE swallows it.  Each entry
    # in expected_rows.json is a (table, min_rows) pair the suite
    # asserts after the script finishes.
    expected_rows_path = files[0].parent / "expected_rows.json"
    if expected_rows_path.exists():
        expected = json.loads(expected_rows_path.read_text())
        shortfalls = []
        for table, want in expected.items():
            try:
                got = db.engine.execute(
                    "SELECT COUNT(*) FROM " + table, fetch=True).rows[0][0]
            except Exception as exc:
                shortfalls.append("%s: query failed (%s)"
                                   % (table, type(exc).__name__))
                continue
            got = int(got)
            if got < want:
                shortfalls.append("%s: %d rows, expected >= %d"
                                   % (table, got, want))
        if shortfalls:
            db.close()
            pytest.fail(
                "%s row-count assertions failed:\n  %s"
                % (name, "\n  ".join(shortfalls)))

    db.close()


def _first_oras(output, limit):
    out = []
    for line in output.splitlines():
        if "ORA-" in line:
            out.append(line.strip())
            if len(out) >= limit:
                break
    return "\n".join(out) if out else "(none captured)"
