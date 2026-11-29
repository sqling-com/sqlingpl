"""Translate: an Oracle script, statement by statement, for another database -- and, for
Postgres on its own, output that runs there as it stands."""
import os

import pytest

from sqlingpl.translate_script import render, translate_script

SCRIPT = """SET SERVEROUTPUT ON
create table emp (empno number(4) primary key, ename varchar2(20), mgr number(4), sal number(8,2), hired date);
insert into emp values (1, 'KING', null, 5000, sysdate);
insert into emp values (2, 'JONES', 1, 3000, sysdate);
insert into emp values (3, 'SCOTT', 2, 2500, sysdate);
create or replace function xyz return varchar is begin return 'Hello World'; end;
/
create or replace function emp_count(p_mgr number) return number is n number; begin select count(*) into n from emp where mgr = p_mgr; return n; end;
/
create or replace procedure raise_sal(p_empno number, p_pct number) is begin update emp set sal = sal * (1 + p_pct / 100) where empno = p_empno; end;
/
select xyz from dual;
select sysdate, nvl(null, 2) as n, instr('abc','b') as i, decode(1, 1, 'one', 'other') as d from dual where rownum <= 1;
select ename, level from emp connect by prior empno = mgr start with mgr is null;
begin raise_sal(3, 10); dbms_output.put_line(xyz); end;
/
select sal from emp where empno = 3;
"""


def by_kind(entries, kind):
    return [e for e in entries if e["kind"] == kind]


def test_each_statement_is_translated_its_own_way():
    out = translate_script(SCRIPT, "postgres")
    sql = [e["sql"] for e in by_kind(out, "sql")]
    assert "create table emp (empno DECIMAL(4) primary key, ename VARCHAR(20)" in sql[0].replace("  ", " ") or "VARCHAR(20)" in sql[0]
    assert "select xyz()" in sql                                         # a bare function, called
    assert any("LOCALTIMESTAMP" in s and "COALESCE" in s and "LIMIT 1" in s and "CASE WHEN" in s for s in sql)
    assert any("WITH RECURSIVE" in s for s in sql)                       # CONNECT BY
    fn = by_kind(out, "function")
    assert len(fn) == 2 and fn[0]["sql"].startswith("CREATE OR REPLACE FUNCTION xyz() RETURNS VARCHAR")
    assert by_kind(out, "procedure")[0]["sql"].startswith("CREATE OR REPLACE PROCEDURE raise_sal(")
    block = by_kind(out, "block")[0]["sql"]
    assert block.startswith("DO $sqlingpl$") and "CALL raise_sal(3, 10);" in block and "RAISE NOTICE" in block
    assert by_kind(out, "sqlplus")[0]["notes"]
    helpers = by_kind(out, "helpers")[0]
    assert "instr" in helpers["notes"][0] and "CREATE OR REPLACE FUNCTION instr(" in helpers["sql"]
    assert not any("FROM dual" in (e["sql"] or "") for e in out)


def test_with_the_engine_s_helpers_dual_and_sysdate_stay():
    out = translate_script("select sysdate from dual;", "postgres", plain=False)
    assert by_kind(out, "sql")[0]["sql"] == "select sysdate() from dual"
    assert not by_kind(out, "helpers")


def test_sqlite_says_where_plsql_runs():
    out = translate_script("create or replace function f return number is begin return 1; end;\n/\nselect f from dual;", "sqlite")
    assert "runs in SQLing" in by_kind(out, "function")[0]["notes"][0]
    assert by_kind(out, "sql")[0]["sql"].startswith("select f()")


URL = os.environ.get("SQLINGPL_PG_URL", "postgresql://postgres:pg@127.0.0.1:55432/sqlingpl_test")
SERVER = URL.rsplit("/", 1)[0] + "/"


def _reachable():
    try:
        import psycopg
        psycopg.connect(SERVER + "postgres", connect_timeout=2).close()
        return True
    except Exception:
        return False


@pytest.mark.skipif(not _reachable(), reason="No PostgreSQL reachable")
def test_the_translation_runs_on_postgres_on_its_own():
    import psycopg
    with psycopg.connect(SERVER + "postgres", autocommit=True) as c:
        c.execute("DROP DATABASE IF EXISTS sqlingpl_translate WITH (FORCE)")
        c.execute("CREATE DATABASE sqlingpl_translate")
    results, notices = [], []
    with psycopg.connect(SERVER + "sqlingpl_translate", autocommit=True) as c:
        c.add_notice_handler(lambda d: notices.append(d.message_primary))
        cur = c.cursor()
        cur.execute(render(translate_script(SCRIPT, "postgres"), "postgres"))
        while True:
            if cur.description:
                results.append(cur.fetchall())
            if not cur.nextset():
                break
    assert results[0] == [("Hello World",)]
    assert [r[0] for r in results[2]] == ["KING", "JONES", "SCOTT"]
    assert float(results[-1][0][0]) == 2750.0 and notices == ["Hello World"]
