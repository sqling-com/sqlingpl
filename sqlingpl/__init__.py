"""sqlingpl -- a PL/SQL interpreter over SQLite and DuckDB.

Two ways in.  As a command line tool::

    python -m sqlingpl script.sql        # or just "sqlingpl" once installed

As a library embedded in another project::

    from sqlingpl import Interpreter

    with Interpreter(database="app.db", capture_output=True) as db:
        db.run_source(open("procs.sql").read())
        total = db.call("order_total", 1234)
        for line in db.take_output():
            log.info(line)

``Interpreter`` can also adopt a connection the host application already
owns, so both sides share one transaction::

    import sqlite3
    conn = sqlite3.connect("app.db")
    db = Interpreter(connection=conn)     # conn is never closed by sqlingpl
"""

from .csv_loader import (
    load_csv,
    load_from_control_text,
    emit_sql_from_control,
    emit_sql_from_control_text,
    emit_create_table,
    emit_create_plus_inserts,
    emit_external_table_ddl,
    emit_control_file,
    preview as preview_csv,
    parse_control,
)
from .errors import PlsqlError, PlsqlSyntaxError
from .interpreter import Interpreter
from .parser import parse
from .sqlldr import load_from_control
from .types import to_display, to_plsql

__version__ = "0.1.13"
__all__ = [
    "Interpreter", "parse", "run",
    "PlsqlError", "PlsqlSyntaxError",
    "to_plsql", "to_display",
]


def run(source, database=":memory:", db_engine="sqlite", output_enabled=True,
        connection=None, capture_output=False):
    """Run PL/SQL source and return the interpreter, for one-shot use.

    The interpreter is returned rather than closed so the caller can read
    variables, call subprograms, or collect output afterwards.
    """
    interpreter = Interpreter(database=database, db_engine=db_engine,
                              output_enabled=output_enabled,
                              connection=connection,
                              capture_output=capture_output)
    interpreter.run_source(source)
    return interpreter
