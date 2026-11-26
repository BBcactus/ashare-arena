#!/usr/bin/env node
/**
 * UI 标准 lint（零依赖）：把 `docs/standards/ui-components.md` 里能手检的两条变成机器检查。
 *
 * 为什么不用 eslint：这个仓库没有 eslint 依赖与配置，装 eslint 等于新增前端依赖，
 * 超出「标准统一」切片的边界。Node 内置能力足够做这两条结构性检查。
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
 *
 * 解析方式：从 `<Button` 起按「花括号嵌套 + 引号」找开标签真正的 `>`。
 * 不能用 `/<Button[^>]*>/`——属性里的 `onClick={() => ...}` 会把正则提前截断，
 * 于是「明明有 aria-label」的按钮被误报成缺失（2026-11-23 的审计就踩了这个坑）。
 *
 * 用法：`npm run lint`（与 lint-time-usage.mjs 串联）。
 */

import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative, resolve, sep } from "node:path";

const ROOT = resolve(import.meta.dirname, "..");
const SRC = join(ROOT, "src");
/** 弹窗提交按钮不许用的说法：新建类的规范词是「创建」。 */
const FORBIDDEN_SUBMIT_LABELS = new Set(["新建", "添加", "新增"]);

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

/** 取一行的可读位置（1-based）。 */
function lineOf(text, index) {
  return text.slice(0, index).split("\n").length;
}

/** @type {{file: string, line: number, rule: string, hint: string}[]} */
const violations = [];
let iconButtons = 0;
let plusIcons = 0;

for (const full of walk(SRC)) {
  const file = relative(ROOT, full).split(sep).join("/");
  const text = readFileSync(full, "utf8");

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
        violations.push({
          file,
          line: lineOf(text, index),
          rule: "icon-button-aria-label",
          hint: '图标按钮没有可访问名：加 aria-label（asChild 时写在 <Button> 上，别写在子节点）',
        });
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
      violations.push({
        file,
        line: lineOf(text, at),
        rule: "plus-icon-classname",
        hint: "<Plus /> 不写 className：尺寸与间距由 Button 基类（gap-2 + [&_svg]:size-4）统一给",
      });
    }
  }

  // 原生确认框：绕开主题与 i18n，也测不了；统一走 components/ui/dialog.tsx
  const nativeConfirm = text.indexOf("window.confirm");
  if (nativeConfirm !== -1) {
    violations.push({
      file,
      line: lineOf(text, nativeConfirm),
      rule: "no-window-confirm",
      hint: "禁 window.confirm：用 components/ui/dialog.tsx 包确认弹窗，写清保留什么、失去什么",
    });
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
      violations.push({
        file,
        line: lineOf(text, footer + body.indexOf(label)),
        rule: "dialog-submit-label",
        hint: `弹窗提交按钮写「${label}」：新建类统一用「创建」（编辑→保存，确认类→确认）`,
      });
    }
    footer = text.indexOf("<DialogFooter", close);
  }
}

for (const item of violations) {
  console.error(`error ${item.file}:${item.line}  [${item.rule}] ${item.hint}`);
}

console.log(
  `\nUI 标准 lint：${iconButtons} 个图标按钮 / ${plusIcons} 个 Plus 图标 / ` +
    `${violations.length} 处违规（口径 docs/standards/ui-components.md §3 §6.3 §7 §10）`
);
process.exit(violations.length > 0 ? 1 : 0);
