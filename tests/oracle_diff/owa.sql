--- mime_header_showpage
DECLARE n owa.vc_arr; v owa.vc_arr; BEGIN owa.init_cgi_env(0, n, v); htp.init; owa_util.mime_header('text/plain'); htp.p('hi'); owa_util.showpage; END;
/
--- plain_page_default_header
DECLARE n owa.vc_arr; v owa.vc_arr; BEGIN owa.init_cgi_env(0, n, v); htp.init; htp.p('<p>plain</p>'); htp.p('two'); owa_util.showpage; END;
/
--- showpage_twice
DECLARE n owa.vc_arr; v owa.vc_arr; BEGIN owa.init_cgi_env(0, n, v); htp.init; htp.p('a'); owa_util.showpage; owa_util.showpage; END;
/
--- get_cgi_env_after_init
DECLARE n owa.vc_arr; v owa.vc_arr; BEGIN n(1) := 'REQUEST_METHOD'; v(1) := 'GET'; owa.init_cgi_env(1, n, v); DBMS_OUTPUT.PUT_LINE('[' || owa_util.get_cgi_env('REQUEST_METHOD') || '|' || owa_util.get_cgi_env('SERVER_NAME') || ']'); END;
/
--- mime_header_open_then_cookie_line
DECLARE n owa.vc_arr; v owa.vc_arr; BEGIN owa.init_cgi_env(0, n, v); htp.init; owa_util.mime_header('text/html', FALSE, 'utf-8'); htp.p('X-Extra: 1'); owa_util.http_header_close; htp.p('body'); owa_util.showpage; END;
/
--- tableprint_showpage
CREATE TABLE emp_t (id NUMBER, name VARCHAR2(20));
INSERT INTO emp_t VALUES (1, 'Ann');
INSERT INTO emp_t VALUES (2, 'Bob');
DECLARE n owa.vc_arr; v owa.vc_arr; more BOOLEAN; BEGIN owa.init_cgi_env(0, n, v); htp.init; more := owa_util.tablePrint('emp_t', 'BORDER', owa_util.html_table, 'id, name', 'order by id'); owa_util.showpage; END;
/
--- cellsprint_showpage
CREATE TABLE emp_t (id NUMBER, name VARCHAR2(20));
INSERT INTO emp_t VALUES (1, 'Ann');
DECLARE n owa.vc_arr; v owa.vc_arr; BEGIN owa.init_cgi_env(0, n, v); htp.init; owa_util.cellsprint('select id, name from emp_t'); owa_util.showpage; END;
/
--- owa_pattern_change
DECLARE s VARCHAR2(50) := 'Hello World'; n INTEGER; BEGIN n := owa_pattern.change(s, 'o', '[&]', 'g'); DBMS_OUTPUT.PUT_LINE(n || ' ' || s); END;
/
--- owa_text_stream
DECLARE m owa_text.multi_line; BEGIN owa_text.stream2multi('a' || CHR(10) || 'b', m); DBMS_OUTPUT.PUT_LINE(m.num_rows); END;
/
--- tableprint_star_and_pre
CREATE TABLE emp_t (id NUMBER, name VARCHAR2(20));
INSERT INTO emp_t VALUES (1, 'Ann');
DECLARE n owa.vc_arr; v owa.vc_arr; more BOOLEAN; BEGIN owa.init_cgi_env(0, n, v); htp.init; more := owa_util.tablePrint('emp_t', NULL, owa_util.html_table, '*'); owa_util.showpage; END;
/
--- listprint_showpage
CREATE TABLE emp_t (id NUMBER, name VARCHAR2(20));
INSERT INTO emp_t VALUES (1, 'Ann');
INSERT INTO emp_t VALUES (2, 'Bob');
DECLARE n owa.vc_arr; v owa.vc_arr; BEGIN owa.init_cgi_env(0, n, v); htp.init; owa_util.listprint('select id, name, CASE WHEN id = 2 THEN 1 END from emp_t order by id', 'p_emp', 2, FALSE); owa_util.showpage; END;
/
--- calendarprint_showpage
CREATE TABLE ev (d DATE, what VARCHAR2(10));
INSERT INTO ev VALUES (DATE '2026-02-03', 'demo');
DECLARE n owa.vc_arr; v owa.vc_arr; BEGIN owa.init_cgi_env(0, n, v); htp.init; owa_util.calendarprint('select d, what, NULL from ev'); owa_util.showpage; END;
/
