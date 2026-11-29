// What a run is, without VS Code: the command line, and the errors in its
// output. Kept apart from extension.js so node:test can check it directly.
"use strict";

const path = require("path");

// Engines the CLI accepts for -e. "" leaves the choice to sqlingpl (SQLite,
// unless the database names a server).
const ENGINES = ["", "sqlite", "duckdb", "postgres", "mariadb", "oracle"];

// A file (or ":memory:", or a server URL) for -d. A relative path is taken
// from the workspace folder, so one setting serves every script in it.
function resolveDatabase(database, workspaceFolder) {
    const value = (database || "").trim();
    if (!value || value === ":memory:") return ":memory:";
    if (value.includes("://") || value.includes("=")) return value;   // a server
    const expanded = value.replace(/\$\{workspaceFolder\}/g, workspaceFolder || "");
    if (path.isAbsolute(expanded) || !workspaceFolder) return expanded;
    return path.join(workspaceFolder, expanded);
}

// Arguments after the command itself. script is a path, or "-" for text sent
// on standard input (a selection, or an editor never saved).
function buildArgs({ database, engine, serverOutput, extraArgs, script }) {
    const args = ["-d", database || ":memory:"];
    if (engine) args.push("-e", engine);
    if (serverOutput === false) args.push("--no-output");
    for (const a of extraArgs || []) args.push(String(a));
    args.push(script);
    return args;
}

// The commands to try, in order, when sqlingpl.command is not set: the
// installed command first, then the package through a Python interpreter.
// On Windows pip often puts Scripts\ off the PATH, so the module form matters.
function candidates(platform, pythonPath) {
    const list = [{ command: "sqlingpl", prefix: [] }];
    if (pythonPath) list.push({ command: pythonPath, prefix: ["-m", "sqlingpl"] });
    if (platform === "win32") list.push({ command: "py", prefix: ["-m", "sqlingpl"] });
    list.push({ command: platform === "win32" ? "python" : "python3", prefix: ["-m", "sqlingpl"] });
    return list;
}

// Errors in what sqlingpl printed, as {line, column, message}, line 1-based.
//   ORA-00942: table or view does not exist (...) (line 3)
//   err.sql: PLS-00103: unexpected token in expression (found ';') at line 5, column 8
function parseErrors(text) {
    const found = [];
    for (const raw of String(text).split(/\r?\n/)) {
        const line = raw.trim();
        let m = /((?:ORA|PLS|SP2)-\d{5}:.*?) at line (\d+)(?:, column (\d+))?\s*$/.exec(line);
        if (m) {
            found.push({ line: +m[2], column: m[3] ? +m[3] : 1, message: m[1] });
            continue;
        }
        m = /((?:ORA|PLS|SP2)-\d{5}:.*) \(line (\d+)\)\s*$/.exec(line);
        if (m) found.push({ line: +m[2], column: 1, message: m[1] });
    }
    return found;
}

// Python says this when the interpreter has no sqlingpl installed.
function missingModule(text) {
    return /No module named '?sqlingpl'?/.test(String(text));
}

// What a shell prints when the command it was given does not exist.
function shellNotFound(text) {
    return /is not recognized as an internal or external command|: (command )?not found|No such file or directory/i
        .test(String(text));
}

module.exports = { ENGINES, resolveDatabase, buildArgs, candidates, parseErrors, missingModule, shellNotFound };
