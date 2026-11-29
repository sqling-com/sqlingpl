--- 11g_continue
BEGIN FOR i IN 1 .. 5 LOOP CONTINUE WHEN MOD(i, 2) = 0; DBMS_OUTPUT.PUT_LINE(i); END LOOP; END;
/
--- 11g_simple_integer
DECLARE n SIMPLE_INTEGER := 2147483647; BEGIN n := n + 1; DBMS_OUTPUT.PUT_LINE(n); END;
/
--- 11g_sequence_in_expression
CREATE SEQUENCE s START WITH 7;
DECLARE v NUMBER; BEGIN v := s.NEXTVAL; DBMS_OUTPUT.PUT_LINE(v || ' ' || s.CURRVAL); END;
/
--- 11g_named_notation_in_sql
CREATE OR REPLACE FUNCTION f(a NUMBER, b NUMBER DEFAULT 10) RETURN NUMBER IS BEGIN RETURN a * 100 + b; END;
/
-- query
SELECT f(b => 2, a => 1), f(3) FROM dual;
--- 11g_compound_trigger
CREATE TABLE t (n NUMBER);
CREATE OR REPLACE TRIGGER t_ct FOR INSERT ON t COMPOUND TRIGGER
  cnt PLS_INTEGER := 0;
  BEFORE STATEMENT IS BEGIN DBMS_OUTPUT.PUT_LINE('before stmt'); END BEFORE STATEMENT;
  AFTER EACH ROW IS BEGIN cnt := cnt + 1; END AFTER EACH ROW;
  AFTER STATEMENT IS BEGIN DBMS_OUTPUT.PUT_LINE('rows ' || cnt); END AFTER STATEMENT;
END;
/
BEGIN INSERT INTO t SELECT level FROM dual CONNECT BY level <= 3; END;
/
--- 11g_follows_trigger
CREATE TABLE t (n NUMBER);
CREATE OR REPLACE TRIGGER t_a BEFORE INSERT ON t FOR EACH ROW BEGIN DBMS_OUTPUT.PUT_LINE('a'); END;
/
CREATE OR REPLACE TRIGGER t_b BEFORE INSERT ON t FOR EACH ROW FOLLOWS t_a BEGIN DBMS_OUTPUT.PUT_LINE('b'); END;
/
BEGIN INSERT INTO t VALUES (1); END;
/
--- 11g_follows_precedes_chain
CREATE TABLE t (n NUMBER, s VARCHAR2(40));
CREATE OR REPLACE TRIGGER t_y BEFORE INSERT ON t FOR EACH ROW BEGIN :NEW.s := :NEW.s || 'y'; END;
/
CREATE OR REPLACE TRIGGER t_z BEFORE INSERT ON t FOR EACH ROW FOLLOWS t_y BEGIN :NEW.s := :NEW.s || 'z'; END;
/
CREATE OR REPLACE TRIGGER t_m BEFORE INSERT ON t FOR EACH ROW FOLLOWS t_z BEGIN :NEW.s := :NEW.s || 'm'; END;
/
CREATE OR REPLACE TRIGGER t_a BEFORE INSERT ON t FOR EACH ROW FOLLOWS t_m BEGIN :NEW.s := :NEW.s || 'a'; END;
/
INSERT INTO t VALUES (1, '');
-- query
SELECT s FROM t;
--- 11g_precedes_refused
CREATE TABLE t (n NUMBER);
CREATE OR REPLACE TRIGGER t_b BEFORE INSERT ON t FOR EACH ROW BEGIN NULL; END;
/
CREATE OR REPLACE TRIGGER t_a BEFORE INSERT ON t FOR EACH ROW PRECEDES t_b BEGIN NULL; END;
/
--- 11g_result_cache
CREATE OR REPLACE FUNCTION sq(n NUMBER) RETURN NUMBER RESULT_CACHE IS BEGIN RETURN n * n; END;
/
BEGIN DBMS_OUTPUT.PUT_LINE(sq(4) + sq(4)); END;
/
--- old_pipelined
CREATE OR REPLACE TYPE num_tab AS TABLE OF NUMBER;
/
CREATE OR REPLACE FUNCTION gen(n NUMBER) RETURN num_tab PIPELINED IS BEGIN FOR i IN 1 .. n LOOP PIPE ROW (i * 10); END LOOP; RETURN; END;
/
-- query
SELECT column_value FROM TABLE(gen(3)) ORDER BY 1;
--- old_table_of_collection
CREATE OR REPLACE TYPE num_tab AS TABLE OF NUMBER;
/
DECLARE v num_tab := num_tab(3, 1, 2); s NUMBER; BEGIN SELECT SUM(column_value) INTO s FROM TABLE(v); DBMS_OUTPUT.PUT_LINE(s); END;
/
--- old_multiset
CREATE OR REPLACE TYPE num_tab AS TABLE OF NUMBER;
/
DECLARE a num_tab := num_tab(1, 2, 2, 3); b num_tab := num_tab(2, 4); r num_tab;
BEGIN r := a MULTISET UNION DISTINCT b; DBMS_OUTPUT.PUT_LINE(r.COUNT);
  r := a MULTISET INTERSECT b; DBMS_OUTPUT.PUT_LINE(r.COUNT || ':' || r(1));
  r := a MULTISET EXCEPT b; DBMS_OUTPUT.PUT_LINE(r.COUNT);
  DBMS_OUTPUT.PUT_LINE(CASE WHEN 3 MEMBER OF a THEN 'member' END || ' ' || CARDINALITY(a) || ' ' || CARDINALITY(SET(a)));
END;
/
--- old_object_type
CREATE OR REPLACE TYPE pt AS OBJECT (x NUMBER, y NUMBER, MEMBER FUNCTION len RETURN NUMBER,
  CONSTRUCTOR FUNCTION pt(s NUMBER) RETURN SELF AS RESULT);
/
CREATE OR REPLACE TYPE BODY pt AS
  MEMBER FUNCTION len RETURN NUMBER IS BEGIN RETURN SQRT(x * x + y * y); END;
  CONSTRUCTOR FUNCTION pt(s NUMBER) RETURN SELF AS RESULT IS BEGIN x := s; y := s; RETURN; END;
END;
/
DECLARE p pt := pt(3, 4); q pt := pt(1); BEGIN DBMS_OUTPUT.PUT_LINE(p.len || ' ' || q.x || q.y); END;
/
--- old_bulk_limit_forall_save_exceptions
CREATE TABLE t (n NUMBER CHECK (n < 3));
DECLARE TYPE nt IS TABLE OF NUMBER; v nt := nt(1, 2, 3, 1); BEGIN
  FORALL i IN 1 .. v.COUNT SAVE EXCEPTIONS INSERT INTO t VALUES (v(i));
EXCEPTION WHEN OTHERS THEN
  DBMS_OUTPUT.PUT_LINE(SQL%BULK_EXCEPTIONS.COUNT || ' at ' || SQL%BULK_EXCEPTIONS(1).ERROR_INDEX);
END;
/
-- query
SELECT COUNT(*) FROM t;
--- old_dbms_sql_to_refcursor
DECLARE c INTEGER := DBMS_SQL.OPEN_CURSOR; r SYS_REFCURSOR; n NUMBER; d INTEGER;
BEGIN DBMS_SQL.PARSE(c, 'SELECT 42 FROM dual', DBMS_SQL.NATIVE); d := DBMS_SQL.EXECUTE(c);
  r := DBMS_SQL.TO_REFCURSOR(c); FETCH r INTO n; DBMS_OUTPUT.PUT_LINE(n); CLOSE r; END;
/
--- 12c_return_result
DECLARE r SYS_REFCURSOR; BEGIN OPEN r FOR SELECT 1 AS a FROM dual; DBMS_SQL.RETURN_RESULT(r); END;
/
--- 12c_utl_call_stack
CREATE OR REPLACE PACKAGE cs AS PROCEDURE p; END;
/
CREATE OR REPLACE PACKAGE BODY cs AS PROCEDURE p IS BEGIN
  DBMS_OUTPUT.PUT_LINE(UTL_CALL_STACK.CONCATENATE_SUBPROGRAM(UTL_CALL_STACK.SUBPROGRAM(1)) || ' depth ' || UTL_CALL_STACK.DYNAMIC_DEPTH
                       || ' line ' || UTL_CALL_STACK.UNIT_LINE(1));
END; END;
/
BEGIN cs.p; END;
/
--- 12c_accessible_by_member
CREATE OR REPLACE PACKAGE api AS PROCEDURE pub; PROCEDURE priv ACCESSIBLE BY (PACKAGE api, PROCEDURE ok_caller); END;
/
CREATE OR REPLACE PACKAGE BODY api AS PROCEDURE pub IS BEGIN priv; END; PROCEDURE priv ACCESSIBLE BY (PACKAGE api, PROCEDURE ok_caller) IS BEGIN DBMS_OUTPUT.PUT_LINE('priv ran'); END; END;
/
CREATE OR REPLACE PROCEDURE ok_caller IS BEGIN api.priv; END;
/
BEGIN api.pub; ok_caller; END;
/
BEGIN api.priv; END;
/
--- 12c_utl_call_stack_frames
CREATE OR REPLACE PACKAGE cs2 AS PROCEDURE p; END;
/
CREATE OR REPLACE PACKAGE BODY cs2 AS PROCEDURE p IS
  PROCEDURE inner_p IS BEGIN
    DBMS_OUTPUT.PUT_LINE(UTL_CALL_STACK.CONCATENATE_SUBPROGRAM(UTL_CALL_STACK.SUBPROGRAM(1)) || ' ' || UTL_CALL_STACK.UNIT_TYPE(1) || ' ' || UTL_CALL_STACK.LEXICAL_DEPTH(1));
    FOR d IN 1 .. UTL_CALL_STACK.DYNAMIC_DEPTH LOOP
      DBMS_OUTPUT.PUT_LINE(d || ' ' || UTL_CALL_STACK.CONCATENATE_SUBPROGRAM(UTL_CALL_STACK.SUBPROGRAM(d)) || ' ' || UTL_CALL_STACK.UNIT_LINE(d));
    END LOOP;
  END;
BEGIN inner_p;
  BEGIN RAISE NO_DATA_FOUND; EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE(UTL_CALL_STACK.ERROR_DEPTH || ' ' || UTL_CALL_STACK.ERROR_NUMBER(1) || ' [' || UTL_CALL_STACK.ERROR_MSG(1) || '] ' || UTL_CALL_STACK.BACKTRACE_LINE(1)); END;
END; END;
/
BEGIN cs2.p; END;
/
--- 12c_return_result_two
DECLARE r SYS_REFCURSOR; r2 SYS_REFCURSOR; BEGIN OPEN r FOR SELECT 1 AS a FROM dual; DBMS_SQL.RETURN_RESULT(r);
OPEN r2 FOR SELECT 'x' AS b, 2 AS c FROM dual; DBMS_OUTPUT.PUT_LINE('out'); DBMS_SQL.RETURN_RESULT(r2); END;
/
--- 12c_pragma_udf
CREATE OR REPLACE FUNCTION dbl(n NUMBER) RETURN NUMBER IS PRAGMA UDF; BEGIN RETURN n * 2; END;
/
-- query
SELECT dbl(21) FROM dual;
--- 12c_accessible_by
CREATE OR REPLACE PACKAGE helper ACCESSIBLE BY (PROCEDURE caller) AS FUNCTION v RETURN NUMBER; END;
/
CREATE OR REPLACE PACKAGE BODY helper AS FUNCTION v RETURN NUMBER IS BEGIN RETURN 5; END; END;
/
CREATE OR REPLACE PROCEDURE caller IS BEGIN DBMS_OUTPUT.PUT_LINE(helper.v); END;
/
BEGIN caller; END;
/
--- 12c_accessible_by_refuses
CREATE OR REPLACE PACKAGE helper ACCESSIBLE BY (PROCEDURE caller) AS FUNCTION v RETURN NUMBER; END;
/
CREATE OR REPLACE PACKAGE BODY helper AS FUNCTION v RETURN NUMBER IS BEGIN RETURN 5; END; END;
/
BEGIN DBMS_OUTPUT.PUT_LINE(helper.v); END;
/
--- 12c_boolean_bind_in_dynamic_plsql
DECLARE b BOOLEAN := TRUE; r VARCHAR2(5);
BEGIN EXECUTE IMMEDIATE 'BEGIN :r := CASE WHEN :b THEN ''yes'' ELSE ''no'' END; END;' USING OUT r, IN b; DBMS_OUTPUT.PUT_LINE(r); END;
/
--- 12c_table_of_package_assoc_array
CREATE OR REPLACE PACKAGE pk AS TYPE rec IS RECORD (k NUMBER, v VARCHAR2(5)); TYPE aa IS TABLE OF rec INDEX BY PLS_INTEGER; END;
/
DECLARE a pk.aa; s VARCHAR2(20);
BEGIN a(1).k := 1; a(1).v := 'x'; a(2).k := 2; a(2).v := 'y';
  SELECT LISTAGG(v, ',') WITHIN GROUP (ORDER BY k) INTO s FROM TABLE(a); DBMS_OUTPUT.PUT_LINE(s); END;
/
--- 122_pragma_deprecate
CREATE OR REPLACE PROCEDURE old_p IS PRAGMA DEPRECATE(old_p, 'use new_p'); BEGIN DBMS_OUTPUT.PUT_LINE('still runs'); END;
/
BEGIN old_p; END;
/
--- 122_long_identifiers
DECLARE a_variable_name_well_past_thirty_characters_long NUMBER := 1;
BEGIN DBMS_OUTPUT.PUT_LINE(a_variable_name_well_past_thirty_characters_long); END;
/
--- 122_static_expression_length
CREATE OR REPLACE PACKAGE k AS c_len CONSTANT PLS_INTEGER := 5; END;
/
DECLARE v VARCHAR2(k.c_len); BEGIN v := 'abcde'; DBMS_OUTPUT.PUT_LINE(LENGTH(v)); END;
/
--- 122_json_object_t
DECLARE o JSON_OBJECT_T := JSON_OBJECT_T('{"a":1,"b":{"c":"x"}}'); a JSON_ARRAY_T;
BEGIN o.put('d', 'new'); DBMS_OUTPUT.PUT_LINE(o.get_number('a') || ' ' || o.get_object('b').get_string('c'));
  a := JSON_ARRAY_T('[1,2]'); a.append(3); DBMS_OUTPUT.PUT_LINE(a.get_size || ' ' || CASE WHEN o.has('d') THEN 'has d' END);
  DBMS_OUTPUT.PUT_LINE(o.to_string); END;
/
--- 122_json_keys
DECLARE o JSON_OBJECT_T := JSON_OBJECT_T('{"z":1,"a":2}'); k JSON_KEY_LIST;
BEGIN k := o.get_keys; FOR i IN 1 .. k.COUNT LOOP DBMS_OUTPUT.PUT_LINE(k(i)); END LOOP; END;
/
--- 122_json_types_more
DECLARE o JSON_OBJECT_T := JSON_OBJECT_T('{"n":1.50,"s":"t","b":true,"z":null,"inner":{"k":1},"arr":[1,"two",{"x":3}]}');
  i JSON_OBJECT_T; a JSON_ARRAY_T; c JSON_OBJECT_T; k JSON_KEY_LIST; v VARCHAR2(200);
BEGIN
  DBMS_OUTPUT.PUT_LINE(o.get_number('n') || '|' || o.get_string('n') || '|' || COALESCE(TO_CHAR(o.get_number('s')), 'null')
    || '|' || CASE WHEN o.get_boolean('b') THEN 'T' END || '|' || o.get_type('z') || '|' || o.get_type('arr') || '|' || o.get_size);
  i := o.get_object('inner'); i.put('added', 2);
  a := o.get_array('arr'); a.append(4); a.put(0, 'first'); a.remove(2);
  DBMS_OUTPUT.PUT_LINE(a.get_size || '|' || a.get_string(0) || '|' || a.get_number(1) || '|' || a.get_type(1) || '|' || a.get(2).to_string);
  c := o.clone; c.put('n', 9); o.rename_key('s', 'str'); o.remove('z');
  k := o.get_keys; FOR x IN 1 .. k.COUNT LOOP v := v || k(x) || ','; END LOOP;
  DBMS_OUTPUT.PUT_LINE(v || ' ' || CASE WHEN o.has('str') AND NOT o.has('s') THEN 'renamed' END);
  DBMS_OUTPUT.PUT_LINE(o.to_string);
  DBMS_OUTPUT.PUT_LINE(c.get_number('n') || ' ' || COALESCE(TO_CHAR(o.get_number('missing')), 'null'));
  v := o.to_string; SELECT JSON_VALUE(v, '$.inner.added') INTO v FROM dual; DBMS_OUTPUT.PUT_LINE('sql ' || v);
END;
/
--- 122_json_wrong_kind
DECLARE o JSON_OBJECT_T; BEGIN o := JSON_OBJECT_T('[1,2]'); END;
/
--- 122_json_element_parse
DECLARE e JSON_ELEMENT_T := JSON_ELEMENT_T.parse('[{"x":1}]');
BEGIN DBMS_OUTPUT.PUT_LINE(CASE WHEN e.is_array THEN 'array' END || ' ' || TREAT(e AS JSON_ARRAY_T).get_size); END;
/
--- 18c_qualified_record
DECLARE TYPE r_t IS RECORD (a NUMBER, b VARCHAR2(5)); r r_t;
BEGIN r := r_t(a => 1, b => 'x'); DBMS_OUTPUT.PUT_LINE(r.a || r.b); r := r_t(2, 'y'); DBMS_OUTPUT.PUT_LINE(r.a || r.b); END;
/
--- 18c_qualified_assoc_array
DECLARE TYPE aa IS TABLE OF VARCHAR2(5) INDEX BY PLS_INTEGER; a aa;
BEGIN a := aa(1 => 'a', 5 => 'e'); DBMS_OUTPUT.PUT_LINE(a.COUNT || ' ' || a(5) || ' ' || a.LAST); END;
/
--- 18c_qualified_string_keys
DECLARE TYPE aa IS TABLE OF NUMBER INDEX BY VARCHAR2(10); a aa;
BEGIN a := aa('x' => 1, 'y' => 2); DBMS_OUTPUT.PUT_LINE(a('y') || ' ' || a.FIRST); END;
/
--- 18c_dbms_session_sleep
BEGIN DBMS_SESSION.SLEEP(0.01); DBMS_OUTPUT.PUT_LINE('slept'); END;
/
--- 18c_private_temporary_table
CREATE PRIVATE TEMPORARY TABLE ora$ptt_x (n NUMBER) ON COMMIT PRESERVE DEFINITION;
INSERT INTO ora$ptt_x VALUES (1);
-- query
SELECT COUNT(*) FROM ora$ptt_x;
--- 21c_for_by_step
BEGIN FOR i IN 1 .. 10 BY 3 LOOP DBMS_OUTPUT.PUT_LINE(i); END LOOP; END;
/
--- 21c_for_multiple_controls
BEGIN FOR i IN 1 .. 2, 10 .. 11, REVERSE 20 .. 21 LOOP DBMS_OUTPUT.PUT_LINE(i); END LOOP; END;
/
--- 21c_for_while
DECLARE s NUMBER := 0; BEGIN FOR i IN 1 .. 100 WHILE s < 10 LOOP s := s + i; END LOOP; DBMS_OUTPUT.PUT_LINE(s); END;
/
--- 21c_for_when
BEGIN FOR i IN 1 .. 10 WHEN MOD(i, 4) = 0 LOOP DBMS_OUTPUT.PUT_LINE(i); END LOOP; END;
/
--- 21c_for_values_of
DECLARE TYPE nt IS TABLE OF VARCHAR2(5); v nt := nt('a', 'b', 'c');
BEGIN FOR x IN VALUES OF v LOOP DBMS_OUTPUT.PUT_LINE(x); END LOOP; END;
/
--- 21c_for_indices_of
DECLARE TYPE aa IS TABLE OF VARCHAR2(5) INDEX BY PLS_INTEGER; v aa;
BEGIN v(3) := 'c'; v(7) := 'g'; FOR i IN INDICES OF v LOOP DBMS_OUTPUT.PUT_LINE(i); END LOOP; END;
/
--- 21c_for_pairs_of
DECLARE TYPE aa IS TABLE OF VARCHAR2(5) INDEX BY VARCHAR2(5); v aa;
BEGIN v('k1') := 'x'; v('k2') := 'y'; FOR k, val IN PAIRS OF v LOOP DBMS_OUTPUT.PUT_LINE(k || '=' || val); END LOOP; END;
/
--- 21c_for_typed_iterand
BEGIN FOR i NUMBER(3,1) IN 1 .. 2 BY 0.5 LOOP DBMS_OUTPUT.PUT_LINE(i); END LOOP; END;
/
--- 21c_for_mutable_iterand
BEGIN FOR i MUTABLE IN 1 .. 10 LOOP DBMS_OUTPUT.PUT_LINE(i); i := i + 4; END LOOP; END;
/
--- 21c_qualified_with_iterator
DECLARE TYPE nt IS TABLE OF NUMBER; v nt;
BEGIN v := nt(FOR i IN 1 .. 4 => i * i); DBMS_OUTPUT.PUT_LINE(v.COUNT || ' ' || v(4)); END;
/
--- 21c_qualified_index_iterator
DECLARE TYPE aa IS TABLE OF NUMBER INDEX BY PLS_INTEGER; v aa;
BEGIN v := aa(FOR i IN 1 .. 3 INDEX i * 10 => i); DBMS_OUTPUT.PUT_LINE(v.FIRST || ' ' || v.LAST || ' ' || v(20)); END;
/
--- 21c_qualified_sequence
DECLARE TYPE nt IS TABLE OF NUMBER; v nt;
BEGIN v := nt(FOR i IN 1 .. 3 SEQUENCE => i + 100); DBMS_OUTPUT.PUT_LINE(v(1) || ' ' || v(3)); END;
/
--- 21c_iteration_mix
CREATE OR REPLACE TYPE num_tab AS TABLE OF NUMBER;
/
CREATE TABLE t (n NUMBER, s VARCHAR2(5));
INSERT INTO t VALUES (1, 'a');
INSERT INTO t VALUES (2, 'b');
DECLARE v num_tab := num_tab(FOR i IN 1 .. 5 WHEN MOD(i, 2) = 1 SEQUENCE => i * 10);
  TYPE aa IS TABLE OF VARCHAR2(5) INDEX BY PLS_INTEGER; a aa;
  TYPE rt IS RECORD (x NUMBER, y VARCHAR2(5)); r rt;
BEGIN
  DBMS_OUTPUT.PUT_LINE(v.COUNT || ':' || v(1) || ',' || v(2) || ',' || v(3));
  FOR rec IN VALUES OF (SELECT n, s FROM t ORDER BY n) LOOP DBMS_OUTPUT.PUT_LINE(rec.n || rec.s); END LOOP;
  FOR i IN 1, REPEAT i * 3 WHILE i < 50 LOOP DBMS_OUTPUT.PUT_LINE('r' || i); END LOOP;
  a := aa(FOR i IN 1 .. 3 INDEX i * 2 => TO_CHAR(i), 100 => 'z');
  DBMS_OUTPUT.PUT_LINE(a.COUNT || a(6) || a(100));
  r := rt(y => 'q', x => 5); DBMS_OUTPUT.PUT_LINE(r.x || r.y);
  FOR i IN REVERSE 1 .. 7 BY 3 LOOP DBMS_OUTPUT.PUT_LINE('rev' || i); END LOOP;
  <<outer>> FOR i IN 1 .. 3, 10 .. 12 LOOP CONTINUE WHEN i = 2; EXIT outer WHEN i = 11; DBMS_OUTPUT.PUT_LINE('c' || i); END LOOP;
  FOR i IN 1.4 .. 3.6 LOOP DBMS_OUTPUT.PUT_LINE('b' || i); END LOOP;
  FOR i IN 1 .. 3 BY 0.5 LOOP DBMS_OUTPUT.PUT_LINE('h' || i); END LOOP;
END;
/
--- 21c_iterand_immutable
BEGIN FOR i IN 1 .. 3 BY 1 LOOP i := 5; END LOOP; END;
/
--- 21c_json_type_plsql
DECLARE j JSON := JSON('{"a":[1,2]}'); BEGIN DBMS_OUTPUT.PUT_LINE(JSON_SERIALIZE(j)); END;
/
--- 23ai_boolean_into_sql
CREATE TABLE t (b BOOLEAN);
DECLARE v BOOLEAN := FALSE; n NUMBER; BEGIN INSERT INTO t VALUES (v); INSERT INTO t VALUES (NOT v);
  SELECT COUNT(*) INTO n FROM t WHERE b; DBMS_OUTPUT.PUT_LINE(n); END;
/
--- 23ai_to_char_boolean
DECLARE b BOOLEAN := TRUE; BEGIN DBMS_OUTPUT.PUT_LINE(TO_CHAR(b) || ' ' || TO_NUMBER(b)); END;
/
--- 23ai_select_without_from_in_plsql
DECLARE n NUMBER; BEGIN SELECT 6 * 7 INTO n; DBMS_OUTPUT.PUT_LINE(n); END;
/
--- 23ai_case_dangling_predicates
DECLARE n NUMBER := 7; BEGIN DBMS_OUTPUT.PUT_LINE(CASE n WHEN < 5 THEN 'small' WHEN IN (6, 7) THEN 'six-seven' ELSE 'big' END); END;
/
--- 23ai_case_dangling_more
CREATE OR REPLACE FUNCTION pick(n NUMBER) RETURN NUMBER IS BEGIN DBMS_OUTPUT.PUT_LINE('pick ' || n); RETURN n; END;
/
DECLARE
  s VARCHAR2(10) := 'apple';
  FUNCTION kind(n NUMBER) RETURN VARCHAR2 IS BEGIN
    RETURN CASE n WHEN IS NULL THEN 'null' WHEN 0, 1 THEN 'bit' WHEN BETWEEN 2 AND 9 THEN 'digit'
      WHEN NOT IN (10, 11) THEN CASE WHEN n < 0 THEN 'negative' ELSE 'other' END ELSE 'ten-ish' END;
  END;
BEGIN
  DBMS_OUTPUT.PUT_LINE(kind(NULL) || ' ' || kind(1) || ' ' || kind(5) || ' ' || kind(10) || ' ' || kind(-3) || ' ' || kind(50));
  CASE s WHEN LIKE 'a%' THEN DBMS_OUTPUT.PUT_LINE('starts with a'); WHEN 'pear' THEN NULL; END CASE;
  DBMS_OUTPUT.PUT_LINE(CASE pick(4) WHEN > 5 THEN 'big' WHEN > 3 THEN 'mid' ELSE 'small' END);
  DBMS_OUTPUT.PUT_LINE(TO_CHAR(FALSE) || ' ' || TO_NUMBER(FALSE) || ' [' || TO_CHAR(CAST(NULL AS BOOLEAN)) || ']');
END;
/
--- 23ai_case_statement_dangling
DECLARE n NUMBER := 12; BEGIN CASE n WHEN > 10 THEN DBMS_OUTPUT.PUT_LINE('over ten'); ELSE DBMS_OUTPUT.PUT_LINE('ten or less'); END CASE; END;
/
--- 23ai_if_not_exists_plsql
CREATE PROCEDURE IF NOT EXISTS p IS BEGIN DBMS_OUTPUT.PUT_LINE('one'); END;
/
CREATE PROCEDURE IF NOT EXISTS p IS BEGIN DBMS_OUTPUT.PUT_LINE('two'); END;
/
BEGIN p; END;
/
--- 23ai_drop_if_exists_plsql
DROP PROCEDURE IF EXISTS nothing_here;
DROP PACKAGE IF EXISTS nothing_either;
BEGIN DBMS_OUTPUT.PUT_LINE('ok'); END;
/
--- old_ref_cursor_strong
DECLARE TYPE rc IS REF CURSOR RETURN dual%ROWTYPE; c rc; r dual%ROWTYPE;
BEGIN OPEN c FOR SELECT * FROM dual; FETCH c INTO r; DBMS_OUTPUT.PUT_LINE(r.dummy); CLOSE c; END;
/
--- old_autonomous_transaction
CREATE TABLE log_t (m VARCHAR2(10));
CREATE OR REPLACE PROCEDURE log_it(m VARCHAR2) IS PRAGMA AUTONOMOUS_TRANSACTION; BEGIN INSERT INTO log_t VALUES (m); COMMIT; END;
/
BEGIN log_it('kept'); INSERT INTO log_t VALUES ('undone'); ROLLBACK; END;
/
-- query
SELECT m FROM log_t;
--- old_exception_init_and_raise
DECLARE e EXCEPTION; PRAGMA EXCEPTION_INIT(e, -20123);
BEGIN RAISE_APPLICATION_ERROR(-20123, 'custom'); EXCEPTION WHEN e THEN DBMS_OUTPUT.PUT_LINE(SQLCODE || ' ' || SQLERRM); END;
/
--- old_varray_and_nested_methods
DECLARE TYPE va IS VARRAY(3) OF NUMBER; v va := va(1, 2); TYPE nt IS TABLE OF NUMBER; n nt := nt(1, 2, 3);
BEGIN v.EXTEND; v(3) := 3; n.DELETE(2); DBMS_OUTPUT.PUT_LINE(v.LIMIT || ' ' || v.COUNT || ' ' || n.COUNT || ' ' || n.NEXT(1) || ' ' || CASE WHEN n.EXISTS(2) THEN 'y' ELSE 'n' END); END;
/
--- old_cursor_variables_and_attributes
DECLARE CURSOR c(p NUMBER) IS SELECT level n FROM dual CONNECT BY level <= p; r c%ROWTYPE;
BEGIN OPEN c(3); LOOP FETCH c INTO r; EXIT WHEN c%NOTFOUND; END LOOP; DBMS_OUTPUT.PUT_LINE(c%ROWCOUNT || ' ' || r.n); CLOSE c; END;
/
--- old_execute_immediate_bulk
DECLARE TYPE nt IS TABLE OF NUMBER; v nt;
BEGIN EXECUTE IMMEDIATE 'SELECT level FROM dual CONNECT BY level <= :n' BULK COLLECT INTO v USING 4; DBMS_OUTPUT.PUT_LINE(v.COUNT); END;
/
--- old_goto_and_labels
BEGIN <<outer>> FOR i IN 1 .. 3 LOOP FOR j IN 1 .. 3 LOOP EXIT outer WHEN j = 2 AND i = 2; DBMS_OUTPUT.PUT_LINE(i || j); END LOOP; END LOOP; GOTO done; DBMS_OUTPUT.PUT_LINE('skipped'); <<done>> DBMS_OUTPUT.PUT_LINE('done'); END;
/
--- old_nocopy_and_out
CREATE OR REPLACE PROCEDURE bump(n IN OUT NOCOPY NUMBER) IS BEGIN n := n + 1; END;
/
DECLARE v NUMBER := 1; BEGIN bump(v); bump(v); DBMS_OUTPUT.PUT_LINE(v); END;
/
--- old_conditional_compilation
BEGIN $IF DBMS_DB_VERSION.VER_LE_11 $THEN DBMS_OUTPUT.PUT_LINE('old'); $ELSE DBMS_OUTPUT.PUT_LINE('new'); $END END;
/
--- old_conditional_inquiries
CREATE OR REPLACE PACKAGE cc_cfg IS
  debug CONSTANT BOOLEAN := TRUE;
  lvl CONSTANT PLS_INTEGER := 3;
END cc_cfg;
/
CREATE OR REPLACE PROCEDURE cc_p IS
BEGIN
  $IF cc_cfg.debug AND cc_cfg.lvl >= 3 $THEN
    DBMS_OUTPUT.PUT_LINE($$PLSQL_UNIT || ' ' || $$PLSQL_UNIT_TYPE || ' line ' || $$PLSQL_LINE);
    $IF $$no_such_flag IS NULL $THEN DBMS_OUTPUT.PUT_LINE('unset flag is null'); $END
  $ELSIF cc_cfg.lvl = 2 $THEN
    DBMS_OUTPUT.PUT_LINE('two');
  $ELSE
    $ERROR 'not compiled' $END
  $END
END;
/
BEGIN cc_p; DBMS_OUTPUT.PUT_LINE('[' || $$PLSQL_UNIT || '] ' || $$PLSQL_UNIT_TYPE || ' ' || $$PLSQL_LINE
  || ' v' || DBMS_DB_VERSION.VERSION); END;
/
--- old_conditional_error
BEGIN $IF DBMS_DB_VERSION.VERSION < 10 $THEN NULL; $ELSE $ERROR 'needs 9i: ' || $$PLSQL_LINE $END $END END;
/
--- old_object_methods
CREATE OR REPLACE TYPE acct AS OBJECT (
  id NUMBER, owner VARCHAR2(20), bal NUMBER,
  CONSTRUCTOR FUNCTION acct(p_owner VARCHAR2) RETURN SELF AS RESULT,
  MEMBER PROCEDURE deposit(n NUMBER),
  MEMBER FUNCTION describe RETURN VARCHAR2,
  MEMBER FUNCTION richer(other acct) RETURN BOOLEAN,
  STATIC FUNCTION opened(p_owner VARCHAR2, p_bal NUMBER) RETURN acct
);
/
CREATE OR REPLACE TYPE BODY acct AS
  CONSTRUCTOR FUNCTION acct(p_owner VARCHAR2) RETURN SELF AS RESULT IS
  BEGIN SELF.id := 0; owner := p_owner; bal := 0; RETURN; END;
  MEMBER PROCEDURE deposit(n NUMBER) IS BEGIN bal := bal + n; END deposit;
  MEMBER FUNCTION describe RETURN VARCHAR2 IS BEGIN RETURN owner || ':' || bal; END;
  MEMBER FUNCTION richer(other acct) RETURN BOOLEAN IS BEGIN RETURN bal > other.bal; END;
  STATIC FUNCTION opened(p_owner VARCHAR2, p_bal NUMBER) RETURN acct IS
    a acct := acct(p_owner);
  BEGIN a.deposit(p_bal); RETURN a; END;
END;
/
DECLARE
  a acct := acct('ann');
  b acct := acct(7, 'bob', 50);
  c acct;
  TYPE acct_list IS TABLE OF acct;
  l acct_list := acct_list();
BEGIN
  a.deposit(10); a.deposit(5);
  DBMS_OUTPUT.PUT_LINE(a.describe || ' ' || b.describe() || ' ' || a.id || b.id);
  c := acct.opened('cy', 99);
  DBMS_OUTPUT.PUT_LINE(c.describe || CASE WHEN c.richer(b) THEN ' richer' END || CASE WHEN a.richer(b) THEN ' no' ELSE ' poorer' END);
  l.EXTEND; l(1) := c; l(1).deposit(1);
  DBMS_OUTPUT.PUT_LINE(l(1).describe);
  b.bal := 1; DBMS_OUTPUT.PUT_LINE(b.describe || c.describe);
  c := b; c.deposit(2); DBMS_OUTPUT.PUT_LINE(b.describe || c.describe);
END;
/
--- old_pipelined_records
CREATE TABLE emp (id NUMBER, name VARCHAR2(10), sal NUMBER);
INSERT INTO emp VALUES (1, 'Ann', 100);
INSERT INTO emp VALUES (2, 'Bob', 200);
CREATE OR REPLACE PACKAGE rpt AS
  TYPE row_t IS RECORD (name VARCHAR2(10), doubled NUMBER);
  TYPE tab_t IS TABLE OF row_t;
  FUNCTION get_rows(p_min NUMBER) RETURN tab_t PIPELINED;
END;
/
CREATE OR REPLACE PACKAGE BODY rpt AS
  FUNCTION get_rows(p_min NUMBER) RETURN tab_t PIPELINED IS
    r row_t;
  BEGIN
    FOR e IN (SELECT name, sal FROM emp WHERE sal >= p_min ORDER BY id) LOOP
      r.name := e.name; r.doubled := e.sal * 2; PIPE ROW (r);
    END LOOP;
    RETURN;
  END;
END;
/
DECLARE n NUMBER := 150; c NUMBER; s VARCHAR2(40);
BEGIN SELECT COUNT(*) INTO c FROM TABLE(rpt.get_rows(n));
  SELECT LISTAGG(x.name || '=' || x.doubled, ',') WITHIN GROUP (ORDER BY x.name) INTO s
    FROM emp e JOIN TABLE(rpt.get_rows(0)) x ON x.name = e.name;
  DBMS_OUTPUT.PUT_LINE(c || ' ' || s); END;
/
-- query
SELECT name, doubled FROM TABLE(rpt.get_rows(50)) ORDER BY doubled DESC;
--- old_dbms_sql_to_cursor_number
DECLARE r SYS_REFCURSOR; c INTEGER; n NUMBER; x NUMBER;
BEGIN OPEN r FOR SELECT level FROM dual CONNECT BY level <= 3; FETCH r INTO x;
  c := DBMS_SQL.TO_CURSOR_NUMBER(r); DBMS_SQL.DEFINE_COLUMN(c, 1, n);
  WHILE DBMS_SQL.FETCH_ROWS(c) > 0 LOOP DBMS_SQL.COLUMN_VALUE(c, 1, n); DBMS_OUTPUT.PUT_LINE(n); END LOOP;
  DBMS_SQL.CLOSE_CURSOR(c); END;
/
--- old_named_notation_in_sql_packages
CREATE OR REPLACE FUNCTION f(a NUMBER, b NUMBER DEFAULT 10, c VARCHAR2 DEFAULT 'z') RETURN VARCHAR2 IS BEGIN RETURN a || '-' || b || '-' || c; END;
/
CREATE OR REPLACE PACKAGE pk AS FUNCTION g(x NUMBER, y NUMBER DEFAULT 5) RETURN NUMBER; END;
/
CREATE OR REPLACE PACKAGE BODY pk AS FUNCTION g(x NUMBER, y NUMBER DEFAULT 5) RETURN NUMBER IS BEGIN RETURN x*y; END; END;
/
DECLARE v VARCHAR2(30); BEGIN SELECT f(a => 7, c => 'in') INTO v FROM dual; DBMS_OUTPUT.PUT_LINE(v); END;
/
-- query
SELECT f(1, c => 'q'), f(c => 'w', a => pk.g(y => 3, x => 2)), pk.g(4) FROM dual;
--- old_multiset_all
CREATE OR REPLACE TYPE num_tab AS TABLE OF NUMBER;
/
DECLARE a num_tab := num_tab(1, 2, 2, 2, 3); b num_tab := num_tab(2, 2, 4); r num_tab;
BEGIN r := a MULTISET INTERSECT b; DBMS_OUTPUT.PUT_LINE(r.COUNT);
  r := a MULTISET INTERSECT DISTINCT b; DBMS_OUTPUT.PUT_LINE(r.COUNT);
  r := a MULTISET EXCEPT DISTINCT b; DBMS_OUTPUT.PUT_LINE(r.COUNT);
  DBMS_OUTPUT.PUT_LINE(COALESCE(TO_CHAR(CARDINALITY(num_tab())), 'null'));
END;
/
--- old_dynamic_compile_errors
DECLARE n NUMBER; e EXCEPTION; PRAGMA EXCEPTION_INIT(e, -6550);
BEGIN
  BEGIN EXECUTE IMMEDIATE 'BEGIN n := ; END;'; EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE('syntax ' || SQLCODE); END;
  BEGIN EXECUTE IMMEDIATE 'BEGIN IF 1 = 1 THEN NULL; END;'; EXCEPTION WHEN e THEN DBMS_OUTPUT.PUT_LINE('by name ' || SQLCODE); END;
  BEGIN EXECUTE IMMEDIATE 'BEGIN no_such_proc; END;'; EXCEPTION WHEN e THEN DBMS_OUTPUT.PUT_LINE('unknown ' || SQLCODE); END;
  BEGIN EXECUTE IMMEDIATE 'CREATE OR REPLACE PROCEDURE broken IS BEGIN x := ; END;';
  EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE('create ' || SQLCODE); END;
  BEGIN EXECUTE IMMEDIATE 'SELEC 1 FROM dual'; EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE('sql ' || SQLCODE); END;
  DBMS_OUTPUT.PUT_LINE('went on');
END;
/
--- old_dynamic_compile_dbms_sql
DECLARE c INTEGER := DBMS_SQL.OPEN_CURSOR; d INTEGER;
BEGIN DBMS_SQL.PARSE(c, 'BEGIN x := ; END;', DBMS_SQL.NATIVE); DBMS_OUTPUT.PUT_LINE('parsed'); d := DBMS_SQL.EXECUTE(c);
EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE('dbms_sql ' || SQLCODE); END;
/
--- old_dynamic_units
BEGIN DBMS_OUTPUT.PUT_LINE('before');
  EXECUTE IMMEDIATE 'CREATE OR REPLACE PROCEDURE dyn_ok IS BEGIN DBMS_OUTPUT.PUT_LINE(''ok ran''); END;';
  EXECUTE IMMEDIATE 'CREATE OR REPLACE PACKAGE dyn_pk AS FUNCTION f RETURN NUMBER; END;';
  EXECUTE IMMEDIATE 'CREATE OR REPLACE PACKAGE BODY dyn_pk AS FUNCTION f RETURN NUMBER IS BEGIN RETURN 7; END; END;';
  DBMS_OUTPUT.PUT_LINE('after'); END;
/
BEGIN EXECUTE IMMEDIATE 'BEGIN dyn_ok; END;'; DBMS_OUTPUT.PUT_LINE(dyn_pk.f); END;
/
DECLARE c INTEGER := DBMS_SQL.OPEN_CURSOR; d INTEGER; r NUMBER;
BEGIN DBMS_SQL.PARSE(c, 'BEGIN :r := :a * 2; END;', DBMS_SQL.NATIVE);
  DBMS_SQL.BIND_VARIABLE(c, ':a', 21); DBMS_SQL.BIND_VARIABLE(c, ':r', r);
  d := DBMS_SQL.EXECUTE(c); DBMS_SQL.VARIABLE_VALUE(c, ':r', r); DBMS_OUTPUT.PUT_LINE('r=' || r || ' d=' || d); DBMS_SQL.CLOSE_CURSOR(c); END;
/
--- old_statement_level_rollback
CREATE TABLE t9 (n NUMBER CHECK (n < 3), s VARCHAR2(5) NOT NULL);
CREATE TABLE p9 (id NUMBER PRIMARY KEY);
CREATE TABLE c9 (pid NUMBER REFERENCES p9(id));
BEGIN INSERT INTO t9 VALUES (1, 'a');
  BEGIN INSERT INTO t9 VALUES (5, 'b'); EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE('check ' || SQLCODE); END;
  BEGIN INSERT INTO t9 VALUES (2, NULL); EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE('notnull ' || SQLCODE); END;
  BEGIN INSERT INTO c9 VALUES (99); EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE('fk ' || SQLCODE); END;
  BEGIN INSERT INTO p9 VALUES (1); INSERT INTO p9 VALUES (1); EXCEPTION WHEN DUP_VAL_ON_INDEX THEN DBMS_OUTPUT.PUT_LINE('dup'); END;
  BEGIN UPDATE t9 SET n = 9; EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE('update ' || SQLCODE); END;
  INSERT INTO t9 VALUES (2, 'c');
END;
/
-- query
SELECT COUNT(*), SUM(n) FROM t9;
SELECT COUNT(*) FROM p9;
--- old_trigger_order_inserts
CREATE TABLE tq (n NUMBER);
CREATE OR REPLACE PACKAGE lg AS s VARCHAR2(32767); END;
/
CREATE OR REPLACE TRIGGER tq_br BEFORE INSERT OR UPDATE OR DELETE ON tq FOR EACH ROW BEGIN lg.s := lg.s || 'B' || COALESCE(:NEW.n, :OLD.n) || ' '; END;
/
CREATE OR REPLACE TRIGGER tq_ar AFTER INSERT OR UPDATE OR DELETE ON tq FOR EACH ROW BEGIN lg.s := lg.s || 'A' || COALESCE(:NEW.n, :OLD.n) || ' '; END;
/
CREATE OR REPLACE TRIGGER tq_bs BEFORE INSERT ON tq BEGIN lg.s := lg.s || 'BS '; END;
/
CREATE OR REPLACE TRIGGER tq_as AFTER INSERT ON tq BEGIN lg.s := lg.s || 'AS '; END;
/
BEGIN lg.s := ''; INSERT INTO tq SELECT level FROM dual CONNECT BY level <= 3; dbms_output.put_line('ins-select: ' || lg.s); END;
/
BEGIN lg.s := ''; UPDATE tq SET n = n + 10; dbms_output.put_line('update: ' || lg.s); END;
/
BEGIN lg.s := ''; DELETE FROM tq; dbms_output.put_line('delete: ' || lg.s); END;
/
DECLARE TYPE nt IS TABLE OF NUMBER; v nt := nt(1,2,3); BEGIN lg.s := ''; FORALL i IN 1..3 INSERT INTO tq VALUES (v(i)); dbms_output.put_line('forall: ' || lg.s); END;
/
BEGIN lg.s := ''; INSERT INTO tq SELECT level FROM dual CONNECT BY level <= 300;
  dbms_output.put_line(REGEXP_COUNT(SUBSTR(lg.s, 1, INSTR(lg.s, 'A1 ')), 'B[0-9]') || ' befores first; then ' || SUBSTR(lg.s, INSTR(lg.s, 'A1 ') , 40)); END;
/
BEGIN lg.s := ''; INSERT INTO tq VALUES (7); dbms_output.put_line('one: ' || lg.s); END;
/
BEGIN INSERT INTO tq VALUES (1); INSERT INTO tq VALUES (2); INSERT INTO tq VALUES (2); END;
/
DECLARE TYPE nt IS TABLE OF NUMBER; v nt := nt(1,2); BEGIN lg.s := ''; FORALL i IN 1..2 UPDATE tq SET n = n + 10 WHERE n = v(i); dbms_output.put_line('forall upd: ' || lg.s); END;
/
DECLARE TYPE nt IS TABLE OF NUMBER; v nt := nt(1,2,3); BEGIN lg.s := ''; FORALL i IN 1..3 INSERT INTO tq SELECT v(i) * 10 + level FROM dual CONNECT BY level <= 2; dbms_output.put_line('forall ins-sel: ' || lg.s); END;
/
DECLARE TYPE nt IS TABLE OF NUMBER; v nt := nt(5,6); BEGIN lg.s := ''; FORALL i IN 1..2 SAVE EXCEPTIONS INSERT INTO tq VALUES (v(i)); dbms_output.put_line('forall save: ' || lg.s); END;
/
--- old_merge_triggers
CREATE TABLE tm (id NUMBER, v VARCHAR2(10));
INSERT INTO tm VALUES (1, 'old');
CREATE OR REPLACE PACKAGE lg AS s VARCHAR2(32767); END;
/
CREATE OR REPLACE TRIGGER tm_br BEFORE INSERT OR UPDATE OR DELETE ON tm FOR EACH ROW BEGIN lg.s := lg.s || CASE WHEN INSERTING THEN 'BI' WHEN UPDATING THEN 'BU' ELSE 'BD' END || COALESCE(:NEW.id, :OLD.id) || ' '; :NEW.v := :NEW.v || '!'; END;
/
CREATE OR REPLACE TRIGGER tm_ar AFTER INSERT OR UPDATE OR DELETE ON tm FOR EACH ROW BEGIN lg.s := lg.s || CASE WHEN INSERTING THEN 'AI' WHEN UPDATING THEN 'AU' ELSE 'AD' END || COALESCE(:NEW.id, :OLD.id) || ' '; END;
/
CREATE OR REPLACE TRIGGER tm_bs BEFORE INSERT OR UPDATE OR DELETE ON tm BEGIN lg.s := lg.s || CASE WHEN INSERTING THEN 'BSI' WHEN UPDATING THEN 'BSU' ELSE 'BSD' END || ' '; END;
/
CREATE OR REPLACE TRIGGER tm_as AFTER INSERT OR UPDATE OR DELETE ON tm BEGIN lg.s := lg.s || CASE WHEN INSERTING THEN 'ASI' WHEN UPDATING THEN 'ASU' ELSE 'ASD' END || ' '; END;
/
BEGIN lg.s := '';
  MERGE INTO tm d USING (SELECT level AS id, 'new' AS v FROM dual CONNECT BY level <= 3) s ON (d.id = s.id)
  WHEN MATCHED THEN UPDATE SET d.v = s.v WHEN NOT MATCHED THEN INSERT (id, v) VALUES (s.id, s.v);
  dbms_output.put_line(lg.s || '| ' || SQL%ROWCOUNT);
END;
/
BEGIN FOR r IN (SELECT id || ':' || v AS x FROM tm ORDER BY id) LOOP dbms_output.put_line(r.x); END LOOP; END;
/
BEGIN lg.s := '';
  MERGE INTO tm d USING (SELECT 9 AS id FROM dual) s ON (d.id = s.id) WHEN NOT MATCHED THEN INSERT (id, v) VALUES (s.id, 'x');
  dbms_output.put_line('insert only: ' || lg.s);
END;
/
DECLARE k NUMBER := 2; tag VARCHAR2(5) := 'bnd'; BEGIN lg.s := '';
  MERGE INTO tm d USING (SELECT k AS id, tag AS v FROM dual) s ON (d.id = s.id)
  WHEN MATCHED THEN UPDATE SET d.v = s.v || k WHERE d.id >= k WHEN NOT MATCHED THEN INSERT (id, v) VALUES (s.id, s.v);
  dbms_output.put_line('binds: ' || lg.s || '| ' || SQL%ROWCOUNT);
  FOR r IN (SELECT id || ':' || v AS x FROM tm WHERE id = k) LOOP dbms_output.put_line(r.x); END LOOP;
END;
/
--- old_insert_all_first
CREATE TABLE staging (id NUMBER, amt NUMBER, d DATE);
INSERT INTO staging VALUES (1, 50, DATE '2026-01-05');
INSERT INTO staging VALUES (2, 500, DATE '2026-02-05');
INSERT INTO staging VALUES (3, 5000, NULL);
INSERT INTO staging VALUES (4, NULL, NULL);
CREATE TABLE big (id NUMBER, amt NUMBER);
CREATE TABLE mid (id NUMBER, amt NUMBER);
CREATE TABLE small (id NUMBER, note VARCHAR2(20));
CREATE TABLE every (id NUMBER, amt NUMBER, d DATE);
INSERT ALL INTO every INTO small VALUES (id, 'all ' || id) SELECT id, amt, d FROM staging;
INSERT FIRST WHEN amt > 1000 THEN INTO big VALUES (id, amt) WHEN amt > 100 THEN INTO mid VALUES (id, amt) ELSE INTO small (id, note) VALUES (id, 'first-else') SELECT id, amt FROM staging;
INSERT ALL WHEN amt > 100 THEN INTO big VALUES (id + 100, amt) WHEN amt > 1000 THEN INTO big VALUES (id + 200, amt) ELSE INTO small VALUES (id, 'all-else') SELECT id, amt FROM staging;
DECLARE lim NUMBER := 400; BEGIN
  INSERT ALL WHEN amt > lim THEN INTO mid VALUES (id + 1000, amt) SELECT id, amt FROM staging WHERE id >= 2;
  DBMS_OUTPUT.PUT_LINE('rows ' || SQL%ROWCOUNT);
  EXECUTE IMMEDIATE 'INSERT ALL INTO mid VALUES (id + 2000, amt) SELECT id, amt FROM staging WHERE id = :1' USING 3;
  DBMS_OUTPUT.PUT_LINE('dyn ' || SQL%ROWCOUNT);
END;
/
INSERT ALL INTO every VALUES (id + 10, amt, d) SELECT id, amt, d FROM every WHERE id < 10;
-- query
SELECT 'big', id, amt FROM big UNION ALL SELECT 'mid', id, amt FROM mid ORDER BY 1, 2;
SELECT id, note FROM small ORDER BY id, note;
SELECT COUNT(*), COUNT(d) FROM every;
--- old_insert_all_triggers
CREATE TABLE ta (n NUMBER);
CREATE TABLE tb (n NUMBER);
CREATE TABLE log_t (seq NUMBER, msg VARCHAR2(20));
CREATE SEQUENCE sq;
CREATE OR REPLACE TRIGGER ta_bs BEFORE INSERT ON ta BEGIN INSERT INTO log_t VALUES (sq.NEXTVAL, 'ta stmt'); END;
/
CREATE OR REPLACE TRIGGER tb_bs BEFORE INSERT ON tb BEGIN INSERT INTO log_t VALUES (sq.NEXTVAL, 'tb stmt'); END;
/
CREATE OR REPLACE TRIGGER ta_br BEFORE INSERT ON ta FOR EACH ROW BEGIN INSERT INTO log_t VALUES (sq.NEXTVAL, 'ta ' || :NEW.n); END;
/
CREATE OR REPLACE TRIGGER tb_br BEFORE INSERT ON tb FOR EACH ROW BEGIN INSERT INTO log_t VALUES (sq.NEXTVAL, 'tb ' || :NEW.n); END;
/
BEGIN INSERT ALL INTO ta VALUES (n) INTO tb VALUES (n * 10) SELECT level AS n FROM dual CONNECT BY level <= 2; END;
/
-- query
SELECT msg FROM log_t ORDER BY seq;
--- old_insert_all_trigger_order
CREATE TABLE ta (n NUMBER);
CREATE TABLE tb (n NUMBER);
CREATE OR REPLACE PACKAGE lg AS s VARCHAR2(32767); END;
/
CREATE OR REPLACE TRIGGER ta_bs BEFORE INSERT ON ta BEGIN lg.s := lg.s || 'BSa '; END;
/
CREATE OR REPLACE TRIGGER ta_as AFTER INSERT ON ta BEGIN lg.s := lg.s || 'ASa '; END;
/
CREATE OR REPLACE TRIGGER tb_bs BEFORE INSERT ON tb BEGIN lg.s := lg.s || 'BSb '; END;
/
CREATE OR REPLACE TRIGGER tb_as AFTER INSERT ON tb BEGIN lg.s := lg.s || 'ASb '; END;
/
CREATE OR REPLACE TRIGGER ta_br BEFORE INSERT ON ta FOR EACH ROW BEGIN lg.s := lg.s || 'Ba' || :NEW.n || ' '; END;
/
CREATE OR REPLACE TRIGGER ta_ar AFTER INSERT ON ta FOR EACH ROW BEGIN lg.s := lg.s || 'Aa' || :NEW.n || ' '; END;
/
CREATE OR REPLACE TRIGGER tb_br BEFORE INSERT ON tb FOR EACH ROW BEGIN lg.s := lg.s || 'Bb' || :NEW.n || ' '; END;
/
CREATE OR REPLACE TRIGGER tb_ar AFTER INSERT ON tb FOR EACH ROW BEGIN lg.s := lg.s || 'Ab' || :NEW.n || ' '; END;
/
DECLARE k NUMBER := 1; BEGIN lg.s := ''; INSERT ALL INTO ta VALUES (n) INTO tb VALUES (n * 10) INTO ta VALUES (n + 5) SELECT level AS n FROM dual CONNECT BY level <= 2; DBMS_OUTPUT.PUT_LINE(lg.s);
  lg.s := ''; INSERT FIRST WHEN n = k THEN INTO tb VALUES (n) ELSE INTO ta VALUES (n) SELECT level AS n FROM dual CONNECT BY level <= 3; DBMS_OUTPUT.PUT_LINE(lg.s || '| ' || SQL%ROWCOUNT);
  lg.s := ''; INSERT ALL WHEN n > 5 THEN INTO ta VALUES (n) SELECT level AS n FROM dual CONNECT BY level <= 2; DBMS_OUTPUT.PUT_LINE('none: ' || lg.s || '| ' || SQL%ROWCOUNT); END;
/
--- old_dbms_assert
BEGIN DBMS_OUTPUT.PUT_LINE(DBMS_ASSERT.ENQUOTE_NAME('emp') || ' ' || DBMS_ASSERT.SIMPLE_SQL_NAME('emp_1')); END;
/
--- old_regexp_in_plsql
BEGIN DBMS_OUTPUT.PUT_LINE(REGEXP_REPLACE('a1b22', '\d+', '#') || ' ' || REGEXP_COUNT('a1b22', '\d')); END;
/
