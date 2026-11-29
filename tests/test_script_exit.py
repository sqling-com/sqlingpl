"""EXIT ends the script it is in, not everything the interpreter is given.

Nearly every SQL*Plus script ever written ends with EXIT, and an installer
runs a folder of them one after another. ``should_exit`` stayed set once
raised, so each script after the first EXIT was a silent no-op that reported
success: a build that ran the 33 scripts of the SQL*Forms 3 corpus kept the
twelve tables from before the first EXIT and lost nine more without a word.

Whether the *session* ends stays the caller's decision, and ``should_exit``
is what it decides on -- the CLI ends its loop on it.
"""
from sqlingpl import Interpreter


def test_exit_stops_the_rest_of_its_own_script():
    i = Interpreter(database=":memory:", capture_output=True)
    i.run_source("CREATE TABLE before_exit (x NUMBER);\n"
                 "exit;\n"
                 "CREATE TABLE after_exit (x NUMBER);")
    made = [r[0] for r in i.engine.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1",
        (), fetch=True).rows]
    assert "before_exit" in made
    assert "after_exit" not in made
    # Still set, because whether the session ends is the caller's to decide
    # and that is what it decides on.
    assert i.should_exit is True
    i.close()


def test_the_next_script_still_runs():
    i = Interpreter(database=":memory:", capture_output=True)
    i.run_source("CREATE TABLE one (x NUMBER);\nexit;")
    i.run_source("CREATE TABLE two (x NUMBER);")
    made = [r[0] for r in i.engine.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1",
        (), fetch=True).rows]
    assert "one" in made and "two" in made
    i.close()
