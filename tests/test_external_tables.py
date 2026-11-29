"""External tables -- CREATE TABLE ... ORGANIZATION EXTERNAL (ORACLE_LOADER).

Oracle's SQL-dialect shape for binding a CSV to a table.  The clause
is stripped out of the CREATE TABLE so the plain column list runs
through the backend, and the file(s) named in LOCATION are read into
the new table in column order.  Unlike real Oracle, sqlingpl reads
once at CREATE TABLE time -- the file is not re-scanned on SELECT.
"""

from __future__ import annotations

import pytest

from sqlingpl import Interpreter


@pytest.fixture
def csv_fixture(tmp_path):
    """Returns the tmp directory with a three-row ``promo.csv`` already in it."""
    (tmp_path / "promo.csv").write_text(
        "promo_id,promo_name,promo_subcategory\n"
        "1,Ten,email\n"
        "2,Five,print\n"
        "3,Free,online\n")
    return tmp_path


def test_external_table_populates_from_location(csv_fixture):
    """Rows arrive in the order the CSV lists them, matched by column position."""
    db = Interpreter(database=":memory:", output_enabled=False)
    db.run_source("""
CREATE DIRECTORY data_dir AS '%s';
CREATE TABLE ext_promotions (
  promo_id          NUMBER(6),
  promo_name        VARCHAR2(50),
  promo_subcategory VARCHAR2(50)
)
ORGANIZATION EXTERNAL (
  TYPE ORACLE_LOADER
  DEFAULT DIRECTORY data_dir
  ACCESS PARAMETERS (
    RECORDS DELIMITED BY NEWLINE
    FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '"'
    SKIP 1
  )
  LOCATION ('promo.csv')
);
""" % csv_fixture)
    rows = db.engine.execute(
        "SELECT promo_id, promo_name, promo_subcategory "
        "FROM ext_promotions ORDER BY promo_id", fetch=True).rows
    assert [(int(r[0]), r[1], r[2]) for r in rows] == [
        (1, "Ten", "email"),
        (2, "Five", "print"),
        (3, "Free", "online"),
    ]


def test_insert_into_regular_table_from_external(csv_fixture):
    """The migration shape: INSERT INTO regular SELECT * FROM external."""
    db = Interpreter(database=":memory:", output_enabled=False)
    db.run_source("""
CREATE DIRECTORY data_dir AS '%s';
CREATE TABLE promotions (
  promo_id          NUMBER(6),
  promo_name        VARCHAR2(50),
  promo_subcategory VARCHAR2(50)
);
CREATE TABLE ext_promotions (
  promo_id          NUMBER(6),
  promo_name        VARCHAR2(50),
  promo_subcategory VARCHAR2(50)
)
ORGANIZATION EXTERNAL (
  TYPE ORACLE_LOADER
  DEFAULT DIRECTORY data_dir
  ACCESS PARAMETERS (
    FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '"'
    SKIP 1
  )
  LOCATION ('promo.csv')
);
INSERT INTO promotions SELECT * FROM ext_promotions;
""" % csv_fixture)
    rows = db.engine.execute(
        "SELECT COUNT(*) FROM promotions", fetch=True).rows
    assert int(rows[0][0]) == 3


def test_external_table_without_skip_reads_header_as_data(tmp_path):
    """No SKIP means the first row loads too -- same as Oracle's behaviour."""
    (tmp_path / "numbers.csv").write_text("1,2\n3,4\n")
    db = Interpreter(database=":memory:", output_enabled=False)
    db.run_source("""
CREATE DIRECTORY data_dir AS '%s';
CREATE TABLE nums (
  a NUMBER(6),
  b NUMBER(6)
)
ORGANIZATION EXTERNAL (
  TYPE ORACLE_LOADER
  DEFAULT DIRECTORY data_dir
  ACCESS PARAMETERS (FIELDS TERMINATED BY ',')
  LOCATION ('numbers.csv')
);
""" % tmp_path)
    rows = db.engine.execute("SELECT COUNT(*) FROM nums", fetch=True).rows
    assert int(rows[0][0]) == 2


def test_external_table_empty_field_is_null(tmp_path):
    """An empty CSV field maps to NULL -- Oracle's default for MISSING FIELD."""
    (tmp_path / "sparse.csv").write_text("1,alpha\n2,\n")
    db = Interpreter(database=":memory:", output_enabled=False)
    db.run_source("""
CREATE DIRECTORY data_dir AS '%s';
CREATE TABLE sparse (
  a NUMBER(6),
  b VARCHAR2(10)
)
ORGANIZATION EXTERNAL (
  TYPE ORACLE_LOADER
  DEFAULT DIRECTORY data_dir
  ACCESS PARAMETERS (FIELDS TERMINATED BY ',')
  LOCATION ('sparse.csv')
);
""" % tmp_path)
    rows = db.engine.execute(
        "SELECT a, b FROM sparse ORDER BY a", fetch=True).rows
    assert [(int(r[0]), r[1]) for r in rows] == [(1, "alpha"), (2, None)]


def test_external_table_multiple_locations(tmp_path):
    """LOCATION may name several files; the loads concatenate."""
    (tmp_path / "a.csv").write_text("1,Alpha\n2,Bravo\n")
    (tmp_path / "b.csv").write_text("3,Charlie\n")
    db = Interpreter(database=":memory:", output_enabled=False)
    db.run_source("""
CREATE DIRECTORY data_dir AS '%s';
CREATE TABLE combined (
  code NUMBER(6),
  name VARCHAR2(20)
)
ORGANIZATION EXTERNAL (
  TYPE ORACLE_LOADER
  DEFAULT DIRECTORY data_dir
  ACCESS PARAMETERS (FIELDS TERMINATED BY ',')
  LOCATION ('a.csv', 'b.csv')
);
""" % tmp_path)
    rows = db.engine.execute(
        "SELECT COUNT(*) FROM combined", fetch=True).rows
    assert int(rows[0][0]) == 3


def _ext(location, extra=""):
    return """
CREATE TABLE ext_x (a VARCHAR2(20), b VARCHAR2(20))
ORGANIZATION EXTERNAL (
  TYPE ORACLE_LOADER
  DEFAULT DIRECTORY logs_dir
  ACCESS PARAMETERS ( RECORDS DELIMITED BY NEWLINE %s FIELDS TERMINATED BY ',' )
  LOCATION ( %s )
) REJECT LIMIT UNLIMITED;
CREATE TABLE after_it (id NUMBER);
""" % (extra, location)


def test_a_missing_file_leaves_the_table_empty_and_the_script_going(tmp_path):
    # one export's export: one external table whose file was not shipped stopped the
    # script, and every table after it was never made.
    import io
    out = io.StringIO()
    db = Interpreter(database=":memory:", stream=out)
    db.run_source("CREATE DIRECTORY logs_dir AS '%s';\n" % tmp_path + _ext("'nowhere.txt'"))
    assert db.engine.execute("SELECT COUNT(*) FROM ext_x", fetch=True).rows == [(0,)]
    assert db.engine.execute("SELECT COUNT(*) FROM after_it", fetch=True).rows == [(0,)]
    assert "external table" in out.getvalue() and "nowhere.txt" in out.getvalue()


def test_a_location_in_another_directory(tmp_path):
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "f.txt").write_text("x,y\n")
    db = Interpreter(database=":memory:", output_enabled=False)
    db.run_source("CREATE DIRECTORY logs_dir AS '%s';\nCREATE DIRECTORY ctl_dir AS '%s';\n"
                  % (tmp_path, tmp_path / "other") + _ext('"CTL_DIR":\'f.txt\''))
    assert db.engine.execute("SELECT a, b FROM ext_x", fetch=True).rows == [("x", "y")]


def test_a_preprocessor_is_never_run(tmp_path):
    (tmp_path / "f.txt").write_text("x,y\n")
    db = Interpreter(database=":memory:", output_enabled=False)
    db.run_source("CREATE DIRECTORY logs_dir AS '%s';\n" % tmp_path
                  + _ext("'f.txt'", "PREPROCESSOR logs_dir:'list.sh'"))
    assert db.engine.execute("SELECT COUNT(*) FROM ext_x", fetch=True).rows == [(0,)]
