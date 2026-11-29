"""Line editing, history and tab completion for the interactive prompt.

Merely importing ``readline`` is what gives ``input()`` arrow keys, Ctrl-A/E,
Ctrl-R and the rest -- without it the terminal's escape sequences arrive as
literal ``^[[A`` garbage.  Everything else here is the polish on top: history
that survives the session, and completion that knows about this database.

Kept out of ``cli.py`` because none of it is essential: if ``readline`` is
missing (a bare Windows Python, say) the REPL still works, just without the
editing.
"""

from __future__ import annotations

import atexit
import os
import sys

try:
    import readline
except ImportError:                      # pragma: no cover - platform specific
    readline = None

HISTORY_FILE = os.path.expanduser("~/.sqling_history")
HISTORY_LENGTH = 2000

# Words offered by completion.  Kept short and high-value: completing every
# keyword in the language makes TAB less useful, not more.
KEYWORDS = [
    "BEGIN", "DECLARE", "END", "EXCEPTION", "WHEN", "THEN", "ELSE", "ELSIF",
    "IF", "LOOP", "WHILE", "FOR", "IN", "REVERSE", "EXIT", "CONTINUE", "NULL",
    "RETURN", "RAISE", "GOTO", "CASE", "IS", "AS", "NOT", "AND", "OR",
    "PROCEDURE", "FUNCTION", "PACKAGE", "BODY", "TYPE", "SUBTYPE", "RECORD",
    "TABLE", "VARRAY", "INDEX BY", "CURSOR", "OPEN", "FETCH", "CLOSE",
    "CONSTANT", "DEFAULT", "PRAGMA", "EXCEPTION_INIT", "BULK COLLECT",
    "EXECUTE IMMEDIATE", "USING", "RETURNING", "SAVEPOINT", "COMMIT",
    "ROLLBACK", "SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "FROM",
    "WHERE", "ORDER BY", "GROUP BY", "HAVING", "JOIN", "VALUES", "SET",
    "CREATE OR REPLACE", "DROP", "NUMBER", "VARCHAR2", "PLS_INTEGER",
    "BOOLEAN", "DATE", "TIMESTAMP", "CLOB", "%TYPE", "%ROWTYPE",
]

DIRECTIVES = [
    "SET", "SHOW", "VARIABLE", "PRINT", "EXEC", "EXIT", "QUIT", "CONNECT",
    "PROMPT", "WHENEVER SQLERROR", "HELP", "DESCRIBE",
]

SHOW_TOPICS = ["ALL", "CONNECTION", "OBJECTS", "TABLES", "ERRORS"]


def enable(interpreter):
    """Turn on editing, history and completion.  Returns True if it worked.

    Only for a real terminal: when input is piped -- a test, a here-doc, a
    script on stdin -- history and completion are pointless and writing a
    history file would be an unwanted side effect.
    """
    if readline is None or not sys.stdin.isatty():
        return False

    _bind_completion_key()
    readline.set_completer(Completer(interpreter).complete)
    # Break words on SQL punctuation but keep "." joined, so DBMS_OUTPUT.PUT_
    # completes as one name rather than restarting after the dot.
    readline.set_completer_delims(" \t\n\"'`~!@#$%^&*()-=+[{]}\\|;:,<>/?")
    _load_history()
    return True


def _bind_completion_key():
    """Bind TAB.  macOS ships libedit, which uses different binding syntax."""
    if "libedit" in (readline.__doc__ or ""):
        readline.parse_and_bind("bind ^I rl_complete")
    else:
        readline.parse_and_bind("tab: complete")


def _load_history():
    try:
        readline.read_history_file(HISTORY_FILE)
    except (OSError, ValueError):
        # No history yet, or a file we cannot parse.  Neither is worth a word
        # to the user at startup.
        pass
    readline.set_history_length(HISTORY_LENGTH)
    atexit.register(save_history)


def save_history():
    if readline is None:
        return
    # Catch Exception, not just OSError: on Windows ``pyreadline3`` has
    # been seen to raise AttributeError and ValueError from its own
    # atexit path once Python has started shutting down.  There is no
    # recovery for a history-save failure and no useful message to
    # print; the user is already on their way out.
    try:
        readline.write_history_file(HISTORY_FILE)
    except Exception:
        pass


def forget_last_line():
    """Drop the most recent history entry.

    Used for lines that are noise on recall: a blank line, the lone ``/`` that
    terminates a block, or ``EXIT`` -- none of which anyone wants the up-arrow
    to offer them.
    """
    if readline is None:
        return
    # ``remove_history_item`` is not part of pyreadline3's surface on
    # Windows, so a plain attribute lookup raises AttributeError when
    # the user types EXIT.  Guard both the lookup and the call -- any
    # failure to prune one history row is harmless; worst case the
    # user sees "EXIT" on the up-arrow next session.
    remove = getattr(readline, "remove_history_item", None)
    if remove is None:
        return
    try:
        length = readline.get_current_history_length()
        if length > 0:
            remove(length - 1)
    except Exception:                      # pragma: no cover - libedit quirk
        pass


class Completer:
    """TAB completion aware of this session's schema and stored code.

    Candidates are recomputed at the start of each completion rather than
    cached for the session, so a table created a moment ago completes.
    """

    def __init__(self, interpreter):
        self.interpreter = interpreter
        self.matches = []

    def complete(self, text, state):
        if state == 0:
            self.matches = self._candidates(text, readline.get_line_buffer())
        try:
            return self.matches[state]
        except IndexError:
            return None

    def _candidates(self, text, line):
        prefix = text.upper()
        words = line.upper().split()
        first = words[0] if words else ""

        # After SET or SHOW, only the option names are useful.
        if first == "SET" and len(words) <= 2:
            pool = self._settings_names()
        elif first == "SHOW" and len(words) <= 2:
            pool = self._settings_names() + SHOW_TOPICS
        elif first in ("PRINT", "VARIABLE", "VAR") and len(words) <= 2:
            pool = self._host_variables()
        elif not words or (len(words) == 1 and not line.endswith(" ")):
            # First word of a line: directives and statement openers.
            pool = DIRECTIVES + KEYWORDS + self._program_units()
        else:
            pool = (KEYWORDS + self._program_units() + self._tables()
                    + self._builtins())

        seen = []
        for word in pool:
            if word.upper().startswith(prefix) and word not in seen:
                seen.append(word)
        return sorted(seen, key=str.upper)

    # -- candidate sources ------------------------------------------------
    #
    # Each is defensive: completion must never raise into the prompt, and a
    # database that cannot answer just contributes nothing.

    def _settings_names(self):
        from .settings import OPTIONS
        return sorted(OPTIONS)

    def _host_variables(self):
        try:
            return [v.name for v in self.interpreter.globals.variables.values()
                    if not v.name.startswith("\x00")]
        except Exception:
            return []

    def _tables(self):
        try:
            return self.interpreter.engine.table_names()
        except Exception:
            return []

    def _program_units(self):
        try:
            return [name for name, _type, _when
                    in self.interpreter.catalog.list_objects()]
        except Exception:
            return []

    def _builtins(self):
        from . import builtins as bi
        from . import packages
        return sorted(bi.BUILTINS) + sorted(packages.SUPPLIED)
