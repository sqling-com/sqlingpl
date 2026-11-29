"""The command line: every way of invoking it, and the REPL's terminator rules.

These run the real CLI in a subprocess rather than calling ``main()`` -- the
whole point is to catch problems that only appear in how Python is started,
such as ``python sqlingpl`` giving a module no package context.
"""

import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BLOCK = "BEGIN DBMS_OUTPUT.PUT_LINE('hello'); END;"


def cli(*args, stdin="", cwd=ROOT):
    result = subprocess.run([sys.executable, *args], input=stdin, cwd=cwd,
                            capture_output=True, text=True, timeout=60)
    return result


@pytest.mark.parametrize("argv,label", [
    (["-m", "sqlingpl"], "python -m sqlingpl"),
    (["-m", "sqlingpl.cli"], "python -m sqlingpl.cli"),
    # Running the package directory, or its __main__ file, gives the module no
    # package context; __main__.py has to cope with that rather than failing
    # on a relative import.
    (["sqlingpl"], "python sqlingpl"),
    ([os.path.join("sqlingpl", "__main__.py")], "python sqlingpl/__main__.py"),
])
def test_every_invocation_runs_a_block(argv, label):
    result = cli(*argv, "-c", BLOCK)
    assert result.returncode == 0, "%s failed: %s" % (label, result.stderr)
    assert result.stdout.strip() == "hello"


def test_directory_form_starts_the_repl():
    result = cli("sqlingpl", stdin="EXIT\n")
    assert result.returncode == 0
    assert "PL/SQL on SQLite" in result.stdout


def test_script_file():
    script = os.path.join(ROOT, "examples", "01_tour.sql")
    result = cli("-m", "sqlingpl", script)
    assert result.returncode == 0, result.stderr
    assert "Hello, world!" in result.stdout


def test_stdin():
    result = cli("-m", "sqlingpl", "-", stdin=BLOCK + "\n/\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "hello"


def test_missing_file_exits_nonzero():
    result = cli("-m", "sqlingpl", "no_such_file.sql")
    assert result.returncode == 2
    assert "no such file" in result.stderr.lower()


def test_runtime_error_exits_nonzero_and_reports_on_stderr():
    result = cli("-m", "sqlingpl", "-c",
                 "BEGIN RAISE_APPLICATION_ERROR(-20001,'boom'); END;")
    assert result.returncode == 1
    assert "ORA-20001: boom" in result.stderr


def test_syntax_error_is_reported_with_a_position():
    result = cli("-m", "sqlingpl", "-c", "BEGIN x := ; END;")
    assert result.returncode == 1
    assert "line 1" in result.stderr


def test_serveroutput_off_suppresses_output():
    result = cli("-m", "sqlingpl", "--no-output", "-c", BLOCK)
    assert result.returncode == 0
    assert result.stdout.strip() == ""


# ---------------------------------------------------------------------------
# REPL terminator rules
# ---------------------------------------------------------------------------

def test_repl_runs_sql_at_the_semicolon():
    result = cli("-m", "sqlingpl", stdin="SELECT 1 AS n;\nEXIT\n")
    assert "1 row selected" in result.stdout


def test_repl_needs_a_slash_for_a_block():
    # The block's own statements end in ";", so only "/" can end the block.
    result = cli("-m", "sqlingpl", stdin=BLOCK + "\n/\nEXIT\n")
    assert "hello" in result.stdout


def test_repl_runs_directives_without_a_terminator():
    # SET / SHOW carry no ";", so they must not sit in the buffer forever.
    result = cli("-m", "sqlingpl", stdin="SHOW TABLES\nEXIT\n")
    assert "TABLE_NAME" in result.stdout


def test_repl_survives_an_error_and_keeps_going():
    result = cli("-m", "sqlingpl",
                 stdin="BEGIN RAISE ZERO_DIVIDE; END;\n/\n"
                       "BEGIN DBMS_OUTPUT.PUT_LINE('still here'); END;\n/\nEXIT\n")
    assert "ORA-01476" in result.stderr
    assert "still here" in result.stdout


def test_stored_units_persist_between_cli_runs(tmp_path):
    database = str(tmp_path / "cli.db")
    first = cli("-m", "sqlingpl", "-d", database, "-c",
                "CREATE OR REPLACE FUNCTION tripled(n NUMBER) RETURN NUMBER IS "
                "BEGIN RETURN n * 3; END;")
    assert first.returncode == 0, first.stderr

    second = cli("-m", "sqlingpl", "-d", database, "-c",
                 "BEGIN DBMS_OUTPUT.PUT_LINE(tripled(5)); END;")
    assert second.returncode == 0, second.stderr
    assert second.stdout.strip() == "15"


def test_repl_runs_create_table_at_the_semicolon():
    # Plain DDL is not a program unit, so it must not wait for a "/".
    result = cli("-m", "sqlingpl",
                 stdin="CREATE TABLE t (a INTEGER);\n"
                       "INSERT INTO t VALUES (1);\n"
                       "SELECT a FROM t;\nEXIT\n")
    assert "1 row selected" in result.stdout


def test_repl_makes_a_program_unit_wait_for_a_slash():
    result = cli("-m", "sqlingpl",
                 stdin="CREATE OR REPLACE FUNCTION f RETURN NUMBER IS\n"
                       "BEGIN RETURN 7; END;\n/\n"
                       "BEGIN DBMS_OUTPUT.PUT_LINE(f()); END;\n/\nEXIT\n")
    assert "FUNCTION F compiled." in result.stdout
    assert "7" in result.stdout


def test_repl_bind_variable_workflow():
    # VARIABLE / EXEC / PRINT carry no terminator and must each run on sight.
    result = cli("-m", "sqlingpl",
                 stdin="VARIABLE deptno NUMBER\n"
                       "EXEC :deptno := 10\n"
                       "PRINT deptno\nEXIT\n")
    assert "DEPTNO" in result.stdout
    assert "10" in result.stdout


def test_repl_bind_variable_used_in_a_query():
    result = cli("-m", "sqlingpl",
                 stdin="CREATE TABLE emp (id INTEGER, dept INTEGER);\n"
                       "INSERT INTO emp VALUES (1,10);\n"
                       "VARIABLE d NUMBER\n"
                       "EXEC :d := 10\n"
                       "SELECT id FROM emp WHERE dept = :d;\nEXIT\n")
    assert "1 row selected" in result.stdout


# ---------------------------------------------------------------------------
# Startup banner and connection identity
# ---------------------------------------------------------------------------

def test_banner_names_the_engine_and_an_in_memory_database():
    result = cli("-m", "sqlingpl", stdin="EXIT\n")
    assert "Engine:   SQLite" in result.stdout
    assert "Database: in-memory" in result.stdout


def test_banner_names_the_database_file_by_absolute_path(tmp_path):
    database = str(tmp_path / "app.db")
    result = cli("-m", "sqlingpl", "-d", database, stdin="EXIT\n")
    assert "Database: %s" % database in result.stdout


def test_banner_reports_the_duckdb_engine(tmp_path):
    pytest.importorskip("duckdb")
    result = cli("-m", "sqlingpl", "-e", "duckdb",
                 "-d", str(tmp_path / "d.db"), stdin="EXIT\n")
    assert "Engine:   DuckDB" in result.stdout


def test_a_script_run_prints_no_banner():
    # Output may be piped into something that parses it, so only the REPL
    # announces itself.
    result = cli("-m", "sqlingpl", "-c", BLOCK)
    assert result.stdout.strip() == "hello"


def test_show_connection_works_at_any_time(tmp_path):
    database = str(tmp_path / "app.db")
    result = cli("-m", "sqlingpl", "-d", database,
                 stdin="SHOW CONNECTION\nEXIT\n")
    assert "Engine:   SQLite" in result.stdout
    assert database in result.stdout


def test_connect_switches_database_and_reports_it(tmp_path):
    target = str(tmp_path / "other.db")
    result = cli("-m", "sqlingpl",
                 stdin="CONNECT %s\nCREATE TABLE t (a INTEGER);\n"
                       "SELECT COUNT(*) AS n FROM t;\nEXIT\n" % target)
    # The path must survive tokenisation: "/tmp/x.db" is not one token.
    assert "Database: %s" % target in result.stdout
    assert "1 row selected" in result.stdout


def test_an_unopenable_database_is_reported_cleanly():
    result = cli("-m", "sqlingpl", "-d", "/nonexistent-dir/x.db", "-c", "SELECT 1;")
    assert result.returncode == 2
    assert "Traceback" not in result.stderr
    assert "cannot open database" in result.stderr


def test_a_file_from_the_other_engine_suggests_the_other_engine(tmp_path):
    pytest.importorskip("duckdb")
    database = str(tmp_path / "duck.db")
    made = cli("-m", "sqlingpl", "-e", "duckdb", "-d", database,
               "-c", "CREATE TABLE t (a INTEGER);")
    assert made.returncode == 0, made.stderr

    result = cli("-m", "sqlingpl", "-d", database, "-c", "SELECT 1;")
    assert result.returncode != 0
    assert "Traceback" not in result.stderr
    assert "--engine duckdb" in result.stderr


@pytest.mark.parametrize("script", [
    "01_tour.sql", "02_database.sql", "05_payroll.sql", "06_report.sql",
    "07_import_export.sql",
])
def test_each_standalone_example_runs(script, tmp_path):
    # The examples are documentation; if one stops working it is wrong
    # documentation, which is worse than none.
    result = subprocess.run(
        [sys.executable, "-m", "sqlingpl", "-d", str(tmp_path / "ex.db"),
         os.path.join(ROOT, "examples", script), "10"],
        cwd=os.path.join(ROOT, "examples"), capture_output=True, text=True,
        timeout=60)
    assert result.returncode == 0, result.stderr


def test_the_paired_stored_examples_run(tmp_path):
    database = str(tmp_path / "shop.db")
    for script in ("03_stored.sql", "04_use_stored.sql"):
        result = subprocess.run(
            [sys.executable, "-m", "sqlingpl", "-d", database,
             os.path.join(ROOT, "examples", script)],
            cwd=ROOT, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, "%s: %s" % (script, result.stderr)


# ---------------------------------------------------------------------------
# Script inclusion
# ---------------------------------------------------------------------------

def _write(directory, name, text):
    path = os.path.join(directory, name)
    with open(path, "w") as handle:
        handle.write(text)
    return path


@pytest.mark.parametrize("form", ["@%s", "@ %s", "START %s", "STA %s"])
def test_script_inclusion_forms(form, tmp_path):
    script = _write(str(tmp_path), "inc.sql", "PROMPT included\n")
    result = cli("-m", "sqlingpl", "-c", form % script)
    assert result.returncode == 0, result.stderr
    assert "included" in result.stdout


def test_the_sql_suffix_is_optional(tmp_path):
    _write(str(tmp_path), "inc.sql", "PROMPT included\n")
    result = cli("-m", "sqlingpl", "-c", "@%s" % os.path.join(str(tmp_path), "inc"))
    assert "included" in result.stdout


def test_an_included_script_takes_parameters(tmp_path):
    # DEFINE is OFF out of the box (so ``AT&T`` in a seed is text, not
    # a prompt); a script that uses positional parameters opts in with
    # SET DEFINE ON.  Same shape as test_substitution.py's autouse
    # fixture, applied inline here because this is a single-call test.
    script = _write(str(tmp_path), "inc.sql",
                    "SET DEFINE ON\nPROMPT got &1\n")
    result = cli("-m", "sqlingpl", "-c", "@%s hello" % script)
    assert "got hello" in result.stdout


def test_at_at_resolves_against_the_calling_script(tmp_path):
    _write(str(tmp_path), "inner.sql", "PROMPT inner\n")
    outer = _write(str(tmp_path), "outer.sql", "@@inner.sql\n")
    # Run from somewhere else entirely: only the calling script's directory
    # can locate inner.sql.
    result = subprocess.run([sys.executable, "-m", "sqlingpl", outer],
                            cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert "inner" in result.stdout


def test_an_include_finds_the_file_whatever_its_capitals(tmp_path):
    """An installer written on a case-insensitive system says @exptype for a
    file called EXPTYPE.SQL, and ran for thirty years. On Linux -- where the
    server runs -- that is a missing file, so the directory decides rather
    than the spelling. The SQL*Forms 3 corpus's NEWREL.SQL includes nine of
    its neighbours this way and reported every one of them missing.

    An exact match always wins: the directory is only listed once the name
    as written has already failed. (Two files differing only in case cannot
    be made on this machine's filesystem, so that half is left to the code.)
    """
    _write(str(tmp_path), "EXPTYPE.SQL", "PROMPT shouted\n")
    outer = _write(str(tmp_path), "outer.sql", "@@exptype\n")
    result = subprocess.run([sys.executable, "-m", "sqlingpl", outer],
                            cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert "shouted" in result.stdout


def test_a_missing_script_is_reported_cleanly():
    result = cli("-m", "sqlingpl", "-c", "@/no/such/script.sql")
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "cannot open script" in result.stderr


def test_repl_finishes_a_rem_line_at_its_newline():
    """REM never reaches the parser, so the REPL has to know it ends here.

    Without that it sits on the "2" continuation prompt waiting for a
    terminator a comment will never have.
    """
    result = cli("-m", "sqlingpl", stdin="REM a note\nSELECT 1 AS n;\nEXIT\n")
    assert "1 row selected" in result.stdout
    assert "  2" not in result.stdout          # never asked for more input


def test_repl_finishes_a_bare_rem_line():
    result = cli("-m", "sqlingpl", stdin="REM\nSELECT 1 AS n;\nEXIT\n")
    assert "1 row selected" in result.stdout
    assert "  2" not in result.stdout


def test_a_script_may_end_with_rem_and_no_newline(tmp_path):
    """A file whose last byte is the "M" of REM still runs to completion."""
    script = tmp_path / "ends_with_rem.sql"
    script.write_text("SELECT 1 AS n;\nREM")
    result = cli("-m", "sqlingpl", str(script))
    assert result.returncode == 0
    assert "1 row selected" in result.stdout


def test_a_script_of_nothing_but_rem_is_a_no_op(tmp_path):
    script = tmp_path / "only_rem.sql"
    script.write_text("REM")
    result = cli("-m", "sqlingpl", str(script))
    assert result.returncode == 0


def test_rem_works_with_windows_line_endings(tmp_path):
    script = tmp_path / "crlf.sql"
    script.write_bytes(b"REM a note\r\nSELECT 1 AS n;\r\n")
    result = cli("-m", "sqlingpl", str(script))
    assert result.returncode == 0
    assert "1 row selected" in result.stdout


def test_the_prompt_does_not_split_a_literal_at_a_semicolon():
    """A ";" inside an unclosed string is not a statement terminator."""
    result = cli("-m", "sqlingpl",
                 stdin="SET FEEDBACK OFF\nCREATE TABLE t (x VARCHAR2(80));\n"
                       "INSERT INTO t VALUES ('first;\nsecond');\n"
                       "SELECT x FROM t;\nEXIT\n")
    assert "first;" in result.stdout
    assert "second" in result.stdout
    assert "unterminated" not in result.stdout + result.stderr


def test_the_prompt_still_completes_an_ordinary_statement():
    result = cli("-m", "sqlingpl", stdin="SELECT 1 AS n;\nEXIT\n")
    assert "1 row selected" in result.stdout


# ---------------------------------------------------------------------------
# --rewrite: Oracle in, target-backend SQL out, no execution
# ---------------------------------------------------------------------------

def test_rewrite_sqlite_translates_nvl_to_coalesce():
    """SQLite does not have NVL; sqlingpl rewrites it to COALESCE on the
    way to the backend, and --rewrite shows that translation."""
    result = cli("-m", "sqlingpl", "--rewrite", "sqlite",
                 "-c", "SELECT NVL(a, b) FROM t;")
    assert result.returncode == 0, result.stderr
    assert "COALESCE(" in result.stdout
    assert "NVL(" not in result.stdout


def test_rewrite_postgres_rewrites_oracle_json_object():
    """JSON_OBJECT(KEY k VALUE v) becomes json_build_object on Postgres -- json, not
    jsonb, which would sort the keys -- written minified as Oracle writes it."""
    result = cli("-m", "sqlingpl", "--rewrite", "postgres",
                 "-c", "SELECT JSON_OBJECT(KEY 'n' VALUE name) FROM t;")
    assert result.returncode == 0, result.stderr
    assert "json_build_object('n', name)" in result.stdout and "sqlingpl_json_compact" in result.stdout


def test_rewrite_sqlite_rewrites_oracle_outer_join():
    """(+) outer join -> LEFT JOIN."""
    result = cli("-m", "sqlingpl", "--rewrite", "sqlite",
                 "-c", "SELECT * FROM e, d WHERE e.id (+) = d.id;")
    assert result.returncode == 0, result.stderr
    assert "LEFT JOIN" in result.stdout.upper()
    assert "(+)" not in result.stdout


def test_rewrite_from_file(tmp_path):
    """--rewrite reads from a file argument the same way run does."""
    script = tmp_path / "x.sql"
    script.write_text(
        "SELECT NVL(a, 0) FROM t;\n"
        "SELECT DECODE(c, 1, 'one', 'other') FROM t;\n")
    result = cli("-m", "sqlingpl", "--rewrite", "sqlite", str(script))
    assert result.returncode == 0, result.stderr
    assert "COALESCE" in result.stdout
    assert "CASE WHEN" in result.stdout


def test_rewrite_without_source_errors():
    """--rewrite needs something to translate -- script path, -c, or stdin."""
    result = cli("-m", "sqlingpl", "--rewrite", "sqlite")
    assert result.returncode != 0
    assert "needs" in result.stderr.lower() or "no " in result.stderr.lower()


def test_rewrite_handles_semicolon_inside_string_literal():
    """A `;` inside '...' is not a statement terminator; the regex
    splitter earlier blew up with "unterminated string literal"."""
    result = cli("-m", "sqlingpl", "--rewrite", "sqlite",
                 "-c", "SELECT 'a;b;c' FROM dual;\nSELECT 'd' FROM dual;")
    assert result.returncode == 0, result.stderr
    assert "'a;b;c'" in result.stdout
    assert "unterminated" not in result.stderr.lower()


# ---------------------------------------------------------------------------
# The ``sqling`` console-script -- the public name.  ``sqlingpl`` is a
# back-compat alias registered in pyproject.toml.
# ---------------------------------------------------------------------------

def test_sqling_cli_is_available_as_a_console_script():
    """Pip's ``pip install -e .`` registers both ``sqling`` and ``sqlingpl``
    scripts; invoking ``sqling --help`` as a shell command should work."""
    import shutil
    sqling = shutil.which("sqling")
    if not sqling:
        pytest.skip("sqling not on PATH (not installed in this env)")
    result = subprocess.run([sqling, "-c", BLOCK],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "hello"


def test_cli_error_prefix_is_sqling():
    """Errors from the CLI are tagged ``sqling: ...`` so a user who greps
    for the prefix learns the current name.  The alias ``sqlingpl`` prints
    the same prefix -- it is one entry point, two script names."""
    result = cli("-m", "sqlingpl", "nope.sql")
    assert result.returncode == 2
    assert result.stderr.startswith("sqling: ")


def test_banner_reads_sqling_not_sqlingpl():
    """The REPL banner names the product as ``sqling``."""
    result = cli("-m", "sqlingpl", stdin="EXIT\n")
    assert "sqling " in result.stdout       # "sqling 0.1.0 -- PL/SQL on ..."
    assert "sqlingpl " not in result.stdout


def test_a_script_not_in_utf8(tmp_path):
    """A Windows-1252 script -- a degree sign in a REM -- stopped with a Python
    traceback before anything ran; it runs, read as the encoding it is in."""
    script = tmp_path / "old.sql"
    script.write_bytes(b"rem 45\xb0 33' 22\" north\n"
                       b"BEGIN DBMS_OUTPUT.PUT_LINE('caf\xe9'); END;\n/\n")
    result = cli("-m", "sqlingpl", str(script), cwd=str(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "café" in result.stdout
    script.write_bytes(b"@@inner.sql\n")
    (tmp_path / "inner.sql").write_bytes(b"-- \xb0\nBEGIN DBMS_OUTPUT.PUT_LINE('inner'); END;\n/\n")
    result = cli("-m", "sqlingpl", str(script), cwd=str(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "inner" in result.stdout


# -- --translate: the whole script, SQL and PL/SQL -----------------------

TRANSLATE_SRC = (
    "SELECT NVL(a, 0) FROM t WHERE ROWNUM <= 5;\n"
    "CREATE OR REPLACE FUNCTION bump(p IN NUMBER) RETURN NUMBER IS\n"
    "BEGIN\n  RETURN NVL(p, 0) * 1.1;\nEND;\n/\n"
)


def test_translate_turns_plsql_into_the_target_s_own_language():
    """--rewrite and --audit stop at SQL and say a PL/SQL block is
    interpreted, which is no use in a migration report. This compiles it."""
    out = cli("-m", "sqlingpl", "--translate", "postgres", "--format", "sql",
              "-c", TRANSLATE_SRC)
    assert out.returncode == 0, out.stderr
    assert "LANGUAGE plpgsql" in out.stdout
    assert "COALESCE(p" in out.stdout            # NVL inside the body too
    assert "LIMIT 5" in out.stdout               # and the SQL alongside it
    assert "nothing sent to postgres" not in out.stdout


def test_translate_brings_the_shims_the_target_needs():
    """A script calling an Oracle function Postgres lacks gets the function
    defined above it, and a note saying which call wanted it."""
    out = cli("-m", "sqlingpl", "--translate", "postgres", "--format", "sql",
              "-c", "SELECT TO_CHAR(d, 'YYYY') FROM t;")
    assert out.returncode == 0, out.stderr
    assert "CREATE OR REPLACE FUNCTION to_char(" in out.stdout
    assert "Postgres lacks" in out.stdout


def test_translate_reports_side_by_side_like_audit():
    out = cli("-m", "sqlingpl", "--translate", "postgres", "-c", TRANSLATE_SRC)
    assert out.returncode == 0, out.stderr
    assert "Oracle" in out.stdout and "postgres" in out.stdout
    assert "statements" in out.stdout


def test_translate_reads_a_whole_folder_as_one_report(tmp_path):
    """A schema is a folder of scripts, and the report is of the schema."""
    (tmp_path / "02_second.sql").write_text("SELECT SYSDATE FROM dual;\n")
    (tmp_path / "01_first.sql").write_text("SELECT NVL(a, 0) FROM t;\n")
    out = cli("-m", "sqlingpl", "--translate", "postgres", str(tmp_path))
    assert out.returncode == 0, out.stderr
    # in name order, each named, and both translated
    assert out.stdout.index("01_first.sql") < out.stdout.index("02_second.sql")
    assert "COALESCE" in out.stdout and "LOCALTIMESTAMP" in out.stdout


def test_translate_writes_a_file_and_says_so(tmp_path):
    target = tmp_path / "report.html"
    out = cli("-m", "sqlingpl", "--translate", "postgres", "--format", "html",
              "--out", str(target), "-c", TRANSLATE_SRC)
    assert out.returncode == 0, out.stderr
    assert "wrote" in out.stderr and str(target) in out.stderr
    page = target.read_text()
    assert page.lstrip().lower().startswith("<!doctype html")
    assert "LANGUAGE plpgsql" in page


def test_format_sql_is_rejected_for_audit():
    """--audit is two columns by definition; silently giving back the text
    form would be worse than saying so."""
    out = cli("-m", "sqlingpl", "--audit", "postgres", "--format", "sql",
              "-c", "SELECT 1 FROM dual;")
    assert out.returncode == 2
    assert "--format sql is for --translate" in out.stderr
