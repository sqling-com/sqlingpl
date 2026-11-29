"""Big scripts run in statement-bounded pieces.

Parsed whole, an 822 MB INSERT dump (fa.vendors.sql) grew the CLI past
25 GB before a row went in.  Above STREAM_ABOVE the CLI now cuts the
script where statements end and runs it a piece at a time.
"""
import io

import pytest

from sqlingpl import cli
from sqlingpl.script_stream import script_pieces

SCRIPT = """SET DEFINE OFF
CREATE TABLE t (n NUMBER, s VARCHAR2(20));
INSERT INTO t VALUES (1, 'a;
b');
-- it's a comment; with a quote
/* block ; ' */ INSERT INTO t VALUES (2, q'[it's;]');
CREATE OR REPLACE
PACKAGE k AS
  x NUMBER := 1;
END;
/
CREATE OR REPLACE PROCEDURE p IS
BEGIN
  INSERT INTO t VALUES (3, 'from p');
END;
/
BEGIN p; END;
/
INSERT INTO t VALUES (4, 'd');
"""


def test_pieces_never_cut_inside_a_statement():
    pieces = list(script_pieces(io.StringIO(SCRIPT), statements_per_piece=1))
    assert "".join(text for _, text in pieces) == SCRIPT
    texts = [text for _, text in pieces]
    assert any(t.startswith("CREATE OR REPLACE\nPACKAGE") and t.endswith("/\n")
               for t in texts), texts
    assert any("'a;\nb'" in t for t in texts)
    # Every piece starts on the line it says.
    lines = SCRIPT.split("\n")
    for first_line, text in pieces:
        assert lines[first_line - 1] == text.split("\n")[0]


def test_cli_streams_and_reports_true_line_numbers(tmp_path, monkeypatch, capsys):
    path = tmp_path / "big.sql"
    path.write_text(SCRIPT + "SELECT count(*) AS n FROM t;\n"
                    "WHENEVER SQLERROR CONTINUE\n"
                    "SELECT * FROM no_such_table;\n")
    monkeypatch.setattr(cli, "STREAM_ABOVE", 10)
    import sqlingpl.script_stream as ss
    real = ss.script_pieces
    monkeypatch.setattr(ss, "script_pieces",
                        lambda handle: real(handle, statements_per_piece=1))
    code = cli.main([str(path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "| 4 " in out, out
    assert "ERROR at line 22:" in out, out


def test_syntax_error_stops_a_streamed_script_under_exit(tmp_path, monkeypatch, capsys):
    # The statements ahead of the bad line, in the same piece, still run:
    # fa.vendors.sql lost its last 1,996 rows to its trailing status line.
    db = tmp_path / "t.db"
    path = tmp_path / "big.sql"
    path.write_text("CREATE TABLE t (n NUMBER);\n"
                    "INSERT INTO t VALUES (1);\n"
                    "485,995 rows selected.\n"
                    "CREATE TABLE never (n NUMBER);\n")
    monkeypatch.setattr(cli, "STREAM_ABOVE", 10)
    code = cli.main(["-d", str(db), str(path)])
    captured = capsys.readouterr()
    assert code == 1
    assert "line 3" in captured.err, captured
    import sqlite3
    conn = sqlite3.connect(str(db))
    # EXIT ROLLBACK, the default: the bad line ends the run and takes back
    # the uncommitted rows -- not some pieces kept and some lost.
    assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    assert not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'never'").fetchall()


def test_continue_keeps_every_row_ahead_of_a_bad_line(tmp_path, monkeypatch, capsys):
    # fa.vendors.sql lost its last 1,996 rows -- the piece holding its
    # trailing status line -- because that piece was refused whole.  Under
    # CONTINUE, set by a wrapper that runs the dump with @, every row loads.
    db = tmp_path / "t.db"
    dump = tmp_path / "dump.sql"
    dump.write_text("INSERT INTO t VALUES (1);\n"
                    "INSERT INTO t VALUES (2);\n"
                    "485,995 rows selected.\n")
    wrapper = tmp_path / "load.sql"
    wrapper.write_text("CREATE TABLE t (n NUMBER);\n"
                       "WHENEVER SQLERROR CONTINUE\n"
                       "@%s\n" % dump)
    import sqlingpl.script_stream as ss
    monkeypatch.setattr(ss, "STREAM_ABOVE", 10)
    code = cli.main(["-d", str(db), str(wrapper)])
    out = capsys.readouterr().out
    assert code == 0
    assert "ERROR at line 3:" in out, out
    import sqlite3
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 2
