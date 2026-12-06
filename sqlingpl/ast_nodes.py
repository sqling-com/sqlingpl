"""AST node definitions.

Plain dataclasses, no behaviour.  The parser builds them; ``interpreter.py``
dispatches on ``type(node).__name__``.

Every node that can fail at runtime carries ``line`` so errors can point at
source.  Nodes are deliberately dumb -- name resolution (is ``foo(1)`` a
function call or a collection subscript?) is deferred to the interpreter,
because PL/SQL's syntax genuinely cannot tell them apart.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Optional, Tuple


class Node:
    line: Optional[int] = None


# ===========================================================================
# Datatypes
# ===========================================================================

@dataclass
class ScalarType(Node):
    """NUMBER(10,2), VARCHAR2(30 CHAR), BOOLEAN, DATE, ..."""
    name: str
    precision: Optional[int] = None
    scale: Optional[int] = None
    line: Optional[int] = None
    # a static expression in place of a number: VARCHAR2(pkg.c_len) (12.2)
    precision_expr: Any = None
    scale_expr: Any = None


@dataclass
class AnchoredType(Node):
    """``emp.sal%TYPE`` or ``emp%ROWTYPE``.

    ``kind`` is 'TYPE' or 'ROWTYPE'.  ``parts`` is the dotted path before the
    ``%``; it may name a table, a table column, or a PL/SQL variable.
    """
    parts: List[str]
    kind: str
    line: Optional[int] = None


@dataclass
class NamedType(Node):
    """A user-declared type: a record, collection, subtype, or REF CURSOR."""
    parts: List[str]
    line: Optional[int] = None


# ===========================================================================
# Declarations
# ===========================================================================

@dataclass
class VarDecl(Node):
    name: str
    datatype: Any
    constant: bool = False
    not_null: bool = False
    default: Any = None
    line: Optional[int] = None


@dataclass
class ExceptionDecl(Node):
    name: str
    line: Optional[int] = None


@dataclass
class PragmaExceptionInit(Node):
    """``PRAGMA EXCEPTION_INIT(my_exc, -20001)`` -- ties a name to an error code."""
    exception_name: str
    error_code: int
    line: Optional[int] = None


@dataclass
class RecordField(Node):
    name: str
    datatype: Any
    not_null: bool = False
    default: Any = None
    line: Optional[int] = None


@dataclass
class RecordTypeDecl(Node):
    name: str
    fields: List[RecordField]
    line: Optional[int] = None


@dataclass
class CollectionTypeDecl(Node):
    """``TYPE t IS TABLE OF x INDEX BY PLS_INTEGER`` / ``VARRAY(n) OF x``.

    ``kind`` is 'ASSOC' (INDEX BY), 'TABLE' (nested table), or 'VARRAY'.
    """
    name: str
    kind: str
    element_type: Any
    index_type: Any = None
    limit: Optional[int] = None
    line: Optional[int] = None


@dataclass
class RefCursorTypeDecl(Node):
    name: str
    return_type: Any = None
    line: Optional[int] = None


@dataclass
class SubtypeDecl(Node):
    name: str
    base: Any
    not_null: bool = False
    line: Optional[int] = None


@dataclass
class CursorDecl(Node):
    name: str
    params: List[Any]
    query: Optional[str]          # raw SQL text; None for a forward declaration
    return_type: Any = None
    line: Optional[int] = None


@dataclass
class Param(Node):
    """A formal parameter.  ``mode`` is 'IN', 'OUT', or 'IN OUT'."""
    name: str
    mode: str = "IN"
    datatype: Any = None
    default: Any = None
    nocopy: bool = False
    line: Optional[int] = None


@dataclass
class SubprogramDecl(Node):
    """A procedure or function: declared nested, in a package, or standalone.

    ``body`` is None for a forward declaration or a package-spec entry.
    """
    name: str
    is_function: bool
    params: List[Param]
    return_type: Any = None
    declarations: List[Any] = field(default_factory=list)
    body: Optional[List[Any]] = None
    handlers: List[Any] = field(default_factory=list)
    line: Optional[int] = None
    # A call specification -- AS LANGUAGE JAVA / C, EXTERNAL, MLE -- names its
    # language here; the unit is stored, and calling it is refused.
    call_spec: Optional[str] = None
    # PIPELINED: its PIPE ROWs make the collection it returns.
    pipelined: bool = False
    # ACCESSIBLE BY (12c), as CreatePackage's
    accessible_by: Optional[List[Any]] = None


def call_spec_description(decl):
    """What a call-spec unit is, in words, for the warning and the error."""
    language = decl.call_spec
    what = {"JAVA": "a Java stored procedure (LANGUAGE JAVA)",
            "C": "an external C procedure (LANGUAGE C / EXTERNAL)",
            "JAVASCRIPT": "a JavaScript procedure (MLE LANGUAGE JAVASCRIPT)"}.get(
                language, "a LANGUAGE %s call specification" % language)
    return "%s is %s" % (decl.name.upper(), what)


# ===========================================================================
# Top-level / stored objects
# ===========================================================================

@dataclass
class Program(Node):
    items: List[Any] = field(default_factory=list)
    line: Optional[int] = None
    source: Optional[str] = None    # kept so SET ECHO can show each statement
    first_line: int = 1             # where source starts in its file
    source_name: Optional[str] = None  # the script, for the resubmit file


@dataclass
class CreateSubprogram(Node):
    """CREATE [OR REPLACE] PROCEDURE|FUNCTION ... -- a stored program unit."""
    subprogram: SubprogramDecl
    or_replace: bool = True
    source: str = ""
    line: Optional[int] = None


@dataclass
class CreatePackage(Node):
    """CREATE [OR REPLACE] PACKAGE [BODY] name IS ... END."""
    name: str
    is_body: bool
    declarations: List[Any] = field(default_factory=list)
    init_body: Optional[List[Any]] = None      # body's BEGIN ... section
    init_handlers: List[Any] = field(default_factory=list)
    or_replace: bool = True
    source: str = ""
    line: Optional[int] = None
    # ACCESSIBLE BY (12c): [(PROCEDURE / FUNCTION / PACKAGE / TRIGGER / TYPE or None, NAME)]
    accessible_by: Optional[List[Any]] = None


@dataclass
class DropObject(Node):
    object_type: str              # PROCEDURE | FUNCTION | PACKAGE | PACKAGE BODY
    name: str
    if_exists: bool = False
    line: Optional[int] = None


@dataclass
class CreateTemporaryTable(Node):
    """CREATE {GLOBAL|PRIVATE} TEMPORARY TABLE -- a shape holding
    session data.  GLOBAL stores a permanent definition and
    per-session rows; PRIVATE (Oracle 18c) stores a session- or
    transaction-scoped definition too.
    """
    name: str
    body: str = ""
    on_commit: str = "DELETE"     # DELETE / PRESERVE / DROP
    scope: str = "GLOBAL"          # GLOBAL or PRIVATE
    line: Optional[int] = None


@dataclass
class CreateMaterializedView(Node):
    """CREATE MATERIALIZED VIEW -- made as a plain view."""
    name: str
    query: str = ""
    or_replace: bool = False
    line: Optional[int] = None


@dataclass
class CreateType(Node):
    """CREATE TYPE -- kept as source; PL/SQL cannot yet declare one."""
    name: str
    source: str = ""
    is_body: bool = False     # True for CREATE TYPE BODY -- stored
                               # separately from the spec so the spec
                               # survives when both arrive back-to-back
                               # in an Oracle export.
    line: Optional[int] = None


@dataclass
class CreateDirectory(Node):
    """CREATE DIRECTORY name AS 'path' -- the alias UTL_FILE opens through."""
    name: str
    path: str = ""
    line: Optional[int] = None


@dataclass
class CreateTrigger(Node):
    """CREATE [OR REPLACE] TRIGGER -- kept as source; nothing fires one."""
    name: str
    source: str = ""
    line: Optional[int] = None


@dataclass
class DropConstraint(Node):
    """ALTER TABLE t DROP CONSTRAINT name -- and the index backing it."""
    table: str
    name: str = ""
    if_exists: bool = False
    line: Optional[int] = None


@dataclass
class AlterTrigger(Node):
    """ALTER TRIGGER ... ENABLE|DISABLE|COMPILE -- accepted, with no effect."""
    name: str
    action: str = ""
    line: Optional[int] = None


@dataclass
class AddConstraint(Node):
    """ALTER TABLE t ADD [CONSTRAINT name] <constraint> -- kept if not enforced."""
    table: str
    name: str = ""
    constraint_type: str = "C"
    columns: str = ""
    references: str = ""
    sql: str = ""
    line: Optional[int] = None
    # ``ADD ( c1, c2 )``: the constraints after the first, each its own node.
    more: list = field(default_factory=list)


@dataclass
class IgnoredStatement(Node):
    """Oracle DDL with nothing to do here -- GRANT, tablespaces, and such."""
    kind: str
    text: str = ""
    line: Optional[int] = None


@dataclass
class UnparsedStatement(Node):
    """A statement the parser could not read, kept in its place in the
    script so it fails when it is reached -- under WHENEVER SQLERROR
    CONTINUE the rest of the script still runs, as in SQL*Plus."""
    message: str
    text: str = ""
    line: Optional[int] = None


@dataclass
class CreateSynonym(Node):
    """CREATE [OR REPLACE] [PUBLIC] SYNONYM [IF NOT EXISTS] name FOR target."""
    name: str
    target: str
    or_replace: bool = False
    line: Optional[int] = None
    public: bool = False
    if_not_exists: bool = False
    db_link: Optional[str] = None


@dataclass
class DropSynonym(Node):
    """DROP [PUBLIC] SYNONYM [IF EXISTS] name [FORCE]."""
    name: str
    public: bool = False
    if_exists: bool = False
    line: Optional[int] = None


@dataclass
class CreateUser(Node):
    """CREATE USER name ... -- in Oracle a user is a schema."""
    name: str
    line: Optional[int] = None


@dataclass
class DropUser(Node):
    """DROP USER name [CASCADE] -- forgets the user and detaches its schema."""
    name: str
    cascade: bool = False
    line: Optional[int] = None


@dataclass
class CreateRole(Node):
    """CREATE ROLE name [NOT IDENTIFIED | IDENTIFIED BY ...] -- sqlingpl
    records the role and ignores the authentication clause the same way it
    ignores IDENTIFIED BY on CREATE USER."""
    name: str
    line: Optional[int] = None


@dataclass
class CreateContext(Node):
    """CREATE [OR REPLACE] CONTEXT ns USING [schema.]pkg
    [ACCESSED GLOBALLY | INITIALIZED EXTERNALLY | INITIALIZED GLOBALLY]

    An application-context namespace and the package Oracle lets set it."""
    name: str
    package: str
    schema: Optional[str] = None
    context_type: str = "ACCESSED LOCALLY"
    or_replace: bool = False
    line: Optional[int] = None


@dataclass
class DropContext(Node):
    """DROP CONTEXT ns -- forgets the namespace. The values a session has
    already set stay set, as they do in Oracle until the session ends."""
    name: str
    line: Optional[int] = None


@dataclass
class DropRole(Node):
    """DROP ROLE name -- forgets the role and every grant on either side."""
    name: str
    line: Optional[int] = None


@dataclass
class AlterRole(Node):
    """ALTER ROLE name ... -- parsed and accepted; the authentication and
    identification clauses have no runtime effect here, so this is a no-op
    beyond confirming the role still exists."""
    name: str
    line: Optional[int] = None


@dataclass
class GrantStmt(Node):
    """GRANT ... TO grantees ... in three shapes:

    * ``kind='ROLE'`` -- ``GRANT role_name TO users_or_roles`` (role
      membership). ``privileges`` carries the role name(s).
    * ``kind='SYSTEM'`` -- ``GRANT sys_priv TO users_or_roles`` (system
      privileges like CREATE TABLE, SELECT ANY TABLE). Multiple privileges
      in one statement are honoured; ``privileges`` is the list.
    * ``kind='OBJECT'`` -- ``GRANT SELECT, UPDATE ON schema.tbl TO ...``.
      ``owner`` / ``object_name`` name the target.

    ``admin_option`` is WITH ADMIN OPTION (ROLE / SYSTEM); ``grant_option``
    is WITH GRANT OPTION (OBJECT). Both default False."""
    kind: str                       # ROLE | SYSTEM | OBJECT
    privileges: List[str] = None
    grantees: List[str] = None
    owner: Optional[str] = None
    object_name: Optional[str] = None
    admin_option: bool = False
    grant_option: bool = False
    line: Optional[int] = None


@dataclass
class RevokeStmt(Node):
    """REVOKE ... FROM grantees ... -- mirror of GrantStmt.

    A REVOKE against something never granted is not an error here; Oracle
    is inconsistent on this (ORA-01927 for some paths, silent for others)
    and the honest thing for a tracked-but-not-enforced model is to note
    the miss and move on."""
    kind: str
    privileges: List[str] = None
    grantees: List[str] = None
    owner: Optional[str] = None
    object_name: Optional[str] = None
    line: Optional[int] = None


@dataclass
class CreateSequence(Node):
    """CREATE SEQUENCE name [START WITH n] [INCREMENT BY n] ..."""
    name: str
    start_with: Optional[int] = None
    increment_by: int = 1
    min_value: Optional[int] = None
    max_value: Optional[int] = None
    cycle: bool = False
    cache: Optional[int] = None
    or_replace: bool = False
    line: Optional[int] = None


@dataclass
class AlterSequence(Node):
    """ALTER SEQUENCE name [RESTART [START WITH n]] [INCREMENT BY n]
    [MINVALUE n] [MAXVALUE n] [CYCLE|NOCYCLE] [CACHE n|NOCACHE] ...

    Each field is None/unset when the statement didn't mention it, so
    the interpreter can tell "change this" from "leave as-is".
    ``restart`` is True for a bare ``RESTART`` with no new START WITH,
    which means "reset to the sequence's START WITH value".
    """
    name: str
    restart: bool = False
    start_with: Optional[int] = None
    increment_by: Optional[int] = None
    min_value: Optional[int] = None
    max_value: Optional[int] = None
    cycle: Optional[bool] = None
    cache: Optional[int] = None
    line: Optional[int] = None


@dataclass
class CommentOn(Node):
    """COMMENT ON TABLE|VIEW|COLUMN ... IS '...' -- an Oracle object comment."""
    object_type: str              # TABLE | VIEW | COLUMN
    name: str                     # the table or view
    column: Optional[str] = None  # set for COMMENT ON COLUMN
    text: Optional[str] = None    # None removes the comment
    line: Optional[int] = None


@dataclass
class SqlPassthrough(Node):
    """A top-level SQL statement handed straight to the database.

    ``is_query`` drives whether results are printed as a table.
    """
    sql: str
    is_query: bool
    line: Optional[int] = None


@dataclass
class HostCommand(Node):
    """A SQL*Plus-style directive: SET SERVEROUTPUT, CONNECT, VARIABLE, ..."""
    name: str
    args: List[str] = field(default_factory=list)
    text: Optional[str] = None    # the raw line, for commands that echo it
    datatype: Any = None          # VARIABLE declares one
    line: Optional[int] = None


# ===========================================================================
# Statements
# ===========================================================================

@dataclass
class Block(Node):
    declarations: List[Any] = field(default_factory=list)
    body: List[Any] = field(default_factory=list)
    handlers: List[Any] = field(default_factory=list)
    label: Optional[str] = None
    line: Optional[int] = None


@dataclass
class ExceptionHandler(Node):
    """``WHEN a OR b THEN ...``.  ``names`` is ['OTHERS'] for the catch-all."""
    names: List[List[str]]
    body: List[Any]
    line: Optional[int] = None


@dataclass
class Assign(Node):
    target: Any                   # Ident / Call (subscript) / field access
    expr: Any
    line: Optional[int] = None


@dataclass
class If(Node):
    branches: List[Tuple[Any, List[Any]]] = field(default_factory=list)
    else_body: Optional[List[Any]] = None
    line: Optional[int] = None


@dataclass
class CaseStmt(Node):
    """``selector`` is None for a searched CASE."""
    selector: Any
    whens: List[Tuple[Any, List[Any]]] = field(default_factory=list)
    else_body: Optional[List[Any]] = None
    line: Optional[int] = None


@dataclass
class LoopStmt(Node):
    body: List[Any]
    label: Optional[str] = None
    line: Optional[int] = None


@dataclass
class WhileLoop(Node):
    condition: Any
    body: List[Any] = field(default_factory=list)
    label: Optional[str] = None
    line: Optional[int] = None


@dataclass
class ForLoop(Node):
    """Numeric range loop.  The index is implicitly declared and read-only."""
    var: str
    reverse: bool
    low: Any
    high: Any
    body: List[Any] = field(default_factory=list)
    label: Optional[str] = None
    line: Optional[int] = None


@dataclass
class IterationControl(Node):
    """One control of a 21c FOR loop: ``lo .. hi [BY step]``, a single
    expression, ``REPEAT expr``, ``VALUES OF`` / ``INDICES OF`` / ``PAIRS OF``
    a collection, or a ``(SELECT ...)`` -- each with its WHILE and WHEN."""
    kind: str                     # RANGE SINGLE REPEAT VALUES INDICES PAIRS QUERY
    low: Any = None
    high: Any = None
    step: Any = None
    reverse: bool = False
    expr: Any = None              # SINGLE / REPEAT / VALUES / INDICES / PAIRS
    query: Optional[str] = None   # QUERY, and VALUES OF (SELECT ...)
    while_cond: Any = None
    when_cond: Any = None
    line: Optional[int] = None


@dataclass
class ForIteration(Node):
    """The 21c FOR loop: ``FOR i [MUTABLE] [type] IN control, control ... LOOP``
    (``FOR k, v IN PAIRS OF`` names two iterands).  The classic shapes stay
    ForLoop / ForCursorLoop."""
    var: str
    controls: List[Any] = field(default_factory=list)
    var2: Optional[str] = None
    mutable: bool = False
    datatype: Any = None
    body: List[Any] = field(default_factory=list)
    label: Optional[str] = None
    line: Optional[int] = None


@dataclass
class IteratorChoice(Node):
    """``FOR i IN ... [INDEX key | SEQUENCE] => value`` in a qualified expression."""
    loop: Any = None              # a ForIteration with no body
    index: Any = None
    sequence: bool = False
    expr: Any = None
    line: Optional[int] = None


@dataclass
class IndexedArg(Node):
    """``key => value`` in a qualified expression, the key an expression."""
    key: Any = None
    expr: Any = None
    line: Optional[int] = None


@dataclass
class ForCursorLoop(Node):
    """``FOR rec IN cur(args) LOOP`` or ``FOR rec IN (SELECT ...) LOOP``.

    Exactly one of ``cursor_name`` / ``query`` is set.
    """
    var: str
    cursor_name: Optional[List[str]] = None
    cursor_args: List[Any] = field(default_factory=list)
    query: Optional[str] = None
    body: List[Any] = field(default_factory=list)
    label: Optional[str] = None
    line: Optional[int] = None


@dataclass
class ExitStmt(Node):
    label: Optional[str] = None
    when: Any = None
    line: Optional[int] = None


@dataclass
class PipeRow(Node):
    """``PIPE ROW (expr)`` -- one row of a pipelined function's result."""
    expr: Any = None
    line: Optional[int] = None


@dataclass
class ContinueStmt(Node):
    label: Optional[str] = None
    when: Any = None
    line: Optional[int] = None


@dataclass
class NullStmt(Node):
    line: Optional[int] = None
    # Set when the parser kept a PRAGMA it does not act on (AUTONOMOUS_TRANSACTION,
    # SERIALLY_REUSABLE, UDF, ...) as this no-op: the pragma's name.
    pragma: Optional[str] = None


@dataclass
class ReturnStmt(Node):
    expr: Any = None
    line: Optional[int] = None


@dataclass
class RaiseStmt(Node):
    """``RAISE`` with no name re-raises the condition being handled."""
    name: Optional[List[str]] = None
    line: Optional[int] = None


@dataclass
class GotoStmt(Node):
    label: str
    line: Optional[int] = None


@dataclass
class LabelStmt(Node):
    """``<<name>>`` appearing among statements, as a GOTO target."""
    name: str
    line: Optional[int] = None


@dataclass
class CallStmt(Node):
    """A procedure call used as a statement."""
    call: Any
    line: Optional[int] = None


@dataclass
class SelectInto(Node):
    sql: str
    targets: List[Any]
    bulk_collect: bool = False
    line: Optional[int] = None


@dataclass
class DmlStmt(Node):
    """INSERT / UPDATE / DELETE / MERGE, optionally with RETURNING INTO."""
    sql: str
    returning_targets: List[Any] = field(default_factory=list)
    returning_bulk: bool = False
    line: Optional[int] = None


@dataclass
class OpenStmt(Node):
    name: List[str]
    args: List[Any] = field(default_factory=list)
    line: Optional[int] = None


@dataclass
class OpenForStmt(Node):
    """``OPEN refcur FOR <sql>`` or ``FOR <string expression>``."""
    name: List[str]
    sql: Optional[str] = None
    expr: Any = None
    using: List[Any] = field(default_factory=list)
    line: Optional[int] = None


@dataclass
class FetchStmt(Node):
    name: List[str]
    targets: List[Any] = field(default_factory=list)
    bulk_collect: bool = False
    limit: Any = None
    line: Optional[int] = None


@dataclass
class CloseStmt(Node):
    name: List[str]
    line: Optional[int] = None


@dataclass
class ExecuteImmediate(Node):
    sql_expr: Any
    into: List[Any] = field(default_factory=list)
    into_bulk: bool = False
    using: List[Any] = field(default_factory=list)   # of UsingArg
    returning: List[Any] = field(default_factory=list)
    line: Optional[int] = None


@dataclass
class UsingArg(Node):
    expr: Any
    mode: str = "IN"
    line: Optional[int] = None


@dataclass
class CommitStmt(Node):
    line: Optional[int] = None


@dataclass
class RollbackStmt(Node):
    savepoint: Optional[str] = None
    line: Optional[int] = None


@dataclass
class SavepointStmt(Node):
    name: str
    line: Optional[int] = None


@dataclass
class ForallStmt(Node):
    """``FORALL i IN low..high`` and the two collection-driven forms.

    ``INDICES OF c`` walks the subscripts a collection actually has, which is
    the only way to drive a sparse one -- ``1..COUNT`` stops at the first
    hole. ``VALUES OF c`` uses its *values* as the subscripts instead.
    ``bound`` names the collection for both; ``low``/``high`` are the range
    form, and may also narrow an ``INDICES OF`` with BETWEEN.
    """
    var: str
    low: Any
    high: Any
    statement: Any
    save_exceptions: bool = False
    bound: Any = None            # the collection, for INDICES OF / VALUES OF
    mode: Optional[str] = None   # "INDICES" or "VALUES"; None is the range form
    line: Optional[int] = None


# ===========================================================================
# Expressions
# ===========================================================================

@dataclass
class Literal(Node):
    value: Any
    type_hint: Optional[str] = None      # NUMBER | STRING | BOOLEAN | NULL
    line: Optional[int] = None


@dataclass
class Ident(Node):
    """A dotted name.  Could be a variable, a record field, a package member,
    a zero-argument function, or a cursor -- resolved at runtime."""
    parts: List[str]
    line: Optional[int] = None


@dataclass
class Call(Node):
    """``name(args)``.  Might be a function call or a collection subscript;
    the interpreter decides once it knows what ``parts`` resolves to."""
    parts: List[str]
    args: List[Any] = field(default_factory=list)
    line: Optional[int] = None


@dataclass
class NamedArg(Node):
    """``p => expr`` in a call."""
    name: str
    expr: Any
    line: Optional[int] = None


@dataclass
class Field(Node):
    """``base.name`` where ``base`` is an arbitrary expression (e.g. ``t(i).col``)."""
    base: Any
    name: str
    line: Optional[int] = None


@dataclass
class Attribute(Node):
    """``cur%FOUND``, ``SQL%ROWCOUNT``, ``c%ISOPEN``."""
    parts: List[str]
    attr: str
    line: Optional[int] = None


@dataclass
class MethodCall(Node):
    """Collection methods: ``t.COUNT``, ``t.EXISTS(i)``, ``t.DELETE(i)``."""
    base: Any
    name: str
    args: List[Any] = field(default_factory=list)
    line: Optional[int] = None


@dataclass
class Unary(Node):
    op: str
    operand: Any
    line: Optional[int] = None


@dataclass
class Binary(Node):
    op: str
    left: Any
    right: Any
    line: Optional[int] = None


@dataclass
class Between(Node):
    expr: Any
    low: Any
    high: Any
    negated: bool = False
    line: Optional[int] = None


@dataclass
class InExpr(Node):
    expr: Any
    items: List[Any] = field(default_factory=list)
    negated: bool = False
    line: Optional[int] = None


@dataclass
class LikeExpr(Node):
    expr: Any
    pattern: Any
    escape: Any = None
    negated: bool = False
    line: Optional[int] = None


@dataclass
class IsNull(Node):
    expr: Any
    negated: bool = False
    line: Optional[int] = None


@dataclass
class CaseSelector(Node):
    """The selector of the simple CASE being matched, in a dangling predicate."""
    line: Optional[int] = None


@dataclass
class CaseChoices(Node):
    """A simple CASE's ``WHEN a, < 5, IN (6, 7), BETWEEN 8 AND 9`` (23ai): each
    choice a value the selector must equal, or a predicate on CaseSelector."""
    choices: List[Any] = field(default_factory=list)
    predicates: List[bool] = field(default_factory=list)
    line: Optional[int] = None


@dataclass
class CaseExpr(Node):
    selector: Any
    whens: List[Tuple[Any, Any]] = field(default_factory=list)
    else_expr: Any = None
    line: Optional[int] = None


@dataclass
class ScalarSubquery(Node):
    """``(SELECT ...)`` used where a value is expected."""
    sql: str
    line: Optional[int] = None


@dataclass
class Conversion(Node):
    """Oracle 12.2's conversion-error forms: ``TO_NUMBER(x DEFAULT d ON CONVERSION ERROR,
    fmt)`` (and TO_DATE, TO_TIMESTAMP, TO_BINARY_*, CAST) and ``VALIDATE_CONVERSION(x AS
    type, fmt)``.  ``kind`` is "number" or "date"; ``datatype`` is CAST's target."""
    function: str
    kind: str
    expr: Any
    default: Any = None
    args: List[Any] = field(default_factory=list)
    datatype: Any = None
    line: Optional[int] = None


@dataclass
class Cast(Node):
    expr: Any
    datatype: Any
    line: Optional[int] = None
