/**
 * T4.2 sweep 修复：admin-v2 暗色下 `text-destructive` 对比度不足的回归测试。
 *
 * 根因：通用 `.dark` 的 `--destructive: 0 62.8% 30.6%`（≈#7f1d1d）作文字色落在 #09090b 上
 * 只有 ≈1.99:1（sweep 在 AgentsPage / ApiKeys / 错误提示都报红）；通用浅色
 * `--destructive: 0 84.2% 60.2%` 落在白底也只有 ≈3.76:1。
 * 修复：`index.css` 里 `.admin-v2` 覆盖浅色 destructive（红 600 + 白前景）、`.dark.admin-v2`
 * 覆盖暗色 destructive（red-400 + 深色前景），AdminV2App 挂载时在 `<html>` 加 `admin-v2` class。
 * 浅色 sweep 另发现三类不达标并同法收敛：通用 muted-foreground 在浅灰底 ≈4.40:1（`.admin-v2:not(.dark)`
 * 加深到 42%）；主站涨跌色 #e64545/#0aa869 落在白底 ≈3.96:1/≈3.08:1（admin-v2 浅色 scoped text-up/down），
 * 状态文字 600 阶（sky/emerald/amber/red）不达标（`StatusBadge` 浅色改 700 阶）。
 * 本测试直接算 WCAG 对比度守住 ≥ 4.5:1。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

const css = readFileSync(resolve(import.meta.dirname, "../../index.css"), "utf8");

function blockTokens(selector: string): Record<string, string> {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = css.match(new RegExp(`${escaped}\\s*\\{([\\s\\S]*?)\\}`));
  assert.ok(match, `index.css 缺少 ${selector} 块`);
  const tokens: Record<string, string> = {};
  for (const [, name, value] of match[1].matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)) {
    tokens[name] = value.trim();
  }
  return tokens;
}

function hslToRgb(hsl: string): [number, number, number] {
  const parts = hsl.split(/\s+/);
  assert.equal(parts.length, 3, `token 不是 HSL 三元组：${hsl}`);
  const h = ((Number.parseFloat(parts[0]) % 360) + 360) % 360;
  const s = Number.parseFloat(parts[1]) / 100;
  const l = Number.parseFloat(parts[2]) / 100;
  const c = (1 - Math.abs(2 * l - 1)) * s;
  const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
  const m = l - c / 2;
  const [r, g, b] =
    h < 60 ? [c, x, 0] :
    h < 120 ? [x, c, 0] :
    h < 180 ? [0, c, x] :
    h < 240 ? [0, x, c] :
    h < 300 ? [x, 0, c] : [c, 0, x];
  return [r + m, g + m, b + m];
}

function luminance(hsl: string): number {
  const [r, g, b] = hslToRgb(hsl).map((channel) =>
    channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4,
  );
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(fg: string, bg: string): number {
  const [lighter, darker] = [luminance(fg), luminance(bg)].sort((a, b) => b - a);
  return (lighter + 0.05) / (darker + 0.05);
}

function hexLuminance(hex: string): number {
  const value = hex.replace("#", "");
  assert.equal(value.length, 6, `不是 6 位 hex：${hex}`);
  const [r, g, b] = [0, 2, 4].map((offset) => {
    const channel = Number.parseInt(value.slice(offset, offset + 2), 16) / 255;
    return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function hexContrast(fgHex: string, bgHex: string): number {
  const [lighter, darker] = [hexLuminance(fgHex), hexLuminance(bgHex)].sort((a, b) => b - a);
  return (lighter + 0.05) / (darker + 0.05);
}

function utilityColor(selector: string): string {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = css.match(new RegExp(`(?:^|\\n)\\s*${escaped}\\s*\\{\\s*color:\\s*(#[0-9a-fA-F]{6});`));
  assert.ok(match, `index.css 缺少 ${selector} 的颜色规则`);
  return match[1];
}

test("通用 .dark 的 destructive 文字确实不达标（记录覆盖原因）", () => {
  const dark = blockTokens(".dark");
  const ratio = contrast(dark["--destructive"], dark["--background"]);
  assert.ok(ratio < 4.5, `通用 .dark 预期 <4.5:1，实际 ${ratio.toFixed(2)}`);
});

test("admin-v2 暗色：text-destructive 对各类暗底 ≥ 4.5:1", () => {
  const dark = blockTokens(".dark");
  const scoped = { ...dark, ...blockTokens(".dark.admin-v2") };
  for (const surface of ["--background", "--card", "--popover", "--muted", "--secondary"]) {
    const ratio = contrast(scoped["--destructive"], scoped[surface]);
    assert.ok(
      ratio >= 4.5,
      `text-destructive on ${surface}: ${ratio.toFixed(2)}:1 (<4.5)`,
    );
  }
});

test("admin-v2 暗色：bg-destructive 上的 text-destructive-foreground ≥ 4.5:1", () => {
  const scoped = { ...blockTokens(".dark"), ...blockTokens(".dark.admin-v2") };
  const ratio = contrast(scoped["--destructive-foreground"], scoped["--destructive"]);
  assert.ok(ratio >= 4.5, `destructive 按钮文字对比度 ${ratio.toFixed(2)}:1 (<4.5)`);
});

test("通用 :root 的浅色 destructive 文字确实不达标（记录覆盖原因）", () => {
  const root = blockTokens(":root");
  const ratio = contrast(root["--destructive"], root["--background"]);
  assert.ok(ratio < 4.5, `通用 :root 预期 <4.5:1，实际 ${ratio.toFixed(2)}`);
});

test("admin-v2 浅色：text-destructive 对各类浅底 ≥ 4.5:1", () => {
  const root = blockTokens(":root");
  const scoped = { ...root, ...blockTokens(".admin-v2") };
  for (const surface of ["--background", "--card", "--popover", "--muted", "--secondary"]) {
    const ratio = contrast(scoped["--destructive"], scoped[surface]);
    assert.ok(
      ratio >= 4.5,
      `浅色 text-destructive on ${surface}: ${ratio.toFixed(2)}:1 (<4.5)`,
    );
  }
});

test("admin-v2 浅色：bg-destructive 上的 text-destructive-foreground ≥ 4.5:1", () => {
  const scoped = { ...blockTokens(":root"), ...blockTokens(".admin-v2") };
  const ratio = contrast(scoped["--destructive-foreground"], scoped["--destructive"]);
  assert.ok(ratio >= 4.5, `浅色 destructive 按钮文字对比度 ${ratio.toFixed(2)}:1 (<4.5)`);
});

test("通用 :root 的 muted-foreground 在 muted 浅灰底上确实不达标（记录覆盖原因）", () => {
  const root = blockTokens(":root");
  const ratio = contrast(root["--muted-foreground"], root["--muted"]);
  assert.ok(ratio < 4.5, `通用 :root muted-foreground 预期 <4.5:1，实际 ${ratio.toFixed(2)}`);
});

test("admin-v2 浅色：muted-foreground 对各类浅底 ≥ 4.5:1", () => {
  const scoped = {
    ...blockTokens(":root"),
    ...blockTokens(".admin-v2"),
    ...blockTokens(".admin-v2:not(.dark)"),
  };
  for (const surface of ["--background", "--card", "--popover", "--muted", "--secondary"]) {
    const ratio = contrast(scoped["--muted-foreground"], scoped[surface]);
    assert.ok(
      ratio >= 4.5,
      `浅色 text-muted-foreground on ${surface}: ${ratio.toFixed(2)}:1 (<4.5)`,
    );
  }
});

test("通用浅色涨跌色落在白底确实不达标（记录 admin-v2 scoped 覆盖原因）", () => {
  assert.ok(hexContrast(utilityColor(".text-up"), "#ffffff") < 4.5);
  assert.ok(hexContrast(utilityColor(".text-down"), "#ffffff") < 4.5);
});

test("admin-v2 浅色：text-up / text-down 对白底与浅灰底 ≥ 4.5:1", () => {
  for (const cls of [".text-up", ".text-down"]) {
    const scoped = utilityColor(`.admin-v2:not(.dark) ${cls}`);
    for (const bg of ["#ffffff", "#f4f4f5"]) {
      const ratio = hexContrast(scoped, bg);
      assert.ok(ratio >= 4.5, `${cls} on ${bg}: ${ratio.toFixed(2)}:1 (<4.5)`);
    }
  }
});

test("admin-v2 作用域 class 只覆盖限定 token，不改其它 token", () => {
  const expected: Record<string, string[]> = {
    ".admin-v2": ["--destructive", "--destructive-foreground"],
    ".dark.admin-v2": ["--destructive", "--destructive-foreground"],
    ".admin-v2:not(.dark)": ["--muted-foreground"],
  };
  for (const [selector, keys] of Object.entries(expected)) {
    assert.deepEqual(Object.keys(blockTokens(selector)).sort(), keys, `${selector} 覆盖了多余 token`);
  }
});
