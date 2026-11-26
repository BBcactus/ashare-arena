#!/usr/bin/env node
// 新页面自检里能自动化的部分。只做两条确定性规则：
//
//   raw-html           pages 与 components（不含 components/ui）下出现
//                      裸 <button>/<input>/<table>/<select>/<textarea>
//                      （应使用 components/ui 的 Button/Input/Table…）
//   swallowed-array    `.data?.items ?? []` 一类兜底，且整个文件没有任何错误态处理
//                      （isError / ErrorState / .error）。启发式，宁少报不多报。
//
// 扫描范围：`src/pages/**` + `src/components/**`，**跳过 `src/components/ui/`**。
// ui 组件本体就是用裸 <button>/<input>/<table>/<textarea> 做封装的，扫它只会得到误报；
// 业务组件里出现裸标签才是真问题（S8 之前只扫 pages，components 里的 24 处一直是盲区）。
//
// 明确**不检查**（靠 docs/standards/frontend-integration-checklist.md 人工过）：
//   - aria-label 是否齐全：lint-ui-standards.mjs 只查 <Button size="icon">，其余元素靠 checklist。
//   - 375px 布局是否破版 / 横向滚动。
//   - 分页 UI 是否用了统一实现。
//   - 组件是否放错目录、是否重复造轮子。
//
// 用法：
//   node .claude/skills/arena-ui-design/scripts/check-page.mjs
//   node ... [--write-baseline] [--no-baseline] [--scan-dir DIR] [--baseline FILE]
// 退出码：0 无新增；1 有新增；2 环境问题。

import { join } from "node:path";
import { readFileSync } from "node:fs";
import {
  DEFAULT_SCAN_DIR,
  SCRIPTS,
  displayPath,
  lineAt,
  normalizeText,
  parseArgs,
  report,
  stripComments,
  walk,
} from "./lib.mjs";

const BASELINE = join(SCRIPTS, "baseline-page.txt");

/** ui 组件本体：裸标签是它的实现手段，不算违规。 */
const UI_DIR = `/components/ui/`;

const RAW_TAG_RE = /<(button|input|table|select|textarea)(?=[\s/>])/g;
const SWALLOW_RE = /\.data\??\.(?:items|fact|roles)\s*\?\?\s*\[\]/g;
const ERROR_SIGNAL_RE = /\bisError\b|\bErrorState\b|\.error\b/;

/**
 * 默认扫描根目录下要扫的子目录。`components/ui/` 里的文件由调用方过滤掉。
 * `--scan-dir` 指到别处时（自测注入）整目录视为页面，不套这层目录约定。
 */
function collectFiles(scanDir) {
  if (scanDir !== DEFAULT_SCAN_DIR) return walk(scanDir);
  return [...walk(join(scanDir, "pages")), ...walk(join(scanDir, "components"))];
}

function isScoped(file) {
  return !file.replace(/\\/g, "/").includes(UI_DIR);
}

function scanFile(file, code, scanDir) {
  const hits = [];
  const rel = displayPath(file, scanDir);
  // key 用稳定标识（标签名 / 命中的代码），message 给人看。
  const add = (index, rule, message, keyDetail) => {
    hits.push({
      key: `${rel}::${rule}::${normalizeText(keyDetail ?? message)}`,
      file: rel,
      line: lineAt(code, index),
      rule,
      message,
    });
  };

  for (const match of code.matchAll(RAW_TAG_RE)) {
    add(
      match.index,
      "raw-html",
      `裸 <${match[1]}>，改用 components/ui 对应组件（frontend/CLAUDE.md §1）`,
      match[1],
    );
  }

  if (!ERROR_SIGNAL_RE.test(code)) {
    for (const match of code.matchAll(SWALLOW_RE)) {
      add(
        match.index,
        "swallowed-array",
        `${match[0]} 没有错误态兜底（文件里找不到 isError/ErrorState/.error），失败会显示成空列表`,
        match[0],
      );
    }
  }

  return hits;
}

function main() {
  const args = parseArgs(process.argv.slice(2), { defaultBaseline: BASELINE });
  const files = collectFiles(args.scanDir).filter((file) => file.endsWith(".tsx") && isScoped(file));
  const violations = [];
  for (const file of files) {
    const code = stripComments(readFileSync(file, "utf8"));
    violations.push(...scanFile(file, code, args.scanDir));
  }

  const code = report({
    label: "check-page",
    scanned: files.length,
    violations,
    args,
  });
  process.exit(code);
}

main();
