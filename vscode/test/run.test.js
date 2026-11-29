// Command line and error parsing, without VS Code.
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const path = require("path");
const run = require("../src/run");

test("a relative database is taken from the workspace folder", () => {
    assert.strictEqual(run.resolveDatabase("app.sqlite", "/w"), path.join("/w", "app.sqlite"));
    assert.strictEqual(run.resolveDatabase("${workspaceFolder}/db/app.duckdb", "/w"), "/w/db/app.duckdb");
    assert.strictEqual(run.resolveDatabase("/abs/app.sqlite", "/w"), "/abs/app.sqlite");
});

test("memory and server databases are passed through", () => {
    assert.strictEqual(run.resolveDatabase("", "/w"), ":memory:");
    assert.strictEqual(run.resolveDatabase(":memory:", "/w"), ":memory:");
    assert.strictEqual(run.resolveDatabase("postgresql://u@h/db", "/w"), "postgresql://u@h/db");
    assert.strictEqual(run.resolveDatabase("host=h dbname=d", "/w"), "host=h dbname=d");
});

test("arguments", () => {
    assert.deepStrictEqual(run.buildArgs({ database: "a.sqlite", engine: "", serverOutput: true, script: "x.sql" }),
        ["-d", "a.sqlite", "x.sql"]);
    assert.deepStrictEqual(run.buildArgs({ database: "a.duckdb", engine: "duckdb", serverOutput: false,
                                          extraArgs: ["--attach", "hr=hr.sqlite"], script: "-" }),
        ["-d", "a.duckdb", "-e", "duckdb", "--no-output", "--attach", "hr=hr.sqlite", "-"]);
});

test("commands to try: the installed command, then Python", () => {
    assert.deepStrictEqual(run.candidates("darwin", null).map(c => c.command), ["sqlingpl", "python3"]);
    assert.deepStrictEqual(run.candidates("win32", "C:\\Py\\python.exe").map(c => c.command),
        ["sqlingpl", "C:\\Py\\python.exe", "py", "python"]);
    assert.deepStrictEqual(run.candidates("linux", null)[1].prefix, ["-m", "sqlingpl"]);
});

test("errors: runtime and parse forms", () => {
    const text = [
        "1 row selected.",
        "ORA-00942: table or view does not exist (no such table: nope) (line 3)",
        "err.sql: PLS-00103: unexpected token in expression (found ';') at line 5, column 8",
        "ORA-20001: boom (line 2)",
    ].join("\n");
    assert.deepStrictEqual(run.parseErrors(text), [
        { line: 3, column: 1, message: "ORA-00942: table or view does not exist (no such table: nope)" },
        { line: 5, column: 8, message: "PLS-00103: unexpected token in expression (found ';')" },
        { line: 2, column: 1, message: "ORA-20001: boom" },
    ]);
    assert.deepStrictEqual(run.parseErrors("Procedure created.\n"), []);
});

test("a Python without sqlingpl is recognised", () => {
    assert.ok(run.missingModule("/usr/bin/python3: No module named sqlingpl"));
    assert.ok(!run.missingModule("ORA-00942: table or view does not exist"));
});

test("a shell's own word for a missing command", () => {
    assert.ok(run.shellNotFound("'no-such' is not recognized as an internal or external command,"));
    assert.ok(run.shellNotFound("/bin/sh: no-such: command not found"));
    assert.ok(!run.shellNotFound("ORA-00942: table or view does not exist"));
});
