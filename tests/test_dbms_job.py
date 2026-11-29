"""DBMS_JOB, the job queue before DBMS_SCHEDULER, and EMPTY_CLOB / EMPTY_BLOB.

Old application code submits jobs and calls EMPTY_CLOB() in PL/SQL and SQL;
both were 'must be declared'.  Jobs are kept for the session and run when
DBMS_JOB.RUN asks -- there is no background queue.  Checked against Oracle
26ai: WHAT is not parsed at SUBMIT, a missing job is ORA-23421.
"""
import pytest

from sqlingpl import PlsqlError
from sqlingpl.check import check_source


def test_submit_run_and_remove(session):
    out = session.run(
        "SET FEEDBACK OFF\n"
        "CREATE TABLE job_log (n NUMBER, note VARCHAR2(30));\n"
        "DECLARE j BINARY_INTEGER;\n"
        "BEGIN\n"
        "  DBMS_JOB.SUBMIT(j, 'INSERT INTO job_log VALUES (job, ''submitted'');', SYSDATE, 'SYSDATE + 1');\n"
        "  DBMS_OUTPUT.PUT_LINE('job ' || j);\n"
        "  DBMS_JOB.ISUBMIT(99, 'INSERT INTO job_log VALUES (job, ''isubmit'');', SYSDATE, NULL);\n"
        "  DBMS_JOB.BROKEN(99, TRUE);\n"
        "  DBMS_JOB.RUN(j);\n"
        "  DBMS_JOB.RUN(99);\n"
        "  DBMS_JOB.WHAT(99, 'NULL;');\n"
        "  DBMS_JOB.REMOVE(99);\n"
        "  BEGIN DBMS_JOB.RUN(99); EXCEPTION WHEN OTHERS THEN DBMS_OUTPUT.PUT_LINE(SQLCODE); END;\n"
        "END;\n/\n")
    assert out == ["job 1", "-23421"], out
    assert session.value("(SELECT COUNT(*) FROM job_log)") == "2"
    assert session.value("(SELECT note FROM job_log WHERE n = 99)") == "isubmit"


def test_what_is_not_parsed_at_submit(session):
    """Oracle 26ai queues 'this is not plsql;' without a word."""
    out = session.run("DECLARE j BINARY_INTEGER;\n"
                      "BEGIN DBMS_JOB.SUBMIT(j, 'this is not plsql;'); DBMS_OUTPUT.PUT_LINE(j); END;\n/\n")
    assert out == ["1"], out


def test_a_missing_job(session):
    with pytest.raises(PlsqlError) as caught:
        session.run("BEGIN DBMS_JOB.REMOVE(7); END;\n/\n")
    assert caught.value.code == -23421


def test_empty_lobs_in_sql_and_plsql(session):
    """An empty LOB is there and has no length: LENGTH 0, not NULL."""
    session.run("SET FEEDBACK OFF\nCREATE TABLE lobs (c CLOB, b BLOB);\n"
                "INSERT INTO lobs VALUES (EMPTY_CLOB(), EMPTY_BLOB());\n")
    assert session.value("(SELECT LENGTH(c) FROM lobs)") == "0"
    assert session.value("(SELECT COUNT(*) FROM lobs WHERE c IS NOT NULL)") == "1"
    assert session.value("(SELECT DBMS_LOB.GETLENGTH(b) FROM lobs)") == "0"
    assert session.block("DECLARE c CLOB := EMPTY_CLOB(); b BLOB := EMPTY_BLOB();\n"
                         "BEGIN DBMS_LOB.APPEND(c, 'x'); DBMS_OUTPUT.PUT_LINE(c); END;") == ["x"]


def test_the_compile_check_knows_them(session):
    found = check_source(session.interp,
                         "DECLARE c CLOB := EMPTY_CLOB(); j BINARY_INTEGER;\n"
                         "BEGIN DBMS_JOB.SUBMIT(j, 'NULL;'); DBMS_JOB.BROKEN(j, TRUE); END;")
    assert [str(d) for d in found] == []
