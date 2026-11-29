// Inside VS Code: open each fixture, run it through the extension's commands,
// and check what came back. No test framework -- a list and a loop.
"use strict";
const vscode = require("vscode");
const assert = require("assert");
const path = require("path");
const fs = require("fs");

const fixture = path.resolve(__dirname, "..", "fixture");

async function open(name) {
    const doc = await vscode.workspace.openTextDocument(path.join(fixture, name));
    return vscode.window.showTextDocument(doc);
}

async function setting(key, value) {
    await vscode.workspace.getConfiguration("sqlingpl").update(key, value, vscode.ConfigurationTarget.Workspace);
}

const tests = {
    async "runs a file: DBMS_OUTPUT and a formatted NUMBER"() {
        await open("shop.sql");
        const r = await vscode.commands.executeCommand("sqlingpl.run");
        assert.strictEqual(r.code, 0, r.stderr);
        assert.match(r.stdout, /Gizmo \$99\.50/);
    },

    async "runs a selection, adding the slash a block needs"() {
        const editor = await open("block.sql");
        editor.selection = new vscode.Selection(1, 0, 3, 4);
        const r = await vscode.commands.executeCommand("sqlingpl.run");
        assert.strictEqual(r.code, 0, r.stderr);
        assert.match(r.stdout, /from the selection/);
        assert.doesNotMatch(r.stdout, /The block below/);
    },

    async "underlines the line that failed"() {
        const editor = await open("broken.sql");
        const r = await vscode.commands.executeCommand("sqlingpl.run");
        assert.notStrictEqual(r.code, 0);
        assert.strictEqual(r.errors.length, 1);
        const d = vscode.languages.getDiagnostics(editor.document.uri);
        assert.strictEqual(d.length, 1);
        assert.strictEqual(d[0].range.start.line, 2);
        assert.match(d[0].message, /ORA-00942/);
    },

    async "a database file keeps tables between runs"() {
        const db = path.join(fixture, "kept.sqlite");
        for (const f of [db, path.join(fixture, "kept_system.db")]) fs.rmSync(f, { force: true });
        await setting("database", "kept.sqlite");
        try {
            await open("shop.sql");
            let r = await vscode.commands.executeCommand("sqlingpl.run");
            assert.strictEqual(r.code, 0, r.stderr);
            assert.ok(fs.existsSync(db), "kept.sqlite was not created in the workspace folder");
            const doc = await vscode.workspace.openTextDocument({ language: "sql",
                content: "SELECT COUNT(*) AS n FROM product;\n" });
            await vscode.window.showTextDocument(doc);
            r = await vscode.commands.executeCommand("sqlingpl.run");
            assert.strictEqual(r.code, 0, r.stderr);
            assert.match(r.stdout, /\b1\b/);
        } finally {
            await setting("database", undefined);
        }
    },

    async "a sqlingpl.command that does not exist is reported, not run"() {
        await setting("command", "no-such-sqlingpl-command");
        try {
            await open("shop.sql");
            const r = await vscode.commands.executeCommand("sqlingpl.run");
            assert.strictEqual(r, undefined);
        } finally {
            await setting("command", undefined);
        }
    },
};

exports.run = async function () {
    let failed = 0;
    for (const [name, fn] of Object.entries(tests)) {
        try {
            await fn();
            console.log("  ok   " + name);
        } catch (e) {
            failed++;
            console.log("  FAIL " + name + "\n       " + (e && e.message));
        }
        await vscode.commands.executeCommand("workbench.action.closeAllEditors");
    }
    if (failed) throw new Error(failed + " test(s) failed");
};
