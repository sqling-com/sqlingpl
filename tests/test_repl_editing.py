"""Interactive line editing: arrow keys, history and TAB completion.

These drive the REPL through a pseudo-terminal, because that is the only way
to exercise the behaviour at all -- readline switches itself off when stdin is
not a tty, which is exactly what the rest of the test suite gives it.
"""

import os
import select
import sys
import time

import pytest

pty = pytest.importorskip("pty")
pytest.importorskip("readline")

# Each test drives a real child process through a terminal, which costs about
# a second.  "pytest -m 'not slow'" skips the lot.
#
# Python 3.12 warns that forkpty() in a multi-threaded process can deadlock.
# The child here execs immediately and touches nothing in between, which is
# the pattern that makes fork safe, so the warning does not apply.
pytestmark = [
    pytest.mark.slow,
    pytest.mark.filterwarnings("ignore:.*multi-threaded.*:DeprecationWarning"),
]

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

UP = "\x1b[A"
DOWN = "\x1b[B"
HOME = "\x01"           # Ctrl-A
TAB = "\t"

# Long enough for readline to redraw between keystrokes; any shorter and input
# overtakes the child's echo, making the transcript unreliable.
SETTLE = 0.15


def drive(keys, history_file=None, settle=SETTLE):
    """Run the REPL under a pty, send ``keys``, return everything it printed."""
    pid, fd = pty.fork()
    if pid == 0:                                   # child
        os.environ["TERM"] = "xterm"
        os.environ["HOME"] = history_file or "/nonexistent-home"
        os.chdir(ROOT)
        os.execv(sys.executable, [sys.executable, "-m", "sqlingpl"])

    output = b""

    def pump(seconds):
        nonlocal output
        deadline = time.time() + seconds
        while time.time() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.1)
            if ready:
                try:
                    output += os.read(fd, 65536)
                except OSError:
                    return

    pump(0.6)                                      # banner
    for key in keys:
        os.write(fd, key.encode())
        time.sleep(settle)
        pump(0.15)
    pump(0.5)
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass
    return output.decode(errors="replace")


# ---------------------------------------------------------------------------
# Editing
# ---------------------------------------------------------------------------

def test_the_banner_mentions_editing_on_a_terminal():
    assert "Arrow keys edit and recall" in drive(["EXIT\n"])


def test_up_arrow_recalls_the_previous_line():
    text = drive(["SELECT 1 AS first_stmt FROM dual;\n", UP, "\n", "EXIT\n"])
    # Once typed, once recalled: the statement runs twice.
    assert text.count("first_stmt") >= 3


def test_no_raw_escape_sequences_reach_the_prompt():
    # The symptom of a missing readline: "^[[A" echoed as literal text.
    text = drive(["SELECT 1 AS n FROM dual;\n", UP, UP, DOWN, "\n", "EXIT\n"])
    assert "^[[A" not in text
    assert "^[[B" not in text


def test_a_line_can_be_edited_before_running():
    # Recall "SELECT 2 ...", go home, and the line is still editable.
    text = drive(["SELECT 2 AS n FROM dual;\n", UP, HOME, "\n", "EXIT\n"])
    assert text.count("| 2") >= 2


def test_history_survives_across_sessions(tmp_path):
    home = str(tmp_path)
    drive(["SELECT 99 AS remembered FROM dual;\n", "EXIT\n"], history_file=home)
    assert os.path.exists(os.path.join(home, ".sqling_history"))

    # A new process: one up-arrow must offer the statement, not the EXIT that
    # ended the previous session.
    text = drive([UP, "\n", "EXIT\n"], history_file=home)
    assert "remembered" in text


def test_exit_is_not_kept_in_history(tmp_path):
    home = str(tmp_path)
    drive(["SELECT 1 AS kept FROM dual;\n", "EXIT\n"], history_file=home)
    with open(os.path.join(home, ".sqling_history")) as handle:
        lines = handle.read().split()
    assert "EXIT" not in lines


def test_the_block_terminator_is_not_kept_in_history():
    # Recalling "/" is never useful; the statement before it is.
    text = drive(["BEGIN DBMS_OUTPUT.PUT_LINE('block'); END;\n", "/\n",
                  UP, "\n", "/\n", "EXIT\n"])
    assert text.count("block") >= 3


# ---------------------------------------------------------------------------
# Completion
# ---------------------------------------------------------------------------

def test_tab_completes_a_set_option():
    text = drive(["SET FEED", TAB, " OFF\n", "SHOW FEEDBACK\n", "EXIT\n"])
    assert "feedback OFF" in text


def test_tab_completes_a_table_created_this_session():
    text = drive(["CREATE TABLE employees_demo (a INTEGER);\n",
                  "SELECT * FROM employ", TAB, ";\n", "EXIT\n"])
    assert "no rows selected" in text


def test_tab_completes_a_stored_program_unit():
    text = drive(["CREATE OR REPLACE FUNCTION my_special_fn RETURN NUMBER IS "
                  "BEGIN RETURN 7; END;\n", "/\n",
                  "BEGIN DBMS_OUTPUT.PUT_LINE(MY_SPECIAL", TAB, "); END;\n",
                  "/\n", "EXIT\n"])
    assert "7" in text.split("compiled.")[-1]


def test_tab_on_an_ambiguous_prefix_offers_the_choices():
    text = drive(["SET ", TAB, TAB, "\n", "EXIT\n"])
    assert "FEEDBACK" in text and "HEADING" in text


def test_completion_never_breaks_the_prompt():
    # A prefix matching nothing must leave the line alone, not raise.
    text = drive(["SELECT zzz_no_such_prefix", TAB, "\n", "EXIT\n"])
    assert "Traceback" not in text


