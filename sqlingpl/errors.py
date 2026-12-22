"""PL/SQL conditions (exceptions) and internal control-flow signals.

Two distinct hierarchies live here and they must not be confused:

* ``PlsqlError`` models an Oracle *condition* -- something a PL/SQL
  ``EXCEPTION`` handler can catch.  It carries an Oracle-style numeric code so
  ``SQLCODE`` / ``SQLERRM`` behave the way scripts expect.
* ``ControlSignal`` subclasses implement EXIT / CONTINUE / RETURN / GOTO.  They
  are plumbing, never catchable by ``WHEN OTHERS``, and every ``except`` clause
  in the interpreter is written to let them through.
"""

from __future__ import annotations


# ---------------------------------------------------------------------------
# Conditions
# ---------------------------------------------------------------------------

class PlsqlError(Exception):
    """A raised PL/SQL condition.

    ``code`` is the Oracle error number (negative for ORA- errors, as SQLCODE
    reports them).  ``name`` is the predefined exception name when one applies,
    which is what ``EXCEPTION WHEN <name>`` matches on.
    """

    def __init__(self, code, message, name=None, line=None):
        self.code = code
        self.message = message
        self.name = name
        self.line = line
        super().__init__(self.sqlerrm)

    @property
    def sqlerrm(self):
        """The message in Oracle's ``ORA-nnnnn: text`` form."""
        if self.code is None:
            return self.message
        if self.code == 100:
            return "ORA-01403: no data found"
        if self.code >= 0:
            return self.message
        return "ORA-%05d: %s" % (-self.code, self.message)

    def __str__(self):
        return self.sqlerrm


class UserDefinedError(PlsqlError):
    """An exception declared in PL/SQL source with ``name EXCEPTION;``.

    Identity, not name, decides whether a handler matches: two blocks may each
    declare ``e_bad`` and they are different conditions.  ``decl_id`` is the
    identity of the declaration that created it.
    """

    def __init__(self, decl_id, name, code=None, message=None):
        self.decl_id = decl_id
        super().__init__(
            code if code is not None else 1,
            message or ("User-Defined Exception" if code is None else message),
            name=name,
        )

    @property
    def sqlerrm(self):
        # SQLERRM inside a handler is Oracle's "User-Defined Exception" (SQLCODE 1); the
        # ORA-06510 text is for one that escapes unhandled.
        if self.code == 1 and self.message == "User-Defined Exception":
            return "User-Defined Exception"
        return super().sqlerrm

    def __str__(self):
        # Escaping unhandled, Oracle reports it as ORA-06510.
        if self.code == 1 and self.message == "User-Defined Exception":
            return "ORA-06510: PL/SQL: unhandled user-defined exception"
        return self.sqlerrm


# ---------------------------------------------------------------------------
# Predefined exceptions
#
# Name -> Oracle error code.  These are the conditions a bare
# ``WHEN NO_DATA_FOUND THEN`` can name without any declaration.
# ---------------------------------------------------------------------------

PREDEFINED = {
    "ACCESS_INTO_NULL":        -6530,
    "CASE_NOT_FOUND":          -6592,
    "COLLECTION_IS_NULL":      -6531,
    "CURSOR_ALREADY_OPEN":     -6511,
    "DML_ERRORS":              -24381,
    "DUP_VAL_ON_INDEX":        -1,
    "INVALID_CURSOR":          -1001,
    "INVALID_NUMBER":          -1722,
    "LOGIN_DENIED":            -1017,
    "NO_DATA_FOUND":           +100,
    "NOT_LOGGED_ON":           -1012,
    "PROGRAM_ERROR":           -6501,
    "ROWTYPE_MISMATCH":        -6504,
    "SELF_IS_NULL":            -30625,
    "STORAGE_ERROR":           -6500,
    "SUBSCRIPT_BEYOND_COUNT":  -6533,
    "SUBSCRIPT_OUTSIDE_LIMIT": -6532,
    "SYS_INVALID_ROWID":       -1410,
    "TIMEOUT_ON_RESOURCE":     -51,
    "TOO_MANY_ROWS":           -1422,
    "VALUE_ERROR":             -6502,
    "ZERO_DIVIDE":             -1476,
}

# Exceptions a supplied package declares, named PACKAGE.NAME in a handler:
# ``WHEN utl_http.end_of_body THEN`` ends every UTL_HTTP read loop.
PACKAGE_EXCEPTIONS = {
    "UTL_HTTP.BAD_ARGUMENT":        -29261,
    "UTL_HTTP.BAD_URL":             -29262,
    "UTL_HTTP.PROTOCOL_ERROR":      -29263,
    "UTL_HTTP.UNKNOWN_SCHEME":      -29264,
    "UTL_HTTP.HEADER_NOT_FOUND":    -29265,
    "UTL_HTTP.END_OF_BODY":         -29266,
    "UTL_HTTP.ILLEGAL_CALL":        -29267,
    "UTL_HTTP.HTTP_CLIENT_ERROR":   -29268,
    "UTL_HTTP.HTTP_SERVER_ERROR":   -29269,
    "UTL_HTTP.TOO_MANY_REQUESTS":   -29270,
    "UTL_HTTP.REQUEST_FAILED":      -29273,
    "UTL_HTTP.TRANSFER_TIMEOUT":    -29276,
    "UTL_FILE.INVALID_PATH":        -29280,
    "UTL_FILE.INVALID_MODE":        -29281,
    "UTL_FILE.INVALID_FILEHANDLE":  -29282,
    "UTL_FILE.INVALID_OPERATION":   -29283,
    "UTL_FILE.READ_ERROR":          -29284,
    "UTL_FILE.WRITE_ERROR":         -29285,
    "UTL_FILE.INTERNAL_ERROR":      -29286,
    "UTL_FILE.ACCESS_DENIED":       -29289,
    "UTL_FILE.INVALID_MAXLINESIZE": -29287,
    "UTL_FILE.INVALID_FILENAME":    -29288,
    "UTL_FILE.INVALID_OFFSET":      -29290,
    "UTL_FILE.DELETE_FAILED":       -29291,
    "UTL_FILE.RENAME_FAILED":       -29292,
    "UTL_FILE.CHARSETMISMATCH":     -29298,
    # the rest of what the packages sqlingpl supplies declare, from Oracle 23ai's
    # own specs (DBA_SOURCE): WHEN utl_smtp.transient_error THEN ... compiles
    "DBMS_CRYPTO.CIPHERSUITEINVALID": -28827,
    "DBMS_CRYPTO.CIPHERSUITENULL": -28829,
    "DBMS_CRYPTO.DOUBLEENCRYPTION": -28233,
    "DBMS_CRYPTO.KEYBADSIZE":      -28234,
    "DBMS_CRYPTO.KEYNULL":         -28239,
    "DBMS_LOB.ACCESS_ERROR":       -22925,
    "DBMS_LOB.CONTENTTYPEBUF_WRONG": -43862,
    "DBMS_LOB.CONTENTTYPE_TOOLONG": -43859,
    "DBMS_LOB.INVALID_ARGVAL":     -21560,
    "DBMS_LOB.INVALID_DIRECTORY":  -22287,
    "DBMS_LOB.NOEXIST_DIRECTORY":  -22285,
    "DBMS_LOB.NOPRIV_DIRECTORY":   -22286,
    "DBMS_LOB.OPEN_TOOMANY":       -22290,
    "DBMS_LOB.OPERATION_FAILED":   -22288,
    "DBMS_LOB.SECUREFILE_BADLOB":  -43856,
    "DBMS_LOB.SECUREFILE_BADPARAM": -43857,
    "DBMS_LOB.SECUREFILE_MARKERASED": -43861,
    "DBMS_LOB.SECUREFILE_OUTOFBOUNDS": -43883,
    "DBMS_LOB.UNOPENED_FILE":      -22289,
    "DBMS_SQL.INCONSISTENT_TYPE":  -6562,
    "DBMS_UTILITY.INV_MALFORMED_SETTINGS": -24238,
    "DBMS_UTILITY.INV_NOT_EXIST_OR_NO_PRIV": -24237,
    "DBMS_UTILITY.INV_RESTRICTED_OBJECT": -24239,
    "UTL_COMPRESS.BUFFER_TOO_SMALL": -29297,
    "UTL_COMPRESS.DATA_ERROR":     -29294,
    "UTL_COMPRESS.INVALID_ARGUMENT": -29261,
    "UTL_COMPRESS.INVALID_HANDLE": -29299,
    "UTL_COMPRESS.STREAM_ERROR":   -29293,
    "UTL_HTTP.HTTP_REDIRECT_ERROR": -29331,
    "UTL_HTTP.INIT_FAILED":        -29272,
    "UTL_HTTP.NETWORK_ACCESS_DENIED": -24247,
    "UTL_HTTP.PARTIAL_MULTIBYTE_CHAR": -29275,
    "UTL_SMTP.INVALID_OPERATION":  -29277,
    "UTL_SMTP.NO_SUPPORTED_SCHEME": -24250,
    "UTL_SMTP.PERMANENT_ERROR":    -29279,
    "UTL_SMTP.TRANSIENT_ERROR":    -29278,
    "UTL_SMTP.UNSUPPORTED_SCHEME": -24249,
    "UTL_TCP.BAD_ARGUMENT":        -29261,
    "UTL_TCP.BUFFER_TOO_SMALL":    -29258,
    "UTL_TCP.END_OF_INPUT":        -29259,
    "UTL_TCP.NETWORK_ACCESS_DENIED": -24247,
    "UTL_TCP.NETWORK_ERROR":       -29260,
    "UTL_TCP.PARTIAL_MULTIBYTE_CHAR": -29275,
    "UTL_TCP.TRANSFER_TIMEOUT":    -29276,
    "UTL_URL.BAD_FIXED_WIDTH_CHARSET": -29274,
    "UTL_URL.BAD_URL":             -29262,
}

# Oracle's own text for each, so RAISE utl_file.invalid_operation says what
# Oracle says (checked against 23ai's UTL_FILE spec and its messages)
_PACKAGE_EXCEPTION_TEXT = {
    -29280: "invalid directory object",
    -29281: "invalid mode",
    -29282: "invalid file ID",
    -29283: "invalid file operation",
    -29284: "file read error",
    -29285: "file write error",
    -29286: "internal error",
    -29287: "invalid maximum line size",
    -29288: "invalid file name",
    -29289: "directory access denied",
    -29290: "invalid offset specified for seek",
    -29291: "file remove operation failed",
    -29292: "file rename operation failed",
    -29298: "character set mismatch",
    -43883: 'Invalid SECUREFILE LOB DELTA UPDATE operation attempted.',
    -43862: 'CONTENTTYPE buffer length incorrect',
    -43861: 'LOB mark offset has been erased.',
    -43859: 'CONTENTTYPE string too long',
    -43857: 'Parameter Error',
    -43856: 'Unsupported LOB type for SECUREFILE LOB operation',
    -29331: 'HTTP redirection',
    -29299: 'invalid handle for piecewise compress or uncompress',
    -29297: 'The compressed representation is too big.',
    -29294: 'A data error occurred during compression or uncompression.',
    -29293: 'A stream error occurred during compression or uncompression.',
    -29279: 'SMTP permanent error',
    -29278: 'SMTP transient error',
    -29277: 'invalid SMTP operation',
    -29276: 'transfer timeout',
    -29275: 'partial multibyte character',
    -29274: 'fixed-width multibyte character set not allowed for a URL',
    -29272: 'initialization failed',
    -29262: 'bad URL',
    -29261: 'bad argument',
    -29260: 'network error',
    -29259: 'end-of-input reached in UTL_HTTP call',
    -29258: 'buffer too small',
    -28829: 'no cipher type specified',
    -28827: 'An invalid cipher type was passed to a PL/SQL function or procedure.',
    -28239: 'A NULL value was used for the encryption or decryption key.',
    -28234: 'invalid key length',
    -28233: 'double encryption not supported',
    -24250: 'No supported authentication scheme found',
    -24249: 'Authentication scheme "" not supported',
    -24247: 'network access denied by access control list (ACL)',
    -22925: 'operation would exceed maximum size allowed for a LOB value',
    -22290: 'operation would exceed the maximum number of opened files or LOBs',
    -22289: 'cannot perform operation on an unopened file or LOB',
    -22288: 'file or LOB operation failed',
    -22287: 'invalid or modified directory occurred during operation',
    -22286: 'insufficient privileges on file or directory to perform operation',
    -22285: 'non-existent directory or file for operation',
    -21560: 'argument at position is null, invalid, or out of range',
}

# Exceptions a supplied package declares with no PRAGMA EXCEPTION_INIT: SQLCODE 1,
# "User-Defined Exception", told apart from every other one by name, not code
PACKAGE_USER_EXCEPTIONS = {"UTL_FILE.FILE_OPEN"}


def package_exception(qualified, line=None):
    """The error ``RAISE pkg.name`` raises, for a supplied package's exception."""
    if qualified in PACKAGE_USER_EXCEPTIONS:
        return UserDefinedError(qualified, qualified.split(".")[-1])
    code = PACKAGE_EXCEPTIONS[qualified]
    text = _PACKAGE_EXCEPTION_TEXT.get(code) or qualified.split(".")[-1].lower().replace("_", " ")
    return PlsqlError(code, text, line=line)

_MESSAGES = {
    "ACCESS_INTO_NULL":        "Reference to uninitialized composite",
    "CASE_NOT_FOUND":          "PL/SQL: case not found while executing CASE statement",
    "COLLECTION_IS_NULL":      "Reference to uninitialized collection",
    "CURSOR_ALREADY_OPEN":     "PL/SQL: cursor already open",
    "DML_ERRORS":              "error(s) in array DML",
    "DUP_VAL_ON_INDEX":        "unique constraint violated",
    "INVALID_CURSOR":          "invalid cursor",
    "INVALID_NUMBER":          "invalid number",
    "LOGIN_DENIED":            "invalid username/password",
    "NO_DATA_FOUND":           "no data found",
    "NOT_LOGGED_ON":           "not logged on",
    "PROGRAM_ERROR":           "PL/SQL: program error",
    "ROWTYPE_MISMATCH":        "host cursor variable and PL/SQL cursor variable types are incompatible",
    "SELF_IS_NULL":            "PL/SQL: method dispatch on NULL SELF argument is disallowed",
    "STORAGE_ERROR":           "PL/SQL: storage error",
    "SUBSCRIPT_BEYOND_COUNT":  "Subscript beyond count",
    "SUBSCRIPT_OUTSIDE_LIMIT": "Subscript outside of limit",
    "SYS_INVALID_ROWID":       "invalid ROWID",
    "TIMEOUT_ON_RESOURCE":     "timeout occurred while waiting for a resource",
    "TOO_MANY_ROWS":           "exact fetch returns more than requested number of rows",
    "VALUE_ERROR":             "PL/SQL: numeric or value error",
    "ZERO_DIVIDE":             "divisor is equal to zero",
}

# Reverse map so a code caught from the database can be reported under its
# familiar name.  NO_DATA_FOUND is listed last-wins safe because codes are unique.
CODE_TO_NAME = {code: name for name, code in PREDEFINED.items()}


def message_for_code(code):
    """The text Oracle reports for an error number, for SQLERRM(n).

    Falls back to Oracle's own "message n not found" wording for codes this
    implementation has no text for -- which is what real Oracle says when a
    message file is missing, so the shape is familiar either way.
    """
    if code == 0:
        return "ORA-0000: normal, successful completion"
    if code == 100 or code == -1403:
        return "ORA-01403: no data found"
    name = CODE_TO_NAME.get(code)
    if name is not None:
        return "ORA-%05d: %s" % (abs(code), _MESSAGES.get(name, name))
    if -20999 <= code <= -20001:
        return "ORA-%05d: " % abs(code)
    return "ORA-%05d: message %d not found" % (abs(code), abs(code))


def predefined(name, detail=None, line=None):
    """Build one of the predefined conditions by name."""
    name = name.upper()
    code = PREDEFINED[name]
    message = _MESSAGES.get(name, name)
    if detail:
        message = "%s: %s" % (message, detail)
    return PlsqlError(code, message, name=name, line=line)


def no_data_found(line=None):
    return predefined("NO_DATA_FOUND", line=line)


def too_many_rows(line=None):
    return predefined("TOO_MANY_ROWS", line=line)


def value_error(detail=None, line=None):
    return predefined("VALUE_ERROR", detail, line=line)


def zero_divide(line=None):
    return predefined("ZERO_DIVIDE", line=line)


def invalid_number(detail=None, line=None):
    return predefined("INVALID_NUMBER", detail, line=line)


def application_error(code, message):
    """RAISE_APPLICATION_ERROR: a user error in the -20000..-20999 range."""
    if not (-20999 <= code <= -20000):
        raise PlsqlError(
            -21000,
            "error number argument to raise_application_error of %s is out of range" % code,
        )
    return PlsqlError(code, message, name=None)


# ---------------------------------------------------------------------------
# Compile-time errors
# ---------------------------------------------------------------------------

class PlsqlSyntaxError(Exception):
    """Raised by the lexer or parser.  Carries source position for reporting."""

    def __init__(self, message, line=None, col=None, source_name=None, code="PLS-00103"):
        self.message = message
        self.line = line
        self.col = col
        self.source_name = source_name
        self.code = code
        # The first line of the anonymous block it was found in, when it was:
        # Oracle reports those as ORA-06550, the line counted from the block.
        self.block_line = None
        where = ""
        if line is not None:
            where = " at line %d" % line
            if col is not None:
                where += ", column %d" % col
        super().__init__("%s: %s%s" % (code, message, where))

    def __str__(self):
        if self.block_line is not None and self.line is not None:
            return "ORA-06550: line %d, column %d:\n%s: %s" % (
                self.line - self.block_line + 1, self.col or 0, self.code, self.message)
        return super().__str__()


# ---------------------------------------------------------------------------
# Control-flow signals
# ---------------------------------------------------------------------------

class ControlSignal(Exception):
    """Base for non-error, non-local control transfer.

    Deliberately not a ``PlsqlError``: ``WHEN OTHERS`` must never swallow these.
    """


class ExitSignal(ControlSignal):
    """EXIT [label] [WHEN cond] -- unwinds to the end of the named/nearest loop."""

    def __init__(self, label=None):
        self.label = label.upper() if label else None
        super().__init__("EXIT")


class ContinueSignal(ControlSignal):
    """CONTINUE [label] [WHEN cond] -- skips to the next iteration."""

    def __init__(self, label=None):
        self.label = label.upper() if label else None
        super().__init__("CONTINUE")


class ReturnSignal(ControlSignal):
    """RETURN [expr] -- unwinds out of the current subprogram."""

    def __init__(self, value=None):
        self.value = value
        super().__init__("RETURN")


class GotoSignal(ControlSignal):
    """GOTO label -- unwinds until a statement list containing ``<<label>>``."""

    def __init__(self, label):
        self.label = label.upper()
        super().__init__("GOTO %s" % label)
