#!/usr/bin/env node
// 文案门禁：说明书式空态、复述标题的 CardDescription、直接调 window.confirm、空态带句号。
//
// 规则都是可判定的启发式，不判断「文案好不好」，只拦住已知的坏味道：
//   window-confirm           代码里直接 window.confirm(...)
//   card-description-restates CardDescription 文本包含同文件最近一个 CardTitle
//   empty-copy-long          空态文案去标点后超过 16 字
//   empty-copy-instructional 空态文案命中禁用词表（「请」「点击」「您可以」…）
//   empty-copy-period        空态文案结尾带标点（。．.? ! ！ ？）
//
// 空态的三种来源都扫：`<EmptyState message="…">`、`empty="…"` 这类空态 prop、
// 以及 `<p className="… text-muted-foreground">…</p>` 就地写的空态文案。
// 一条文案可能同时踩多条规则（太长 + 带句号），每条独立报——只修一条时另一条要看得见。
//
// 用法：
//   node .claude/skills/arena-ui-design/scripts/check-copy.mjs
//   node ... [--write-baseline] [--no-baseline] [--scan-dir DIR] [--baseline FILE]
// 退出码：0 无新增；1 有新增；2 环境问题。

import { readFileSync } from "node:fs";
import { join } from "node:path";
import {
  SCRIPTS,
  countChars,
  displayPath,
  lineAt,
  normalizeText,
  parseArgs,
  report,
  stripComments,
  walk,
} from "./lib.mjs";

const BASELINE = join(SCRIPTS, "baseline-copy.txt");

/** 空态文案长度阈值：去空白/标点后的字符数。一句话应该在这以内。 */
const MAX_COPY_CHARS = 16;
/** 说明书式文案的高频词。只用于空态，不扫正文。 */
const BANNED_WORDS = [
  "点击",
  "请",
  "您可以",
  "你可以",
  "用于",
  "说明",
  "提示",
  "注意",
  "这里",
  "将会",
  "如果",
  "需要",
  "支持",
  "本系统",
  "输入",
  "选择",
  "建议",
  "尝试",
  "即可",
];

/** 空态文案结尾不许有的标点：中文全角与 ASCII 都算（存量违规用的是「。」）。 */
const TRAILING_PUNCT_RE = /[。．.?!！？]\s*$/;
/** 就地写的空态：muted 文字 + 空态措辞，才认定是空态文案，避免把所有灰字都当空态。 */
const EMPTY_COPY_HINT_RE = /还没有|还没|暂无|没有|为空|未绑|由管理员/;

const CARD_RE =
  /<CardTitle\b[^>]*>([\s\S]*?)<\/CardTitle>|<CardDescription\b[^>]*>([\s\S]*?)<\/CardDescription>/g;
const EMPTY_MESSAGE_RE = /<EmptyState\b[^>]*?\bmessage=(?:"([^"]*)"|'([^']*)'|\{[^}]*?"([^"]*)"[^}]*?\})/g;
/** 空态 prop：`empty="还没有事件。"` / `empty={'…'}`，试过 FeedSection 这类自建空态组件。 */
const EMPTY_PROP_RE = /\bempty=(?:"([^"]*)"|'([^']*)'|\{\s*"([^"]*)"\s*\})/g;
const INLINE_EMPTY_RE =
  /<(p|div)\b[^>]*className=(?:"([^"]*)"|'([^']*)')[^>]*>([^<{]+)<\/\1>/g;

function textOf(jsx) {
  return jsx
    .replace(/<[^>]+>/g, " ")
    .replace(/\{[^{}]*\}/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

/** 一条空态文案可能同时踩几条规则，全部返回，由调用方逐条 add。 */
function inspectCopy(text) {
  const plain = text.trim();
  if (!plain) return [];
  const verdicts = [];
  const length = countChars(plain);
  if (length > MAX_COPY_CHARS) verdicts.push({ rule: "empty-copy-long", length });
  const banned = BANNED_WORDS.find((word) => plain.includes(word));
  if (banned) verdicts.push({ rule: "empty-copy-instructional", banned });
  if (TRAILING_PUNCT_RE.test(plain)) {
    verdicts.push({ rule: "empty-copy-period", punct: plain.trim().slice(-1) });
  }
  return verdicts;
}

function scanFile(file, code, scanDir) {
  const hits = [];
  const rel = displayPath(file, scanDir);
  // key 用稳定标识（不含解释性文字），message 给人看；改措辞不会让 baseline 失效。
  const add = (index, rule, message, keyDetail) => {
    hits.push({
      key: `${rel}::${rule}::${normalizeText(keyDetail ?? message)}`,
      file: rel,
      line: lineAt(code, index),
      rule,
      message,
    });
  };

  for (const match of code.matchAll(/\bwindow\.confirm\s*\(/g)) {
    add(
      match.index,
      "window-confirm",
      "用 Dialog 二次确认（ui-components §5），不要 window.confirm",
      "window.confirm",
    );
  }

  let title = "";
  for (const match of code.matchAll(CARD_RE)) {
    const titleText = match[1] === undefined ? "" : textOf(match[1]);
    const descText = match[2] === undefined ? "" : textOf(match[2]);
    if (titleText) {
      title = titleText;
      continue;
    }
    if (!descText || !title) continue;
    const normalizedTitle = normalizeText(title);
    const normalizedDesc = normalizeText(descText);
    if (normalizedTitle.length >= 2 && normalizedDesc.includes(normalizedTitle)) {
      add(
        match.index,
        "card-description-restates",
        `CardDescription 复述标题「${title}」：「${descText}」，删掉或改成用户需要的新信息`,
        `${title}=>${descText}`,
      );
    }
  }

  for (const match of code.matchAll(EMPTY_MESSAGE_RE)) {
    const text = match.slice(1).find((part) => part !== undefined) ?? "";
    for (const verdict of inspectCopy(text)) {
      add(match.index, verdict.rule, describe(verdict, text), text);
    }
  }

  for (const match of code.matchAll(EMPTY_PROP_RE)) {
    const text = match.slice(1).find((part) => part !== undefined) ?? "";
    for (const verdict of inspectCopy(text)) {
      add(match.index, verdict.rule, describe(verdict, text), text);
    }
  }

  for (const match of code.matchAll(INLINE_EMPTY_RE)) {
    const className = match[2] ?? match[3] ?? "";
    if (!className.includes("text-muted-foreground")) continue;
    const text = textOf(match[4]);
    // 空态要么居中（text-center），要么文案本身就是空态措辞；否则只是普通说明文字。
    if (!className.includes("text-center") && !EMPTY_COPY_HINT_RE.test(text)) continue;
    for (const verdict of inspectCopy(text)) {
      add(match.index, verdict.rule, describe(verdict, text), text);
    }
  }

  return hits;
}

function describe(verdict, text) {
  if (verdict.rule === "empty-copy-long") {
    return `空态 ${verdict.length} 字（阈值 ${MAX_COPY_CHARS}）：「${text}」——一句话 + 一个按钮`;
  }
  if (verdict.rule === "empty-copy-period") {
    return `空态文案结尾带「${verdict.punct}」：「${text}」——句末标点省掉（ui-components.md §4.3）`;
  }
  return `空态像说明书（含「${verdict.banned}」）：「${text}」`;
}

function main() {
  const args = parseArgs(process.argv.slice(2), { defaultBaseline: BASELINE });
  const files = walk(args.scanDir);
  const violations = [];
  for (const file of files) {
    const code = stripComments(readFileSync(file, "utf8"));
    violations.push(...scanFile(file, code, args.scanDir));
  }

  const code = report({
    label: "check-copy",
    scanned: files.length,
    violations,
    args,
  });
  process.exit(code);
}

main();
