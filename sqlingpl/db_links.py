"""Database links: recorded, and then ignored where they are referenced.

A script that sets up an Oracle schema often creates links to other databases::

    CREATE DATABASE LINK prod CONNECT TO scott IDENTIFIED BY tiger USING 'prd';

There is nothing on the other end of that here, so the statement cannot do what
it says. Failing on it would stop a script that may have hundreds of useful
lines after it, so instead the link is *recorded* -- name, the user it connects
as, the service it names -- in the catalog, where it keeps until something can
use it. A backend that does support links has everything it needs there, and in
the meantime ``USER_DB_LINKS`` answers as Oracle's does.

A reference through a link is then read as the local table::

    SELECT ... FROM PURCH.TBLLEASES@PRODLINK    ->    PURCH.TBLLEASES

which is what makes a module runnable here: the tables stand in locally, and
the query that named a remote one finds the stand-in. The link is not *lost* --
it is on record, and the substitution is reported once per link so it is
visible rather than silent. What it does mean is that ``emp@a`` and ``emp@b``
both read the one local ``emp``; two links to tables of the same name cannot be
told apart, and that is the price of running the script at all.

The password is deliberately not recorded. Nothing here can use it, Oracle's
own ``USER_DB_LINKS`` does not give it back either, and a credential written to
a file that nobody needs is a liability rather than a feature.
"""

import re

from .merge import _Text


_NAME = r"(?:\"[^\"]+\"|[A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)*)"
# A link's name may carry a connection qualifier: HQ@PAYROLL is link HQ reached
# through qualifier PAYROLL -- several links to one database, each as its own user
# or instance.  FROM t@hq@payroll names it so, and so does CREATE DATABASE LINK.
_LINK = r"%s(?:\s*@\s*[A-Za-z_][\w$#]*)?" % _NAME

# CREATE [SHARED] [PUBLIC] DATABASE LINK <name>
#     [CONNECT TO <user> IDENTIFIED BY <password>] [USING '<service>']
#
# Read in pieces rather than as one expression: the clauses are optional, can
# be written in either order, and a link with none of them -- which is what a
# link to the current user's own schema looks like -- is still a link.
CREATE = re.compile(
    r"^\s*CREATE\s+(?:SHARED\s+)?(?:PUBLIC\s+)?DATABASE\s+LINK\s+"
    r"(?P<name>%s)" % _LINK, re.I)
DROP = re.compile(
    r"^\s*DROP\s+(?:PUBLIC\s+)?DATABASE\s+LINK\s+(?P<name>%s)" % _LINK, re.I)
ALTER = re.compile(
    r"^\s*ALTER\s+(?:SHARED\s+)?(?:PUBLIC\s+)?DATABASE\s+LINK\s+"
    r"(?P<name>%s)" % _LINK, re.I)

_CONNECT_TO = re.compile(r"\bCONNECT\s+TO\s+(?P<user>%s)" % _NAME, re.I)
_USING = re.compile(r"\bUSING\s+'(?P<service>[^']*)'", re.I)

# <object>@<link>. The name before the "@" is required: on its own at the start
# of a line "@" is SQL*Plus asking for a script to be run, which is a different
# thing entirely and belongs to the parser.
#
# A link may carry a domain -- prod.world -- so dots after the "@" are taken as
# part of its name. The object keeps its own qualification: PURCH.TBLLEASES@L is
# PURCH.TBLLEASES locally, not TBLLEASES.
REFERENCE = re.compile(
    r"(?P<object>\"[^\"]+\"|[A-Za-z_][\w$#]*"
    r"(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$#]*))?)"
    r"\s*@\s*(?P<link>%s)" % _LINK)


class Link(object):
    """One recorded link, as much of it as is worth keeping."""

    def __init__(self, name, user=None, service=None):
        self.name = name
        self.user = user
        self.service = service

    def __repr__(self):                                  # pragma: no cover
        return "Link(%r, user=%r, service=%r)" % (
            self.name, self.user, self.service)


def statement(sql):
    """``(action, Link)`` for a DATABASE LINK statement, or None.

    `action` is "create", "drop" or "alter". Only a create carries detail; the
    other two need the name alone.
    """
    for action, pattern in (("create", CREATE), ("alter", ALTER),
                            ("drop", DROP)):
        match = pattern.match(sql)
        if match is None:
            continue
        name = re.sub(r"\s+", "", match.group("name")).strip('"').upper()
        if action == "drop":
            return action, Link(name)
        # CREATE and ALTER carry the same clauses, and ALTER changes only the
        # ones it names -- so an absent clause has to stay None here and be
        # filled in from what is already recorded, rather than being read as
        # "set this to nothing".
        user = _CONNECT_TO.search(sql)
        service = _USING.search(sql)
        return action, Link(
            name,
            user.group("user").strip('"') if user else None,
            service.group("service") if service else None)
    return None


def strip(sql):
    """`sql` with every ``@link`` removed, and the links that were in it.

    Quoted text and comments are left alone, so an email address in a string
    and a note in a comment are not mistaken for a link.
    """
    if "@" not in sql:
        return sql, []           # the common case, without a scan
    text = _Text(sql)
    out, seen, at = [], [], 0
    for match in REFERENCE.finditer(text.sql):
        marker = text.sql.index("@", match.start(), match.end())
        # The "@" itself has to be code. Testing the match's start instead would
        # let through a string whose opening quote sits outside the match.
        if not text.code[marker]:
            continue
        link = re.sub(r"\s+", "", match.group("link")).strip('"').upper()
        if link not in seen:
            seen.append(link)
        out.append(text.sql[at:marker])
        at = match.end()
    if not seen:
        return sql, []
    out.append(text.sql[at:])
    return "".join(out), seen
