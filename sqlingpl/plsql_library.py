"""Supplied packages written in PL/SQL.

Most supplied packages are Python (packages.py). A few are better as PL/SQL: they declare
package variables their callers read and write -- APEX_WEB_SERVICE.G_REQUEST_HEADERS,
G_STATUS_CODE -- and they are made of other supplied packages anyway. A package named here
is compiled from this source the first time it is used and no package of that name is in the
database; one the database has (an application's own APEX_WEB_SERVICE) wins.
"""

APEX_APPLICATION_GLOBAL_SPEC = """
CREATE OR REPLACE PACKAGE apex_application_global AS
  TYPE vc_arr2 IS TABLE OF VARCHAR2(32767) INDEX BY BINARY_INTEGER;
  empty_vc_arr vc_arr2;
END apex_application_global;
"""

# APEX's REST client, on UTL_HTTP: MAKE_REST_REQUEST with the request headers in
# G_REQUEST_HEADERS, and the response's status and headers left in G_STATUS_CODE /
# G_REASON_PHRASE / G_HEADERS. Calls go through UTL_HTTP, so the host's list of allowed
# hosts applies (ORA-24247 for any other).
APEX_WEB_SERVICE_SPEC = """
CREATE OR REPLACE PACKAGE apex_web_service AS
  TYPE header IS RECORD (name VARCHAR2(256), value VARCHAR2(32767));
  TYPE header_table IS TABLE OF header INDEX BY BINARY_INTEGER;
  g_request_headers header_table;
  g_headers         header_table;
  g_status_code     NUMBER;
  g_reason_phrase   VARCHAR2(4000);

  FUNCTION make_rest_request(
    p_url              IN VARCHAR2,
    p_http_method      IN VARCHAR2,
    p_username         IN VARCHAR2 DEFAULT NULL,
    p_password         IN VARCHAR2 DEFAULT NULL,
    p_scheme           IN VARCHAR2 DEFAULT 'Basic',
    p_proxy_override   IN VARCHAR2 DEFAULT NULL,
    p_transfer_timeout IN NUMBER   DEFAULT 180,
    p_body             IN CLOB     DEFAULT NULL,
    p_body_blob        IN BLOB     DEFAULT NULL,
    p_parm_name        IN apex_application_global.vc_arr2 DEFAULT apex_application_global.empty_vc_arr,
    p_parm_value       IN apex_application_global.vc_arr2 DEFAULT apex_application_global.empty_vc_arr,
    p_wallet_path      IN VARCHAR2 DEFAULT NULL,
    p_wallet_pwd       IN VARCHAR2 DEFAULT NULL,
    p_https_host       IN VARCHAR2 DEFAULT NULL,
    p_credential_static_id IN VARCHAR2 DEFAULT NULL,
    p_token_url        IN VARCHAR2 DEFAULT NULL) RETURN CLOB;

  PROCEDURE set_request_headers(
    p_name_01 IN VARCHAR2, p_value_01 IN VARCHAR2,
    p_name_02 IN VARCHAR2 DEFAULT NULL, p_value_02 IN VARCHAR2 DEFAULT NULL,
    p_name_03 IN VARCHAR2 DEFAULT NULL, p_value_03 IN VARCHAR2 DEFAULT NULL,
    p_name_04 IN VARCHAR2 DEFAULT NULL, p_value_04 IN VARCHAR2 DEFAULT NULL,
    p_name_05 IN VARCHAR2 DEFAULT NULL, p_value_05 IN VARCHAR2 DEFAULT NULL,
    p_reset   IN BOOLEAN  DEFAULT TRUE);

  PROCEDURE clear_request_headers;

  FUNCTION url_encode(p_url IN VARCHAR2) RETURN VARCHAR2;
END apex_web_service;
"""

APEX_WEB_SERVICE_BODY = """
CREATE OR REPLACE PACKAGE BODY apex_web_service AS

  FUNCTION url_encode(p_url IN VARCHAR2) RETURN VARCHAR2 IS
  BEGIN
    RETURN utl_url.escape(p_url, TRUE);
  END;

  PROCEDURE clear_request_headers IS
  BEGIN
    g_request_headers.delete;
  END;

  PROCEDURE add_header(p_name IN VARCHAR2, p_value IN VARCHAR2) IS
    n PLS_INTEGER := g_request_headers.count + 1;
  BEGIN
    IF p_name IS NOT NULL THEN
      g_request_headers(n).name := p_name;
      g_request_headers(n).value := p_value;
    END IF;
  END;

  PROCEDURE set_request_headers(
    p_name_01 IN VARCHAR2, p_value_01 IN VARCHAR2,
    p_name_02 IN VARCHAR2 DEFAULT NULL, p_value_02 IN VARCHAR2 DEFAULT NULL,
    p_name_03 IN VARCHAR2 DEFAULT NULL, p_value_03 IN VARCHAR2 DEFAULT NULL,
    p_name_04 IN VARCHAR2 DEFAULT NULL, p_value_04 IN VARCHAR2 DEFAULT NULL,
    p_name_05 IN VARCHAR2 DEFAULT NULL, p_value_05 IN VARCHAR2 DEFAULT NULL,
    p_reset   IN BOOLEAN  DEFAULT TRUE) IS
  BEGIN
    IF p_reset THEN g_request_headers.delete; END IF;
    add_header(p_name_01, p_value_01); add_header(p_name_02, p_value_02); add_header(p_name_03, p_value_03);
    add_header(p_name_04, p_value_04); add_header(p_name_05, p_value_05);
  END;

  FUNCTION make_rest_request(
    p_url              IN VARCHAR2,
    p_http_method      IN VARCHAR2,
    p_username         IN VARCHAR2 DEFAULT NULL,
    p_password         IN VARCHAR2 DEFAULT NULL,
    p_scheme           IN VARCHAR2 DEFAULT 'Basic',
    p_proxy_override   IN VARCHAR2 DEFAULT NULL,
    p_transfer_timeout IN NUMBER   DEFAULT 180,
    p_body             IN CLOB     DEFAULT NULL,
    p_body_blob        IN BLOB     DEFAULT NULL,
    p_parm_name        IN apex_application_global.vc_arr2 DEFAULT apex_application_global.empty_vc_arr,
    p_parm_value       IN apex_application_global.vc_arr2 DEFAULT apex_application_global.empty_vc_arr,
    p_wallet_path      IN VARCHAR2 DEFAULT NULL,
    p_wallet_pwd       IN VARCHAR2 DEFAULT NULL,
    p_https_host       IN VARCHAR2 DEFAULT NULL,
    p_credential_static_id IN VARCHAR2 DEFAULT NULL,
    p_token_url        IN VARCHAR2 DEFAULT NULL) RETURN CLOB IS
    method VARCHAR2(10) := upper(coalesce(p_http_method, 'GET'));
    url    VARCHAR2(32767) := p_url;
    form   VARCHAR2(32767);
    body   CLOB := p_body;
    req    utl_http.req;
    resp   utl_http.resp;
    buf    VARCHAR2(32767);
    result CLOB;
    hname  VARCHAR2(256);
    hvalue VARCHAR2(32767);
  BEGIN
    -- name/value parameters: the query string of a GET, else a form-encoded body
    FOR k IN 1 .. p_parm_name.count LOOP
      form := form || CASE WHEN k > 1 THEN '&' END || url_encode(p_parm_name(k)) || '='
              || CASE WHEN p_parm_value.exists(k) THEN url_encode(p_parm_value(k)) END;
    END LOOP;
    IF form IS NOT NULL THEN
      IF method IN ('GET', 'DELETE', 'HEAD') THEN
        url := url || CASE WHEN instr(url, '?') > 0 THEN '&' ELSE '?' END || form;
      ELSIF body IS NULL THEN
        body := form;
        add_header('Content-Type', 'application/x-www-form-urlencoded');
      END IF;
    END IF;
    utl_http.set_transfer_timeout(coalesce(p_transfer_timeout, 180));
    req := utl_http.begin_request(url, method, 'HTTP/1.1');
    IF p_username IS NOT NULL THEN
      utl_http.set_authentication(req, p_username, p_password, coalesce(p_scheme, 'Basic'));
    END IF;
    FOR k IN 1 .. g_request_headers.count LOOP
      utl_http.set_header(req, g_request_headers(k).name, g_request_headers(k).value);
    END LOOP;
    IF body IS NOT NULL THEN
      utl_http.write_text(req, body);
    END IF;
    resp := utl_http.get_response(req);
    g_status_code := resp.status_code;
    g_reason_phrase := resp.reason_phrase;
    g_headers.delete;
    FOR k IN 1 .. utl_http.get_header_count(resp) LOOP
      utl_http.get_header(resp, k, hname, hvalue);
      g_headers(k).name := hname;
      g_headers(k).value := hvalue;
    END LOOP;
    BEGIN
      LOOP
        utl_http.read_text(resp, buf, 32767);
        result := result || buf;
      END LOOP;
    EXCEPTION WHEN utl_http.end_of_body THEN
      utl_http.end_response(resp);
    END;
    RETURN result;
  END;

END apex_web_service;
"""

APEX_UTIL_SPEC = """
CREATE OR REPLACE PACKAGE apex_util AS
  FUNCTION string_to_table(p_string IN VARCHAR2, p_separator IN VARCHAR2 DEFAULT ':')
    RETURN apex_application_global.vc_arr2;
  FUNCTION table_to_string(p_table IN apex_application_global.vc_arr2, p_string IN VARCHAR2 DEFAULT ':')
    RETURN VARCHAR2;
END apex_util;
"""

APEX_UTIL_BODY = """
CREATE OR REPLACE PACKAGE BODY apex_util AS
  FUNCTION string_to_table(p_string IN VARCHAR2, p_separator IN VARCHAR2 DEFAULT ':')
    RETURN apex_application_global.vc_arr2 IS
    out apex_application_global.vc_arr2; rest VARCHAR2(32767) := p_string; at PLS_INTEGER;
    sep VARCHAR2(100) := coalesce(p_separator, ':');
  BEGIN
    IF p_string IS NULL THEN RETURN out; END IF;
    LOOP
      at := instr(rest, sep);
      IF at = 0 THEN out(out.count + 1) := rest; EXIT; END IF;
      out(out.count + 1) := substr(rest, 1, at - 1);
      rest := substr(rest, at + length(sep));
    END LOOP;
    RETURN out;
  END;

  FUNCTION table_to_string(p_table IN apex_application_global.vc_arr2, p_string IN VARCHAR2 DEFAULT ':')
    RETURN VARCHAR2 IS
    out VARCHAR2(32767);
  BEGIN
    FOR k IN 1 .. p_table.count LOOP
      out := out || CASE WHEN k > 1 THEN coalesce(p_string, ':') END || p_table(k);
    END LOOP;
    RETURN out;
  END;
END apex_util;
"""

def _owa_sources():
    """The OWA packages of owa_packages.sql, as {NAME: (spec, body)}."""
    import os
    import re
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "owa_packages.sql")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    found = {}
    heads = list(re.finditer(r"(?im)^CREATE\s+OR\s+REPLACE\s+PACKAGE\s+(BODY\s+)?([\w$#]+)", text))
    for k, head in enumerate(heads):
        end = heads[k + 1].start() if k + 1 < len(heads) else len(text)
        unit = text[head.start():end]
        unit = unit[:re.search(r"(?m)^/\s*$", unit).start()] if re.search(r"(?m)^/\s*$", unit) else unit
        spec, body = found.get(head.group(2).upper(), (None, None))
        if head.group(1):
            body = unit
        else:
            spec = unit
        found[head.group(2).upper()] = (spec, body)
    return found


SOURCES = {
    "APEX_APPLICATION_GLOBAL": (APEX_APPLICATION_GLOBAL_SPEC, None),
    "APEX_WEB_SERVICE": (APEX_WEB_SERVICE_SPEC, APEX_WEB_SERVICE_BODY),
    "APEX_UTIL": (APEX_UTIL_SPEC, APEX_UTIL_BODY),
}
# The PL/SQL Web Toolkit's OWA packages (owa_toolkit.py has what they stand on)
SOURCES.update(_owa_sources())
# What conditional compilation's $IF DBMS_DB_VERSION.VER_LE_n reads, for code that reads it at run time
from .conditional import db_version_spec  # noqa: E402
SOURCES["DBMS_DB_VERSION"] = (db_version_spec(), None)
