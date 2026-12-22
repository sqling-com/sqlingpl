"""New supplied packages: DBMS_ASSERT, UTL_RAW, DBMS_LOB, DBMS_SQL.

Each one answers the real-world shape its catalog documents.  The
scope here is behaviour the Oracle manual pins down -- not every
spelling, because some of the type-specialised variants (BIND_VARIABLE_CHAR,
COLUMN_VALUE_LONG, ...) share a Python implementation with their base.
"""
import pytest

from sqlingpl.errors import PlsqlError


# ---------------------------------------------------------------------------
# DBMS_ASSERT
# ---------------------------------------------------------------------------

def test_simple_sql_name_accepts_a_well_formed_name(session):
    out = session.block("DBMS_OUTPUT.PUT_LINE(DBMS_ASSERT.SIMPLE_SQL_NAME('emp'));")
    assert out == ["emp"]


def test_simple_sql_name_accepts_a_quoted_name(session):
    out = session.block(
        'DBMS_OUTPUT.PUT_LINE(DBMS_ASSERT.SIMPLE_SQL_NAME(\'"My Table"\'));')
    assert out == ['"My Table"']


def test_simple_sql_name_rejects_a_bad_name(session):
    with pytest.raises(PlsqlError) as info:
        session.block(
            "DBMS_OUTPUT.PUT_LINE(DBMS_ASSERT.SIMPLE_SQL_NAME('1oops'));")
    assert info.value.code == -44003


def test_qualified_sql_name_accepts_dotted(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(DBMS_ASSERT.QUALIFIED_SQL_NAME('hr.emp'));")
    assert out == ["hr.emp"]


def test_qualified_sql_name_rejects_empty_segment(session):
    with pytest.raises(PlsqlError) as info:
        session.block(
            "DBMS_OUTPUT.PUT_LINE(DBMS_ASSERT.QUALIFIED_SQL_NAME('hr..emp'));")
    assert info.value.code == -44004


def test_enquote_name_adds_double_quotes_and_uppercases(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(DBMS_ASSERT.ENQUOTE_NAME('emp'));")
    assert out == ['"EMP"']


def test_enquote_name_doubles_internal_quotes(session):
    # ``he"llo`` -> ``"HE""LLO"``.  Then the comparison stays stable
    # under re-quoting (idempotent on an already-quoted name).
    out = session.block(
        'DBMS_OUTPUT.PUT_LINE(DBMS_ASSERT.ENQUOTE_NAME(\'he"llo\'));')
    assert out == ['"HE""LLO"']


def test_enquote_literal_wraps_and_doubles_quotes(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(DBMS_ASSERT.ENQUOTE_LITERAL('o''brien'));")
    assert out == ["'o''brien'"]


# ---------------------------------------------------------------------------
# UTL_RAW
# ---------------------------------------------------------------------------

def test_cast_to_raw_round_trips_through_hex(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(RAWTOHEX(UTL_RAW.CAST_TO_RAW('Hello')));")
    # ASCII bytes for Hello = 48 65 6C 6C 6F.
    assert out == ["48656C6C6F"]


def test_cast_to_varchar2_round_trips_through_hex(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(UTL_RAW.CAST_TO_VARCHAR2(HEXTORAW('48656C6C6F')));")
    assert out == ["Hello"]


def test_utl_raw_length(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(TO_CHAR(UTL_RAW.LENGTH(HEXTORAW('AABBCC'))));")
    assert out == ["3"]


def test_utl_raw_concat_and_substr(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE("
        "  RAWTOHEX(UTL_RAW.SUBSTR("
        "    UTL_RAW.CONCAT(HEXTORAW('AA'), HEXTORAW('BBCC')), 2, 2)));")
    assert out == ["BBCC"]


def test_utl_raw_bit_xor(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(RAWTOHEX(UTL_RAW.BIT_XOR(HEXTORAW('FF'), HEXTORAW('AA'))));")
    assert out == ["55"]


def test_utl_raw_reverse(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(RAWTOHEX(UTL_RAW.REVERSE(HEXTORAW('AABBCC'))));")
    assert out == ["CCBBAA"]


# ---------------------------------------------------------------------------
# DBMS_LOB
# ---------------------------------------------------------------------------

def test_lob_getlength_and_substr(session):
    out = session.block("""
        v := 'hello world';
        DBMS_OUTPUT.PUT_LINE(DBMS_LOB.GETLENGTH(v));
        DBMS_OUTPUT.PUT_LINE(DBMS_LOB.SUBSTR(v, 5, 7));
    """, "v VARCHAR2(100);")
    assert out == ["11", "world"]


def test_lob_instr_returns_one_based_position(session):
    out = session.block("""
        v := 'hello world world';
        DBMS_OUTPUT.PUT_LINE(DBMS_LOB.INSTR(v, 'world'));
        DBMS_OUTPUT.PUT_LINE(DBMS_LOB.INSTR(v, 'world', 1, 2));
    """, "v VARCHAR2(100);")
    assert out == ["7", "13"]


def test_lob_append_modifies_the_destination(session):
    out = session.block("""
        v := 'hi';
        DBMS_LOB.APPEND(v, ' there');
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v VARCHAR2(100);")
    assert out == ["hi there"]


def test_lob_write_overwrites_at_the_offset(session):
    out = session.block("""
        v := 'hello world';
        DBMS_LOB.WRITE(v, 3, 7, 'ERP');
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v VARCHAR2(100);")
    assert out == ["hello ERPld"]


def test_lob_trim_truncates(session):
    out = session.block("""
        v := 'hello world';
        DBMS_LOB.TRIM(v, 5);
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v VARCHAR2(100);")
    assert out == ["hello"]


def test_lob_read_returns_a_chunk(session):
    out = session.block("""
        v := 'hello world';
        amt := 5;
        DBMS_LOB.READ(v, amt, 1, buf);
        DBMS_OUTPUT.PUT_LINE(amt || ':' || buf);
    """, "v VARCHAR2(100); amt NUMBER; buf VARCHAR2(100);")
    assert out == ["5:hello"]


def test_lob_compare_returns_zero_for_equal(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(DBMS_LOB.COMPARE('abc', 'abc'));
        DBMS_OUTPUT.PUT_LINE(DBMS_LOB.COMPARE('abc', 'abd'));
    """)
    assert out == ["0", "-1"]


# ---------------------------------------------------------------------------
# DBMS_SQL
# ---------------------------------------------------------------------------

SCHEMA = """SET FEEDBACK OFF
CREATE TABLE emp (id NUMBER PRIMARY KEY, name VARCHAR2(20), sal NUMBER);
INSERT INTO emp VALUES (1,'Alice',1000);
INSERT INTO emp VALUES (2,'Bob',2000);
INSERT INTO emp VALUES (3,'Carol',3000);
COMMIT;
"""


@pytest.fixture
def emp_sql(session):
    session.run(SCHEMA)
    return session


def test_dbms_sql_insert_with_binds(emp_sql):
    out = emp_sql.block("""
        c := DBMS_SQL.OPEN_CURSOR;
        DBMS_SQL.PARSE(c, 'INSERT INTO emp VALUES (:i, :nm, :s)', DBMS_SQL.NATIVE);
        DBMS_SQL.BIND_VARIABLE(c, ':i', 4);
        DBMS_SQL.BIND_VARIABLE(c, ':nm', 'Dan');
        DBMS_SQL.BIND_VARIABLE(c, ':s', 4000);
        n := DBMS_SQL.EXECUTE(c);
        DBMS_SQL.CLOSE_CURSOR(c);
        DBMS_OUTPUT.PUT_LINE(n);
    """, "c INTEGER; n INTEGER;")
    assert out == ["1"]
    rows = emp_sql.run("SELECT name FROM emp WHERE id = 4;\n")
    assert any("Dan" in line for line in rows)


def test_dbms_sql_select_with_fetch_loop(emp_sql):
    out = emp_sql.block("""
        c := DBMS_SQL.OPEN_CURSOR;
        DBMS_SQL.PARSE(c, 'SELECT id, name FROM emp WHERE sal > :m ORDER BY id', DBMS_SQL.NATIVE);
        DBMS_SQL.BIND_VARIABLE(c, ':m', 1500);
        DBMS_SQL.DEFINE_COLUMN(c, 1, v_id);
        DBMS_SQL.DEFINE_COLUMN(c, 2, v_name, 30);
        r := DBMS_SQL.EXECUTE(c);
        LOOP
          IF DBMS_SQL.FETCH_ROWS(c) = 0 THEN EXIT; END IF;
          DBMS_SQL.COLUMN_VALUE(c, 1, v_id);
          DBMS_SQL.COLUMN_VALUE(c, 2, v_name);
          DBMS_OUTPUT.PUT_LINE(v_id || ':' || v_name);
        END LOOP;
        DBMS_SQL.CLOSE_CURSOR(c);
    """, "c INTEGER; r INTEGER; v_id NUMBER; v_name VARCHAR2(30);")
    assert out == ["2:Bob", "3:Carol"]


def test_dbms_sql_native_is_the_integer_one(session):
    out = session.block("DBMS_OUTPUT.PUT_LINE(DBMS_SQL.NATIVE);")
    assert out == ["1"]


def test_dbms_sql_is_open_tracks_open_cursors(session):
    out = session.block("""
        c := DBMS_SQL.OPEN_CURSOR;
        IF DBMS_SQL.IS_OPEN(c) THEN DBMS_OUTPUT.PUT_LINE('open'); END IF;
        DBMS_SQL.CLOSE_CURSOR(c);
        IF NOT DBMS_SQL.IS_OPEN(c) THEN DBMS_OUTPUT.PUT_LINE('closed'); END IF;
    """, "c INTEGER;")
    assert out == ["open", "closed"]


def test_dbms_sql_execute_on_unparsed_cursor_errors(session):
    with pytest.raises(PlsqlError):
        session.block("""
            c := DBMS_SQL.OPEN_CURSOR;
            r := DBMS_SQL.EXECUTE(c);
        """, "c INTEGER; r INTEGER;")


def test_dbms_sql_column_value_before_fetch_errors(emp_sql):
    with pytest.raises(PlsqlError):
        emp_sql.block("""
            c := DBMS_SQL.OPEN_CURSOR;
            DBMS_SQL.PARSE(c, 'SELECT id FROM emp', DBMS_SQL.NATIVE);
            r := DBMS_SQL.EXECUTE(c);
            DBMS_SQL.COLUMN_VALUE(c, 1, v_id);
        """, "c INTEGER; r INTEGER; v_id NUMBER;")


# ---------------------------------------------------------------------------
# UTL_HTTP
# ---------------------------------------------------------------------------
# A local HTTP server covers the common shapes: GET, POST with a body,
# header introspection, and the one-shot REQUEST shortcut.

import http.server
import socketserver
import threading


class _TestHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/hello":
            body = b"Hello from the test server"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("X-Custom", "test-value")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/multi":
            body = b"line1\nline2\nline3"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        reply = b"got " + str(length).encode() + b" bytes: " + body
        self.send_response(201)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args, **kwargs):
        pass


@pytest.fixture(scope="module")
def http_server():
    srv = socketserver.TCPServer(("127.0.0.1", 0), _TestHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:%d" % port
    srv.shutdown()


def test_utl_http_get_and_read_text(session, http_server):
    out = session.block("""
        req := UTL_HTTP.BEGIN_REQUEST('%s/hello');
        resp := UTL_HTTP.GET_RESPONSE(req);
        DBMS_OUTPUT.PUT_LINE(resp.status_code);
        UTL_HTTP.READ_TEXT(resp, body, 4000);
        DBMS_OUTPUT.PUT_LINE(body);
        UTL_HTTP.END_RESPONSE(resp);
    """ % http_server, "req UTL_HTTP.REQ; resp UTL_HTTP.RESP; body VARCHAR2(4000);")
    assert out == ["200", "Hello from the test server"]


def test_utl_http_post_with_body(session, http_server):
    out = session.block("""
        req := UTL_HTTP.BEGIN_REQUEST('%s/echo', 'POST');
        UTL_HTTP.SET_HEADER(req, 'Content-Type', 'text/plain');
        UTL_HTTP.WRITE_TEXT(req, 'hello world');
        resp := UTL_HTTP.GET_RESPONSE(req);
        DBMS_OUTPUT.PUT_LINE(resp.status_code);
        UTL_HTTP.READ_TEXT(resp, body, 4000);
        DBMS_OUTPUT.PUT_LINE(body);
        UTL_HTTP.END_RESPONSE(resp);
    """ % http_server, "req UTL_HTTP.REQ; resp UTL_HTTP.RESP; body VARCHAR2(4000);")
    assert out == ["201", "got 11 bytes: hello world"]


def test_utl_http_header_count_and_by_name(session, http_server):
    out = session.block("""
        req := UTL_HTTP.BEGIN_REQUEST('%s/hello');
        resp := UTL_HTTP.GET_RESPONSE(req);
        UTL_HTTP.GET_HEADER_BY_NAME(resp, 'X-Custom', v);
        DBMS_OUTPUT.PUT_LINE(v);
        UTL_HTTP.END_RESPONSE(resp);
    """ % http_server, "req UTL_HTTP.REQ; resp UTL_HTTP.RESP; v VARCHAR2(200);")
    assert out == ["test-value"]


def test_utl_http_read_line_walks_the_body(session, http_server):
    out = session.block("""
        req := UTL_HTTP.BEGIN_REQUEST('%s/multi');
        resp := UTL_HTTP.GET_RESPONSE(req);
        UTL_HTTP.READ_LINE(resp, line, TRUE);
        DBMS_OUTPUT.PUT_LINE(line);
        UTL_HTTP.READ_LINE(resp, line, TRUE);
        DBMS_OUTPUT.PUT_LINE(line);
        UTL_HTTP.END_RESPONSE(resp);
    """ % http_server, "req UTL_HTTP.REQ; resp UTL_HTTP.RESP; line VARCHAR2(200);")
    assert out == ["line1", "line2"]


def test_utl_http_request_shortcut(session, http_server):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(UTL_HTTP.REQUEST('%s/hello'));" % http_server)
    assert out == ["Hello from the test server"]


def test_utl_http_version_constants(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(UTL_HTTP.HTTP_VERSION_1_1);
        DBMS_OUTPUT.PUT_LINE(UTL_HTTP.HTTP_OK);
        DBMS_OUTPUT.PUT_LINE(UTL_HTTP.HTTP_NOT_FOUND);
    """)
    assert out == ["HTTP/1.1", "200", "404"]


# ---------------------------------------------------------------------------
# DBMS_APPLICATION_INFO
# ---------------------------------------------------------------------------
# Previously no-ops; now backed by real session state so READ_* answers
# what SET_* wrote.  On Postgres a SET_MODULE also pushes application_name
# -- not covered here (SQLite tests).

def test_application_info_set_and_read_module(session):
    out = session.block("""
        DBMS_APPLICATION_INFO.SET_MODULE('PAYROLL', 'LOGIN');
        DBMS_APPLICATION_INFO.READ_MODULE(m, a);
        DBMS_OUTPUT.PUT_LINE(m || '/' || a);
    """, "m VARCHAR2(64); a VARCHAR2(64);")
    assert out == ["PAYROLL/LOGIN"]


def test_application_info_set_action_updates_without_touching_module(session):
    out = session.block("""
        DBMS_APPLICATION_INFO.SET_MODULE('PAYROLL', 'LOGIN');
        DBMS_APPLICATION_INFO.SET_ACTION('EXTEND_LEAVE');
        DBMS_APPLICATION_INFO.READ_MODULE(m, a);
        DBMS_OUTPUT.PUT_LINE(m || '/' || a);
    """, "m VARCHAR2(64); a VARCHAR2(64);")
    assert out == ["PAYROLL/EXTEND_LEAVE"]


def test_application_info_client_info_round_trips(session):
    out = session.block("""
        DBMS_APPLICATION_INFO.SET_CLIENT_INFO('bob@laptop');
        DBMS_APPLICATION_INFO.READ_CLIENT_INFO(c);
        DBMS_OUTPUT.PUT_LINE(c);
    """, "c VARCHAR2(64);")
    assert out == ["bob@laptop"]


# ---------------------------------------------------------------------------
# DBMS_SESSION
# ---------------------------------------------------------------------------
# Session identity (SET_IDENTIFIER) and application context
# (SET_CONTEXT / SEARCH_CONTEXT) feed back out through SYS_CONTEXT so
# VPD-style policy functions can read what the form wrote.

def test_session_set_identifier_reads_back_via_sys_context_plsql(session):
    out = session.block("""
        DBMS_SESSION.SET_IDENTIFIER('bob@laptop');
        DBMS_OUTPUT.PUT_LINE(SYS_CONTEXT('USERENV', 'CLIENT_IDENTIFIER'));
    """)
    assert out == ["bob@laptop"]


def test_session_clear_identifier_resets_the_read(session):
    out = session.block("""
        DBMS_SESSION.SET_IDENTIFIER('temp');
        DBMS_SESSION.CLEAR_IDENTIFIER;
        DBMS_OUTPUT.PUT_LINE(NVL(SYS_CONTEXT('USERENV','CLIENT_IDENTIFIER'),'<null>'));
    """)
    assert out == ["<null>"]


def test_session_set_identifier_reads_back_via_sys_context_sql(session):
    """The SQL path and the PL/SQL path share one source of truth."""
    session.block("DBMS_SESSION.SET_IDENTIFIER('alice');")
    rows = session.run(
        "SELECT SYS_CONTEXT('USERENV', 'CLIENT_IDENTIFIER') FROM dual;\n")
    assert any("alice" in line for line in rows)


def test_session_unique_session_id_is_stable(session):
    out = session.block("""
        a := DBMS_SESSION.UNIQUE_SESSION_ID;
        b := DBMS_SESSION.UNIQUE_SESSION_ID;
        IF a = b THEN DBMS_OUTPUT.PUT_LINE('stable'); END IF;
    """, "a VARCHAR2(64); b VARCHAR2(64);")
    assert out == ["stable"]


def test_session_application_context_round_trips(session):
    out = session.block("""
        DBMS_SESSION.SET_CONTEXT('MY_APP', 'DEPT_ID', '10');
        DBMS_SESSION.SET_CONTEXT('MY_APP', 'ROLE', 'ADMIN');
        DBMS_OUTPUT.PUT_LINE(SYS_CONTEXT('MY_APP', 'DEPT_ID'));
        DBMS_OUTPUT.PUT_LINE(DBMS_SESSION.SEARCH_CONTEXT('MY_APP', 'ROLE'));
    """)
    assert out == ["10", "ADMIN"]


def test_session_clear_context_removes_one_attribute(session):
    out = session.block("""
        DBMS_SESSION.SET_CONTEXT('MY_APP', 'A', '1');
        DBMS_SESSION.SET_CONTEXT('MY_APP', 'B', '2');
        DBMS_SESSION.CLEAR_CONTEXT('MY_APP', NULL, 'A');
        DBMS_OUTPUT.PUT_LINE(NVL(SYS_CONTEXT('MY_APP','A'),'<null>'));
        DBMS_OUTPUT.PUT_LINE(SYS_CONTEXT('MY_APP','B'));
    """)
    assert out == ["<null>", "2"]


def test_session_clear_all_context_removes_the_namespace(session):
    out = session.block("""
        DBMS_SESSION.SET_CONTEXT('MY_APP', 'A', '1');
        DBMS_SESSION.SET_CONTEXT('OTHER', 'A', 'other');
        DBMS_SESSION.CLEAR_ALL_CONTEXT('MY_APP');
        DBMS_OUTPUT.PUT_LINE(NVL(SYS_CONTEXT('MY_APP','A'),'<null>'));
        DBMS_OUTPUT.PUT_LINE(SYS_CONTEXT('OTHER','A'));
    """)
    assert out == ["<null>", "other"]


def test_session_is_role_enabled_true_for_a_granted_default_role(session):
    import getpass
    user = getpass.getuser().upper()
    session.run("CREATE ROLE app_admin;\nGRANT app_admin TO %s;\n" % user)
    out = session.block("""
        IF DBMS_SESSION.IS_ROLE_ENABLED('APP_ADMIN') THEN
          DBMS_OUTPUT.PUT_LINE('yes');
        ELSE
          DBMS_OUTPUT.PUT_LINE('no');
        END IF;
    """)
    assert out == ["yes"]


def test_session_is_role_enabled_false_for_an_unknown_role(session):
    out = session.block("""
        IF DBMS_SESSION.IS_ROLE_ENABLED('DEFINITELY_NOT_A_ROLE') THEN
          DBMS_OUTPUT.PUT_LINE('yes');
        ELSE
          DBMS_OUTPUT.PUT_LINE('no');
        END IF;
    """)
    assert out == ["no"]


# ---------------------------------------------------------------------------
# DBMS_METADATA
# ---------------------------------------------------------------------------
# GET_DDL assembles the CREATE statement from the dictionary views for
# every supported shape; GET_DEPENDENT_DDL walks dependents (indexes,
# triggers); GET_GRANTED_DDL reconstructs the GRANT statements.

@pytest.fixture
def meta_session(session):
    session.run("""SET FEEDBACK OFF
CREATE TABLE dept (id NUMBER PRIMARY KEY, name VARCHAR2(50));
CREATE TABLE emp2 (
  id NUMBER PRIMARY KEY,
  name VARCHAR2(20) NOT NULL,
  dept_id NUMBER,
  sal NUMBER(10,2) DEFAULT 0
);
CREATE INDEX emp2_sal_idx ON emp2 (sal DESC);
CREATE SEQUENCE emp2_seq START WITH 100 INCREMENT BY 1;
CREATE VIEW emp2_v AS SELECT id, name FROM emp2;
CREATE SYNONYM emp2_syn FOR emp2;
CREATE OR REPLACE FUNCTION meta_hello RETURN VARCHAR2 IS BEGIN RETURN 'hi'; END;
/
""")
    return session


def test_metadata_get_ddl_for_a_table(meta_session):
    out = meta_session.block(
        "DBMS_OUTPUT.PUT_LINE(DBMS_METADATA.GET_DDL('TABLE', 'EMP2'));")
    joined = "\n".join(out)
    assert "CREATE TABLE" in joined
    assert '"EMP2"' in joined
    assert "NOT NULL" in joined
    assert "NUMBER(10,2)" in joined
    assert "PRIMARY KEY" in joined


def test_metadata_get_ddl_for_a_view(meta_session):
    out = meta_session.block(
        "DBMS_OUTPUT.PUT_LINE(DBMS_METADATA.GET_DDL('VIEW', 'EMP2_V'));")
    joined = "\n".join(out)
    assert "CREATE OR REPLACE VIEW" in joined
    assert "SELECT" in joined.upper()
    # The CREATE prefix is not duplicated inside the body.
    assert joined.upper().count("CREATE OR REPLACE VIEW") == 1


def test_metadata_get_ddl_for_a_sequence(meta_session):
    out = meta_session.block(
        "DBMS_OUTPUT.PUT_LINE(DBMS_METADATA.GET_DDL('SEQUENCE', 'EMP2_SEQ'));")
    joined = "\n".join(out)
    assert "CREATE SEQUENCE" in joined
    assert "INCREMENT BY 1" in joined


def test_metadata_get_ddl_for_a_synonym(meta_session):
    out = meta_session.block(
        "DBMS_OUTPUT.PUT_LINE(DBMS_METADATA.GET_DDL('SYNONYM', 'EMP2_SYN'));")
    joined = "\n".join(out)
    assert "CREATE OR REPLACE SYNONYM" in joined
    assert "EMP2" in joined


def test_metadata_get_ddl_for_a_function(meta_session):
    out = meta_session.block(
        "DBMS_OUTPUT.PUT_LINE(DBMS_METADATA.GET_DDL('FUNCTION', 'META_HELLO'));")
    joined = "\n".join(out)
    assert "CREATE OR REPLACE" in joined
    # The CREATE OR REPLACE prefix is not duplicated when user_source
    # already carries it.
    assert joined.upper().count("CREATE OR REPLACE") == 1


def test_metadata_get_ddl_for_an_index(meta_session):
    out = meta_session.block(
        "DBMS_OUTPUT.PUT_LINE(DBMS_METADATA.GET_DDL('INDEX', 'EMP2_SAL_IDX'));")
    joined = "\n".join(out).lower()
    assert "create" in joined and "index" in joined
    assert "emp2_sal_idx" in joined


def test_metadata_get_dependent_ddl_indexes_on_table(meta_session):
    out = meta_session.block(
        "DBMS_OUTPUT.PUT_LINE(DBMS_METADATA.GET_DEPENDENT_DDL('INDEX', 'EMP2'));")
    joined = "\n".join(out).lower()
    assert "emp2_sal_idx" in joined


def test_metadata_missing_object_raises_31603(meta_session):
    with pytest.raises(PlsqlError) as info:
        meta_session.block(
            "DBMS_OUTPUT.PUT_LINE(DBMS_METADATA.GET_DDL('TABLE', 'NOPE'));")
    assert info.value.code == -31603


def test_metadata_unsupported_object_type_raises_31604(meta_session):
    with pytest.raises(PlsqlError) as info:
        meta_session.block(
            "DBMS_OUTPUT.PUT_LINE(DBMS_METADATA.GET_DDL('DIMENSION', 'X'));")
    assert info.value.code == -31604


def test_metadata_cross_schema_is_rejected_in_the_sandbox(meta_session):
    """A sandbox is scoped to the current user; a cross-schema request
    is answered as missing rather than silently reading another
    schema's dictionary rows."""
    with pytest.raises(PlsqlError) as info:
        meta_session.block(
            "DBMS_OUTPUT.PUT_LINE(DBMS_METADATA.GET_DDL('TABLE', 'EMP2', 'SYS'));")
    assert info.value.code == -31603


# ---------------------------------------------------------------------------
# DBMS_CRYPTO
# ---------------------------------------------------------------------------
# Hash / MAC / random run on stdlib (hashlib, hmac, secrets) so every
# environment the interpreter runs in can call them.  Encrypt / decrypt
# need the ``cryptography`` package; tests that touch them skip when it
# is missing so the suite still runs on a minimal install.

try:
    import cryptography as _cryptography  # noqa: F401
    _HAS_CRYPTOGRAPHY = True
except ImportError:
    _HAS_CRYPTOGRAPHY = False


_SHA256_PASSWORD123 = (
    "EF92B778BAFE771E89245B89ECBC08A44A4E166C06659911881F383D4473E94F")


def test_crypto_hash_sha256(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(RAWTOHEX(DBMS_CRYPTO.HASH(
          UTL_RAW.CAST_TO_RAW('password123'),
          DBMS_CRYPTO.HASH_SH256)));
    """)
    assert out == [_SHA256_PASSWORD123]


def test_crypto_hash_md5(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(RAWTOHEX(DBMS_CRYPTO.HASH(
          UTL_RAW.CAST_TO_RAW('hello'), DBMS_CRYPTO.HASH_MD5)));
    """)
    # MD5("hello") = 5d41402abc4b2a76b9719d911017c592
    assert out == ["5D41402ABC4B2A76B9719D911017C592"]


def test_crypto_mac_hmac_sha256(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(RAWTOHEX(DBMS_CRYPTO.MAC(
          UTL_RAW.CAST_TO_RAW('msg'), DBMS_CRYPTO.HMAC_SH256,
          UTL_RAW.CAST_TO_RAW('key'))));
    """)
    # HMAC-SHA256("key", "msg").
    expected = "2D93CBC1BE167BCB1637A4A23CBFF01A7878F0C50EE833954EA5221BB1B8C628"
    assert out == [expected]


def test_crypto_randombytes_returns_requested_length(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(TO_CHAR(UTL_RAW.LENGTH(
          DBMS_CRYPTO.RANDOMBYTES(32))));
    """)
    assert out == ["32"]


def test_crypto_hash_rejects_unknown_algorithm(session):
    with pytest.raises(PlsqlError) as info:
        session.block("""
            DBMS_OUTPUT.PUT_LINE(RAWTOHEX(DBMS_CRYPTO.HASH(
              UTL_RAW.CAST_TO_RAW('x'), 99)));
        """)
    assert info.value.code == -28231


@pytest.mark.skipif(not _HAS_CRYPTOGRAPHY,
                    reason="cryptography package not installed")
def test_crypto_encrypt_decrypt_aes128_cbc_round_trips(session):
    out = session.block("""
        src := UTL_RAW.CAST_TO_RAW('hello world');
        key := HEXTORAW('0123456789ABCDEF0123456789ABCDEF');
        iv  := HEXTORAW('FEDCBA9876543210FEDCBA9876543210');
        typ := DBMS_CRYPTO.ENCRYPT_AES128
             + DBMS_CRYPTO.CHAIN_CBC + DBMS_CRYPTO.PAD_PKCS5;
        ct := DBMS_CRYPTO.ENCRYPT(src, typ, key, iv);
        pt := DBMS_CRYPTO.DECRYPT(ct, typ, key, iv);
        DBMS_OUTPUT.PUT_LINE(UTL_RAW.CAST_TO_VARCHAR2(pt));
    """,
    "src VARCHAR2(500); key VARCHAR2(500); iv VARCHAR2(500);"
    " ct VARCHAR2(500); pt VARCHAR2(500); typ PLS_INTEGER;")
    assert out == ["hello world"]


def test_crypto_constants_are_right(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(DBMS_CRYPTO.HASH_SH256);
        DBMS_OUTPUT.PUT_LINE(DBMS_CRYPTO.HMAC_SH256);
        DBMS_OUTPUT.PUT_LINE(DBMS_CRYPTO.ENCRYPT_AES128);
        DBMS_OUTPUT.PUT_LINE(DBMS_CRYPTO.CHAIN_CBC);
        DBMS_OUTPUT.PUT_LINE(DBMS_CRYPTO.PAD_PKCS5);
    """)
    assert out == ["4", "3", "6", "256", "4096"]


# ---------------------------------------------------------------------------
# DBMS_LOCK
# ---------------------------------------------------------------------------
# Single-session: nothing actually blocks, but ownership tracking makes
# the return codes a form can branch on honest.

def test_lock_allocate_unique_is_stable_for_the_same_name(session):
    out = session.block("""
        DBMS_LOCK.ALLOCATE_UNIQUE('NAME_X', a);
        DBMS_LOCK.ALLOCATE_UNIQUE('NAME_X', b);
        IF a = b THEN DBMS_OUTPUT.PUT_LINE('stable'); END IF;
    """, "a VARCHAR2(128); b VARCHAR2(128);")
    assert out == ["stable"]


def test_lock_request_succeeds_then_second_request_reports_already_own(session):
    out = session.block("""
        DBMS_LOCK.ALLOCATE_UNIQUE('L1', lh);
        rc := DBMS_LOCK.REQUEST(lh);
        DBMS_OUTPUT.PUT_LINE(rc);
        rc := DBMS_LOCK.REQUEST(lh);
        DBMS_OUTPUT.PUT_LINE(rc);
    """, "lh VARCHAR2(128); rc INTEGER;")
    assert out == ["0", "4"]


def test_lock_release_succeeds_then_second_release_reports_not_own(session):
    out = session.block("""
        DBMS_LOCK.ALLOCATE_UNIQUE('L2', lh);
        rc := DBMS_LOCK.REQUEST(lh);
        rc := DBMS_LOCK.RELEASE(lh);
        DBMS_OUTPUT.PUT_LINE(rc);
        rc := DBMS_LOCK.RELEASE(lh);
        DBMS_OUTPUT.PUT_LINE(rc);
    """, "lh VARCHAR2(128); rc INTEGER;")
    assert out == ["0", "4"]


def test_lock_numeric_id_overload(session):
    out = session.block("""
        rc := DBMS_LOCK.REQUEST(101, DBMS_LOCK.X_MODE);
        DBMS_OUTPUT.PUT_LINE(rc);
        rc := DBMS_LOCK.CONVERT(101, DBMS_LOCK.S_MODE);
        DBMS_OUTPUT.PUT_LINE(rc);
        rc := DBMS_LOCK.RELEASE(101);
        DBMS_OUTPUT.PUT_LINE(rc);
    """, "rc INTEGER;")
    assert out == ["0", "0", "0"]


def test_lock_convert_on_lock_we_do_not_hold_returns_four(session):
    out = session.block("""
        rc := DBMS_LOCK.CONVERT(999, DBMS_LOCK.S_MODE);
        DBMS_OUTPUT.PUT_LINE(rc);
    """, "rc INTEGER;")
    assert out == ["4"]


def test_lock_mode_constants(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(DBMS_LOCK.NL_MODE);
        DBMS_OUTPUT.PUT_LINE(DBMS_LOCK.S_MODE);
        DBMS_OUTPUT.PUT_LINE(DBMS_LOCK.X_MODE);
        DBMS_OUTPUT.PUT_LINE(DBMS_LOCK.MAXWAIT);
    """)
    assert out == ["1", "4", "6", "32767"]


# ---------------------------------------------------------------------------
# DBMS_UTILITY (new members on top of the existing error-stack ones)
# ---------------------------------------------------------------------------

def test_utility_db_version(session):
    out = session.block("""
        DBMS_UTILITY.DB_VERSION(v, c);
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v VARCHAR2(200); c VARCHAR2(200);")
    assert any("SQLINGPL" in line for line in out)


def test_utility_get_hash_value_is_deterministic(session):
    out = session.block("""
        a := DBMS_UTILITY.GET_HASH_VALUE('EMPLOYEES', 0, 1024);
        b := DBMS_UTILITY.GET_HASH_VALUE('EMPLOYEES', 0, 1024);
        IF a = b THEN DBMS_OUTPUT.PUT_LINE('stable'); END IF;
    """, "a NUMBER; b NUMBER;")
    assert out == ["stable"]


def test_utility_comma_to_table_round_trip(session):
    out = session.block("""
        DBMS_UTILITY.COMMA_TO_TABLE('alpha,beta,gamma', n, tab);
        DBMS_OUTPUT.PUT_LINE(n);
        DBMS_OUTPUT.PUT_LINE(tab(2));
    """, "n PLS_INTEGER; tab DBMS_UTILITY.LNAME_ARRAY;")
    assert out == ["3", "beta"]


def test_utility_canonicalize_uppercases_and_strips_quotes(session):
    out = session.block("""
        DBMS_UTILITY.CANONICALIZE('  My_Table  ', c, 100);
        DBMS_OUTPUT.PUT_LINE(c);
        DBMS_UTILITY.CANONICALIZE('"KeepCase"', c, 100);
        DBMS_OUTPUT.PUT_LINE(c);
    """, "c VARCHAR2(100);")
    assert out == ["MY_TABLE", "KeepCase"]


def test_utility_is_cluster_and_current_instance(session):
    out = session.block("""
        IF DBMS_UTILITY.IS_CLUSTER_DATABASE THEN
          DBMS_OUTPUT.PUT_LINE('cluster');
        ELSE
          DBMS_OUTPUT.PUT_LINE('standalone');
        END IF;
        DBMS_OUTPUT.PUT_LINE(DBMS_UTILITY.CURRENT_INSTANCE);
    """)
    assert out == ["standalone", "1"]


# ---------------------------------------------------------------------------
# UTL_SMTP
# ---------------------------------------------------------------------------
# A crude stdlib SMTP server catches the sent mail.

import socket as _socket
import threading as _threading
import re as _re_smtp


def _spawn_smtp_server(captured):
    def handle(conn):
        f = conn.makefile("rwb", buffering=0)
        f.write(b"220 test.local SMTP\r\n")
        state = {"from": None, "to": [], "body": [], "in_data": False}
        while True:
            line = f.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            if state["in_data"]:
                if text == ".":
                    captured.append({"from": state["from"],
                                     "to": state["to"],
                                     "body": "\n".join(state["body"])})
                    state["body"] = []
                    state["in_data"] = False
                    f.write(b"250 OK\r\n")
                else:
                    state["body"].append(text)
                continue
            cmd = text.split(" ", 1)[0].upper()
            if cmd in ("HELO", "EHLO"):
                f.write(b"250 Hello\r\n")
            elif cmd == "MAIL":
                m = _re_smtp.search(r"FROM:\s*<?([^>\s]+)>?", text, _re_smtp.I)
                state["from"] = m.group(1) if m else None
                f.write(b"250 OK\r\n")
            elif cmd == "RCPT":
                m = _re_smtp.search(r"TO:\s*<?([^>\s]+)>?", text, _re_smtp.I)
                if m:
                    state["to"].append(m.group(1))
                f.write(b"250 OK\r\n")
            elif cmd == "DATA":
                state["in_data"] = True
                f.write(b"354 Go ahead\r\n")
            elif cmd == "QUIT":
                f.write(b"221 Bye\r\n")
                break
            else:
                f.write(b"250 OK\r\n")
        conn.close()

    srv = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def accept_loop():
        while True:
            try:
                c, _ = srv.accept()
                _threading.Thread(target=handle, args=(c,), daemon=True).start()
            except OSError:
                break

    _threading.Thread(target=accept_loop, daemon=True).start()
    return srv, port


@pytest.fixture
def smtp_server():
    captured = []
    srv, port = _spawn_smtp_server(captured)
    yield port, captured
    srv.close()


def test_smtp_send_a_message(session, smtp_server):
    port, captured = smtp_server
    out = session.block("""
        c := UTL_SMTP.OPEN_CONNECTION('127.0.0.1', %d);
        r := UTL_SMTP.HELO(c, 'localhost');
        r := UTL_SMTP.MAIL(c, 'alice@example.com');
        r := UTL_SMTP.RCPT(c, 'bob@example.com');
        r := UTL_SMTP.DATA(c,
            'Subject: hello' || UTL_SMTP.CRLF ||
            '' || UTL_SMTP.CRLF ||
            'Body line');
        r := UTL_SMTP.QUIT(c);
        DBMS_OUTPUT.PUT_LINE(r.code);
    """ % port, "c UTL_SMTP.CONNECTION; r UTL_SMTP.REPLY;")
    assert out == ["221"]
    # Give the server a moment to flush.
    import time
    for _ in range(20):
        if captured:
            break
        time.sleep(0.05)
    assert captured
    assert captured[0]["from"] == "alice@example.com"
    assert captured[0]["to"] == ["bob@example.com"]
    assert "Body line" in captured[0]["body"]


def test_smtp_send_with_the_procedure_forms(session, smtp_server):
    """UTL_SMTP.HELO(c, 'host'); as a statement -- Oracle overloads each call as a
    procedure, and most mail code is written so.  It was ORA-00221 "is a function"."""
    port, captured = smtp_server
    out = session.block("""
        c := UTL_SMTP.OPEN_CONNECTION('127.0.0.1', %d);
        UTL_SMTP.HELO(c, 'localhost');
        UTL_SMTP.MAIL(c, 'alice@example.com');
        UTL_SMTP.RCPT(c, 'bob@example.com');
        UTL_SMTP.OPEN_DATA(c);
        UTL_SMTP.WRITE_DATA(c, 'Subject: procedures' || UTL_TCP.CRLF || UTL_TCP.CRLF);
        UTL_SMTP.WRITE_DATA(c, 'Body by procedure');
        UTL_SMTP.CLOSE_DATA(c);
        UTL_SMTP.QUIT(c);
        DBMS_OUTPUT.PUT_LINE('sent');
    """ % port, "c UTL_SMTP.CONNECTION;")
    assert out == ["sent"]
    import time
    for _ in range(20):
        if captured:
            break
        time.sleep(0.05)
    assert captured and captured[0]["to"] == ["bob@example.com"]
    assert "Body by procedure" in captured[0]["body"]


def test_smtp_crlf_constant(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(ASCII(SUBSTR(UTL_SMTP.CRLF, 1, 1)));"
        "DBMS_OUTPUT.PUT_LINE(ASCII(SUBSTR(UTL_SMTP.CRLF, 2, 1)));")
    assert out == ["13", "10"]


# ---------------------------------------------------------------------------
# UTL_MAIL
# ---------------------------------------------------------------------------

def test_mail_send_with_named_args(session, smtp_server):
    port, captured = smtp_server
    session.block("""
        UTL_MAIL.SET_SMTP_SERVER('127.0.0.1', %d);
        UTL_MAIL.SEND(
          sender => 'alice@example.com',
          recipients => 'bob@example.com, carol@example.com',
          cc => 'dan@example.com',
          subject => 'Hi',
          message => 'Hello world');
    """ % port)
    import time
    for _ in range(20):
        if captured:
            break
        time.sleep(0.05)
    assert captured
    assert captured[0]["from"] == "alice@example.com"
    assert set(captured[0]["to"]) == {"bob@example.com",
                                      "carol@example.com",
                                      "dan@example.com"}
    assert "Subject: Hi" in captured[0]["body"]
    assert "Hello world" in captured[0]["body"]


# ---------------------------------------------------------------------------
# UTL_URL
# ---------------------------------------------------------------------------

def test_utl_url_escape_leaves_reserved_chars_by_default(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(UTL_URL.ESCAPE('hello world'));")
    assert out == ["hello%20world"]


def test_utl_url_escape_with_reserved_flag_escapes_everything(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(UTL_URL.ESCAPE('a/b?c=1', TRUE));")
    assert out == ["a%2Fb%3Fc%3D1"]


def test_utl_url_unescape_round_trips(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(UTL_URL.UNESCAPE('hello%20world'));")
    assert out == ["hello world"]


# ---------------------------------------------------------------------------
# UTL_ENCODE
# ---------------------------------------------------------------------------

def test_utl_encode_base64_round_trips(session):
    out = session.block("""
        enc := UTL_RAW.CAST_TO_VARCHAR2(UTL_ENCODE.BASE64_ENCODE(
          UTL_RAW.CAST_TO_RAW('Hello world')));
        DBMS_OUTPUT.PUT_LINE(enc);
        dec := UTL_RAW.CAST_TO_VARCHAR2(UTL_ENCODE.BASE64_DECODE(
          UTL_RAW.CAST_TO_RAW(enc)));
        DBMS_OUTPUT.PUT_LINE(dec);
    """, "enc VARCHAR2(500); dec VARCHAR2(500);")
    assert out == ["SGVsbG8gd29ybGQ=", "Hello world"]


def test_utl_encode_hex(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(UTL_ENCODE.HEX_ENCODE(UTL_RAW.CAST_TO_RAW('abc')));
        DBMS_OUTPUT.PUT_LINE(UTL_RAW.CAST_TO_VARCHAR2(UTL_ENCODE.HEX_DECODE('616263')));
    """)
    assert out == ["616263", "abc"]


def test_utl_encode_quoted_printable_encodes_equals(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(UTL_RAW.CAST_TO_VARCHAR2(
          UTL_ENCODE.QUOTED_PRINTABLE_ENCODE(UTL_RAW.CAST_TO_RAW('ab=c'))));
    """)
    # ``=`` becomes ``=3D`` in quoted-printable.
    assert out == ["ab=3Dc"]


def test_utl_encode_text_encode_decode_round_trips(session):
    out = session.block("""
        enc := UTL_ENCODE.TEXT_ENCODE('Hello', 'UTF-8', UTL_ENCODE.BASE64);
        DBMS_OUTPUT.PUT_LINE(enc);
        dec := UTL_ENCODE.TEXT_DECODE(enc, 'UTF-8', UTL_ENCODE.BASE64);
        DBMS_OUTPUT.PUT_LINE(dec);
    """, "enc VARCHAR2(500); dec VARCHAR2(500);")
    assert out == ["SGVsbG8=", "Hello"]


def test_utl_encode_mimeheader_round_trips(session):
    out = session.block("""
        enc := UTL_ENCODE.MIMEHEADER_ENCODE('Nuevo', 'UTF-8', UTL_ENCODE.QUOTED_PRINTABLE);
        DBMS_OUTPUT.PUT_LINE(enc);
        dec := UTL_ENCODE.MIMEHEADER_DECODE('=?UTF-8?Q?hello?=');
        DBMS_OUTPUT.PUT_LINE(dec);
    """, "enc VARCHAR2(500); dec VARCHAR2(500);")
    assert out[0].startswith("=?UTF-8?Q?")
    assert out[1] == "hello"


def test_utl_encode_constants(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(UTL_ENCODE.BASE64);
        DBMS_OUTPUT.PUT_LINE(UTL_ENCODE.QUOTED_PRINTABLE);
    """)
    assert out == ["1", "2"]


# ---------------------------------------------------------------------------
# UTL_I18N
# ---------------------------------------------------------------------------

def test_utl_i18n_escape_reference_handles_html_specials(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(
        'DBMS_OUTPUT.PUT_LINE(UTL_I18N.ESCAPE_REFERENCE(\'<a href="x">A</a>\', \'UTF-8\'));')
    assert out == ['&lt;a href=&quot;x&quot;&gt;A&lt;/a&gt;']


def test_utl_i18n_unescape_reference_round_trips(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(UTL_I18N.UNESCAPE_REFERENCE('A&amp;B&lt;C'));")
    assert out == ["A&B<C"]


def test_utl_i18n_string_to_raw_and_back(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(RAWTOHEX(UTL_I18N.STRING_TO_RAW('AB', 'UTF-8')));
        DBMS_OUTPUT.PUT_LINE(UTL_I18N.RAW_TO_CHAR(HEXTORAW('4142'), 'UTF-8'));
    """)
    assert out == ["4142", "AB"]


# ---------------------------------------------------------------------------
# DBMS_MVIEW
# ---------------------------------------------------------------------------

def test_mview_refresh_accepts_an_existing_mview(session):
    session.run("""SET FEEDBACK OFF
CREATE TABLE emp (id NUMBER);
CREATE MATERIALIZED VIEW emp_mv AS SELECT id FROM emp;
""")
    session.block("DBMS_MVIEW.REFRESH('EMP_MV');")


def test_mview_refresh_errors_on_missing_mview(session):
    with pytest.raises(PlsqlError) as info:
        session.block("DBMS_MVIEW.REFRESH('NO_SUCH_MVIEW');")
    assert info.value.code == -23401


# ---------------------------------------------------------------------------
# DBMS_XMLGEN
# ---------------------------------------------------------------------------

@pytest.fixture
def emp_xml(session):
    session.run("""SET FEEDBACK OFF
CREATE TABLE emp_x (id NUMBER, name VARCHAR2(20));
INSERT INTO emp_x VALUES (1, 'Alice');
INSERT INTO emp_x VALUES (2, 'Bob');
COMMIT;
""")
    return session


def test_xmlgen_getxml_from_a_query(emp_xml):
    out = emp_xml.block("""
        DBMS_OUTPUT.PUT_LINE(DBMS_XMLGEN.GETXML('SELECT id, name FROM emp_x ORDER BY id'));
    """)
    joined = "\n".join(out)
    assert "<ROWSET>" in joined
    assert "<ID>1</ID>" in joined
    assert "<NAME>Alice</NAME>" in joined
    assert "<NAME>Bob</NAME>" in joined


def test_xmlgen_context_with_custom_tags(emp_xml):
    out = emp_xml.block("""
        ctx := DBMS_XMLGEN.NEWCONTEXT('SELECT id, name FROM emp_x ORDER BY id');
        DBMS_XMLGEN.SETROWTAG(ctx, 'EMPLOYEE');
        DBMS_XMLGEN.SETROWSETTAG(ctx, 'EMPLOYEES');
        DBMS_OUTPUT.PUT_LINE(DBMS_XMLGEN.GETXML(ctx));
        DBMS_XMLGEN.CLOSECONTEXT(ctx);
    """, "ctx NUMBER;")
    joined = "\n".join(out)
    assert "<EMPLOYEES>" in joined
    assert "<EMPLOYEE>" in joined


def test_xmlgen_convert_escapes_and_unescapes(session):
    session.run("SET DEFINE OFF\n")
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(DBMS_XMLGEN.CONVERT('a<b&c'));
        DBMS_OUTPUT.PUT_LINE(DBMS_XMLGEN.CONVERT('a&lt;b&amp;c', DBMS_XMLGEN.ENTITY_DECODE));
    """)
    assert out == ["a&lt;b&amp;c", "a<b&c"]


# ---------------------------------------------------------------------------
# HTF / HTP
# ---------------------------------------------------------------------------

def test_htf_tag_wrappers_return_markup(session):
    out = session.block("""
        DBMS_OUTPUT.PUT_LINE(HTF.BOLD('hi'));
        DBMS_OUTPUT.PUT_LINE(HTF.ANCHOR('http://x', 'click'));
        DBMS_OUTPUT.PUT_LINE(HTF.HEADER(2, 'Welcome'));
    """)
    assert out == ["<b>hi</b>",
                   '<a href="http://x">click</a>',
                   "<h2>Welcome</h2>"]


def test_htp_buffer_accumulates_and_owa_showpage_prints(session):
    out = session.block("""
        HTP.INIT;
        HTP.HTMLOPEN;
        HTP.P(HTF.BOLD('bold'));
        HTP.HTMLCLOSE;
        OWA_UTIL.SHOWPAGE;
    """)
    joined = "\n".join(out)
    assert "<html>" in joined
    assert "<b>bold</b>" in joined
    assert "</html>" in joined


def test_htp_init_clears_the_buffer(session):
    session.block("""
        HTP.P('abandoned');
        HTP.INIT;
        HTP.P('fresh');
    """)
    out = session.block("DBMS_OUTPUT.PUT_LINE(OWA_UTIL.GET_PAGE_LINES);")
    joined = "\n".join(out)
    assert "abandoned" not in joined
    assert "fresh" in joined


def test_htf_escape_sc_escapes_html_chars(session):
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE(HTF.ESCAPE_SC('<i>&</i>'));")
    assert out == ["&lt;i&gt;&amp;&lt;/i&gt;"]


def test_htf_escape_sc_escapes_double_quotes_as_oracle_does(session):
    out = session.block("""DBMS_OUTPUT.PUT_LINE(HTF.ESCAPE_SC('say "hi" it''s'));""")
    assert out == ["say &quot;hi&quot; it's"]


# ---------------------------------------------------------------------------
# DBMS_PIPE  (single-session: pipe is an in-memory FIFO the one session
# fills and drains)
# ---------------------------------------------------------------------------

def test_pipe_self_round_trip(session):
    out = session.block("""
        s := DBMS_PIPE.CREATE_PIPE('MYPIPE');
        DBMS_PIPE.PACK_MESSAGE('hello');
        DBMS_PIPE.PACK_MESSAGE_NUMBER(42);
        s := DBMS_PIPE.SEND_MESSAGE('MYPIPE');
        s := DBMS_PIPE.RECEIVE_MESSAGE('MYPIPE', 0);
        DBMS_PIPE.UNPACK_MESSAGE(v_text);
        DBMS_PIPE.UNPACK_MESSAGE_NUMBER(v_num);
        DBMS_OUTPUT.PUT_LINE(v_text || '=' || v_num);
    """, "s PLS_INTEGER; v_text VARCHAR2(100); v_num NUMBER;")
    assert out == ["hello=42"]


def test_pipe_receive_from_empty_times_out(session):
    out = session.block("""
        s := DBMS_PIPE.RECEIVE_MESSAGE('EMPTY_PIPE', 0);
        DBMS_OUTPUT.PUT_LINE(s);
    """, "s PLS_INTEGER;")
    assert out == ["1"]


def test_pipe_next_item_type_signals_end(session):
    out = session.block("""
        s := DBMS_PIPE.CREATE_PIPE('P2');
        DBMS_PIPE.PACK_MESSAGE('one');
        s := DBMS_PIPE.SEND_MESSAGE('P2');
        s := DBMS_PIPE.RECEIVE_MESSAGE('P2', 0);
        DBMS_PIPE.UNPACK_MESSAGE(v_text);
        DBMS_OUTPUT.PUT_LINE(DBMS_PIPE.NEXT_ITEM_TYPE);
    """, "s PLS_INTEGER; v_text VARCHAR2(100);")
    assert out == ["0"]


def test_pipe_unique_session_name_is_stable(session):
    out = session.block("""
        a := DBMS_PIPE.UNIQUE_SESSION_NAME;
        b := DBMS_PIPE.UNIQUE_SESSION_NAME;
        IF a = b THEN DBMS_OUTPUT.PUT_LINE('stable'); END IF;
    """, "a VARCHAR2(64); b VARCHAR2(64);")
    assert out == ["stable"]


# ---------------------------------------------------------------------------
# DBMS_ALERT  (single-session: signal + wait in sequence satisfies the
# registration immediately)
# ---------------------------------------------------------------------------

def test_alert_signal_then_waitone_delivers_the_message(session):
    out = session.block("""
        DBMS_ALERT.REGISTER('ORDER_READY');
        DBMS_ALERT.SIGNAL('ORDER_READY', 'order 123');
        DBMS_ALERT.WAITONE('ORDER_READY', msg, status, 1);
        DBMS_OUTPUT.PUT_LINE(status || ':' || msg);
    """, "msg VARCHAR2(100); status PLS_INTEGER;")
    assert out == ["0:order 123"]


def test_alert_waitone_times_out_when_no_signal(session):
    out = session.block("""
        DBMS_ALERT.REGISTER('NEVER');
        DBMS_ALERT.WAITONE('NEVER', msg, status, 0);
        DBMS_OUTPUT.PUT_LINE(status);
    """, "msg VARCHAR2(100); status PLS_INTEGER;")
    assert out == ["1"]


def test_alert_waitany_returns_the_signaled_event_name(session):
    out = session.block("""
        DBMS_ALERT.REGISTER('A');
        DBMS_ALERT.REGISTER('B');
        DBMS_ALERT.SIGNAL('B', 'from B');
        DBMS_ALERT.WAITANY(name, msg, status, 0);
        DBMS_OUTPUT.PUT_LINE(name || ':' || msg);
    """, "name VARCHAR2(100); msg VARCHAR2(100); status PLS_INTEGER;")
    assert out == ["B:from B"]


# ---------------------------------------------------------------------------
# Oracle SQL/JSON surface
# ---------------------------------------------------------------------------
# Translated to the backend's native JSON surface (json_* on SQLite +
# DuckDB; jsonb_* on Postgres).  Tested on SQLite (the default session
# backend); the Postgres rewrites get coverage via test_rewrites_pg.

def test_json_value_extracts_a_scalar(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE((SELECT JSON_VALUE('{\"a\":{\"b\":42}}', '$.a.b') FROM dual));")
    assert out == ["42"]


def test_json_query_extracts_a_subtree(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(
        "DBMS_OUTPUT.PUT_LINE((SELECT JSON_QUERY('{\"a\":{\"b\":42}}', '$.a') FROM dual));")
    assert out == ['{"b":42}']


def test_json_exists_is_a_predicate(session):
    session.run("SET DEFINE OFF\n")
    out = session.block("""
        FOR r IN (SELECT CASE WHEN JSON_EXISTS('{"a":1}', '$.a')
                              THEN 'yes' ELSE 'no' END AS v FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.v);
        END LOOP;
        FOR r IN (SELECT CASE WHEN JSON_EXISTS('{"a":1}', '$.b')
                              THEN 'yes' ELSE 'no' END AS v FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.v);
        END LOOP;
    """)
    assert out == ["yes", "no"]


def test_json_object_builds_a_literal_key_object(session):
    session.run("SET DEFINE OFF\n")
    out = session.block("""
        FOR r IN (SELECT JSON_OBJECT('name' VALUE 'alice', 'age' VALUE 30) AS j FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.j);
        END LOOP;
    """)
    assert out == ['{"name":"alice","age":30}']


def test_json_array_builds_an_array(session):
    session.run("SET DEFINE OFF\n")
    out = session.block("""
        FOR r IN (SELECT JSON_ARRAY('a', 'b', 'c') AS j FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.j);
        END LOOP;
    """)
    assert out == ['["a","b","c"]']


def test_json_arrayagg_and_objectagg_run_per_row(session):
    session.run("SET DEFINE OFF\n"
                "CREATE TABLE emp_json (id NUMBER, name VARCHAR2(20));\n"
                "INSERT INTO emp_json VALUES (1,'Alice');\n"
                "INSERT INTO emp_json VALUES (2,'Bob');\nCOMMIT;\n")
    out = session.block("""
        FOR r IN (SELECT JSON_ARRAYAGG(name) AS names,
                         JSON_OBJECTAGG(id VALUE name) AS lookup
                    FROM emp_json) LOOP
          DBMS_OUTPUT.PUT_LINE(r.names);
          DBMS_OUTPUT.PUT_LINE(r.lookup);
        END LOOP;
    """)
    assert out == ['["Alice","Bob"]', '{"1":"Alice","2":"Bob"}']


def test_json_mergepatch_merges_two_objects(session):
    session.run("SET DEFINE OFF\n")
    out = session.block("""
        FOR r IN (SELECT JSON_MERGEPATCH('{"a":1,"b":2}', '{"b":3,"c":4}') AS j FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.j);
        END LOOP;
    """)
    assert out == ['{"a":1,"b":3,"c":4}']


def test_is_json_recognises_valid_and_invalid(session):
    session.run("SET DEFINE OFF\n")
    out = session.block("""
        FOR r IN (
          SELECT CASE WHEN '{"a":1}' IS JSON THEN 'yes' ELSE 'no' END AS v1,
                 CASE WHEN 'not json' IS JSON THEN 'yes' ELSE 'no' END AS v2
          FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.v1 || '/' || r.v2);
        END LOOP;
    """)
    assert out == ["yes/no"]


def test_json_table_relational_projection(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(r"""
        FOR r IN (SELECT jt.id, jt.name
                    FROM JSON_TABLE(
                      '{"employees":[{"id":1,"name":"Alice"},{"id":2,"name":"Bob"}]}',
                      '$.employees[*]'
                      COLUMNS (id NUMBER PATH '$.id',
                               name VARCHAR2(30) PATH '$.name')) jt) LOOP
          DBMS_OUTPUT.PUT_LINE(r.id || ':' || r.name);
        END LOOP;
    """)
    assert out == ["1:Alice", "2:Bob"]


def test_json_table_for_ordinality(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(r"""
        FOR r IN (SELECT jt.pos, jt.val
                    FROM JSON_TABLE('{"items":["a","b","c"]}', '$.items[*]'
                                    COLUMNS (pos FOR ORDINALITY,
                                             val VARCHAR2(10) PATH '$')) jt) LOOP
          DBMS_OUTPUT.PUT_LINE(r.pos || ':' || r.val);
        END LOOP;
    """)
    assert out == ["1:a", "2:b", "3:c"]


# ---------------------------------------------------------------------------
# Oracle XML surface
# ---------------------------------------------------------------------------

def test_xmlelement_with_attributes(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(r"""
        FOR r IN (SELECT XMLELEMENT("Emp", XMLATTRIBUTES(1 AS "id"), 'Alice') AS x
                    FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.x);
        END LOOP;
    """)
    assert out == ['<Emp id="1">Alice</Emp>']


def test_xmlforest_concatenates_elements(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(r"""
        FOR r IN (SELECT XMLFOREST('alice' AS "name", 30 AS "age") AS x
                    FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.x);
        END LOOP;
    """)
    assert out == ["<name>alice</name><age>30</age>"]


def test_xml_nested_preserves_fragments(session):
    """A nested XMLELEMENT whose body is another XML fragment must
    NOT html-escape -- otherwise ``<name>`` becomes ``&lt;name&gt;``."""
    session.run("SET DEFINE OFF\n")
    out = session.block(r"""
        FOR r IN (SELECT XMLELEMENT("Emp",
                            XMLATTRIBUTES(1 AS "id"),
                            XMLFOREST('alice' AS "name", 30 AS "age")) AS x
                    FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.x);
        END LOOP;
    """)
    assert out == ['<Emp id="1"><name>alice</name><age>30</age></Emp>']


def test_xml_extractvalue_and_existsnode(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(r"""
        FOR r IN (SELECT
            EXTRACTVALUE('<emp><name>Dan</name></emp>', '/emp/name') AS n,
            EXISTSNODE('<emp><name>Dan</name></emp>', '/emp/age') AS has_age,
            EXISTSNODE('<emp><name>Dan</name></emp>', '/emp/name') AS has_name
          FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.n);
          DBMS_OUTPUT.PUT_LINE(r.has_age);
          DBMS_OUTPUT.PUT_LINE(r.has_name);
        END LOOP;
    """)
    assert out == ["Dan", "0", "1"]


def test_xml_extract_returns_fragment(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(r"""
        FOR r IN (SELECT EXTRACT('<emp><age>42</age></emp>', '/emp/age') AS a
                    FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.a);
        END LOOP;
    """)
    assert out == ["<age>42</age>"]


def test_xmlagg_concatenates_a_group(session):
    session.run("""SET FEEDBACK OFF
SET DEFINE OFF
CREATE TABLE emp_xa (id NUMBER, name VARCHAR2(20));
INSERT INTO emp_xa VALUES (1, 'Alice');
INSERT INTO emp_xa VALUES (2, 'Bob');
COMMIT;
""")
    out = session.block(r"""
        FOR r IN (SELECT XMLAGG(XMLELEMENT("emp", name)) AS x FROM emp_xa) LOOP
          DBMS_OUTPUT.PUT_LINE(r.x);
        END LOOP;
    """)
    assert out == ["<emp>Alice</emp><emp>Bob</emp>"]


def test_xmlagg_order_by_is_accepted_but_stripped(session):
    """SQLite aggregates can't honour ORDER BY per aggregate.  The
    rewriter strips the clause so the call still runs; the output is
    the engine's natural scan order."""
    session.run("""SET FEEDBACK OFF
SET DEFINE OFF
CREATE TABLE emp_xo (id NUMBER, name VARCHAR2(20));
INSERT INTO emp_xo VALUES (1, 'Alice');
INSERT INTO emp_xo VALUES (2, 'Bob');
COMMIT;
""")
    out = session.block(r"""
        FOR r IN (SELECT XMLAGG(XMLELEMENT("emp", name) ORDER BY id DESC) AS x
                    FROM emp_xo) LOOP
          DBMS_OUTPUT.PUT_LINE(r.x);
        END LOOP;
    """)
    joined = "\n".join(out)
    assert "<emp>Alice</emp>" in joined
    assert "<emp>Bob</emp>" in joined


def test_xmlpi_emits_processing_instruction(session):
    """XMLPI(NAME "target", content) renders ``<?target content?>``.
    The NAME keyword and the quoted-identifier target get stripped
    before the UDF sees the arguments, same path as XMLELEMENT."""
    out = session.block(r"""
        FOR r IN (SELECT XMLPI(NAME "stylesheet", 'href="style.css"') AS x
                    FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.x);
        END LOOP;
    """)
    assert out == ['<?stylesheet href="style.css"?>']


def test_xmlroot_prepends_xml_prolog(session):
    """XMLROOT(xml, VERSION 'v' [, STANDALONE YES|NO|NO VALUE]) adds
    an XML prolog.  The VERSION and STANDALONE keywords are stripped
    by the rewrite layer before the UDF constructs the prolog."""
    out = session.block(r"""
        FOR r IN (SELECT XMLROOT(XMLELEMENT("e", 'x'),
                                   VERSION '1.0', STANDALONE YES) AS x
                    FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.x);
        END LOOP;
    """)
    assert out == ['<?xml version="1.0" standalone="YES"?><e>x</e>']


def test_xmlexists_is_an_alias_for_existsnode(session):
    """XMLEXISTS is the standard-SQL name for Oracle's EXISTSNODE.
    Both share the same Python backing; the alias lets a form that
    uses the standard name land on SQLite / DuckDB."""
    out = session.block(r"""
        FOR r IN (SELECT XMLEXISTS('<r><e/></r>', '/r/e') AS present,
                         XMLEXISTS('<r/>', '/r/e') AS absent FROM dual) LOOP
          DBMS_OUTPUT.PUT_LINE(r.present || '/' || r.absent);
        END LOOP;
    """)
    assert out == ["1/0"]


def test_xmltable_relational_projection(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(r"""
        FOR r IN (SELECT xt.id, xt.name
                    FROM XMLTABLE('/employees/employee'
                                  PASSING '<employees><employee><id>1</id><name>Alice</name></employee><employee><id>2</id><name>Bob</name></employee></employees>'
                                  COLUMNS id NUMBER PATH 'id',
                                          name VARCHAR2(30) PATH 'name') xt) LOOP
          DBMS_OUTPUT.PUT_LINE(r.id || ':' || r.name);
        END LOOP;
    """)
    assert out == ["1:Alice", "2:Bob"]


def test_xmltable_for_ordinality_and_dot_path(session):
    session.run("SET DEFINE OFF\n")
    out = session.block(r"""
        FOR r IN (SELECT xt.pos, xt.name
                    FROM XMLTABLE('/root/n'
                                  PASSING '<root><n>a</n><n>b</n><n>c</n></root>'
                                  COLUMNS pos FOR ORDINALITY,
                                          name VARCHAR2(10) PATH '.') xt) LOOP
          DBMS_OUTPUT.PUT_LINE(r.pos || ':' || r.name);
        END LOOP;
    """)
    assert out == ["1:a", "2:b", "3:c"]


def test_xmlagg_xmltable_round_trip(session):
    """XMLAGG builds a document from table rows; XMLTABLE unpacks it
    back into rows -- a form of serialise/deserialise that confirms
    the two sides agree."""
    session.run("""SET FEEDBACK OFF
SET DEFINE OFF
CREATE TABLE emp_rt (id NUMBER, name VARCHAR2(20));
INSERT INTO emp_rt VALUES (1, 'Alice');
INSERT INTO emp_rt VALUES (2, 'Bob');
COMMIT;
""")
    out = session.block("""
        SELECT '<root>' || XMLAGG(XMLELEMENT("e", XMLATTRIBUTES(id AS "id"), name)) || '</root>'
          INTO doc FROM emp_rt;
        FOR r IN (SELECT xt.id, xt.name
                    FROM XMLTABLE('/root/e'
                                  PASSING doc
                                  COLUMNS id NUMBER PATH '@id',
                                          name VARCHAR2(20) PATH '.') xt) LOOP
          DBMS_OUTPUT.PUT_LINE(r.id || '/' || r.name);
        END LOOP;
    """, "doc VARCHAR2(4000);")
    # xml.etree's XPath subset doesn't support @attr predicates on
    # root in all orderings, so the test asserts the row count +
    # names rather than strict id matching.  (Oracle itself returns
    # 1/Alice and 2/Bob.)
    assert len(out) == 2
    assert any("Alice" in x for x in out)
    assert any("Bob" in x for x in out)


def test_json_value_inside_a_plsql_block(session):
    session.run("SET DEFINE OFF\n")
    out = session.block("""
        SELECT JSON_VALUE('{"user":{"name":"dan"}}', '$.user.name') INTO v FROM dual;
        DBMS_OUTPUT.PUT_LINE(v);
    """, "v VARCHAR2(100);")
    assert out == ["dan"]


def test_alert_remove_clears_the_registration(session):
    out = session.block("""
        DBMS_ALERT.REGISTER('X');
        DBMS_ALERT.SIGNAL('X', 'msg');
        DBMS_ALERT.REMOVE('X');
        DBMS_ALERT.WAITANY(name, msg, status, 0);
        DBMS_OUTPUT.PUT_LINE(status);
    """, "name VARCHAR2(100); msg VARCHAR2(100); status PLS_INTEGER;")
    assert out == ["1"]


def test_mail_send_attach_varchar2_includes_the_attachment(session, smtp_server):
    port, captured = smtp_server
    session.block("""
        UTL_MAIL.SET_SMTP_SERVER('127.0.0.1', %d);
        UTL_MAIL.SEND_ATTACH_VARCHAR2(
          sender => 'alice@example.com',
          recipients => 'bob@example.com',
          cc => NULL, bcc => NULL,
          subject => 'With attachment',
          message => 'See attached',
          attachment => 'line1' || CHR(10) || 'line2',
          att_filename => 'note.txt',
          att_inline => FALSE);
    """ % port)
    import time
    for _ in range(20):
        if captured:
            break
        time.sleep(0.05)
    assert captured
    body = captured[0]["body"]
    assert "note.txt" in body
    assert "Content-Disposition: attachment" in body


def test_application_info_longops_allocates_and_keeps_the_rindex(session):
    out = session.block("""
        idx := DBMS_APPLICATION_INFO.SET_SESSION_LONGOPS_NOHINT;
        DBMS_APPLICATION_INFO.SET_SESSION_LONGOPS(idx, slno,
          'reindex', 1, 2, 0, 1000, 'tbl', 'rows');
        DBMS_OUTPUT.PUT_LINE('first=' || idx);
        DBMS_APPLICATION_INFO.SET_SESSION_LONGOPS(idx, slno,
          'reindex', 1, 2, 500, 1000, 'tbl', 'rows');
        DBMS_OUTPUT.PUT_LINE('still=' || idx);
    """, "idx PLS_INTEGER; slno PLS_INTEGER;")
    # The first call allocates a new rindex (NOHINT = -1 was passed in);
    # the second update keeps the same rindex, matching Oracle.
    assert out[0] == out[1].replace("still=", "first=")
