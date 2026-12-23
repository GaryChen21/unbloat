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

function resolvePython() {
  const isWin = process.platform === "win32";
  if (isWin) {
    const localAppData = process.env.LOCALAPPDATA || path.join(os.homedir(), "AppData", "Local");
    const pyPrograms = path.join(localAppData, "Programs", "Python");
    if (fs.existsSync(pyPrograms)) {
      const dirs = fs
        .readdirSync(pyPrograms)
        .filter((d) => d.toLowerCase().startsWith("python3"))
        .sort()
        .reverse();
      for (const d of dirs) {
        const candidate = path.join(pyPrograms, d, "python.exe");
        if (fs.existsSync(candidate)) return candidate;
      }
    }
    const pathEntries = (process.env.PATH || "")
      .split(";")
      .filter((p) => p && !p.toLowerCase().includes("windowsapps"));
    for (const dir of pathEntries) {
      const candidate = path.join(dir, "python.exe");
      if (fs.existsSync(candidate)) return candidate;
    }
  }

  for (const cmd of ["python3", "python"]) {
    const probe = spawnSync(cmd, ["--version"], { stdio: "ignore" });
    if (probe.status === 0) return cmd;
  }
  console.error("Unbloat requires Python >= 3.10 on PATH.");
  process.exit(1);
}

function copyDirRecursive(src, dest) {
  fs.mkdirSync(dest, { recursive: true });
  for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
    if (entry.name === "__pycache__" || entry.name.endsWith(".pyc")) continue;
    const s = path.join(src, entry.name);
    const d = path.join(dest, entry.name);
    if (entry.isDirectory()) {
      copyDirRecursive(s, d);
    } else {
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
process.exit(res.status ?? 0);
