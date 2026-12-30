#!/usr/bin/env node
/**
 * Cross-platform launcher & multi-agent installer for Unbloat.
 * Supports:
 *   npx unbloat install [--global | --project]
 *   npx unbloat mcp
 *   npx unbloat <any unbloat CLI command>
 */

import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, "..");
const PKG_VERSION = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, "package.json"), "utf8")).version;
const SKILL_SRC = path.join(REPO_ROOT, "skills", "unbloat");
const RUNNER_PY = path.join(SKILL_SRC, "scripts", "unbloat_run.py");

/** Version check by running it: a leftover or broken python.exe must not end the search. */
function isSupportedPython(cmd) {
  const check = "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)";
  return spawnSync(cmd, ["-c", check], { stdio: "ignore", windowsHide: true }).status === 0;
}

/** "Python313-arm64" -> 13. Sorting the names as text put Python39 above Python313. */
function pythonMinor(dirName) {
  const m = /^python3(\d+)/i.exec(dirName);
  return m ? Number(m[1]) : -1;
}

function resolvePython() {
  const isWin = process.platform === "win32";
  if (isWin) {
    const localAppData = process.env.LOCALAPPDATA || path.join(os.homedir(), "AppData", "Local");
    const pyPrograms = path.join(localAppData, "Programs", "Python");
    if (fs.existsSync(pyPrograms)) {
      const dirs = fs
        .readdirSync(pyPrograms)
        .filter((d) => d.toLowerCase().startsWith("python3"))
        .sort((a, b) => pythonMinor(b) - pythonMinor(a));
      for (const d of dirs) {
        const candidate = path.join(pyPrograms, d, "python.exe");
        if (fs.existsSync(candidate) && isSupportedPython(candidate)) return candidate;
      }
    }
    const pathEntries = (process.env.PATH || "")
      .split(";")
      .filter((p) => p && !p.toLowerCase().includes("windowsapps"));
    for (const dir of pathEntries) {
      const candidate = path.join(dir, "python.exe");
      if (fs.existsSync(candidate) && isSupportedPython(candidate)) return candidate;
    }
  }

  for (const cmd of ["python3", "python"]) {
    if (isSupportedPython(cmd)) return cmd;
  }
  console.error("Unbloat requires Python >= 3.10 on PATH.");
  process.exit(1);
}

function copyDirRecursive(src, dest) {
  fs.mkdirSync(dest, { recursive: true });
  for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
    if (entry.name === "__pycache__" || entry.name.endsWith(".pyc") || entry.isSymbolicLink()) continue;
    const s = path.join(src, entry.name);
    const d = path.join(dest, entry.name);
    if (entry.isDirectory()) {
      copyDirRecursive(s, d);
    } else if (entry.isFile()) {
      fs.copyFileSync(s, d);
    }
  }
}

function installMultiAgent(scope = "global") {
  const home = os.homedir();
  const targets = [];

  if (scope === "project") {
    targets.push(path.join(process.cwd(), ".agents", "skills", "unbloat"));
    targets.push(path.join(process.cwd(), ".claude", "skills", "unbloat"));
  } else {
    // Antigravity & Gemini CLI global skill directories
    targets.push(path.join(home, ".gemini", "config", "skills", "unbloat"));
    targets.push(path.join(home, ".gemini", "skills", "unbloat"));
    // Claude Code, Cursor, Codex, Hermes if their parent config folders exist
    const optionalParents = [
      [path.join(home, ".claude"), path.join(home, ".claude", "skills", "unbloat")],
      [path.join(home, ".cursor"), path.join(home, ".cursor", "skills", "unbloat")],
      [path.join(home, ".codex"), path.join(home, ".codex", "skills", "unbloat")],
      [
        path.join(home, "AppData", "Local", "hermes", "skills"),
        path.join(home, "AppData", "Local", "hermes", "skills", "unbloat"),
      ],
      [
        path.join(home, ".hermes", "skills"),
        path.join(home, ".hermes", "skills", "unbloat"),
      ],
      [
        path.join(home, ".local", "share", "hermes", "skills"),
        path.join(home, ".local", "share", "hermes", "skills", "unbloat"),
      ],
    ];
    for (const [parentDir, destDir] of optionalParents) {
      if (fs.existsSync(parentDir)) targets.push(destDir);
    }
  }

  const installed = [];
  for (const dest of targets) {
    copyDirRecursive(SKILL_SRC, dest);
    const bundledPkgDest = path.join(dest, "scripts", "unbloat");
    copyDirRecursive(path.join(REPO_ROOT, "src", "unbloat"), bundledPkgDest);
    installed.push(dest);
  }

  console.log(`Unbloat v${PKG_VERSION} installed to ${installed.length} agent target(s):`);
  for (const p of installed) {
    console.log(`  - ${p}`);
  }
}

const args = process.argv.slice(2);
if (args[0] === "install") {
  const scope = args.includes("--project") || args.includes("-p") ? "project" : "global";
  installMultiAgent(scope);
  process.exit(0);
}

const py = resolvePython();
const res = spawnSync(py, [RUNNER_PY, ...args], { stdio: "inherit" });
if (res.error) console.error(`unbloat: could not run ${py}: ${res.error.message}`);
// `status` is null when Python never started or was killed by a signal. Neither is a success.
process.exit(res.status ?? 1);
