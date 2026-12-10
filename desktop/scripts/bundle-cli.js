// Cross-platform CLI bundler for desktop/package.json (replaces sh-only invocation on Windows).
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const root = path.resolve(__dirname, "..", "..");
const args = [
  "run", "--with", "pyinstaller", "pyinstaller",
  "--noconfirm", "--clean", "--onedir", "--name", "freehand",
  "--distpath", "desktop/runtime",
  "--workpath", "desktop/.pyinstaller",
  "--specpath", "desktop/.pyinstaller",
  "--collect-all", "freehand",
  "--collect-all", "anthropic",
  "--collect-all", "prompt_toolkit",
  "--collect-all", "rich",
  "--hidden-import", "freehand.terminal_child",
  "--hidden-import", "freehand.__main__",
  "desktop/bundle_entry.py",
];
execFileSync("uv", args, { cwd: root, stdio: "inherit" });

const exe = process.platform === "win32" ? "freehand.exe" : "freehand";
const bin = path.join(root, "desktop", "runtime", "freehand", exe);
const home = fs.mkdtempSync(path.join(os.tmpdir(), "freehand-bundle-"));
try {
  execFileSync(bin, ["--version"], {
    cwd: root,
    stdio: "inherit",
    env: { ...process.env, FREEHAND_HOME: home },
  });
} finally {
  fs.rmSync(home, { recursive: true, force: true });
}
