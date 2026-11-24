#!/usr/bin/env node
/**
 * 时间出口 lint（零依赖）：禁掉两条会「按系统时区/按 UTC 字符串」出错的写法。
 *
 * 为什么不 eslint：这个仓库没有 eslint 依赖、没有 eslint 配置、也没有
 * node_modules（2026-11 核对），装 eslint 等于新增前端依赖，超出本切片约束。
 * 本脚本用 Node 内置能力做同一件事，规则口径见 `docs/standards/time.md` §4.2：
 *
 * 1. 禁 `toLocaleString` / `toLocaleDateString` / `toLocaleTimeString`
 *    —— 结果依赖运行环境的系统时区，同一份数据在不同机器显示不同；
 * 2. 禁时间字符串切片（`.slice(11, 16)` / `new Date().toISOString().slice(0, 10)`）
 *    —— 切的是 UTC 墙上时间，比北京时间少 8 小时。
 *
 * 豁免：`src/lib/time.ts` 是唯一时间出口，内部可以用 `Intl` / 比较时间分量；
 * 它自己保证输出按 Asia/Shanghai 换算（文件头有说明）。
 *
 * 数字格式化（`1234.5.toLocaleString()`）不是本规则目标：只匹配带时间语义的
 * `toLocaleString` 调用（选项里出现 hour/minute/second 等，或 receiver 是 Date）。
 *
 * 用法：`npm run lint`。存量已在 item 106 清零，**任何违规都判 error 并以退出码 1
 * 失败**——CI 靠退出码拦截，不再有「先记 warn 以后再说」这一档（那一档让 11 条
 * 违规在仓库里躺了一个月）。
 */

import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative, resolve, sep } from "node:path";

const ROOT = resolve(import.meta.dirname, "..");
const SRC = join(ROOT, "src");
const EXEMPT = new Set(["src/lib/time.ts"]);

const TIME_OPTION_RE =
  /\b(hour|minute|second|hourCycle|timeZone|weekday|timeZoneName|month|year|day)\s*:/;
const LOCALE_METHOD_RE = /\.(toLocaleString|toLocaleDateString|toLocaleTimeString)\s*\(/g;
/** 时间串切片：`.slice(11, 16)` 一律可疑；`.slice(0, 10)` 只在一眼是日期串时可疑。 */
const SLICE_CLOCK_RE = /\.slice\(\s*11\s*,\s*16\s*\)/;
const SLICE_DATE_RE =
  /(toISOString\(\)|[A-Za-z_$][\w$]*(?:\.value)?)\s*\.slice\(\s*0\s*,\s*10\s*\)/;
const DATEISH_RE = /(iso|utc|time|date|_at\b|at\b)/i;

/** @param {string} dir @returns {string[]} */
function walk(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) out.push(...walk(full));
    else if (/\.(ts|tsx)$/.test(name)) out.push(full);
  }
  return out;
}

/** 取一行的可读位置（1-based）。 */
function lineOf(text, index) {
  return text.slice(0, index).split("\n").length;
}

/** @type {{file: string, line: number, rule: string, hint: string}[]} */
const violations = [];

for (const full of walk(SRC)) {
  const file = relative(ROOT, full).split(sep).join("/");
  if (EXEMPT.has(file)) continue;
  const text = readFileSync(full, "utf8");
  const lines = text.split("\n");

  for (const match of text.matchAll(LOCALE_METHOD_RE)) {
    const method = match[1];
    const tail = text.slice(match.index + match[0].length, match.index + match[0].length + 240);
    const receiverStart = Math.max(0, match.index - 60);
    const receiver = text.slice(receiverStart, match.index);
    const isDateTimeMethod = method !== "toLocaleString";
    // 数字格式化也走 toLocaleString：只拦「选项带时间分量」或「receiver 是 Date」的调用
    const looksLikeTime = TIME_OPTION_RE.test(tail) || /\bnew Date\(|\bDate\b|\.at\b/.test(receiver);
    if (!isDateTimeMethod && !looksLikeTime) continue;
    violations.push({
      file,
      line: lineOf(text, match.index),
      rule: "no-locale-time",
      hint: `${method}() 依赖系统时区，改用 @/lib/time 的 formatBeijingTime/formatBeijingDate`,
    });
  }

  lines.forEach((line, index) => {
    if (line.trimStart().startsWith("*") || line.trimStart().startsWith("//")) return;
    if (SLICE_CLOCK_RE.test(line)) {
      violations.push({
        file,
        line: index + 1,
        rule: "no-time-slice",
        hint: "切片取的是 UTC 时分，改用 formatBeijingTime(iso)",
      });
    }
    const dateSlice = line.match(SLICE_DATE_RE);
    if (dateSlice && (dateSlice[1] === "toISOString()" || DATEISH_RE.test(dateSlice[1]))) {
      violations.push({
        file,
        line: index + 1,
        rule: "no-time-slice",
        hint: "toISOString().slice(0,10) 是 UTC 日期（北京 8 点前取到昨天），改用 beijingToday()/formatBeijingDate()",
      });
    }
  });
}

for (const item of violations) {
  console.error(`error ${item.file}:${item.line}  [${item.rule}] ${item.hint}`);
}

console.log(
  `
时间出口 lint：${violations.length} 处违规 ` +
    `（口径 docs/standards/time.md §4.2；时间出口是 src/lib/time.ts，别处不许另算时区）`
);
process.exit(violations.length > 0 ? 1 : 0);
