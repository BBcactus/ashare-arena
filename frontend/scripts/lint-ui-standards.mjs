#!/usr/bin/env node
/**
 * UI 标准 lint（零依赖）：把 `docs/standards/ui-components.md` 里能手检的规则变成机器检查。
 *
 * 为什么不用 eslint：这个仓库没有 eslint 依赖与配置，装 eslint 等于新增前端依赖，
 * 超出「标准统一」切片的边界。Node 内置能力足够做这几条结构性检查。
 *
 * 规则（口径见 docs/standards/ui-components.md）：
 *
 * 1. `§7 图标按钮`：`<Button size="icon">` 必须带 `aria-label`。
 *    只读开标签本身——`asChild` 时把 `aria-label` 写到子节点（`<Link aria-label>`）
 *    运行时虽然有效，但静态检查看不到，所以要求写在 `<Button>` 上，由 Slot 透传。
 * 2. `§6.3 弹窗提交文案`：弹窗底部不许出现「新建 / 添加 / 新增」——
 *    新建→创建、编辑→保存、确认类→确认。「新建」只用于工具栏与弹窗标题。
 * 3. `§3 新建按钮`：`<Plus />` 不许写 `className`。图标尺寸与间距由 Button 基类
 *    （`gap-2` + `[&_svg]:size-4`）统一给，各处 `mr-1 size-3.5` 只会让间距一格格不齐。
 * 4. `§10 弹窗`：禁 `window.confirm`——原生弹窗绕开主题与 i18n，用 `components/ui/dialog.tsx`。
 * 5. `§9 空态`：空了就 `<EmptyState>`（`components/market/data-state.tsx`），
 *    不许在 `x.length === 0 ? <p className="text-muted-foreground">…</p>` 里手写。
 *    只认「空态三元 + 裸 <p>/<div> + muted/居中样式」这一种形态；文案本身按条件变
 *    （`{filtered ? "…" : "…"}`）或只是单元格占位（「—」「无关联」）的不算——
 *    启发式，宁少报不多报。
 * 6. `§4 涨跌色`：`.tsx` 里不许出现 `#e64545` / `#0aa869`——用 `text-up` / `text-down`；
 *    图表要具体色值时从 `components/charts/chart-theme.ts` 取（它是唯一允许写这两个
 *    hex 的地方，且是 `.ts` 不是 `.tsx`）。
 *
 * 存量：三条新规则（空态、涨跌色、Plus）落地时仓库里有历史遗留，逐条记在
 * `scripts/baseline-ui-standards.txt`，门禁只拦「新增」。修掉存量后跑
 * `node scripts/lint-ui-standards.mjs --write-baseline` 收敛。
 *
 * 解析方式：从 `<Button` 起按「花括号嵌套 + 引号」找开标签真正的 `>`。
 * 不能用 `/<Button[^>]*>/`——属性里的 `onClick={() => ...}` 会把正则提前截断，
 * 于是「明明有 aria-label」的按钮被误报成缺失（2026-11-23 的审计就踩了这个坑）。
 *
 * 用法：`npm run lint`（与 lint-time-usage.mjs 串联）。
 */

import { existsSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { join, relative, resolve, sep } from "node:path";

const ROOT = resolve(import.meta.dirname, "..");
const SRC = join(ROOT, "src");
const BASELINE = join(ROOT, "scripts", "baseline-ui-standards.txt");
/** 弹窗提交按钮不许用的说法：新建类的规范词是「创建」。 */
const FORBIDDEN_SUBMIT_LABELS = new Set(["新建", "添加", "新增"]);

/** 涨跌色的两个 token 值：业务组件只准用 text-up / text-down / 主题变量。 */
const UPSIDE_HEX_RE = /#e64545\b|#0aa869\b/gi;
/** 空态三元的判断条件：`x.length === 0` / `!x.length` / `isEmpty`。 */
const EMPTY_COND_RE = /(?:\b\w[\w.?]*\.length\s*===?\s*0|!\s*\w[\w.?]*\.length|\bisEmpty\b)\s*\?/g;
/** 空态允许的现成实现（data-state.tsx 的 EmptyState/ErrorState、Prompt 的 EmptyCard）。 */
const EMPTY_COMPONENT_RE = /<(EmptyState|ErrorState|EmptyCard)\b/;
/** 空态分支的裸包裹元素。 */
const RAW_WRAPPER_RE = /<(p|div)\b([^>]*)>/;
/** 文案按条件变（`{filtered ? "…" : "…"}`）：静态读不出全文，宁少报。 */
const CONDITIONAL_COPY_RE = /\{[^{}]*\?[^{}]*\}/;
/** 单元格占位（「—」「无关联」「未绑账户」）不是空态，短到 1–3 字的一律放过。 */
const PLACEHOLDER_MAX_CHARS = 3;

/** @param {string} dir @returns {string[]} */
function walk(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) out.push(...walk(full));
    else if (/\.tsx$/.test(name)) out.push(full);
  }
  return out;
}

/** 从 `start`（指向 `<`）起找开标签结束的 `>`，跳过 `{}` 表达式与引号字符串。 */
function openTagEnd(text, start) {
  let depth = 0;
  /** @type {string | null} */
  let quote = null;
  for (let i = start; i < text.length; i += 1) {
    const ch = text[i];
    if (quote) {
      if (ch === quote) quote = null;
      continue;
    }
    if (ch === '"' || ch === "'" || ch === "`") quote = ch;
    else if (ch === "{") depth += 1;
    else if (ch === "}") depth -= 1;
    else if (ch === ">" && depth === 0) return i;
  }
  return -1;
}

/** 从 `?` 之后取三元的一支：顶层 `:` / `)` / `]` / `}` 前的内容。 */
function branchAfter(text, start) {
  let depth = 0;
  /** @type {string | null} */
  let quote = null;
  for (let i = start; i < text.length; i += 1) {
    const ch = text[i];
    if (quote) {
      if (ch === quote && text[i - 1] !== "\\") quote = null;
      continue;
    }
    if (ch === '"' || ch === "'" || ch === "`") quote = ch;
    else if (ch === "{" || ch === "(" || ch === "[") depth += 1;
    else if (ch === "}" || ch === ")" || ch === "]") {
      if (depth === 0) return text.slice(start, i);
      depth -= 1;
    } else if (ch === ":" && depth === 0) return text.slice(start, i);
  }
  return text.slice(start);
}

/** JSX 分支里的可见文字：去标签、去表达式、压空白。 */
function visibleText(jsx) {
  return jsx
    .replace(/<[^>]+>/g, " ")
    .replace(/\{[^{}]*\}/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

/** 基线 key 的稳定部分：去空白与标点，改措辞不会让基线失效。 */
function normalizeText(text) {
  return text
    .replace(/[^\p{L}\p{N}]/gu, "")
    .toLowerCase();
}

/** 取一行的可读位置（1-based）。 */
function lineOf(text, index) {
  return text.slice(0, index).split("\n").length;
}

function loadBaseline(file) {
  if (!existsSync(file)) return new Set();
  return new Set(
    readFileSync(file, "utf8")
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter((line) => line && !line.startsWith("#")),
  );
}

/** @type {{key: string, file: string, line: number, rule: string, hint: string}[]} */
const violations = [];
let iconButtons = 0;
let plusIcons = 0;

for (const full of walk(SRC)) {
  const file = relative(ROOT, full).split(sep).join("/");
  const text = readFileSync(full, "utf8");

  /** 记录一条违规；key 不含行号，行号只用于打印。 */
  const add = (at, rule, hint, detail) => {
    violations.push({
      key: `${file}::${rule}::${normalizeText(detail) || "dynamic"}`,
      file,
      line: lineOf(text, at),
      rule,
      hint,
    });
  };

  let index = 0;
  while ((index = text.indexOf("<Button", index)) !== -1) {
    const next = text[index + 7];
    if (next && !/[\s/>]/.test(next)) {
      index += 7; // <ButtonGroup / <ButtonFoo：不是 Button 本体
      continue;
    }
    const end = openTagEnd(text, index);
    if (end === -1) break;
    const tag = text.slice(index, end + 1);
    index = end + 1;

    if (/size="icon"/.test(tag)) {
      iconButtons += 1;
      if (!/aria-label=/.test(tag)) {
        add(
          index,
          "icon-button-aria-label",
          "图标按钮没有可访问名：加 aria-label（asChild 时写在 <Button> 上，别写在子节点）",
          "icon",
        );
      }
    }
  }

  // Plus 图标：形状统一由 Button 基类给，写 className 就是各写各的尺寸
  let plus = 0;
  while ((plus = text.indexOf("<Plus", plus)) !== -1) {
    const next = text[plus + 5];
    if (next && !/[\s/>]/.test(next)) {
      plus += 5; // <PlusCircle / <PlusSquare：不是 Plus 本体
      continue;
    }
    const end = openTagEnd(text, plus);
    if (end === -1) break;
    const tag = text.slice(plus, end + 1);
    const at = plus;
    plus = end + 1;
    plusIcons += 1;
    if (/className=/.test(tag)) {
      add(
        at,
        "plus-icon-classname",
        "<Plus /> 不写 className：尺寸与间距由 Button 基类（gap-2 + [&_svg]:size-4）统一给",
        "plus",
      );
    }
  }

  // 原生确认框：绕开主题与 i18n，也测不了；统一走 components/ui/dialog.tsx
  const nativeConfirm = text.indexOf("window.confirm");
  if (nativeConfirm !== -1) {
    add(
      nativeConfirm,
      "no-window-confirm",
      "禁 window.confirm：用 components/ui/dialog.tsx 包确认弹窗，写清保留什么、失去什么",
      "window.confirm",
    );
  }

  // 涨跌色：只用 text-up / text-down；图表要色值从 chart-theme.ts 取（那个文件是 .ts，不在扫描范围）
  for (const match of text.matchAll(UPSIDE_HEX_RE)) {
    add(
      match.index,
      "hex-color-token",
      `写死了涨跌色 ${match[0]}：用 text-up / text-down（图表从 components/charts/chart-theme.ts 取常量）`,
      match[0].toLowerCase(),
    );
  }

  // 空态：`x.length === 0 ? (<p className="…text-muted-foreground…">…</p>)` 手写了 EmptyState 的活
  for (const match of text.matchAll(EMPTY_COND_RE)) {
    const branch = branchAfter(text, match.index + match[0].length);
    if (EMPTY_COMPONENT_RE.test(branch)) continue; // 已经用了 EmptyState / ErrorState / EmptyCard
    if (CONDITIONAL_COPY_RE.test(branch)) continue; // 文案按条件变，静态读不全，放过
    const wrapper = RAW_WRAPPER_RE.exec(branch);
    if (!wrapper) continue; // 渲染的是组件（<List/>、{items.map(...)}），不是手写空态
    const className = /className=(?:"([^"]*)"|'([^']*)')/.exec(wrapper[2]) ?? [];
    const classes = className[1] ?? className[2] ?? "";
    if (!classes.includes("text-muted-foreground") && !classes.includes("text-center")) continue;
    const copy = visibleText(branch);
    const chars = [...copy.replace(/[^\p{L}\p{N}]/gu, "")].length;
    if (chars > 0 && chars <= PLACEHOLDER_MAX_CHARS) continue; // 「—」「无关联」是单元格占位
    add(
      match.index,
      "inline-empty-state",
      `空态手写了裸 <${wrapper[1]}>：改用 components/market/data-state.tsx 的 EmptyState（§9）`,
      copy || "dynamic",
    );
  }

  // 弹窗底部的新建类提交按钮：只扫 DialogFooter 区块，工具栏的「新建<对象>」不算
  let footer = text.indexOf("<DialogFooter");
  while (footer !== -1) {
    const close = text.indexOf("</DialogFooter>", footer);
    if (close === -1) break;
    const body = text.slice(footer, close);
    for (const line of body.split("\n")) {
      const label = line.trim();
      if (!FORBIDDEN_SUBMIT_LABELS.has(label)) continue;
      add(
        footer + body.indexOf(label),
        "dialog-submit-label",
        `弹窗提交按钮写「${label}」：新建类统一用「创建」（编辑→保存，确认类→确认）`,
        label,
      );
    }
    footer = text.indexOf("<DialogFooter", close);
  }
}

const writeBaseline = process.argv.includes("--write-baseline");
const noBaseline = process.argv.includes("--no-baseline");
if (writeBaseline) {
  writeFileSync(
    BASELINE,
    [
      "# lint-ui-standards baseline（存量债，不计为新违规）",
      "# 格式：<相对 frontend 的路径>::<规则>::<细节>；不含行号。",
      "# 新增条目必须在 PR 里说明为什么是存量、本片为什么不修。",
      "",
      ...[...new Set(violations.map((item) => item.key))].sort(),
      "",
    ].join("\n"),
    "utf8",
  );
  console.log(`[baseline] 已写入 ${violations.length} 条 → ${relative(ROOT, BASELINE)}`);
  process.exit(0);
}

const baseline = noBaseline ? new Set() : loadBaseline(BASELINE);
const fresh = violations.filter((item) => !baseline.has(item.key));
const stale = [...baseline].filter((key) => !violations.some((item) => item.key === key));

for (const item of violations) {
  const tag = baseline.has(item.key) ? "base" : "error";
  console.error(`${tag} ${item.file}:${item.line}  [${item.rule}] ${item.hint}`);
}
if (stale.length) {
  console.log(`提示：baseline 有 ${stale.length} 条已不再命中，可跑 --write-baseline 收敛。`);
}

console.log(
  `\nUI 标准 lint：${iconButtons} 个图标按钮 / ${plusIcons} 个 Plus 图标 / ` +
    `${violations.length} 处命中（存量 ${violations.length - fresh.length}，新增 ${fresh.length}）` +
    `（口径 docs/standards/ui-components.md §3 §4 §6.3 §7 §9 §10）`,
);
process.exit(fresh.length > 0 ? 1 : 0);
