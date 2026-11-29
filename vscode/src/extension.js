// Run the open PL/SQL script -- or the selected part of it -- through
// sqlingpl, and show what it printed in the "SQLing" output panel.
"use strict";

const vscode = require("vscode");
const { spawn } = require("child_process");
const path = require("path");
const run = require("./run");

let output;
let diagnostics;
let current = null;          // the running child, so Stop can end it
let working = null;          // the command that worked last, tried first next time

function activate(context) {
    output = vscode.window.createOutputChannel("SQLing");
    diagnostics = vscode.languages.createDiagnosticCollection("sqlingpl");
    context.subscriptions.push(
        output, diagnostics,
        vscode.commands.registerCommand("sqlingpl.run", () => runEditor(false)),
        vscode.commands.registerCommand("sqlingpl.runFile", () => runEditor(true)),
        vscode.commands.registerCommand("sqlingpl.stop", stop),
        vscode.commands.registerCommand("sqlingpl.install", () => install()),
        vscode.workspace.onDidChangeConfiguration(e => {
            if (e.affectsConfiguration("sqlingpl.command")) working = null;
        }),
        vscode.workspace.onDidChangeTextDocument(e => diagnostics.delete(e.document.uri)),
    );
}

function deactivate() {
    stop();
}

// wholeFile: run the file even when text is selected.
async function runEditor(wholeFile) {
    const editor = vscode.window.activeTextEditor;
    if (!editor) {
        vscode.window.showWarningMessage("Open a PL/SQL script to run it.");
        return;
    }
    if (current) {
        vscode.window.showWarningMessage("A script is still running. Stop it first (SQLing: Stop).");
        return;
    }
    const doc = editor.document;
    const selection = editor.selection;
    const useSelection = !wholeFile && !selection.isEmpty;
    const config = vscode.workspace.getConfiguration("sqlingpl", doc.uri);
    // An editor never saved belongs to no folder; it shares the first one's
    // database, or two runs of the same setting would open two files.
    const folder = vscode.workspace.getWorkspaceFolder(doc.uri)
        || (vscode.workspace.workspaceFolders || [])[0];
    const workspace = folder ? folder.uri.fsPath : undefined;

    // A saved file runs from its path, so @@other.sql finds its neighbours.
    // A selection, or a file never saved, goes in on standard input.
    let script = "-";
    let input = null;
    let firstLine = 0;
    if (useSelection) {
        input = doc.getText(selection);
        firstLine = selection.start.line;
    } else if (doc.isUntitled) {
        input = doc.getText();
    } else {
        if (doc.isDirty && !(await doc.save())) return;
        script = doc.uri.fsPath;
    }
    // SQL*Plus runs a PL/SQL block only once it sees the "/" after it; a
    // selection that ends at END; would otherwise do nothing at all.
    if (input !== null && !/(^|\n)\s*\/\s*$/.test(input) && /\bEND\b[^;]*;\s*$/i.test(input)) {
        input += "\n/\n";
    }

    const database = run.resolveDatabase(config.get("database"), workspace);
    const args = run.buildArgs({
        database,
        engine: config.get("engine"),
        serverOutput: config.get("serverOutput"),
        extraArgs: config.get("extraArgs"),
        script,
    });
    const cwd = doc.isUntitled ? (workspace || process.cwd()) : path.dirname(doc.uri.fsPath);

    if (config.get("clearOutput")) output.clear();
    output.show(true);
    diagnostics.delete(doc.uri);
    const label = useSelection ? "selection of " + path.basename(doc.fileName)
        : path.basename(doc.fileName);
    output.appendLine("▶ " + label + "  (database: " + database + ")");

    const started = Date.now();
    const result = await execute(config, args, cwd, input);
    if (!result) return;     // nothing could be started; the reason is already shown
    const seconds = ((Date.now() - started) / 1000).toFixed(1);
    output.appendLine(result.code === 0 ? "✓ done in " + seconds + "s"
        : result.signal ? "■ stopped" : "✗ finished with errors in " + seconds + "s");

    const found = run.parseErrors(result.stdout + "\n" + result.stderr);
    diagnostics.set(doc.uri, found.map(e => {
        const line = Math.min(Math.max(firstLine + e.line - 1, 0), doc.lineCount - 1);
        const text = doc.lineAt(line);
        const start = Math.min(Math.max(e.column - 1, text.firstNonWhitespaceCharacterIndex), text.text.length);
        const d = new vscode.Diagnostic(new vscode.Range(line, start, line, text.text.length),
            e.message, vscode.DiagnosticSeverity.Error);
        d.source = "sqlingpl";
        return d;
    }));
    return { code: result.code, stdout: result.stdout, stderr: result.stderr, errors: found };
}

// Try each way of starting sqlingpl until one starts; remember it.
async function execute(config, args, cwd, input) {
    const custom = (config.get("command") || "").trim();
    const tries = custom ? [{ command: custom, prefix: [], shell: true }]
        : (working ? [working] : run.candidates(process.platform, await pythonPath()));
    let lastPython = null;
    for (const attempt of tries) {
        const result = await spawnOnce(attempt, args, cwd, input);
        if (result.notFound) continue;
        if (attempt.prefix.length && run.missingModule(result.stderr)) {
            lastPython = attempt.command;
            continue;
        }
        working = attempt;
        return result;
    }
    working = null;
    offerInstall(custom, lastPython);
    return null;
}

function spawnOnce(attempt, args, cwd, input) {
    return new Promise(resolve => {
        let child;
        const all = attempt.prefix.concat(args);
        try {
            child = spawn(attempt.command, attempt.shell ? all.map(quote) : all, {
                cwd,
                shell: !!attempt.shell,
                // Unbuffered, so DBMS_OUTPUT and an error arrive in the order they happened.
                env: Object.assign({}, process.env, { PYTHONUNBUFFERED: "1", PYTHONIOENCODING: "utf-8" }),
            });
        } catch (e) {
            resolve({ notFound: true });
            return;
        }
        let stdout = "", stderr = "", started = false;
        child.on("spawn", () => { started = true; current = child; });
        child.stdout.on("data", b => { const s = b.toString(); stdout += s; output.append(s); });
        child.stderr.on("data", b => {
            const s = b.toString(); stderr += s;
            // A missing module is our problem to report, not the user's output.
            if (!(attempt.prefix.length && run.missingModule(stderr))) output.append(s);
        });
        child.on("error", err => {
            if (!started && err.code === "ENOENT") resolve({ notFound: true });
            else { output.appendLine(String(err.message || err)); resolve({ code: 1, stdout, stderr }); }
        });
        child.on("close", (code, signal) => {
            if (current === child) current = null;
            // A shell reports a missing command in its own words: 127 from sh,
            // and from cmd.exe "is not recognized" with an exit code that varies.
            if (attempt.shell && (code === 127 || code === 9009 || run.shellNotFound(stderr))) {
                resolve({ notFound: true, stdout, stderr });
                return;
            }
            resolve({ code, signal, stdout, stderr });
        });
        if (input !== null) child.stdin.end(input);
        else child.stdin.end();
    });
}

function quote(a) {
    if (/^[\w@%+=:,./\\-]+$/.test(a)) return a;
    return process.platform === "win32" ? '"' + a.replace(/"/g, '""') + '"' : "'" + a.replace(/'/g, "'\\''") + "'";
}

// The interpreter the Python extension has selected, when it is installed.
async function pythonPath() {
    try {
        const ext = vscode.extensions.getExtension("ms-python.python");
        if (!ext) return null;
        const api = ext.isActive ? ext.exports : await ext.activate();
        if (api && api.environments && api.environments.getActiveEnvironmentPath) {
            const env = api.environments.getActiveEnvironmentPath();
            return env && env.path ? env.path : null;
        }
    } catch (e) { /* no Python extension, or an API it does not have */ }
    return null;
}

function stop() {
    if (current) {
        current.kill();
        current = null;
    }
}

async function offerInstall(custom, python) {
    if (custom) {
        vscode.window.showErrorMessage("SQLing could not run \"" + custom + "\" (the sqlingpl.command setting).");
        return;
    }
    const pick = await vscode.window.showErrorMessage(
        "sqlingpl is not installed. Install it with pip?", "Install", "Settings");
    if (pick === "Install") install(python);
    else if (pick === "Settings") vscode.commands.executeCommand("workbench.action.openSettings", "sqlingpl");
}

// In a terminal the user can see: pip may ask questions, and they should
// know what was installed where.
async function install(python) {
    const py = python || (await pythonPath()) || (process.platform === "win32" ? "py" : "python3");
    const term = vscode.window.createTerminal("Install sqlingpl");
    term.show();
    // PowerShell, VS Code's default terminal on Windows, runs a quoted path only after "&".
    const exe = process.platform === "win32" && /\s/.test(py) ? "& " + quote(py) : quote(py);
    term.sendText(exe + " -m pip install --upgrade sqlingpl");
    working = null;
}

module.exports = { activate, deactivate };
