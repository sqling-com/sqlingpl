"""REST calls from PL/SQL: UTL_HTTP and APEX_WEB_SERVICE, against a server on this machine,
and the host's list of allowed hosts (Oracle's network ACLs: ORA-24247 for any other)."""
import http.server
import json
import threading

import pytest

from sqlingpl import Interpreter
from sqlingpl.errors import PlsqlError


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self, code, payload, headers=()):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/away"):
            self.send_response(302)
            self.send_header("Location", "http://localhost.invalid.example/elsewhere")
            self.end_headers()
            return
        self._reply(200, {"path": self.path, "accept": self.headers.get("Accept"),
                          "results": [{"type": "noun", "definition": "a pet"}]})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self._reply(201, {"got": self.rfile.read(length).decode(), "type": self.headers.get("Content-Type")},
                    [("X-Made", "yes")])


@pytest.fixture(scope="module")
def server():
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()


def run(source, acl=None):
    i = Interpreter(database=":memory:", capture_output=True)
    i.http_acl = acl
    i.run_source("SET SERVEROUTPUT ON\n" + source)
    return "\n".join(i.take_output())


def test_utl_http_read_loop_ends_on_end_of_body(server):
    out = run("""
DECLARE r utl_http.req; s utl_http.resp; b VARCHAR2(100); t VARCHAR2(32767);
BEGIN
  r := utl_http.begin_request('%s/dict?word=dog', 'GET');
  s := utl_http.get_response(r);
  BEGIN LOOP utl_http.read_text(s, b, 10); t := t || b; END LOOP;
  EXCEPTION WHEN utl_http.end_of_body THEN utl_http.end_response(s); END;
  FOR d IN (SELECT jt.definition FROM JSON_TABLE(t, '$.results[*]' COLUMNS (definition VARCHAR2(100) PATH '$.definition')) jt) LOOP
    dbms_output.put_line(s.status_code || ' ' || d.definition);
  END LOOP;
END;
/""" % server)
    assert "200 a pet" in out


def test_apex_web_service_get_with_parameters_and_headers(server):
    out = run("""
DECLARE c CLOB; p VARCHAR2(200); a VARCHAR2(100);
BEGIN
  apex_web_service.set_request_headers('Accept', 'application/json');
  c := apex_web_service.make_rest_request(p_url => '%s/dict', p_http_method => 'GET',
         p_parm_name => apex_util.string_to_table('word:ret'), p_parm_value => apex_util.string_to_table('dog:json'));
  SELECT JSON_VALUE(c, '$.path'), JSON_VALUE(c, '$.accept') INTO p, a FROM dual;
  dbms_output.put_line(apex_web_service.g_status_code || ' ' || p || ' ' || a);
END;
/""" % server)
    assert "200 /dict?word=dog&ret=json application/json" in out


def test_apex_web_service_post_and_response_headers(server):
    out = run("""
DECLARE c CLOB; g VARCHAR2(200); made VARCHAR2(10);
BEGIN
  apex_web_service.g_request_headers(1).name := 'Content-Type';
  apex_web_service.g_request_headers(1).value := 'application/json';
  c := apex_web_service.make_rest_request(p_url => '%s/words', p_http_method => 'POST', p_body => '{"word":"dog"}');
  SELECT JSON_VALUE(c, '$.got') INTO g FROM dual;
  FOR k IN 1 .. apex_web_service.g_headers.count LOOP
    IF lower(apex_web_service.g_headers(k).name) = 'x-made' THEN made := apex_web_service.g_headers(k).value; END IF;
  END LOOP;
  dbms_output.put_line(apex_web_service.g_status_code || ' ' || g || ' ' || made);
END;
/""" % server)
    assert '201 {"word":"dog"} yes' in out


def test_a_host_not_allowed_is_refused(server):
    with pytest.raises(PlsqlError, match="ORA-24247"):
        run("DECLARE x VARCHAR2(2000); BEGIN x := utl_http.request('%s/dict'); END;\n/" % server, acl=["api.example.com"])
    assert "a pet" in run("DECLARE x VARCHAR2(2000); BEGIN x := utl_http.request('%s/dict'); dbms_output.put_line(x); END;\n/"
                          % server, acl=["127.0.0.1"])
    with pytest.raises(PlsqlError, match="ORA-24247"):              # nothing allowed at all
        run("DECLARE c CLOB; BEGIN c := apex_web_service.make_rest_request('%s/dict', 'GET'); END;\n/" % server, acl=[])


def test_a_redirect_to_a_host_not_allowed_is_refused(server):
    with pytest.raises(PlsqlError, match="ORA-24247.*localhost.invalid.example"):
        run("DECLARE x VARCHAR2(2000); BEGIN x := utl_http.request('%s/away'); END;\n/" % server, acl=["127.0.0.1"])


def test_an_application_s_own_package_of_the_name_wins():
    out = run("""
CREATE OR REPLACE PACKAGE apex_util AS FUNCTION table_to_string(x NUMBER) RETURN VARCHAR2; END;
/
CREATE OR REPLACE PACKAGE BODY apex_util AS FUNCTION table_to_string(x NUMBER) RETURN VARCHAR2 IS BEGIN RETURN 'mine'; END; END;
/
BEGIN dbms_output.put_line(apex_util.table_to_string(1)); END;
/""")
    assert "mine" in out
