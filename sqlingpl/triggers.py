"""Reading a trigger's header, for the sake of the dictionary.

Nothing here fires a trigger.  What it does is take the text that
``CREATE TRIGGER`` stored and pull the header apart into the columns
``USER_TRIGGERS`` publishes -- when it fires, on what, against which table --
so that an application can ask the database what triggers a table has and get
an answer, and so a migration can read the pieces back out separately instead
of re-parsing the source itself.

The scan is deliberately *tolerant* rather than a grammar.  A schema script is
the one place a trigger arrives from, and it must not stop on one: a header
this does not understand should cost the header, not the script.  So unknown
words are skipped rather than rejected, and anything missing comes back as
None -- which is how the DB2 triggers that turn up in ported schemas
(``NO CASCADE BEFORE INSERT ... MODE DB2SQL``) still yield a usable row.

The body is not parsed at all.  It is split off at the first ``DECLARE``,
``BEGIN`` or ``CALL`` outside brackets and kept whole, which is what Oracle's
TRIGGER_BODY holds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# One pass over the text, keeping positions: DESCRIPTION and TRIGGER_BODY are
# slices of the original source, not a reconstruction from the tokens, so
# whatever was written comes back as it was written.
_TOKEN = re.compile(r"""
      (?P<skip>\s+|--[^\n]*|/\*.*?\*/)
    | (?P<string>'(?:[^']|'')*')
    | (?P<quoted>"(?:[^"]|"")*")
    | (?P<word>[A-Za-z_][A-Za-z_0-9$#]*)
    | (?P<other>.)
""", re.VERBOSE | re.DOTALL)

# Where the header stops and the code starts.
_BODY_STARTS = ("DECLARE", "BEGIN", "CALL")

# Words that end a REFERENCING clause.  Everything between "REFERENCING" and
# one of these is the clause, whatever is in it: Oracle allows OLD, NEW and
# PARENT in any order, with AS optional.
_AFTER_REFERENCING = ("FOR", "WHEN", "ENABLE", "DISABLE", "FOLLOWS",
                      "PRECEDES", "COMPOUND", "MODE") + _BODY_STARTS

# Events that are not DML.  They are listed so the trigger's type can be
# reported as Oracle reports it -- "AFTER EVENT" rather than "AFTER
# STATEMENT" -- and so "ON DATABASE" is not mistaken for a table.
_SYSTEM_EVENTS = (
    "STARTUP", "SHUTDOWN", "SERVERERROR", "LOGON", "LOGOFF", "SUSPEND",
    "DB_ROLE_CHANGE", "CREATE", "ALTER", "DROP", "GRANT", "REVOKE",
    "RENAME", "TRUNCATE", "COMMENT", "ANALYZE", "ASSOCIATE", "DISASSOCIATE",
    "AUDIT", "NOAUDIT",
)

_DML_EVENTS = ("INSERT", "UPDATE", "DELETE")

_DEFAULT_REFERENCING = "REFERENCING NEW AS NEW OLD AS OLD"


@dataclass
class Trigger:
    """One trigger's header, in the shape ``USER_TRIGGERS`` publishes it."""

    name: str = ""
    trigger_type: Optional[str] = None
    triggering_event: Optional[str] = None
    table_name: Optional[str] = None
    base_object_type: str = "TABLE"
    column_name: Optional[str] = None
    referencing_names: str = _DEFAULT_REFERENCING
    when_clause: Optional[str] = None
    action_type: str = "PL/SQL"
    description: str = ""
    body: str = ""
    update_columns: tuple = ()
    # FOLLOWS / PRECEDES (11g): the bare upper-case names of the triggers
    # this one fires after / before
    follows: tuple = ()
    precedes: tuple = ()


def parse(source):
    """The header of one ``CREATE TRIGGER``, never raising.

    A trigger whose header cannot be read still gets a row -- with its name
    if that much was legible -- because a missing row reads as "there is no
    trigger", which is the one answer that is certainly wrong.
    """
    try:
        return _Scan(source).run()
    except Exception:
        return Trigger(description=source.strip(), body="")


class _Scan:
    def __init__(self, source):
        self.source = source
        self.tokens = _tokenize(source)
        self.i = 0
        self.result = Trigger()

    # -- the token stream -------------------------------------------------

    def at_end(self):
        return self.i >= len(self.tokens)

    @property
    def word(self):
        """The current token's text folded up, or "" past the end."""
        return self.tokens[self.i][0].upper() if not self.at_end() else ""

    def start(self):
        return self.tokens[self.i][1]

    def accept(self, *words):
        if self.word in words:
            self.i += 1
            return True
        return False

    # -- the header -------------------------------------------------------

    def run(self):
        result = self.result
        self.accept("CREATE")
        if self.accept("OR"):
            self.accept("REPLACE")
        self.accept("EDITIONABLE", "NONEDITIONABLE")
        self.accept("TRIGGER")

        name_at = self.start() if not self.at_end() else 0
        result.name = self.dotted_name()

        timing = None
        events = []
        instead = False
        compound = False
        body_at = len(self.source)

        while not self.at_end():
            word = self.word
            if word in _BODY_STARTS:
                body_at = self.start()
                break
            if word == "<" and self.source[self.start():self.start() + 2] == "<<":
                body_at = self.start()          # a labelled block: << label >>
                break
            if word in ("BEFORE", "AFTER"):
                timing = word
                self.i += 1
            elif word == "INSTEAD":
                instead = True
                self.i += 1
                self.accept("OF")
            elif word in _DML_EVENTS or word in _SYSTEM_EVENTS:
                events.append(word)
                self.i += 1
                if word == "UPDATE" and self.accept("OF"):
                    result.update_columns = self.column_list()
            elif word == "ON":
                self.i += 1
                self.on_clause()
            elif word == "REFERENCING":
                result.referencing_names = self.referencing()
            elif word == "WHEN":
                self.i += 1
                result.when_clause = self.parenthesised()
            elif word == "COMPOUND":
                self.i += 1
                if self.accept("TRIGGER"):
                    compound = True
                    body_at = self.start() if not self.at_end() else len(self.source)
                    break
            elif word in ("FOLLOWS", "PRECEDES"):
                self.i += 1
                names = [self.dotted_name()]
                while self.accept(","):
                    names.append(self.dotted_name())
                names = tuple(n.replace('"', "").rpartition(".")[2].upper() for n in names if n)
                if word == "FOLLOWS":
                    result.follows += names
                else:
                    result.precedes += names
            else:
                # FOR EACH ROW, ENABLE, DISABLE, and whatever a dialect put
                # here that this does not know about.
                self.i += 1

        result.description = self.source[name_at:body_at].strip()
        result.body = self.source[body_at:].strip()
        result.action_type = ("CALL" if result.body.upper().startswith("CALL")
                              else "PL/SQL")
        result.triggering_event = " OR ".join(events) or None
        result.trigger_type = self.trigger_type(timing, events, instead,
                                                compound)
        if instead:
            # INSTEAD OF exists because a view cannot be written to directly,
            # so the thing it is on is a view by definition.
            result.base_object_type = "VIEW"
        return result

    def trigger_type(self, timing, events, instead, compound):
        if compound:
            return "COMPOUND"
        if instead:
            return "INSTEAD OF"
        if timing is None:
            return None
        if self.result.base_object_type in ("DATABASE", "SCHEMA") or (
                events and all(event in _SYSTEM_EVENTS for event in events)
                and not any(event in _DML_EVENTS for event in events)):
            return "%s EVENT" % timing
        return "%s %s" % (timing, "EACH ROW" if self.for_each_row()
                          else "STATEMENT")

    def for_each_row(self):
        return re.search(r"\bFOR\s+EACH\s+ROW\b",
                         self.result.description, re.IGNORECASE) is not None

    def on_clause(self):
        """What the trigger is on -- a table, a view, or the database itself.

        The name is left qualified: whoever stores it splits the owner off,
        the same way a stored unit's owner is taken from its name.
        """
        name = self.dotted_name().upper()
        if name == "DATABASE":
            self.result.base_object_type = "DATABASE"
        elif name == "SCHEMA" or name.endswith(".SCHEMA"):
            # "ON SCHEMA" and "ON hr.SCHEMA" -- every object in one schema.
            self.result.base_object_type = "SCHEMA"
        else:
            self.result.table_name = name

    def referencing(self):
        at = self.start()
        self.i += 1                                      # REFERENCING
        while not self.at_end() and self.word not in _AFTER_REFERENCING:
            self.i += 1
        end = self.start() if not self.at_end() else len(self.source)
        return " ".join(self.source[at:end].split())

    def dotted_name(self):
        parts = []
        while not self.at_end():
            token = self.tokens[self.i][0]
            if not re.match(r'^[A-Za-z_"]', token):
                break
            parts.append(token)
            self.i += 1
            if self.word == ".":
                self.i += 1
                continue
            break
        return ".".join(parts)

    def column_list(self):
        columns = []
        while not self.at_end():
            name = self.dotted_name()
            if not name:
                break
            columns.append(name.upper())
            if not self.accept(","):
                break
        return tuple(columns)

    def parenthesised(self):
        """The text inside one pair of brackets, brackets removed."""
        if self.word != "(":
            return None
        at = self.start()
        depth = 0
        while not self.at_end():
            if self.word == "(":
                depth += 1
            elif self.word == ")":
                depth -= 1
                if depth == 0:
                    self.i += 1
                    break
            self.i += 1
        end = self.start() if not self.at_end() else len(self.source)
        text = " ".join(self.source[at:end].split())
        # Exactly the one pair walked above: stripping characters would take
        # the inner brackets of "(a > (b))" with it.
        if text.startswith("(") and text.endswith(")"):
            text = text[1:-1]
        return text.strip() or None


def _tokenize(source):
    """``[(text, offset)]`` -- whitespace and comments dropped, positions kept."""
    tokens = []
    for match in _TOKEN.finditer(source):
        if match.lastgroup == "skip":
            continue
        tokens.append((match.group(), match.start()))
    return tokens


def firing_order(triggers):
    """Names in the order Oracle fires triggers of one timing point on a table:
    as FOLLOWS and PRECEDES say, by name where they say nothing (Oracle's own
    order there is not documented; by name is what sqlingpl has always used).
    ``triggers`` is [(NAME, follows, precedes)]; a cycle falls back to names."""
    names = sorted({name for name, _, _ in triggers})
    after = {name: set() for name in names}           # name -> names it must follow
    for name, follows, precedes in triggers:
        for other in follows:
            if other in after and other != name:
                after[name].add(other)
        for other in precedes:
            if other in after and other != name:
                after[other].add(name)
    order, placed = [], set()
    while len(order) < len(names):
        ready = [n for n in names if n not in placed and after[n] <= placed]
        if not ready:                                  # a cycle: the rest by name
            ready = [n for n in names if n not in placed]
        order.append(ready[0])
        placed.add(ready[0])
    return order

