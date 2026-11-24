// 两个 UI 扫描脚本共用的小工具：遍历、去注释、baseline、报告。
// 只用 Node 标准库；与 frontend/scripts/*.mjs 的零依赖风格一致。

import { existsSync, readFileSync, readdirSync, statSync, writeFileSync } from "node:fs";
import { join, relative, resolve } from "node:path";

export const SCRIPTS = import.meta.dirname;
export const ROOT = resolve(SCRIPTS, "../../../..");
export const DEFAULT_SCAN_DIR = join(ROOT, "frontend/src");
export const DEFAULT_BASELINE = join(SCRIPTS, "baseline.txt");

/** 递归列出目录下的 .tsx / .ts 文件（跳过 node_modules 与隐藏目录）。 */
export function walk(dir) {
  const files = [];
  for (const name of readdirSync(dir).sort()) {
    if (name === "node_modules" || name.startsWith(".")) continue;
    const path = join(dir, name);
    const stat = statSync(path);
    if (stat.isDirectory()) files.push(...walk(path));
    else if (/\.(tsx|ts)$/.test(name)) files.push(path);
  }
  return files;
}

/**
 * 把注释替换成空白（保留换行，行号不变），字符串原样保留。
 * 只处理 // 与 /* *\/ 两种；正则字面量里的 // 可能被误判，属已知边界。
 */
export function stripComments(code) {
  const out = [];
  let i = 0;
  let quote = null;
  while (i < code.length) {
    const char = code[i];
    const next = code[i + 1];
    if (quote) {
      out.push(char);
      if (char === "\\") {
        if (next !== undefined) out.push(next);
        i += 2;
        continue;
      }
      if (char === quote) quote = null;
      i += 1;
      continue;
    }
    if (char === '"' || char === "'" || char === "`") {
      quote = char;
      out.push(char);
      i += 1;
      continue;
    }
    if (char === "/" && next === "/") {
      while (i < code.length && code[i] !== "\n") i += 1;
      continue;
    }
    if (char === "/" && next === "*") {
      i += 2;
      out.push(" ");
      while (i < code.length && !(code[i] === "*" && code[i + 1] === "/")) {
        if (code[i] === "\n") out.push("\n");
        i += 1;
      }
      i += 2;
      continue;
    }
    out.push(char);
    i += 1;
  }
  return out.join("");
}

export function lineAt(code, index) {
  let line = 1;
  for (let i = 0; i < index; i += 1) if (code[i] === "\n") line += 1;
  return line;
}

/** 文案归一：去掉空白、标点、符号并转小写，用于 baseline 与「复述」比较。 */
export function normalizeText(text) {
  return text.replace(/[\s\p{P}\p{S}]/gu, "").toLowerCase();
}

export function countChars(text) {
  return Array.from(text.replace(/[\s\p{P}\p{S}]/gu, "")).length;
}

export function parseArgs(
  argv,
  { defaultScan = DEFAULT_SCAN_DIR, defaultBaseline = DEFAULT_BASELINE } = {},
) {
  const args = {
    scanDir: defaultScan,
    baseline: defaultBaseline,
    writeBaseline: false,
    noBaseline: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--write-baseline") args.writeBaseline = true;
    else if (arg === "--no-baseline") args.noBaseline = true;
    else if (arg === "--scan-dir") args.scanDir = resolve(argv[++i] ?? "");
    else if (arg === "--baseline") args.baseline = resolve(argv[++i] ?? "");
    else if (arg === "--help" || arg === "-h") {
      console.log("用法：node check-*.mjs [--write-baseline] [--no-baseline] [--scan-dir DIR]");
      process.exit(0);
    } else {
      console.error(`未知参数：${arg}`);
      process.exit(2);
    }
  }
  if (!existsSync(args.scanDir)) {
    console.error(`扫描目录不存在：${args.scanDir}`);
    process.exit(2);
  }
  return args;
}

export function displayPath(file, scanDir) {
  if (file.startsWith(ROOT)) return relative(ROOT, file).split("\\").join("/");
  return relative(scanDir, file).split("\\").join("/");
}

export function loadBaseline(path) {
  if (!existsSync(path)) return new Set();
  return new Set(
    readFileSync(path, "utf8")
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter((line) => line && !line.startsWith("#")),
  );
}

export function writeBaseline(path, keys, header) {
  const lines = [...header, "", ...[...keys].sort()];
  writeFileSync(path, `${lines.join("\n")}\n`, "utf8");
}

/**
 * 统一报告：violations = [{ key, file, line, message }]。
 * 返回 process.exitCode 应使用的值（0/1）。
 */
export function report({ label, scanned, violations, args }) {
  const baseline = args.noBaseline ? new Set() : loadBaseline(args.baseline);
  if (args.writeBaseline) {
    writeBaseline(args.baseline, new Set(violations.map((v) => v.key)), [
      `# ${label} baseline（存量债，不计为新违规）`,
      "# 格式：<相对仓库根路径>::<规则>::<细节>；不含行号。",
      "# 新增条目必须在 PR 里说明为什么是存量、本片为什么不修。",
    ]);
    console.log(`[baseline] 已写入 ${violations.length} 条 → ${args.baseline}`);
    return 0;
  }

  const sorted = [...violations].sort((a, b) => a.key.localeCompare(b.key));
  const fresh = sorted.filter((v) => !baseline.has(v.key));
  const stale = [...baseline].filter((key) => !violations.some((v) => v.key === key));

  console.log(`扫描文件：${scanned}`);
  console.log(`baseline：${baseline.size} 条；本次命中 ${sorted.length} 条；新增 ${fresh.length} 条`);
  if (stale.length) {
    console.log(`提示：baseline 有 ${stale.length} 条已不再命中，可跑 --write-baseline 收敛。`);
  }
  for (const v of sorted) {
    const tag = baseline.has(v.key) ? "base" : "NEW ";
    console.log(`  ${tag} ${v.file}:${v.line} [${v.rule}] ${v.message}`);
  }
  if (fresh.length === 0) {
    console.log("OK：没有新增问题。");
    return 0;
  }
  console.log(`\n新增 ${fresh.length} 条，见 docs/standards/ui-components.md 与 frontend/CLAUDE.md §0。`);
  return 1;
}
