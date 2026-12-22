"""The exceptions supplied packages declare, raised and caught by name (2026-12-21).

WHEN utl_smtp.transient_error THEN ... was ORA-06550 "must be declared": the UTL_SMTP
names, and 40-odd others, were never listed, though UTL_SMTP raised their codes.
Every name and code here is from Oracle 23ai's own package specs (DBA_SOURCE).
"""
import pytest

from sqlingpl import Interpreter, errors

ORACLE = {
    "UTL_SMTP.INVALID_OPERATION": -29277, "UTL_SMTP.TRANSIENT_ERROR": -29278,
    "UTL_SMTP.PERMANENT_ERROR": -29279, "UTL_SMTP.UNSUPPORTED_SCHEME": -24249,
    "UTL_SMTP.NO_SUPPORTED_SCHEME": -24250,
    "UTL_FILE.INVALID_OPERATION": -29283, "UTL_FILE.INVALID_PATH": -29280,
    "UTL_TCP.END_OF_INPUT": -29259, "UTL_TCP.NETWORK_ERROR": -29260,
    "UTL_HTTP.END_OF_BODY": -29266, "UTL_HTTP.NETWORK_ACCESS_DENIED": -24247,
    "DBMS_LOB.UNOPENED_FILE": -22289, "DBMS_LOB.OPERATION_FAILED": -22288,
    "DBMS_LOB.NOEXIST_DIRECTORY": -22285, "DBMS_LOB.INVALID_ARGVAL": -21560,
    "UTL_URL.BAD_URL": -29262, "DBMS_CRYPTO.KEYNULL": -28239,
}


def test_the_codes_are_oracles():
    for name, code in ORACLE.items():
        assert errors.PACKAGE_EXCEPTIONS[name] == code, name


@pytest.mark.parametrize("name", sorted(errors.PACKAGE_EXCEPTIONS))
def test_raised_and_caught_by_name(name):
    i = Interpreter(capture_output=True)
    i.run_source("SET SERVEROUTPUT ON\nBEGIN RAISE %s; EXCEPTION WHEN %s THEN DBMS_OUTPUT.PUT_LINE(SQLCODE); END;\n/\n"
                 % (name, name))
    assert i.take_output() == [str(errors.PACKAGE_EXCEPTIONS[name])]


def test_the_message_is_oracles():
    i = Interpreter(capture_output=True)
    i.run_source("SET SERVEROUTPUT ON\nBEGIN RAISE utl_smtp.transient_error;\n"
                 "EXCEPTION WHEN utl_smtp.permanent_error THEN DBMS_OUTPUT.PUT_LINE('wrong');\n"
                 "WHEN utl_smtp.transient_error THEN DBMS_OUTPUT.PUT_LINE(SQLERRM); END;\n/\n")
    assert i.take_output() == ["ORA-29278: SMTP transient error"]


def test_smtp_on_a_connection_never_opened_is_invalid_operation():
    i = Interpreter(capture_output=True)
    i.run_source("SET SERVEROUTPUT ON\nDECLARE c UTL_SMTP.CONNECTION;\nBEGIN UTL_SMTP.QUIT(c);\n"
                 "EXCEPTION WHEN utl_smtp.invalid_operation THEN DBMS_OUTPUT.PUT_LINE(SQLCODE); END;\n/\n")
    assert i.take_output() == ["-29277"]
