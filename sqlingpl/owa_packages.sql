-- The PL/SQL Web Toolkit's own packages: OWA, OWA_UTIL, OWA_COOKIE, OWA_TEXT,
-- OWA_PATTERN, OWA_IMAGE, OWA_OPT_LOCK, OWA_CACHE, OWA_SEC.
--
-- PL/SQL in Oracle too; an application declares parameters of their types
-- (owa.vc_arr, owa_util.ident_arr) and calls their procedures. Supplied to every
-- session through plsql_library (a database's own package of the same name wins).
-- HTP / HTF are web_toolkit.py. Underneath, SQLING_OWA.* (owa_toolkit.py) are what
-- PL/SQL cannot know by itself: the request's CGI environment and cookies, which a
-- gateway fills in, and what the page set for the response. Outside a request they
-- are empty, as Oracle's are in SQL*Plus.
--
-- Headers work the way mod_plsql's do: OWA_UTIL writes "Name: value" lines
-- into the HTP buffer, then a blank line closes the header block.  An
-- application that opens the header (bclose_header => FALSE) can add its
-- own lines with htp.p before OWA_UTIL.HTTP_HEADER_CLOSE.

CREATE OR REPLACE PACKAGE owa AS
  TYPE vc_arr IS TABLE OF VARCHAR2(32000) INDEX BY BINARY_INTEGER;
  TYPE nc_arr IS TABLE OF NVARCHAR2(32000) INDEX BY BINARY_INTEGER;
  -- The request's CGI environment, as the gateway sets it before the call:
  -- applications test owa.num_cgi_vars > 0 to know they are in a web request.
  num_cgi_vars NUMBER;
  cgi_var_name vc_arr;
  cgi_var_val  vc_arr;
  -- set the request's environment: what a test or a batch job running a page does
  PROCEDURE init_cgi_env(num_params IN NUMBER, param_name IN vc_arr, param_val IN vc_arr);
END owa;
/

CREATE OR REPLACE PACKAGE BODY owa AS
  PROCEDURE init_cgi_env(num_params IN NUMBER, param_name IN vc_arr, param_val IN vc_arr) IS
  BEGIN
    sqling_owa.clear_cgi;
    cgi_var_name.DELETE;
    cgi_var_val.DELETE;
    num_cgi_vars := COALESCE(num_params, 0);
    FOR i IN 1 .. num_cgi_vars LOOP
      sqling_owa.set_cgi(param_name(i), param_val(i));
      cgi_var_name(i) := param_name(i);
      cgi_var_val(i)  := param_val(i);
    END LOOP;
  END;
BEGIN
  -- package state starts afresh with every request, so this runs once per request
  num_cgi_vars := sqling_owa.cgi_count;
  FOR i IN 1 .. num_cgi_vars LOOP
    cgi_var_name(i) := sqling_owa.cgi_name(i);
    cgi_var_val(i)  := sqling_owa.cgi(cgi_var_name(i));
  END LOOP;
END owa;
/

CREATE OR REPLACE PACKAGE owa_util AS
  TYPE ident_arr IS TABLE OF VARCHAR2(30) INDEX BY BINARY_INTEGER;
  TYPE num_arr IS TABLE OF NUMBER INDEX BY BINARY_INTEGER;
  TYPE vc_arr IS TABLE OF VARCHAR2(32000) INDEX BY BINARY_INTEGER;

  FUNCTION get_cgi_env(param_name IN VARCHAR2) RETURN VARCHAR2;
  FUNCTION get_owa_service_path RETURN VARCHAR2;
  FUNCTION get_procedure RETURN VARCHAR2;
  PROCEDURE print_cgi_env;

  PROCEDURE mime_header(ccontent_type IN VARCHAR2 DEFAULT 'text/html',
                        bclose_header IN BOOLEAN DEFAULT TRUE,
                        ccharset      IN VARCHAR2 DEFAULT NULL);
  PROCEDURE redirect_url(curl IN VARCHAR2, bclose_header IN BOOLEAN DEFAULT TRUE);
  PROCEDURE status_line(nstatus       IN INTEGER,
                        creason       IN VARCHAR2 DEFAULT NULL,
                        bclose_header IN BOOLEAN DEFAULT TRUE);
  PROCEDURE http_header_close;

  -- the rest of Oracle's OWA_UTIL
  TYPE dateType IS TABLE OF VARCHAR2(10) INDEX BY BINARY_INTEGER;
  TYPE ip_address IS TABLE OF INTEGER INDEX BY BINARY_INTEGER;
  HTML_TABLE CONSTANT INTEGER := 1;
  PRE_TABLE  CONSTANT INTEGER := 2;

  FUNCTION tablePrint(ctable       IN VARCHAR2,
                      cattributes  IN VARCHAR2 DEFAULT NULL,
                      ntable_type  IN INTEGER  DEFAULT HTML_TABLE,
                      ccolumns     IN VARCHAR2 DEFAULT '*',
                      cclauses     IN VARCHAR2 DEFAULT NULL,
                      ccol_aliases IN VARCHAR2 DEFAULT NULL,
                      nrow_min     IN NUMBER   DEFAULT 0,
                      nrow_max     IN NUMBER   DEFAULT NULL) RETURN BOOLEAN;
  PROCEDURE cellsprint(p_theQuery IN VARCHAR2, p_max_rows IN NUMBER DEFAULT 100,
                       p_format_numbers IN VARCHAR2 DEFAULT NULL);
  PROCEDURE cellsprint(p_theCursor IN INTEGER, p_max_rows IN NUMBER DEFAULT 100,
                       p_format_numbers IN VARCHAR2 DEFAULT NULL);
  PROCEDURE cellsprint(p_theQuery IN VARCHAR2, p_max_rows IN NUMBER, p_format_numbers IN VARCHAR2,
                       p_skip_rec IN NUMBER, p_more_data OUT BOOLEAN);
  PROCEDURE cellsprint(p_theCursor IN INTEGER, p_max_rows IN NUMBER, p_format_numbers IN VARCHAR2,
                       p_skip_rec IN NUMBER, p_more_data OUT BOOLEAN);
  PROCEDURE listprint(p_theQuery IN VARCHAR2, p_cname IN VARCHAR2, p_nsize IN NUMBER,
                      p_multiple IN BOOLEAN DEFAULT FALSE);
  PROCEDURE listprint(p_theCursor IN INTEGER, p_cname IN VARCHAR2, p_nsize IN NUMBER,
                      p_multiple IN BOOLEAN DEFAULT FALSE);
  PROCEDURE calendarprint(p_query IN VARCHAR2, p_mf_only IN VARCHAR2 DEFAULT 'N');
  PROCEDURE calendarprint(p_cursor IN INTEGER, p_mf_only IN VARCHAR2 DEFAULT 'N');
  PROCEDURE choose_date(p_name IN VARCHAR2, p_date IN DATE DEFAULT SYSDATE);
  FUNCTION todate(p_dateArray IN dateType) RETURN DATE;
  FUNCTION bind_variables(theQuery IN VARCHAR2,
    bv1Name IN VARCHAR2 DEFAULT NULL, bv1Value IN VARCHAR2 DEFAULT NULL,
    bv2Name IN VARCHAR2 DEFAULT NULL, bv2Value IN VARCHAR2 DEFAULT NULL,
    bv3Name IN VARCHAR2 DEFAULT NULL, bv3Value IN VARCHAR2 DEFAULT NULL,
    bv4Name IN VARCHAR2 DEFAULT NULL, bv4Value IN VARCHAR2 DEFAULT NULL,
    bv5Name IN VARCHAR2 DEFAULT NULL, bv5Value IN VARCHAR2 DEFAULT NULL,
    bv6Name IN VARCHAR2 DEFAULT NULL, bv6Value IN VARCHAR2 DEFAULT NULL,
    bv7Name IN VARCHAR2 DEFAULT NULL, bv7Value IN VARCHAR2 DEFAULT NULL,
    bv8Name IN VARCHAR2 DEFAULT NULL, bv8Value IN VARCHAR2 DEFAULT NULL,
    bv9Name IN VARCHAR2 DEFAULT NULL, bv9Value IN VARCHAR2 DEFAULT NULL,
    bv10Name IN VARCHAR2 DEFAULT NULL, bv10Value IN VARCHAR2 DEFAULT NULL,
    bv11Name IN VARCHAR2 DEFAULT NULL, bv11Value IN VARCHAR2 DEFAULT NULL,
    bv12Name IN VARCHAR2 DEFAULT NULL, bv12Value IN VARCHAR2 DEFAULT NULL,
    bv13Name IN VARCHAR2 DEFAULT NULL, bv13Value IN VARCHAR2 DEFAULT NULL,
    bv14Name IN VARCHAR2 DEFAULT NULL, bv14Value IN VARCHAR2 DEFAULT NULL,
    bv15Name IN VARCHAR2 DEFAULT NULL, bv15Value IN VARCHAR2 DEFAULT NULL,
    bv16Name IN VARCHAR2 DEFAULT NULL, bv16Value IN VARCHAR2 DEFAULT NULL,
    bv17Name IN VARCHAR2 DEFAULT NULL, bv17Value IN VARCHAR2 DEFAULT NULL,
    bv18Name IN VARCHAR2 DEFAULT NULL, bv18Value IN VARCHAR2 DEFAULT NULL,
    bv19Name IN VARCHAR2 DEFAULT NULL, bv19Value IN VARCHAR2 DEFAULT NULL,
    bv20Name IN VARCHAR2 DEFAULT NULL, bv20Value IN VARCHAR2 DEFAULT NULL,
    bv21Name IN VARCHAR2 DEFAULT NULL, bv21Value IN VARCHAR2 DEFAULT NULL,
    bv22Name IN VARCHAR2 DEFAULT NULL, bv22Value IN VARCHAR2 DEFAULT NULL,
    bv23Name IN VARCHAR2 DEFAULT NULL, bv23Value IN VARCHAR2 DEFAULT NULL,
    bv24Name IN VARCHAR2 DEFAULT NULL, bv24Value IN VARCHAR2 DEFAULT NULL,
    bv25Name IN VARCHAR2 DEFAULT NULL, bv25Value IN VARCHAR2 DEFAULT NULL) RETURN INTEGER;
  PROCEDURE showsource(cname IN VARCHAR2);
  PROCEDURE signature;
  PROCEDURE signature(cname IN VARCHAR2);
  PROCEDURE who_called_me(owner OUT VARCHAR2, name OUT VARCHAR2, lineno OUT NUMBER, caller_t OUT VARCHAR2);
  PROCEDURE showpage;
  FUNCTION get_version RETURN VARCHAR2;
  -- not Oracle's: the whole page so far as one text, read as GET_PAGE reads it (kept
  -- from the engine's first OWA_UTIL)
  FUNCTION get_page_lines RETURN CLOB;
END owa_util;
/

CREATE OR REPLACE PACKAGE BODY owa_util AS
  -- text a printer made, into the page a line at a time, as Oracle's write it
  -- (one buffer row each, so SHOWPAGE shows the lines whole)
  PROCEDURE put_lines(text IN CLOB) IS
    pos PLS_INTEGER := 1;
    at  PLS_INTEGER;
  BEGIN
    WHILE pos <= COALESCE(LENGTH(text), 0) LOOP
      at := INSTR(text, CHR(10), pos);
      IF at = 0 THEN
        htp.prn(SUBSTR(text, pos));
        EXIT;
      END IF;
      htp.p(SUBSTR(text, pos, at - pos));
      pos := at + 1;
    END LOOP;
  END;

  FUNCTION get_cgi_env(param_name IN VARCHAR2) RETURN VARCHAR2 IS
  BEGIN
    RETURN sqling_owa.cgi(param_name);
  END;

  -- The DAD's own path, with the trailing slash: /hr/
  FUNCTION get_owa_service_path RETURN VARCHAR2 IS
  BEGIN
    RETURN sqling_owa.cgi('SCRIPT_NAME') || '/';
  END;

  FUNCTION get_procedure RETURN VARCHAR2 IS
  BEGIN
    RETURN sqling_owa.cgi('SQLING_PROCEDURE');
  END;

  PROCEDURE print_cgi_env IS
    n PLS_INTEGER := sqling_owa.cgi_count;
  BEGIN
    FOR i IN 1 .. n LOOP
      htp.p(sqling_owa.cgi_name(i) || ' = ' || sqling_owa.cgi(sqling_owa.cgi_name(i)) || '<br>');
    END LOOP;
  END;

  PROCEDURE mime_header(ccontent_type IN VARCHAR2 DEFAULT 'text/html',
                        bclose_header IN BOOLEAN DEFAULT TRUE,
                        ccharset      IN VARCHAR2 DEFAULT NULL) IS
  BEGIN
    sqling_owa.headers_written;
    -- a charset only when one is given, as Oracle's (the gateway sends UTF-8 text as such)
    htp.p('Content-type: ' || ccontent_type || CASE WHEN ccharset IS NOT NULL THEN '; charset=' || ccharset END);
    IF bclose_header THEN
      http_header_close;
    END IF;
  END;

  PROCEDURE redirect_url(curl IN VARCHAR2, bclose_header IN BOOLEAN DEFAULT TRUE) IS
  BEGIN
    sqling_owa.headers_written;
    htp.p('Location: ' || curl);
    IF bclose_header THEN
      http_header_close;
    END IF;
  END;

  PROCEDURE status_line(nstatus       IN INTEGER,
                        creason       IN VARCHAR2 DEFAULT NULL,
                        bclose_header IN BOOLEAN DEFAULT TRUE) IS
  BEGIN
    sqling_owa.headers_written;
    htp.p('Status: ' || nstatus || ' ' || creason);
    IF bclose_header THEN
      http_header_close;
    END IF;
  END;

  PROCEDURE http_header_close IS
  BEGIN
    htp.p('');
  END;

  -- The printers build their markup in the gateway (SQLING_OWA.*_PRINT), which
  -- runs the query; a cursor overload hands over a DBMS_SQL cursor already
  -- parsed and bound (bind_variables makes one).
  FUNCTION tablePrint(ctable       IN VARCHAR2,
                      cattributes  IN VARCHAR2 DEFAULT NULL,
                      ntable_type  IN INTEGER  DEFAULT HTML_TABLE,
                      ccolumns     IN VARCHAR2 DEFAULT '*',
                      cclauses     IN VARCHAR2 DEFAULT NULL,
                      ccol_aliases IN VARCHAR2 DEFAULT NULL,
                      nrow_min     IN NUMBER   DEFAULT 0,
                      nrow_max     IN NUMBER   DEFAULT NULL) RETURN BOOLEAN IS
    l VARCHAR2(32767) := sqling_owa.table_print(ctable, cattributes, ntable_type, ccolumns,
                                              cclauses, ccol_aliases, nrow_min, nrow_max);
  BEGIN
    put_lines(SUBSTR(l, 2));
    RETURN SUBSTR(l, 1, 1) = 'M';
  END;

  PROCEDURE cells(p_query IN VARCHAR2, p_cursor IN INTEGER, p_max_rows IN NUMBER,
                  p_format_numbers IN VARCHAR2, p_skip_rec IN NUMBER, p_more OUT BOOLEAN) IS
    l VARCHAR2(32767) := sqling_owa.cells_print(p_query, p_cursor, p_max_rows, p_format_numbers, p_skip_rec);
  BEGIN
    put_lines(SUBSTR(l, 2));
    p_more := SUBSTR(l, 1, 1) = 'M';
  END;

  PROCEDURE cellsprint(p_theQuery IN VARCHAR2, p_max_rows IN NUMBER DEFAULT 100,
                       p_format_numbers IN VARCHAR2 DEFAULT NULL) IS
    more BOOLEAN;
  BEGIN
    cells(p_theQuery, NULL, p_max_rows, p_format_numbers, 0, more);
  END;

  PROCEDURE cellsprint(p_theCursor IN INTEGER, p_max_rows IN NUMBER DEFAULT 100,
                       p_format_numbers IN VARCHAR2 DEFAULT NULL) IS
    more BOOLEAN;
  BEGIN
    cells(NULL, p_theCursor, p_max_rows, p_format_numbers, 0, more);
  END;

  PROCEDURE cellsprint(p_theQuery IN VARCHAR2, p_max_rows IN NUMBER, p_format_numbers IN VARCHAR2,
                       p_skip_rec IN NUMBER, p_more_data OUT BOOLEAN) IS
  BEGIN
    cells(p_theQuery, NULL, p_max_rows, p_format_numbers, p_skip_rec, p_more_data);
  END;

  PROCEDURE cellsprint(p_theCursor IN INTEGER, p_max_rows IN NUMBER, p_format_numbers IN VARCHAR2,
                       p_skip_rec IN NUMBER, p_more_data OUT BOOLEAN) IS
  BEGIN
    cells(NULL, p_theCursor, p_max_rows, p_format_numbers, p_skip_rec, p_more_data);
  END;

  PROCEDURE listprint(p_theQuery IN VARCHAR2, p_cname IN VARCHAR2, p_nsize IN NUMBER,
                      p_multiple IN BOOLEAN DEFAULT FALSE) IS
  BEGIN
    put_lines(sqling_owa.list_print(p_theQuery, NULL, p_cname, p_nsize, CASE WHEN p_multiple THEN 'Y' ELSE 'N' END));
  END;

  PROCEDURE listprint(p_theCursor IN INTEGER, p_cname IN VARCHAR2, p_nsize IN NUMBER,
                      p_multiple IN BOOLEAN DEFAULT FALSE) IS
  BEGIN
    put_lines(sqling_owa.list_print(NULL, p_theCursor, p_cname, p_nsize, CASE WHEN p_multiple THEN 'Y' ELSE 'N' END));
  END;

  PROCEDURE calendarprint(p_query IN VARCHAR2, p_mf_only IN VARCHAR2 DEFAULT 'N') IS
  BEGIN
    put_lines(sqling_owa.calendar_print(p_query, NULL, p_mf_only));
  END;

  PROCEDURE calendarprint(p_cursor IN INTEGER, p_mf_only IN VARCHAR2 DEFAULT 'N') IS
  BEGIN
    put_lines(sqling_owa.calendar_print(NULL, p_cursor, p_mf_only));
  END;

  -- three lists named p_name -- day, month, year -- that arrive as one dateType
  PROCEDURE choose_date(p_name IN VARCHAR2, p_date IN DATE DEFAULT SYSDATE) IS
    d   DATE := COALESCE(p_date, SYSDATE);
    yr  PLS_INTEGER := TO_NUMBER(TO_CHAR(d, 'YYYY'));
    sel VARCHAR2(30);
  BEGIN
    htp.p('<select name="' || htf.escape_sc(p_name) || '" size="1">');
    FOR i IN 1 .. 31 LOOP
      sel := CASE WHEN i = TO_NUMBER(TO_CHAR(d, 'DD')) THEN 'selected="selected" ' END;
      htp.p('<option ' || sel || 'value="' || LPAD(i, 2, '0') || '">' || i || '</option>');
    END LOOP;
    htp.p('</select>');
    htp.p('-');
    htp.p('<select name="' || htf.escape_sc(p_name) || '" size="1">');
    FOR i IN 1 .. 12 LOOP
      sel := CASE WHEN i = TO_NUMBER(TO_CHAR(d, 'MM')) THEN 'selected="selected" ' END;
      htp.p('<option ' || sel || 'value="' || LPAD(i, 2, '0') || '">'
            || UPPER(TO_CHAR(TO_DATE(LPAD(i, 2, '0') || '-01-2000', 'MM-DD-YYYY'), 'MON')) || '</option>');
    END LOOP;
    htp.p('</select>');
    htp.p('-');
    htp.p('<select name="' || htf.escape_sc(p_name) || '" size="1">');
    FOR i IN yr - 5 .. yr + 5 LOOP
      sel := CASE WHEN i = yr THEN 'selected="selected" ' END;
      htp.p('<option ' || sel || 'value="' || i || '">' || i || '</option>');
    END LOOP;
    htp.p('</select>');
  END;

  FUNCTION todate(p_dateArray IN dateType) RETURN DATE IS
  BEGIN
    IF REGEXP_LIKE(p_dateArray(2), '^[0-9]+$') THEN
      RETURN TO_DATE(p_dateArray(1) || '-' || p_dateArray(2) || '-' || p_dateArray(3), 'DD-MM-YYYY');
    END IF;
    RETURN TO_DATE(p_dateArray(1) || '-' || p_dateArray(2) || '-' || p_dateArray(3), 'DD-MON-YYYY');
  END;

  FUNCTION bind_variables(theQuery IN VARCHAR2,
    bv1Name IN VARCHAR2 DEFAULT NULL, bv1Value IN VARCHAR2 DEFAULT NULL,
    bv2Name IN VARCHAR2 DEFAULT NULL, bv2Value IN VARCHAR2 DEFAULT NULL,
    bv3Name IN VARCHAR2 DEFAULT NULL, bv3Value IN VARCHAR2 DEFAULT NULL,
    bv4Name IN VARCHAR2 DEFAULT NULL, bv4Value IN VARCHAR2 DEFAULT NULL,
    bv5Name IN VARCHAR2 DEFAULT NULL, bv5Value IN VARCHAR2 DEFAULT NULL,
    bv6Name IN VARCHAR2 DEFAULT NULL, bv6Value IN VARCHAR2 DEFAULT NULL,
    bv7Name IN VARCHAR2 DEFAULT NULL, bv7Value IN VARCHAR2 DEFAULT NULL,
    bv8Name IN VARCHAR2 DEFAULT NULL, bv8Value IN VARCHAR2 DEFAULT NULL,
    bv9Name IN VARCHAR2 DEFAULT NULL, bv9Value IN VARCHAR2 DEFAULT NULL,
    bv10Name IN VARCHAR2 DEFAULT NULL, bv10Value IN VARCHAR2 DEFAULT NULL,
    bv11Name IN VARCHAR2 DEFAULT NULL, bv11Value IN VARCHAR2 DEFAULT NULL,
    bv12Name IN VARCHAR2 DEFAULT NULL, bv12Value IN VARCHAR2 DEFAULT NULL,
    bv13Name IN VARCHAR2 DEFAULT NULL, bv13Value IN VARCHAR2 DEFAULT NULL,
    bv14Name IN VARCHAR2 DEFAULT NULL, bv14Value IN VARCHAR2 DEFAULT NULL,
    bv15Name IN VARCHAR2 DEFAULT NULL, bv15Value IN VARCHAR2 DEFAULT NULL,
    bv16Name IN VARCHAR2 DEFAULT NULL, bv16Value IN VARCHAR2 DEFAULT NULL,
    bv17Name IN VARCHAR2 DEFAULT NULL, bv17Value IN VARCHAR2 DEFAULT NULL,
    bv18Name IN VARCHAR2 DEFAULT NULL, bv18Value IN VARCHAR2 DEFAULT NULL,
    bv19Name IN VARCHAR2 DEFAULT NULL, bv19Value IN VARCHAR2 DEFAULT NULL,
    bv20Name IN VARCHAR2 DEFAULT NULL, bv20Value IN VARCHAR2 DEFAULT NULL,
    bv21Name IN VARCHAR2 DEFAULT NULL, bv21Value IN VARCHAR2 DEFAULT NULL,
    bv22Name IN VARCHAR2 DEFAULT NULL, bv22Value IN VARCHAR2 DEFAULT NULL,
    bv23Name IN VARCHAR2 DEFAULT NULL, bv23Value IN VARCHAR2 DEFAULT NULL,
    bv24Name IN VARCHAR2 DEFAULT NULL, bv24Value IN VARCHAR2 DEFAULT NULL,
    bv25Name IN VARCHAR2 DEFAULT NULL, bv25Value IN VARCHAR2 DEFAULT NULL) RETURN INTEGER IS
    c INTEGER := dbms_sql.open_cursor;
  BEGIN
    dbms_sql.parse(c, theQuery, dbms_sql.native);
    IF bv1Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv1Name, bv1Value); END IF;
    IF bv2Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv2Name, bv2Value); END IF;
    IF bv3Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv3Name, bv3Value); END IF;
    IF bv4Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv4Name, bv4Value); END IF;
    IF bv5Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv5Name, bv5Value); END IF;
    IF bv6Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv6Name, bv6Value); END IF;
    IF bv7Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv7Name, bv7Value); END IF;
    IF bv8Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv8Name, bv8Value); END IF;
    IF bv9Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv9Name, bv9Value); END IF;
    IF bv10Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv10Name, bv10Value); END IF;
    IF bv11Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv11Name, bv11Value); END IF;
    IF bv12Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv12Name, bv12Value); END IF;
    IF bv13Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv13Name, bv13Value); END IF;
    IF bv14Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv14Name, bv14Value); END IF;
    IF bv15Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv15Name, bv15Value); END IF;
    IF bv16Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv16Name, bv16Value); END IF;
    IF bv17Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv17Name, bv17Value); END IF;
    IF bv18Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv18Name, bv18Value); END IF;
    IF bv19Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv19Name, bv19Value); END IF;
    IF bv20Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv20Name, bv20Value); END IF;
    IF bv21Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv21Name, bv21Value); END IF;
    IF bv22Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv22Name, bv22Value); END IF;
    IF bv23Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv23Name, bv23Value); END IF;
    IF bv24Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv24Name, bv24Value); END IF;
    IF bv25Name IS NOT NULL THEN dbms_sql.bind_variable(c, bv25Name, bv25Value); END IF;
    RETURN c;
  END;

  PROCEDURE showsource(cname IN VARCHAR2) IS
    src VARCHAR2(32767) := sqling_owa.source_of(cname);
  BEGIN
    htp.p('<h1>Source code for ' || htf.escape_sc(cname) || '</h1>');
    htp.p('<pre>');
    htp.prn(htf.escape_sc(src));
    htp.p('</pre>');
    signature;
  END;

  PROCEDURE signature IS
  BEGIN
    htp.p('<hr />');
    htp.p('This page was produced by the ');
    htp.p('<b>PL/SQL Web ToolKit</b> on ' || TO_CHAR(SYSDATE, 'Month DD, YYYY HH:MI PM') || '<br />');
  END;

  PROCEDURE signature(cname IN VARCHAR2) IS
  BEGIN
    signature;
    htp.p('<a href="' || get_owa_service_path || 'owa_util.showsource?cname=' || cname
          || '">View PL/SQL source code</a>');
  END;

  -- the caller of the unit that calls this, read from the PL/SQL call stack
  PROCEDURE who_called_me(owner OUT VARCHAR2, name OUT VARCHAR2, lineno OUT NUMBER, caller_t OUT VARCHAR2) IS
    stack VARCHAR2(32767) := dbms_utility.format_call_stack;
    line  VARCHAR2(4000);
    n     PLS_INTEGER := 0;
    at    PLS_INTEGER;
  BEGIN
    -- lines after the 3-line heading: this procedure, its caller, the caller's caller
    LOOP
      at := INSTR(stack, CHR(10));
      EXIT WHEN at = 0;
      line := SUBSTR(stack, 1, at - 1);
      stack := SUBSTR(stack, at + 1);
      n := n + 1;
      IF n = 6 THEN
        -- handle, line, then what is running: 0x7585e660<TAB>   3  procedure HR.EMP_ADD
        lineno := TO_NUMBER(REGEXP_SUBSTR(line, '^\S+\s+([0-9]+)', 1, 1, NULL, 1));
        line := TRIM(REGEXP_SUBSTR(line, '^\S+\s+[0-9]+\s+(.*)$', 1, 1, NULL, 1));
        IF LOWER(line) LIKE 'anonymous block%' THEN
          caller_t := 'ANONYMOUS BLOCK';
        ELSE
          caller_t := UPPER(REGEXP_SUBSTR(line, '^(package body|package|procedure|function|trigger|type body)', 1, 1, 'i'));
          line := TRIM(SUBSTR(line, COALESCE(LENGTH(caller_t), 0) + 1));
          IF INSTR(line, '.') > 0 THEN
            owner := SUBSTR(line, 1, INSTR(line, '.') - 1);
            name  := SUBSTR(line, INSTR(line, '.') + 1);
          ELSE
            name := line;
          END IF;
        END IF;
        RETURN;
      END IF;
    END LOOP;
  END;

  -- the page so far, to DBMS_OUTPUT (SQL*Plus testing a page)
  -- the page so far, headers and all, to DBMS_OUTPUT a row at a time, each without
  -- the line break that ends it (the blank one after the header too: SQL*Plus does
  -- not show it, Oracle's writes it), and the buffer read
  PROCEDURE showpage IS
    pg htp.htbuf_arr;
    n  INTEGER := 99999999;
  BEGIN
    htp.get_page(pg, n);
    FOR i IN 1 .. COALESCE(n, 0) LOOP
      dbms_output.put_line(CASE WHEN SUBSTR(pg(i), -1) = CHR(10)
                                THEN SUBSTR(pg(i), 1, LENGTH(pg(i)) - 1) ELSE pg(i) END);
    END LOOP;
  END;

  FUNCTION get_page_lines RETURN CLOB IS
    pg   htp.htbuf_arr;
    n    INTEGER := 99999999;
    page CLOB;
  BEGIN
    htp.get_page(pg, n);
    FOR i IN 1 .. COALESCE(n, 0) LOOP
      page := page || pg(i);
    END LOOP;
    RETURN page;
  END;

  FUNCTION get_version RETURN VARCHAR2 IS
  BEGIN
    RETURN '3.0.0.0.0';
  END;
END owa_util;
/

CREATE OR REPLACE PACKAGE owa_cookie AS
  TYPE vc_arr IS TABLE OF VARCHAR2(4000) INDEX BY BINARY_INTEGER;
  TYPE cookie IS RECORD (
    name     VARCHAR2(4000),
    vals     vc_arr,
    num_vals INTEGER
  );

  FUNCTION get(name IN VARCHAR2) RETURN cookie;
  PROCEDURE get_all(names OUT vc_arr, vals OUT vc_arr, num_vals OUT INTEGER);
  PROCEDURE send(name    IN VARCHAR2,
                 value   IN VARCHAR2,
                 expires IN DATE     DEFAULT NULL,
                 path    IN VARCHAR2 DEFAULT NULL,
                 domain  IN VARCHAR2 DEFAULT NULL,
                 secure  IN VARCHAR2 DEFAULT NULL);
  PROCEDURE remove(name IN VARCHAR2, val IN VARCHAR2, path IN VARCHAR2 DEFAULT NULL);
END owa_cookie;
/

CREATE OR REPLACE PACKAGE BODY owa_cookie AS
  FUNCTION get(name IN VARCHAR2) RETURN cookie IS
    result cookie;
  BEGIN
    result.name := name;
    result.num_vals := 0;
    FOR i IN 1 .. sqling_owa.cookie_count LOOP
      IF sqling_owa.cookie_name(i) = name THEN
        result.num_vals := result.num_vals + 1;
        result.vals(result.num_vals) := sqling_owa.cookie_value(i);
      END IF;
    END LOOP;
    RETURN result;
  END;

  PROCEDURE get_all(names OUT vc_arr, vals OUT vc_arr, num_vals OUT INTEGER) IS
  BEGIN
    num_vals := sqling_owa.cookie_count;
    FOR i IN 1 .. num_vals LOOP
      names(i) := sqling_owa.cookie_name(i);
      vals(i) := sqling_owa.cookie_value(i);
    END LOOP;
  END;

  -- Inside an open header: between owa_util.mime_header(bclose_header =>
  -- FALSE) and owa_util.http_header_close, as Oracle requires.
  PROCEDURE send(name    IN VARCHAR2,
                 value   IN VARCHAR2,
                 expires IN DATE     DEFAULT NULL,
                 path    IN VARCHAR2 DEFAULT NULL,
                 domain  IN VARCHAR2 DEFAULT NULL,
                 secure  IN VARCHAR2 DEFAULT NULL) IS
    line VARCHAR2(32000) := 'Set-Cookie: ' || name || '=' || value;
  BEGIN
    IF expires IS NOT NULL THEN
      line := line || '; expires=' || sqling_owa.http_date(expires);
    END IF;
    IF path IS NOT NULL THEN
      line := line || '; path=' || path;
    END IF;
    IF domain IS NOT NULL THEN
      line := line || '; domain=' || domain;
    END IF;
    IF secure IS NOT NULL THEN
      line := line || '; secure';
    END IF;
    htp.p(line);
  END;

  PROCEDURE remove(name IN VARCHAR2, val IN VARCHAR2, path IN VARCHAR2 DEFAULT NULL) IS
  BEGIN
    htp.p('Set-Cookie: ' || name || '=' || val
          || '; expires=Thu, 01 Jan 1970 00:00:00 GMT'
          || CASE WHEN path IS NOT NULL THEN '; path=' || path END);
  END;
END owa_cookie;
/

-- ============================================================================
-- OWA_TEXT: text as rows -- what OWA_PATTERN works on a page at a time
-- ============================================================================
CREATE OR REPLACE PACKAGE owa_text AS
  TYPE vc_arr  IS TABLE OF VARCHAR2(32767) INDEX BY BINARY_INTEGER;
  TYPE int_arr IS TABLE OF INTEGER INDEX BY BINARY_INTEGER;
  TYPE multi_line IS RECORD (
    rows        vc_arr,
    num_rows    INTEGER,
    partial_row BOOLEAN
  );
  TYPE row_list IS RECORD (
    rows     int_arr,
    num_rows INTEGER
  );

  PROCEDURE stream2multi(stream IN VARCHAR2, mline OUT multi_line);
  PROCEDURE add2multi(stream IN VARCHAR2, mline IN OUT multi_line, continue IN BOOLEAN DEFAULT TRUE);
  PROCEDURE new_row_list(rlist OUT row_list);
  FUNCTION new_row_list RETURN row_list;
  PROCEDURE print_multi(mline IN multi_line);
  PROCEDURE print_row_list(rlist IN row_list);
END owa_text;
/

CREATE OR REPLACE PACKAGE BODY owa_text AS
  PROCEDURE stream2multi(stream IN VARCHAR2, mline OUT multi_line) IS
  BEGIN
    mline.num_rows := 0;
    mline.partial_row := FALSE;
    add2multi(stream, mline, FALSE);
  END;

  -- each line of the stream a row; a stream not ending in a newline leaves a
  -- partial row, which the next stream continues when continue is TRUE
  PROCEDURE add2multi(stream IN VARCHAR2, mline IN OUT multi_line, continue IN BOOLEAN DEFAULT TRUE) IS
    rest VARCHAR2(32767) := stream;
    at   PLS_INTEGER;
    part VARCHAR2(32767);
  BEGIN
    mline.num_rows := COALESCE(mline.num_rows, 0);
    IF rest IS NULL THEN
      RETURN;
    END IF;
    LOOP
      at := INSTR(rest, CHR(10));
      part := CASE WHEN at > 0 THEN SUBSTR(rest, 1, at) ELSE rest END;
      IF continue AND COALESCE(mline.partial_row, FALSE) AND mline.num_rows > 0 THEN
        mline.rows(mline.num_rows) := mline.rows(mline.num_rows) || part;
      ELSE
        mline.num_rows := mline.num_rows + 1;
        mline.rows(mline.num_rows) := part;
      END IF;
      mline.partial_row := at = 0;
      EXIT WHEN at = 0 OR at = LENGTH(rest);
      rest := SUBSTR(rest, at + 1);
    END LOOP;
    IF at > 0 AND at = LENGTH(rest) THEN
      mline.partial_row := FALSE;
    END IF;
  END;

  PROCEDURE new_row_list(rlist OUT row_list) IS
  BEGIN
    rlist.num_rows := 0;
  END;

  FUNCTION new_row_list RETURN row_list IS
    r row_list;
  BEGIN
    r.num_rows := 0;
    RETURN r;
  END;

  PROCEDURE print_multi(mline IN multi_line) IS
  BEGIN
    FOR i IN 1 .. COALESCE(mline.num_rows, 0) LOOP
      htp.prn(mline.rows(i));
    END LOOP;
  END;

  PROCEDURE print_row_list(rlist IN row_list) IS
  BEGIN
    FOR i IN 1 .. COALESCE(rlist.num_rows, 0) LOOP
      htp.p(rlist.rows(i));
    END LOOP;
  END;
END owa_text;
/

-- ============================================================================
-- OWA_PATTERN: the toolkit's regular expressions (MATCH, AMATCH, CHANGE, GETPAT)
-- ============================================================================
CREATE OR REPLACE PACKAGE owa_pattern AS
  TYPE pattern IS TABLE OF VARCHAR2(4000) INDEX BY BINARY_INTEGER;

  FUNCTION match(line IN VARCHAR2, pat IN VARCHAR2, flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN;
  FUNCTION match(line IN VARCHAR2, pat IN OUT pattern, flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN;
  FUNCTION match(line IN VARCHAR2, pat IN VARCHAR2, backrefs OUT owa_text.vc_arr,
                 flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN;
  FUNCTION match(line IN VARCHAR2, pat IN OUT pattern, backrefs OUT owa_text.vc_arr,
                 flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN;
  FUNCTION match(mline IN owa_text.multi_line, pat IN VARCHAR2, rlist OUT owa_text.row_list,
                 flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN;
  FUNCTION match(mline IN owa_text.multi_line, pat IN OUT pattern, rlist OUT owa_text.row_list,
                 flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN;

  FUNCTION amatch(line IN VARCHAR2, from_loc IN INTEGER, pat IN VARCHAR2,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER;
  FUNCTION amatch(line IN VARCHAR2, from_loc IN INTEGER, pat IN OUT pattern,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER;
  FUNCTION amatch(line IN VARCHAR2, from_loc IN INTEGER, pat IN VARCHAR2, backrefs OUT owa_text.vc_arr,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER;
  FUNCTION amatch(line IN VARCHAR2, from_loc IN INTEGER, pat IN OUT pattern, backrefs OUT owa_text.vc_arr,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER;

  FUNCTION change(line IN OUT VARCHAR2, from_str IN VARCHAR2, to_str IN VARCHAR2,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER;
  PROCEDURE change(line IN OUT VARCHAR2, from_str IN VARCHAR2, to_str IN VARCHAR2,
                   flags IN VARCHAR2 DEFAULT NULL);
  FUNCTION change(mline IN OUT owa_text.multi_line, from_str IN VARCHAR2, to_str IN VARCHAR2,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER;
  PROCEDURE change(mline IN OUT owa_text.multi_line, from_str IN VARCHAR2, to_str IN VARCHAR2,
                   flags IN VARCHAR2 DEFAULT NULL);

  PROCEDURE getpat(arg IN VARCHAR2, pat IN OUT pattern);
END owa_pattern;
/

CREATE OR REPLACE PACKAGE BODY owa_pattern AS
  -- SQLING_OWA.PAT_SEARCH answers 'start|end|group1<US>group2...' or NULL
  FUNCTION search(line IN VARCHAR2, pat IN VARCHAR2, flags IN VARCHAR2, from_loc IN INTEGER,
                  anchored IN INTEGER, backrefs OUT owa_text.vc_arr) RETURN INTEGER IS
    r    VARCHAR2(32767) := sqling_owa.pat_search(line, pat, flags, from_loc, anchored);
    rest VARCHAR2(32767);
    at   PLS_INTEGER;
    n    PLS_INTEGER := 0;
  BEGIN
    IF r IS NULL THEN
      RETURN 0;
    END IF;
    rest := SUBSTR(r, INSTR(r, '|', 1, 2) + 1);
    IF rest IS NOT NULL OR INSTR(r, '|', 1, 2) < LENGTH(r) THEN
      LOOP
        at := INSTR(rest, CHR(31));
        n := n + 1;
        backrefs(n) := CASE WHEN at > 0 THEN SUBSTR(rest, 1, at - 1) ELSE rest END;
        EXIT WHEN at = 0;
        rest := SUBSTR(rest, at + 1);
      END LOOP;
    END IF;
    -- AMATCH answers the position after the match; MATCH only whether it matched
    RETURN TO_NUMBER(SUBSTR(r, INSTR(r, '|') + 1, INSTR(r, '|', 1, 2) - INSTR(r, '|') - 1));
  END;

  FUNCTION pat_text(pat IN pattern) RETURN VARCHAR2 IS
  BEGIN
    RETURN CASE WHEN pat.EXISTS(1) THEN pat(1) END;
  END;

  FUNCTION match(line IN VARCHAR2, pat IN VARCHAR2, flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN IS
    b owa_text.vc_arr;
  BEGIN
    RETURN search(line, pat, flags, 1, 0, b) > 0;
  END;

  FUNCTION match(line IN VARCHAR2, pat IN OUT pattern, flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN IS
    b owa_text.vc_arr;
  BEGIN
    RETURN search(line, pat_text(pat), flags, 1, 0, b) > 0;
  END;

  FUNCTION match(line IN VARCHAR2, pat IN VARCHAR2, backrefs OUT owa_text.vc_arr,
                 flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN IS
  BEGIN
    RETURN search(line, pat, flags, 1, 0, backrefs) > 0;
  END;

  FUNCTION match(line IN VARCHAR2, pat IN OUT pattern, backrefs OUT owa_text.vc_arr,
                 flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN IS
  BEGIN
    RETURN search(line, pat_text(pat), flags, 1, 0, backrefs) > 0;
  END;

  -- the rows of a multi_line that match, in rlist
  FUNCTION match(mline IN owa_text.multi_line, pat IN VARCHAR2, rlist OUT owa_text.row_list,
                 flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN IS
    b owa_text.vc_arr;
  BEGIN
    rlist.num_rows := 0;
    FOR i IN 1 .. COALESCE(mline.num_rows, 0) LOOP
      IF search(mline.rows(i), pat, flags, 1, 0, b) > 0 THEN
        rlist.num_rows := rlist.num_rows + 1;
        rlist.rows(rlist.num_rows) := i;
      END IF;
    END LOOP;
    RETURN rlist.num_rows > 0;
  END;

  FUNCTION match(mline IN owa_text.multi_line, pat IN OUT pattern, rlist OUT owa_text.row_list,
                 flags IN VARCHAR2 DEFAULT NULL) RETURN BOOLEAN IS
  BEGIN
    RETURN match(mline, pat_text(pat), rlist, flags);
  END;

  FUNCTION amatch(line IN VARCHAR2, from_loc IN INTEGER, pat IN VARCHAR2,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER IS
    b owa_text.vc_arr;
  BEGIN
    RETURN search(line, pat, flags, from_loc, 1, b);
  END;

  FUNCTION amatch(line IN VARCHAR2, from_loc IN INTEGER, pat IN OUT pattern,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER IS
    b owa_text.vc_arr;
  BEGIN
    RETURN search(line, pat_text(pat), flags, from_loc, 1, b);
  END;

  FUNCTION amatch(line IN VARCHAR2, from_loc IN INTEGER, pat IN VARCHAR2, backrefs OUT owa_text.vc_arr,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER IS
  BEGIN
    RETURN search(line, pat, flags, from_loc, 1, backrefs);
  END;

  FUNCTION amatch(line IN VARCHAR2, from_loc IN INTEGER, pat IN OUT pattern, backrefs OUT owa_text.vc_arr,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER IS
  BEGIN
    RETURN search(line, pat_text(pat), flags, from_loc, 1, backrefs);
  END;

  -- SQLING_OWA.PAT_CHANGE answers 'count|new line'
  FUNCTION change(line IN OUT VARCHAR2, from_str IN VARCHAR2, to_str IN VARCHAR2,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER IS
    r VARCHAR2(32767) := sqling_owa.pat_change(line, from_str, to_str, flags);
  BEGIN
    line := SUBSTR(r, INSTR(r, '|') + 1);
    RETURN TO_NUMBER(SUBSTR(r, 1, INSTR(r, '|') - 1));
  END;

  PROCEDURE change(line IN OUT VARCHAR2, from_str IN VARCHAR2, to_str IN VARCHAR2,
                   flags IN VARCHAR2 DEFAULT NULL) IS
    n INTEGER;
  BEGIN
    n := change(line, from_str, to_str, flags);
  END;

  FUNCTION change(mline IN OUT owa_text.multi_line, from_str IN VARCHAR2, to_str IN VARCHAR2,
                  flags IN VARCHAR2 DEFAULT NULL) RETURN INTEGER IS
    total INTEGER := 0;
    row_text VARCHAR2(32767);
  BEGIN
    FOR i IN 1 .. COALESCE(mline.num_rows, 0) LOOP
      row_text := mline.rows(i);
      total := total + change(row_text, from_str, to_str, flags);
      mline.rows(i) := row_text;
    END LOOP;
    RETURN total;
  END;

  PROCEDURE change(mline IN OUT owa_text.multi_line, from_str IN VARCHAR2, to_str IN VARCHAR2,
                   flags IN VARCHAR2 DEFAULT NULL) IS
    n INTEGER;
  BEGIN
    n := change(mline, from_str, to_str, flags);
  END;

  -- the "compiled" pattern is the pattern itself: Python's re compiles and caches it
  PROCEDURE getpat(arg IN VARCHAR2, pat IN OUT pattern) IS
  BEGIN
    pat.DELETE;
    pat(1) := arg;
  END;
END owa_pattern;
/

-- ============================================================================
-- OWA_IMAGE: where an image input was clicked -- a POINT parameter takes the
-- name.x and name.y fields the browser sends
-- ============================================================================
CREATE OR REPLACE PACKAGE owa_image AS
  TYPE point IS TABLE OF VARCHAR2(32767) INDEX BY BINARY_INTEGER;
  null_point point;
  FUNCTION get_x(p IN point) RETURN INTEGER;
  FUNCTION get_y(p IN point) RETURN INTEGER;
END owa_image;
/

CREATE OR REPLACE PACKAGE BODY owa_image AS
  FUNCTION get_x(p IN point) RETURN INTEGER IS
  BEGIN
    RETURN CASE WHEN p.EXISTS(1) THEN TO_NUMBER(p(1)) END;
  END;

  FUNCTION get_y(p IN point) RETURN INTEGER IS
  BEGIN
    RETURN CASE WHEN p.EXISTS(2) THEN TO_NUMBER(p(2)) END;
  END;
END owa_image;
/

-- ============================================================================
-- OWA_OPT_LOCK: optimistic locking -- a row's values carried in the form, checked
-- against the row when the form comes back, or a checksum of them
-- ============================================================================
CREATE OR REPLACE PACKAGE owa_opt_lock AS
  TYPE vcArray IS TABLE OF VARCHAR2(2000) INDEX BY BINARY_INTEGER;

  FUNCTION checksum(p_buff IN VARCHAR2) RETURN NUMBER;
  FUNCTION checksum(p_owner IN VARCHAR2, p_tname IN VARCHAR2, p_rowid IN ROWID) RETURN NUMBER;
  FUNCTION get_rowid(p_old_values IN vcArray) RETURN ROWID;
  PROCEDURE store_values(p_owner IN VARCHAR2, p_tname IN VARCHAR2, p_rowid IN ROWID);
  FUNCTION verify_values(p_old_values IN vcArray) RETURN BOOLEAN;
END owa_opt_lock;
/

CREATE OR REPLACE PACKAGE BODY owa_opt_lock AS
  TYPE t_names IS TABLE OF VARCHAR2(128) INDEX BY BINARY_INTEGER;

  FUNCTION qualified(p_owner IN VARCHAR2, p_tname IN VARCHAR2) RETURN VARCHAR2 IS
  BEGIN
    RETURN CASE WHEN p_owner IS NOT NULL THEN p_owner || '.' END || p_tname;
  END;

  FUNCTION columns_of(p_owner IN VARCHAR2, p_tname IN VARCHAR2) RETURN t_names IS
    names t_names;
  BEGIN
    SELECT column_name BULK COLLECT INTO names
      FROM all_tab_columns
     WHERE table_name = UPPER(p_tname)
       AND (p_owner IS NULL OR owner = UPPER(p_owner))
     ORDER BY column_id;
    RETURN names;
  END;

  -- the row's columns, each as text, in column order
  FUNCTION row_values(p_owner IN VARCHAR2, p_tname IN VARCHAR2, p_rowid IN ROWID) RETURN vcArray IS
    names t_names := columns_of(p_owner, p_tname);
    vals  vcArray;
    v     VARCHAR2(2000);
  BEGIN
    FOR i IN 1 .. names.COUNT LOOP
      EXECUTE IMMEDIATE 'SELECT TO_CHAR(' || names(i) || ') FROM ' || qualified(p_owner, p_tname)
                        || ' WHERE ROWID = :r' INTO v USING p_rowid;
      vals(i) := v;
    END LOOP;
    RETURN vals;
  END;

  FUNCTION checksum(p_buff IN VARCHAR2) RETURN NUMBER IS
  BEGIN
    RETURN sqling_owa.checksum(p_buff);
  END;

  FUNCTION checksum(p_owner IN VARCHAR2, p_tname IN VARCHAR2, p_rowid IN ROWID) RETURN NUMBER IS
    vals vcArray := row_values(p_owner, p_tname, p_rowid);
    buf  VARCHAR2(32767);
  BEGIN
    FOR i IN 1 .. vals.COUNT LOOP
      buf := buf || vals(i) || CHR(31);
    END LOOP;
    RETURN sqling_owa.checksum(buf);
  END;

  -- the hidden fields store_values writes: owner, table, rowid, then each column
  FUNCTION get_rowid(p_old_values IN vcArray) RETURN ROWID IS
  BEGIN
    RETURN p_old_values(3);
  END;

  PROCEDURE store_values(p_owner IN VARCHAR2, p_tname IN VARCHAR2, p_rowid IN ROWID) IS
    vals vcArray := row_values(p_owner, p_tname, p_rowid);
    fld  VARCHAR2(200) := 'old_' || p_tname;
  BEGIN
    htp.formHidden(fld, p_owner);
    htp.formHidden(fld, p_tname);
    htp.formHidden(fld, p_rowid);
    FOR i IN 1 .. vals.COUNT LOOP
      htp.formHidden(fld, vals(i));
    END LOOP;
  END;

  -- TRUE when the row still has the values the form was drawn with
  FUNCTION verify_values(p_old_values IN vcArray) RETURN BOOLEAN IS
    now_vals vcArray;
  BEGIN
    now_vals := row_values(p_old_values(1), p_old_values(2), p_old_values(3));
    IF now_vals.COUNT <> p_old_values.COUNT - 3 THEN
      RETURN FALSE;
    END IF;
    FOR i IN 1 .. now_vals.COUNT LOOP
      IF COALESCE(now_vals(i), CHR(0)) <> COALESCE(p_old_values(i + 3), CHR(0)) THEN
        RETURN FALSE;
      END IF;
    END LOOP;
    RETURN TRUE;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RETURN FALSE;                    -- the row is gone
  END;
END owa_opt_lock;
/

-- ============================================================================
-- OWA_CACHE: validation (ETag) and expires-based caching of a page
-- ============================================================================
CREATE OR REPLACE PACKAGE owa_cache AS
  system_level CONSTANT VARCHAR2(6) := 'SYSTEM';
  user_level   CONSTANT VARCHAR2(4) := 'USER';

  PROCEDURE disable;
  FUNCTION get_etag RETURN VARCHAR2;
  FUNCTION get_level RETURN VARCHAR2;
  PROCEDURE set_cache(p_etag IN VARCHAR2, p_level IN VARCHAR2);
  PROCEDURE set_expires(p_expires IN NUMBER, p_level IN VARCHAR2);
  PROCEDURE set_not_modified;
  PROCEDURE set_surrogate_control(p_value IN VARCHAR2);
END owa_cache;
/

CREATE OR REPLACE PACKAGE BODY owa_cache AS
  -- the If-None-Match the browser sent: the tag of the copy it has
  FUNCTION get_etag RETURN VARCHAR2 IS
  BEGIN
    RETURN TRIM(BOTH '"' FROM owa_util.get_cgi_env('HTTP_IF_NONE_MATCH'));
  END;

  FUNCTION get_level RETURN VARCHAR2 IS
  BEGIN
    RETURN CASE WHEN owa_util.get_cgi_env('HTTP_IF_NONE_MATCH') IS NOT NULL THEN system_level END;
  END;

  PROCEDURE disable IS
  BEGIN
    sqling_owa.add_header('Cache-Control', 'no-store');
  END;

  -- USER level: one browser's copy (private); SYSTEM: any cache may keep it (public)
  PROCEDURE set_cache(p_etag IN VARCHAR2, p_level IN VARCHAR2) IS
  BEGIN
    sqling_owa.add_header('ETag', '"' || p_etag || '"');
    sqling_owa.add_header('Cache-Control',
                        CASE WHEN UPPER(p_level) = user_level THEN 'private' ELSE 'public' END || ', no-cache');
  END;

  -- p_expires in minutes, as Oracle's
  PROCEDURE set_expires(p_expires IN NUMBER, p_level IN VARCHAR2) IS
  BEGIN
    sqling_owa.add_header('Cache-Control',
                        CASE WHEN UPPER(p_level) = user_level THEN 'private' ELSE 'public' END
                        || ', max-age=' || ROUND(COALESCE(p_expires, 0) * 60));
  END;

  -- the browser's copy is current: answer 304 with no page
  PROCEDURE set_not_modified IS
  BEGIN
    sqling_owa.set_status(304);
  END;

  PROCEDURE set_surrogate_control(p_value IN VARCHAR2) IS
  BEGIN
    sqling_owa.add_header('Surrogate-Control', p_value);
  END;
END owa_cache;
/

-- ============================================================================
-- OWA_SEC: who is signing in, and how the gateway decides whether they may.
-- The scheme is set where Oracle's applications set it -- in their OWA_CUSTOM
-- package's initialization -- and the gateway acts on it before every call:
--   NO_CHECK     nothing is checked (and there is no OWA_CUSTOM: this)
--   GLOBAL       OWA_CUSTOM.AUTHORIZE decides for every procedure
--   PER_PACKAGE  the called package's AUTHORIZE decides (OWA_CUSTOM.AUTHORIZE for
--                a procedure in no package)
--   CUSTOM       OWA_CUSTOM.AUTHORIZE in the application's own schema -- here, as GLOBAL
-- A FALSE answer is a 401 asking for HTTP Basic sign-in to the protection realm.
-- ============================================================================
CREATE OR REPLACE PACKAGE owa_sec AS
  NO_CHECK    CONSTANT PLS_INTEGER := 1;
  GLOBAL      CONSTANT PLS_INTEGER := 2;
  PER_PACKAGE CONSTANT PLS_INTEGER := 3;
  CUSTOM      CONSTANT PLS_INTEGER := 4;

  PROCEDURE set_authorization(scheme IN PLS_INTEGER);
  FUNCTION get_user_id RETURN VARCHAR2;
  FUNCTION get_password RETURN VARCHAR2;
  FUNCTION get_client_ip RETURN owa_util.ip_address;
  FUNCTION get_client_hostname RETURN VARCHAR2;
  PROCEDURE set_protection_realm(realm IN VARCHAR2);

  -- for the gateway: the scheme in force
  FUNCTION get_authorization RETURN PLS_INTEGER;
END owa_sec;
/

CREATE OR REPLACE PACKAGE BODY owa_sec AS
  g_scheme PLS_INTEGER := NO_CHECK;

  PROCEDURE set_authorization(scheme IN PLS_INTEGER) IS
  BEGIN
    g_scheme := scheme;
  END;

  FUNCTION get_authorization RETURN PLS_INTEGER IS
  BEGIN
    RETURN g_scheme;
  END;

  FUNCTION get_user_id RETURN VARCHAR2 IS
  BEGIN
    RETURN sqling_owa.auth_user;
  END;

  FUNCTION get_password RETURN VARCHAR2 IS
  BEGIN
    RETURN sqling_owa.auth_password;
  END;

  FUNCTION get_client_ip RETURN owa_util.ip_address IS
    ip   owa_util.ip_address;
    addr VARCHAR2(100) := owa_util.get_cgi_env('REMOTE_ADDR');
  BEGIN
    FOR i IN 1 .. 4 LOOP
      ip(i) := TO_NUMBER(REGEXP_SUBSTR(addr, '[0-9]+', 1, i));
    END LOOP;
    RETURN ip;
  END;

  FUNCTION get_client_hostname RETURN VARCHAR2 IS
  BEGIN
    RETURN COALESCE(owa_util.get_cgi_env('REMOTE_HOST'), owa_util.get_cgi_env('REMOTE_ADDR'));
  END;

  PROCEDURE set_protection_realm(realm IN VARCHAR2) IS
  BEGIN
    sqling_owa.set_realm(realm);
  END;
END owa_sec;
/
