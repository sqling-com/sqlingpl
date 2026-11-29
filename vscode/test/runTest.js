// Downloads a VS Code build (once, into .vscode-test/) and runs test/suite in it.
"use strict";
const fs = require("fs");
const path = require("path");
const { downloadAndUnzipVSCode, runTests } = require("@vscode/test-electron");

(async () => {
    let executable = await downloadAndUnzipVSCode();
    // VS Code 1.148 renamed the macOS binary from Electron to Code; the
    // launcher (test-electron 2.5) still names the old one.
    if (!fs.existsSync(executable)) executable = path.join(path.dirname(executable), "Code");
    await runTests({
        vscodeExecutablePath: executable,
        extensionDevelopmentPath: path.resolve(__dirname, ".."),
        extensionTestsPath: path.resolve(__dirname, "suite"),
        launchArgs: [path.resolve(__dirname, "fixture"), "--disable-extensions"],
    });
})().catch(err => {
    console.error(err);
    process.exit(1);
});
