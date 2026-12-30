/**
 * T2.9 策略管理页（parity #15）测试。
 *
 * 覆盖验收点：
 * - 纯模型：展示口径（mandate/百分比/brief/list）、payload 与旧页 parity（mandate 先于名称、
 *   更新仅改名才带 name 且不传 source、打法创建先 template 后 key/名称、更新先名称后 template）、
 *   template JSON 非法时给出行/列（含 Node 24 无 position 文案时的扫描兜底）与等宽错误片段；
 * - SSR：`?tab=roles|playbooks`、角色/打法两表与来源/状态、空态与 gap 不当 0、
 *   首载骨架、首载错误（adminErrorMessage + request_id + 重试）、旧数据刷新失败「非最新」、
 *   刷新中 `UpdatingNotice`；
 * - 表单：`RoleFormSheet`/`PlaybookFormSheet` 新建与编辑字段、aria 关联、`FormSheet` footer
 *   `role="alert"`、字段级 `role="alert"` + `aria-describedby`、JSON 错误等宽片段、
 *   编辑详情加载骨架 / 失败重试 / 禁提交；
 * - 失效映射：roles.* 与 playbooks.* → strategy + agents + audit。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import {
  clearSsrModuleStubs,
  clearSsrQueries,
  query,
  queryKeyId,
  renderSsr,
  stubSsrModule,
} from "./helpers/index.ts";
import type {
  StrategyPlaybook,
  StrategyPlaybookSummary,
  StrategyRole,
} from "@/lib/admin-api";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

function uiStub(specifier: string, body: string): void {
  stubSsrModule(
    specifier,
    `import React from ${reactUrl};\nconst h = React.createElement;\n${body}`,
  );
}

// `useAdminMutation` 依赖 sonner；SSR 进程里换成无害桩，避免加载浏览器侧运行时。
stubSsrModule(
  "sonner",
  `export const toast = { success() {}, error() {}, info() {} };
export default toast;`,
);

uiStub(
  "@/components/ui/dialog",
  `
export function Dialog({ open, children }) {
  return open ? h(React.Fragment, null, children) : null;
}
export function DialogContent({ children, ...rest }) {
  const { onOpenAutoFocus, onCloseAutoFocus, ...dom } = rest;
  return h("div", { "data-stub": "dialog-content", ...dom }, children);
}
export function DialogHeader({ children, ...rest }) {
  return h("div", rest, children);
}
export function DialogFooter({ children, ...rest }) {
  return h("div", rest, children);
}
export function DialogTitle({ children, ...rest }) {
  return h("h2", rest, children);
}
export function DialogDescription({ children, asChild, ...rest }) {
  if (asChild && React.isValidElement(children)) {
    return React.cloneElement(children, rest);
  }
  return h("p", rest, children);
}
export function DialogTrigger({ children }) {
  return h(React.Fragment, null, children);
}
export function DialogClose({ children }) {
  return h(React.Fragment, null, children);
}
export function DialogPortal({ children }) {
  return h(React.Fragment, null, children);
}
export function DialogOverlay() {
  return null;
}
`,
);

uiStub(
  "@/components/ui/sheet",
  `
export function Sheet({ open, children }) {
  return open ? h(React.Fragment, null, children) : null;
}
export function SheetContent({ children, ...rest }) {
  const { onOpenAutoFocus, onCloseAutoFocus, ...dom } = rest;
  return h("div", { "data-stub": "sheet-content", ...dom }, children);
}
export function SheetHeader({ children, ...rest }) {
  return h("div", rest, children);
}
export function SheetFooter({ children, ...rest }) {
  return h("div", rest, children);
}
export function SheetTitle({ children, ...rest }) {
  return h("h2", rest, children);
}
export function SheetDescription({ children, ...rest }) {
  return h("p", rest, children);
}
export function SheetTrigger({ children }) {
  return h(React.Fragment, null, children);
}
export function SheetClose({ children }) {
  return h(React.Fragment, null, children);
}
export function SheetPortal({ children }) {
  return h(React.Fragment, null, children);
}
export function SheetOverlay() {
  return null;
}
`,
);

const model = await import("../pages/strategy/strategy-model.ts");
const { StrategyPage } = await import("../pages/strategy/StrategyPage.tsx");
const { RoleFormSheet, RoleFormFields } =
  await import("../pages/strategy/RoleFormSheet.tsx");
const { PlaybookFormSheet, PlaybookFormFields } =
  await import("../pages/strategy/PlaybookFormSheet.tsx");
const { FormSheet } = await import("../ui/form-sheet.tsx");
const { qk } = await import("../api/query-keys.ts");
const { adminInvalidationKeys } = await import("../api/invalidate.ts");

/* ---------------- 夹具 ---------------- */

const ROLE_ALPHA: StrategyRole = {
  id: 1,
  name: "游资甲",
  mandate: {
    max_position_pct: 0.2,
    max_gross_pct: 0.8,
    max_daily_loss_pct: 0.03,
    max_trades_per_day: 5,
  },
  allowed_playbooks: ["daban"],
  forbidden: ["st", "退市整理"],
  tags: ["游资", "打板"],
  style: "打板",
  horizon: "3d",
  brief: { persona: "只做首板" },
  source: "user",
  agent_id: null,
  status: "active",
  created_at: "2026-12-20T10:00:00+08:00",
  updated_at: "2026-12-20T10:00:00+08:00",
};

const ROLE_BETA: StrategyRole = {
  id: 2,
  name: "量化乙",
  mandate: {
    max_position_pct: 0.125,
    max_gross_pct: 0.5,
    max_daily_loss_pct: 0.015,
    max_trades_per_day: 20,
  },
  allowed_playbooks: [],
  forbidden: [],
  tags: [],
  style: null,
  horizon: null,
  brief: null,
  source: "agent",
  agent_id: "agent-7",
  status: "draft",
  created_at: "2026-12-20T10:00:00+08:00",
  updated_at: "2026-12-20T10:00:00+08:00",
};

const PB_DABAN: StrategyPlaybookSummary = {
  id: 11,
  key: "daban",
  name: "打板接力",
  version: 3,
  description: "首板打板",
  source: "user",
  status: "active",
};

const PB_CUSTOM: StrategyPlaybookSummary = {
  id: 12,
  key: "custom_x",
  name: "自定义",
  version: 1,
  description: null,
  source: "agent",
  status: "draft",
};

const PB_DABAN_DETAIL: StrategyPlaybook = {
  ...PB_DABAN,
  template: { mode: "daban", sizing_pct: 20, stop_loss_pct: -5 },
  agent_id: "agent-9",
  created_at: "2026-12-20T10:00:00+08:00",
  updated_at: "2026-12-20T10:00:00+08:00",
};

const PB_CUSTOM_DETAIL: StrategyPlaybook = {
  ...PB_CUSTOM,
  template: { mode: "custom" },
  agent_id: "agent-7",
  created_at: "2026-12-20T10:00:00+08:00",
  updated_at: "2026-12-20T10:00:00+08:00",
};

function envelope<T>(items: T[]) {
  return {
    fact: { items, count: items.length, as_of: "2026-12-21T02:00:00+08:00" },
    gap: null,
    evidence: null,
    as_of: "2026-12-21T02:00:00+08:00",
  };
}

function detailEnvelope(playbook: StrategyPlaybook) {
  return { fact: { playbook }, gap: null, evidence: null, as_of: null };
}

function baseQueries(
  rolesResult: unknown,
  playbooksResult: unknown,
): Array<[unknown, unknown]> {
  return [
    [qk.strategy.roles(), rolesResult],
    [qk.strategy.playbooks(), playbooksResult],
  ];
}

function tagsWithAttr(html: string, tag: string, needle: string): string[] {
  const pattern = new RegExp(`<${tag}\\b[^>]*${needle}[^>]*>`, "g");
  return html.match(pattern) ?? [];
}

/* ---------------- 纯模型：展示口径 ---------------- */

test("strategy-model：百分比/mandate/brief/list 展示口径", () => {
  assert.equal(model.pctText(0.2), "20%");
  assert.equal(model.pctText(0.125), "12.5%");
  assert.equal(model.pctText(0.015), "1.5%");
  assert.equal(model.pctText(null), "—");
  assert.equal(model.pctText(undefined), "—");
  assert.equal(
    model.mandateSummary(ROLE_ALPHA.mandate),
    "单票 20% · 总仓 80% · 日止损 3% · 日交易 5 笔",
  );
  assert.equal(
    model.mandateSummary(ROLE_BETA.mandate),
    "单票 12.5% · 总仓 50% · 日止损 1.5% · 日交易 20 笔",
  );
  assert.equal(model.mandateSummary(null), "—");

  assert.deepEqual(model.splitList("游资, 打板，短线 龙头"), [
    "游资",
    "打板",
    "短线",
    "龙头",
  ]);
  assert.deepEqual(model.splitList("  "), []);

  // 百分数输入回填去浮点尾差
  assert.equal(model.percentInputText(0.03), "3");
  assert.equal(model.percentInputText(0.125), "12.5");
  assert.equal(model.toNumberOrNull(" "), null);
  assert.equal(model.toNumberOrNull("abc"), null);
  assert.equal(model.toNumberOrNull(" 20 "), 20);

  assert.equal(model.buildBrief(model.EMPTY_BRIEF), null);
  assert.deepEqual(
    model.buildBrief({ ...model.EMPTY_BRIEF, persona: " 只做首板 ", notes: " " }),
    { persona: "只做首板" },
  );
  assert.deepEqual(
    model.briefToForm({ buy_logic: "打板" }).sell_logic,
    "",
  );
});

/* ---------------- 纯模型：角色 payload parity ---------------- */

test("strategy-model：角色 payload 校验顺序与提交语义（旧页 parity）", () => {
  const valid = {
    ...model.EMPTY_ROLE_FORM,
    name: " 游资甲 ",
    allowed_playbooks: ["daban"],
    forbidden: "st, 退市,",
    tags: "游资, 打板",
    style: " 打板 ",
    horizon: " ",
    status: "draft" as const,
    source: "preset" as const,
  };

  const create = model.buildRoleCreateInput(valid);
  assert.equal(create.ok, true);
  if (create.ok) {
    assert.deepEqual(create.input, {
      name: "游资甲",
      mandate: {
        max_position_pct: 0.2,
        max_gross_pct: 0.8,
        max_daily_loss_pct: 0.03,
        max_trades_per_day: 5,
      },
      allowed_playbooks: ["daban"],
      forbidden: ["st", "退市"],
      tags: ["游资", "打板"],
      style: "打板",
      horizon: null,
      brief: null,
      status: "draft",
      source: "preset",
    });
  }

  // trades 取整（Math.trunc）
  const decimalTrades = model.buildMandate({
    ...model.EMPTY_ROLE_FORM,
    max_trades_per_day: "5.9",
  });
  assert.equal(typeof decimalTrades, "object");
  if (typeof decimalTrades !== "string") {
    assert.equal(decimalTrades.max_trades_per_day, 5);
  }

  // 更新：未改名 → 不带 name；永不传 source
  const sameName = model.buildRoleUpdateInput(valid, "游资甲");
  assert.equal(sameName.ok, true);
  if (sameName.ok) {
    assert.equal("name" in sameName.input, false);
    assert.equal("source" in sameName.input, false);
    assert.deepEqual(sameName.input.mandate, {
      max_position_pct: 0.2,
      max_gross_pct: 0.8,
      max_daily_loss_pct: 0.03,
      max_trades_per_day: 5,
    });
    assert.equal(sameName.input.status, "draft");
    assert.deepEqual(sameName.input.forbidden, ["st", "退市"]);
  }

  const renamed = model.buildRoleUpdateInput(
    { ...valid, name: " 新游资 " },
    "游资甲",
  );
  assert.equal(renamed.ok, true);
  if (renamed.ok) assert.equal(renamed.input.name, "新游资");

  // 校验顺序：mandate 先于角色名
  assert.deepEqual(
    model.buildRoleCreateInput({
      ...model.EMPTY_ROLE_FORM,
      name: "",
      max_gross_pct: "abc",
    }),
    { ok: false, error: "mandate 四个字段都要填数字" },
  );
  assert.deepEqual(model.buildRoleCreateInput(model.EMPTY_ROLE_FORM), {
    ok: false,
    error: "角色名不能为空",
  });

  const fieldErrors = model.validateRoleForm({
    ...model.EMPTY_ROLE_FORM,
    name: "",
    max_position_pct: "",
    max_gross_pct: "abc",
  });
  assert.deepEqual(fieldErrors, {
    name: "角色名不能为空",
    max_position_pct: "请填数字",
    max_gross_pct: "请填数字",
    form: "mandate 四个字段都要填数字",
  });

  // 删除后果文案保持旧页原文
  assert.equal(
    model.ROLE_DELETE_IMPACT,
    "角色模板删除后不可恢复；已绑定它的 agent 会退回无 mandate 状态。",
  );
});

test("strategy-model：roleFormFromRole 回填与 dirty 判定", () => {
  const form = model.roleFormFromRole(ROLE_ALPHA);
  assert.equal(form.name, "游资甲");
  assert.equal(form.max_position_pct, "20");
  assert.equal(form.max_gross_pct, "80");
  assert.equal(form.max_daily_loss_pct, "3");
  assert.equal(form.max_trades_per_day, "5");
  assert.deepEqual(form.allowed_playbooks, ["daban"]);
  assert.equal(form.forbidden, "st, 退市整理");
  assert.equal(form.tags, "游资, 打板");
  assert.equal(form.style, "打板");
  assert.equal(form.horizon, "3d");
  assert.equal(form.brief.persona, "只做首板");
  assert.equal(form.brief.notes, "");

  assert.equal(model.roleFormIsDirty(form, form), false);
  assert.equal(
    model.roleFormIsDirty({ ...form, name: "游资甲2" }, form),
    true,
  );
  assert.equal(
    model.roleFormIsDirty({ ...form, allowed_playbooks: [] }, form),
    true,
  );
  assert.equal(
    model.roleFormIsDirty(
      { ...form, brief: { ...form.brief, notes: "补一句" } },
      form,
    ),
    true,
  );

  const beta = model.roleFormFromRole(ROLE_BETA);
  assert.equal(beta.max_position_pct, "12.5");
  assert.equal(beta.max_daily_loss_pct, "1.5");
  assert.equal(beta.forbidden, "");
  assert.equal(beta.style, "");
});

/* ---------------- 纯模型：template JSON 解析与错误定位 ---------------- */

test("strategy-model：template 解析合法对象/非对象与等宽错误定位", () => {
  const ok = model.parseTemplateText('{"mode":"daban","sizing_pct":20}');
  assert.equal(ok.ok, true);
  if (ok.ok) assert.deepEqual(ok.value, { mode: "daban", sizing_pct: 20 });

  for (const bad of ["[1,2]", "null", '"text"', "3"]) {
    const result = model.parseTemplateText(bad);
    assert.equal(result.ok, false, bad);
    if (!result.ok) {
      assert.equal(result.message, "template 必须是 JSON 对象");
      assert.equal(result.line, undefined);
      assert.equal(result.excerpt, undefined);
    }
  }

  // 行内语法错误：第 3 行第 17 列（`}`）
  const midLine = '{\n  "mode": "daban",\n  "sizing_pct": }\n}';
  const badMid = model.parseTemplateText(midLine);
  assert.equal(badMid.ok, false);
  if (!badMid.ok) {
    assert.match(badMid.message, /^template 不是合法 JSON：第 3 行第 17 列（/);
    assert.equal(badMid.line, 3);
    assert.equal(badMid.column, 17);
    assert.equal(
      badMid.excerpt,
      `3 |   "sizing_pct": }\n  | ${" ".repeat(16)}^`,
    );
  }

  // 截断：按末尾定位（第 1 行第 8 列）
  const truncated = model.parseTemplateText('{"a": 1');
  assert.equal(truncated.ok, false);
  if (!truncated.ok) {
    assert.match(truncated.message, /^template 不是合法 JSON：第 1 行第 8 列/);
    assert.equal(truncated.line, 1);
    assert.equal(truncated.column, 8);
  }

  // 尾逗号：指向第 3 行第 1 列的 `}`
  const trailing = model.parseTemplateText('{\n  "a": 1,\n}');
  assert.equal(trailing.ok, false);
  if (!trailing.ok) {
    assert.equal(trailing.line, 3);
    assert.equal(trailing.column, 1);
  }

  // 定位纯函数与扫描器
  assert.deepEqual(model.locateJsonError("ab\ncd", 4), { line: 2, column: 2 });
  assert.deepEqual(model.locateJsonError("ab\n", null), { line: 2, column: 1 });
  assert.equal(model.scanJsonSyntaxError('{"a": [1, true, null]}'), null);
  assert.equal(model.scanJsonSyntaxError('{"a": }'), 6);
  assert.equal(model.scanJsonSyntaxError('{"a": 1} x'), 9);
});

/* ---------------- 纯模型：打法 payload parity ---------------- */

test("strategy-model：打法校验顺序、payload 与 dirty", () => {
  const createForm = {
    ...model.EMPTY_PLAYBOOK_FORM,
    key: " custom_x ",
    name: " 自定义 ",
    description: " 说明 ",
    template: '{"mode":"custom"}',
    source: "preset" as const,
    status: "draft" as const,
  };
  const built = model.buildPlaybookCreateInput(createForm);
  assert.equal(built.ok, true);
  if (built.ok) {
    assert.deepEqual(built.input, {
      key: "custom_x",
      name: "自定义",
      template: { mode: "custom" },
      description: "说明",
      source: "preset",
      status: "draft",
    });
  }

  const updateForm = {
    ...model.EMPTY_PLAYBOOK_FORM,
    key: "daban",
    name: " 打板 ",
    description: "  ",
    template: '{"mode":"daban"}',
    status: "draft" as const,
    source: "agent" as const,
  };
  const updated = model.buildPlaybookUpdateInput(updateForm);
  assert.equal(updated.ok, true);
  if (updated.ok) {
    assert.deepEqual(updated.input, {
      template: { mode: "daban" },
      name: "打板",
      description: null,
      status: "draft",
    });
    assert.equal("key" in updated.input, false);
    assert.equal("source" in updated.input, false);
  }

  // 创建：先校验 template，再校验 key/名称
  assert.deepEqual(
    model.buildPlaybookCreateInput(model.EMPTY_PLAYBOOK_FORM),
    { ok: false, error: "key 与名称都要填" },
  );
  const bothBad = model.validatePlaybookForm(
    { ...model.EMPTY_PLAYBOOK_FORM, template: "[1]" },
    "create",
  );
  assert.equal(bothBad.errors.form, "template 必须是 JSON 对象");
  assert.equal(bothBad.errors.key, "请填写 key");
  assert.equal(bothBad.errors.name, "请填写名称");

  // 更新：先校验名称，再校验 template
  const editBothBad = model.validatePlaybookForm(
    { ...model.EMPTY_PLAYBOOK_FORM, name: "", template: "{" },
    "edit",
  );
  assert.equal(editBothBad.errors.form, "名称不能为空");
  assert.equal(editBothBad.errors.name, "名称不能为空");
  assert.ok(
    editBothBad.errors.template?.startsWith("template 不是合法 JSON："),
  );
  const updateBadTemplate = model.buildPlaybookUpdateInput({
    ...model.EMPTY_PLAYBOOK_FORM,
    name: "x",
    template: "[1]",
  });
  assert.equal(updateBadTemplate.ok, false);
  if (!updateBadTemplate.ok) {
    assert.equal(updateBadTemplate.error, "template 必须是 JSON 对象");
  }
  assert.deepEqual(
    model.buildPlaybookCreateInput({ ...model.EMPTY_PLAYBOOK_FORM, name: "x" }),
    { ok: false, error: "key 与名称都要填" },
  );

  // 回填与 dirty
  const fromDetail = model.playbookFormFromPlaybook(PB_DABAN_DETAIL);
  assert.equal(fromDetail.key, "daban");
  assert.equal(fromDetail.name, "打板接力");
  assert.equal(fromDetail.description, "首板打板");
  assert.equal(
    fromDetail.template,
    JSON.stringify(PB_DABAN_DETAIL.template, null, 2),
  );
  assert.equal(model.playbookFormIsDirty(fromDetail, fromDetail), false);
  assert.equal(
    model.playbookFormIsDirty({ ...fromDetail, status: "draft" }, fromDetail),
    true,
  );
});

test("strategy-model：toast / 提示 / 刷新失败文案统一 adminErrorMessage", () => {
  assert.equal(model.joinWarnings(["a", "b"]), "a；b");
  assert.equal(model.joinWarnings(undefined), "");
  assert.equal(model.roleSavedToast("create", "游资甲"), "已创建角色「游资甲」");
  assert.equal(
    model.roleSavedToast("update", "游资甲", ["阈值偏高", "未绑定"]),
    "已保存角色「游资甲」：阈值偏高；未绑定",
  );
  assert.equal(model.roleDeletedToast("游资甲"), "已删除角色「游资甲」");
  assert.equal(model.playbookSavedToast("create", "daban"), "已创建打法「daban」");
  assert.equal(model.playbookSavedToast("update", "daban"), "已保存打法「daban」");
  assert.equal(
    model.strategyRefreshFailureMessage(new Error("boom")),
    "刷新失败，下面仍是上次的结果：boom",
  );
  assert.equal(
    model.strategyRefreshFailureMessage({ status: 403, message: "forbidden" }),
    "刷新失败，下面仍是上次的结果：当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
  );
});

test("strategy：query key 与失效映射指向 strategy + agents + audit", () => {
  assert.deepEqual([...qk.strategy.all()], ["admin-v2", "strategy"]);
  assert.deepEqual([...qk.strategy.roles()], ["admin-v2", "strategy", "roles"]);
  assert.deepEqual(
    [...qk.strategy.playbooks()],
    ["admin-v2", "strategy", "playbooks"],
  );
  assert.deepEqual(
    [...qk.strategy.playbook("daban")],
    ["admin-v2", "strategy", "playbooks", "detail", "daban"],
  );

  const names = [
    "roles.create",
    "roles.update",
    "roles.delete",
    "playbooks.create",
    "playbooks.update",
    "playbooks.delete",
  ] as const;
  for (const name of names) {
    const keys = adminInvalidationKeys(name, {
      roleName: "游资甲",
      playbookKey: "daban",
    });
    const ids = keys.map((key) => queryKeyId(key));
    assert.ok(ids.includes(queryKeyId(qk.strategy.all())), `${name} → strategy`);
    assert.ok(ids.includes(queryKeyId(qk.agents.all())), `${name} → agents`);
    assert.ok(ids.includes(queryKeyId(qk.audit.all())), `${name} → audit`);
  }
});

/* ---------------- SSR：StrategyPage ---------------- */

test("StrategyPage SSR：默认 roles tab、页头、角色表与来源/状态", () => {
  const html = renderSsr(createElement(StrategyPage), {
    initialEntries: ["/admin-v2/strategy"],
    queries: baseQueries(
      query(envelope([ROLE_ALPHA, ROLE_BETA])),
      query(envelope([PB_DABAN, PB_CUSTOM])),
    ),
  });

  // 唯一 h1 + 页面说明 + URL tabs
  assert.equal((html.match(/<h1/g) ?? []).length, 1);
  assert.match(html, /<h1[^>]*>策略管理<\/h1>/);
  assert.match(html, /角色约束风控（mandate）并限定允许打法/);
  assert.match(html, /data-slot="page-tabs"/);
  assert.match(html, /aria-selected="true"[^>]*>角色<\/button>/);
  assert.match(html, /aria-selected="false"[^>]*>打法<\/button>/);

  // 只渲染当前 tab 的卡片
  assert.match(html, /<h2[^>]*>角色/);
  assert.match(html, />新建角色<\/button>/);
  assert.equal(html.includes("新建打法"), false);

  // 角色行：mandate / 标签 / 允许打法 / 禁用项 / 风格·周期 / 来源 / 状态
  assert.match(html, /游资甲/);
  assert.match(html, /量化乙/);
  assert.match(html, /单票 20% · 总仓 80% · 日止损 3% · 日交易 5 笔/);
  assert.match(html, /单票 12\.5% · 总仓 50% · 日止损 1\.5% · 日交易 20 笔/);
  assert.match(html, /<span[^>]*>st \/ 退市整理<\/span>/);
  assert.match(html, /<span[^>]*>打板 · 3d<\/span>/);
  assert.match(html, /公共/);
  assert.match(html, /#agent-7/);
  assert.match(html, />启用</);
  assert.match(html, />草稿</);
  assert.match(html, /游资/);
  assert.match(html, /打板/);

  // 行操作有可读 aria-label
  assert.match(html, /aria-label="编辑角色「游资甲」"/);
  assert.match(html, /aria-label="删除角色「游资甲」"/);
  assert.match(html, /aria-label="编辑角色「量化乙」"/);
  assert.match(html, /aria-label="删除角色「量化乙」"/);
});

test("StrategyPage SSR：?tab=playbooks 打法表、版本与详情 agent_id 接线", () => {
  const html = renderSsr(createElement(StrategyPage), {
    initialEntries: ["/admin-v2/strategy?tab=playbooks"],
    queries: [
      ...baseQueries(
        query(envelope([ROLE_ALPHA])),
        query(envelope([PB_DABAN, PB_CUSTOM])),
      ),
      [qk.strategy.playbook("daban"), query(detailEnvelope(PB_DABAN_DETAIL))],
      [
        qk.strategy.playbook("custom_x"),
        query(detailEnvelope(PB_CUSTOM_DETAIL)),
      ],
    ],
  });

  assert.match(html, /aria-selected="true"[^>]*>打法<\/button>/);
  assert.equal(html.includes("新建角色"), false);
  assert.match(html, />新建打法<\/button>/);
  assert.match(html, /<h2[^>]*>打法/);

  assert.match(html, /打板接力/);
  assert.match(html, /v3/);
  assert.match(html, /首板打板/);
  assert.match(html, /自定义/);
  assert.match(html, /v1/);
  // 列表不带 agent_id：来源列用详情查询补上
  assert.match(html, /#agent-9/);
  assert.match(html, /#agent-7/);
  assert.match(html, /aria-label="编辑打法「daban」"/);
  assert.match(html, /aria-label="编辑打法「custom_x」"/);
  // 打法没有删除操作（旧页 parity）
  assert.equal(html.includes('aria-label="删除打法'), false);
});

test("StrategyPage SSR：未知 ?tab= 回落角色；空态与 gap 不当 0", () => {
  const unknown = renderSsr(createElement(StrategyPage), {
    initialEntries: ["/admin-v2/strategy?tab=weird"],
    queries: baseQueries(
      query(envelope([ROLE_ALPHA])),
      query(envelope([PB_DABAN, PB_CUSTOM])),
    ),
  });
  assert.match(unknown, /aria-selected="true"[^>]*>角色<\/button>/);
  assert.match(unknown, />新建角色<\/button>/);

  const emptyRoles = renderSsr(createElement(StrategyPage), {
    queries: baseQueries(
      query(envelope([])),
      query(envelope([PB_DABAN])),
    ),
  });
  assert.match(emptyRoles, /还没有角色/);
  assert.equal(emptyRoles.includes("游资甲"), false);

  const gapRoles = renderSsr(createElement(StrategyPage), {
    queries: baseQueries(
      query({
        fact: null,
        gap: "角色库暂不可用：上游超时",
        evidence: null,
        as_of: null,
      }),
      query(envelope([PB_DABAN])),
    ),
  });
  assert.match(gapRoles, /角色库暂不可用：上游超时/);
  assert.equal(gapRoles.includes("还没有角色"), false);

  const emptyPlaybooks = renderSsr(createElement(StrategyPage), {
    initialEntries: ["/admin-v2/strategy?tab=playbooks"],
    queries: baseQueries(query(envelope([])), query(envelope([]))),
  });
  assert.match(emptyPlaybooks, /还没有打法/);

  const gapPlaybooks = renderSsr(createElement(StrategyPage), {
    initialEntries: ["/admin-v2/strategy?tab=playbooks"],
    queries: baseQueries(
      query(envelope([])),
      query({
        fact: null,
        gap: "打法库暂不可用",
        evidence: null,
        as_of: null,
      }),
    ),
  });
  assert.match(gapPlaybooks, /打法库暂不可用/);
  assert.equal(gapPlaybooks.includes("还没有打法"), false);
});

test("StrategyPage SSR：首载骨架与首载错误（adminErrorMessage + request_id + 重试）", () => {
  const loadingRoles = renderSsr(createElement(StrategyPage), {
    queries: baseQueries(
      query(undefined, {
        isLoading: true,
        isPending: true,
        isFetching: true,
        status: "pending",
        isSuccess: false,
      }),
      query(envelope([PB_DABAN])),
    ),
  });
  assert.match(loadingRoles, /data-slot="table-skeleton"/);
  assert.match(loadingRoles, /aria-busy="true"/);
  assert.equal(loadingRoles.includes("还没有角色"), false);

  const loadingPlaybooks = renderSsr(createElement(StrategyPage), {
    initialEntries: ["/admin-v2/strategy?tab=playbooks"],
    queries: baseQueries(
      query(envelope([ROLE_ALPHA])),
      query(undefined, {
        isLoading: true,
        isPending: true,
        isFetching: true,
        status: "pending",
        isSuccess: false,
      }),
    ),
  });
  assert.match(loadingPlaybooks, /data-slot="table-skeleton"/);
  assert.equal(loadingPlaybooks.includes("还没有打法"), false);

  const failed = Object.assign(new Error("boom"), { request_id: "req-123" });
  const errorHtml = renderSsr(createElement(StrategyPage), {
    queries: baseQueries(
      query(undefined, {
        error: failed,
        isError: true,
        status: "error",
        isSuccess: false,
      }),
      query(envelope([PB_DABAN])),
    ),
  });
  assert.match(errorHtml, /role="alert"/);
  assert.match(errorHtml, /boom/);
  assert.match(errorHtml, /请求 ID：req-123/);
  assert.match(errorHtml, />重试<\/button>/);

  const forbidden = Object.assign(new Error("forbidden"), { status: 403 });
  const forbiddenHtml = renderSsr(createElement(StrategyPage), {
    queries: baseQueries(
      query(undefined, {
        error: forbidden,
        isError: true,
        status: "error",
        isSuccess: false,
      }),
      query(envelope([PB_DABAN])),
    ),
  });
  assert.match(forbiddenHtml, /当前管理员没有这个操作的权限/);
  assert.equal(forbiddenHtml.includes("forbidden"), false);
});

test("StrategyPage SSR：刷新失败保留旧行并标非最新；刷新中显示 UpdatingNotice", () => {
  const stale = renderSsr(createElement(StrategyPage), {
    queries: baseQueries(
      query(envelope([ROLE_ALPHA]), {
        error: new Error("boom"),
        isError: true,
        status: "error",
        isFetching: false,
      }),
      query(envelope([PB_DABAN])),
    ),
  });
  assert.match(stale, /刷新失败，下面仍是上次的结果：boom/);
  assert.match(stale, />非最新</);
  assert.match(stale, /游资甲/);
  assert.match(stale, />重试<\/button>/);

  const updating = renderSsr(createElement(StrategyPage), {
    queries: baseQueries(
      query(envelope([ROLE_ALPHA]), { isFetching: true }),
      query(envelope([PB_DABAN])),
    ),
  });
  assert.match(updating, /data-slot="updating-notice"/);
  assert.match(updating, /正在更新…/);
  assert.match(updating, /游资甲/);
});

/* ---------------- SSR：表单抽屉 ---------------- */

test("FormSheet：提交/校验错误位于 footer 上方 role=alert", () => {
  const html = renderSsr(
    createElement(FormSheet, {
      open: true,
      onOpenChange() {},
      title: "新建角色",
      submitLabel: "创建",
      isPending: false,
      error: model.MANDATE_ERROR,
      onSubmit() {},
      children: createElement("p", null, "字段"),
    }),
    { router: false },
  );
  assert.match(
    html,
    /data-slot="form-sheet-error"[^>]*role="alert"[^>]*>mandate 四个字段都要填数字/,
  );
  const errorAt = html.indexOf('data-slot="form-sheet-error"');
  const footerAt = html.indexOf('data-slot="form-sheet-footer"');
  assert.ok(errorAt > 0 && footerAt > errorAt, "错误应在 footer 之前/上方");
});

test("RoleFormSheet SSR：新建角色默认值、必填 aria、状态/来源与打法多选", () => {
  const html = renderSsr(
    createElement(RoleFormSheet, {
      open: true,
      role: null,
      playbooks: [PB_DABAN],
      onOpenChange() {},
      onSaved() {},
    }),
    { router: false },
  );

  assert.match(html, /<h2[^>]*>新建角色<\/h2>/);
  assert.match(html, /mandate 是交易风控的硬约束，越权直接拒单。/);
  assert.match(html, /<form[^>]*novalidate/);

  // 字段与默认值
  for (const id of [
    "role-name",
    "role-trades",
    "role-position",
    "role-gross",
    "role-daily",
    "role-horizon",
    "role-forbidden",
    "role-style",
    "role-tags",
    "role-brief-persona",
    "role-brief-buy_logic",
    "role-brief-sell_logic",
    "role-brief-risk_discipline",
    "role-brief-notes",
  ]) {
    assert.ok(html.includes(`id="${id}"`), `缺少字段 ${id}`);
    assert.ok(html.includes(`for="${id}"`), `缺少 label for=${id}`);
  }
  assert.match(html, /id="role-position"[^>]*value="20"/);
  assert.match(html, /id="role-gross"[^>]*value="80"/);
  assert.match(html, /id="role-daily"[^>]*value="3"/);
  assert.match(html, /id="role-trades"[^>]*value="5"/);
  assert.match(html, /placeholder="游资, 打板, 短线"/);
  assert.match(html, /placeholder="3d \/ 5d \/ 20d"/);

  // 必填：角色名 + mandate 四字段 = 5 个（必填）
  assert.equal((html.match(/（必填）/g) ?? []).length, 5);

  // 状态 / 来源分组（新建显示来源）与 aria-pressed
  assert.match(html, /id="role-status-label"[^>]*>状态</);
  assert.match(html, /id="role-source-label"[^>]*>来源</);
  assert.match(html, /aria-pressed="true"[^>]*>启用</);
  assert.match(html, /aria-pressed="false"[^>]*>草稿</);
  assert.match(html, /aria-pressed="true"[^>]*>公共</);
  assert.match(html, /aria-pressed="false"[^>]*>预设</);
  assert.match(html, /aria-pressed="false"[^>]*>打板接力</);

  // 提交/取消
  assert.match(html, /type="submit"[^>]*>创建</);
  assert.match(html, />取消</);
  assert.equal(html.includes("form-sheet-error"), false);
});

test("RoleFormSheet SSR：编辑角色回填、来源隐藏、标题与保存文案", () => {
  const html = renderSsr(
    createElement(RoleFormSheet, {
      open: true,
      role: ROLE_ALPHA,
      playbooks: [PB_DABAN],
      onOpenChange() {},
      onSaved() {},
    }),
    { router: false },
  );

  assert.match(html, /<h2[^>]*>编辑 游资甲<\/h2>/);
  assert.match(
    html,
    /改动下一次风控判定就生效，正在持仓的仓位不会被强平。/,
  );
  assert.match(html, /id="role-name"[^>]*value="游资甲"/);
  assert.match(html, /id="role-position"[^>]*value="20"/);
  assert.match(html, /id="role-gross"[^>]*value="80"/);
  assert.match(html, /id="role-daily"[^>]*value="3"/);
  assert.match(html, /id="role-trades"[^>]*value="5"/);
  assert.match(html, /id="role-horizon"[^>]*value="3d"/);
  assert.match(html, /id="role-forbidden"[^>]*value="st, 退市整理"/);
  assert.match(html, /id="role-style"[^>]*value="打板"/);
  assert.match(html, /id="role-tags"[^>]*value="游资, 打板"/);
  // 已选打法 aria-pressed=true
  assert.match(html, /aria-pressed="true"[^>]*>打板接力</);
  // 编辑时隐藏来源分组
  assert.equal(html.includes('id="role-source-label"'), false);
  assert.match(html, /type="submit"[^>]*>保存</);
});

test("RoleFormFields SSR：字段级错误 role=alert + aria-invalid/aria-describedby", () => {
  const invalidForm = {
    ...model.EMPTY_ROLE_FORM,
    name: "  ",
    max_position_pct: "",
    max_gross_pct: "abc",
  };
  const errors = model.validateRoleForm(invalidForm);
  assert.equal(errors.form, "mandate 四个字段都要填数字");

  const html = renderSsr(
    createElement(RoleFormFields, {
      form: invalidForm,
      errors,
      playbooks: [],
      isEdit: false,
      onChange() {},
    }),
    { router: false },
  );

  assert.match(
    html,
    /id="role-name-error"[^>]*role="alert"[^>]*>角色名不能为空</,
  );
  assert.match(html, /id="role-gross-error"[^>]*role="alert"[^>]*>请填数字</);
  assert.match(html, /id="role-position-error"[^>]*role="alert"/);

  const nameTag = tagsWithAttr(html, "input", 'id="role-name"')[0] ?? "";
  assert.ok(nameTag.includes('aria-invalid="true"'));
  assert.ok(nameTag.includes('aria-describedby="role-name-error"'));
  const grossTag = tagsWithAttr(html, "input", 'id="role-gross"')[0] ?? "";
  assert.ok(grossTag.includes('aria-invalid="true"'));
  assert.ok(grossTag.includes('aria-describedby="role-gross-error"'));
  // 无错字段不挂 aria-invalid
  const dailyTag = tagsWithAttr(html, "input", 'id="role-daily"')[0] ?? "";
  assert.equal(dailyTag.includes("aria-invalid"), false);

  // 无打法时给空态
  assert.match(html, /还没有打法/);
});

test("PlaybookFormSheet SSR：新建默认模板等宽、字段与提交文案", () => {
  const html = renderSsr(
    createElement(PlaybookFormSheet, {
      open: true,
      editKey: null,
      playbook: null,
      onOpenChange() {},
    }),
    { router: false },
  );

  assert.match(html, /<h2[^>]*>新建打法<\/h2>/);
  assert.match(html, /模板里的 mode \/ sizing_pct \/ stop_loss_pct 是必填键。/);
  assert.match(html, /id="playbook-key"[^>]*placeholder="daban \/ custom_x"/);
  assert.match(html, /id="playbook-name"/);
  assert.match(html, /id="playbook-description"/);
  const textareaTag =
    tagsWithAttr(html, "textarea", 'id="playbook-template"')[0] ?? "";
  assert.ok(textareaTag.includes("font-mono"));
  assert.ok(textareaTag.includes("min-h-40"));
  assert.ok(textareaTag.includes('spellcheck="false"'));
  assert.match(html, /sizing_pct/);
  assert.match(html, /stop_loss_pct/);
  assert.match(html, /id="playbook-status-label"[^>]*>状态</);
  assert.match(html, /id="playbook-source-label"[^>]*>来源</);
  assert.match(html, /type="submit"[^>]*>创建</);
  assert.equal(html.includes("template-error-excerpt"), false);
});

test("PlaybookFormSheet SSR：编辑回填详情模板、key 禁用、来源隐藏", () => {
  const html = renderSsr(
    createElement(PlaybookFormSheet, {
      open: true,
      editKey: "daban",
      playbook: PB_DABAN_DETAIL,
      onOpenChange() {},
    }),
    { router: false },
  );

  assert.match(html, /<h2[^>]*>编辑 daban<\/h2>/);
  assert.match(html, /保存后 version 自增，模板演进可追溯。/);
  const keyTag = tagsWithAttr(html, "input", 'id="playbook-key"')[0] ?? "";
  assert.ok(keyTag.includes('value="daban"'));
  assert.ok(keyTag.includes('disabled=""'));
  assert.match(html, /id="playbook-name"[^>]*value="打板接力"/);
  assert.match(html, /id="playbook-description"[^>]*value="首板打板"/);
  const textareaTag =
    tagsWithAttr(html, "textarea", 'id="playbook-template"')[0] ?? "";
  assert.ok(textareaTag.includes("font-mono"));
  assert.match(html, /sizing_pct/);
  assert.match(html, /stop_loss_pct/);
  assert.equal(html.includes('id="playbook-source-label"'), false);
  assert.match(html, /type="submit"[^>]*>保存</);
});

test("PlaybookFormSheet SSR：编辑详情未到达显示骨架并禁提交；失败给可重试 ErrorState", () => {
  const loading = renderSsr(
    createElement(PlaybookFormSheet, {
      open: true,
      editKey: "daban",
      playbook: null,
      onOpenChange() {},
    }),
    { router: false },
  );
  assert.match(loading, /data-slot="table-skeleton"/);
  assert.match(loading, /aria-busy="true"/);
  assert.equal(loading.includes('id="playbook-template"'), false);
  assert.match(loading, /type="submit"[^>]*disabled=""/);

  const failure = Object.assign(new Error("boom"), {
    status: 500,
    request_id: "req-9",
  });
  const errored = renderSsr(
    createElement(PlaybookFormSheet, {
      open: true,
      editKey: "daban",
      playbook: null,
      detailError: failure,
      onRetryDetail() {},
      onOpenChange() {},
    }),
    { router: false },
  );
  assert.match(errored, /role="alert"/);
  assert.match(errored, /加载打法详情失败：服务暂时不可用，请稍后重试/);
  assert.match(errored, /请求 ID：req-9/);
  assert.match(errored, />重试<\/button>/);
  assert.equal(errored.includes('id="playbook-template"'), false);
  assert.match(errored, /type="submit"[^>]*disabled=""/);
});

test("PlaybookFormFields SSR：JSON 非法给出行/列 + 等宽片段，字段 aria 关联", () => {
  const template = '{\n  "mode": "daban",\n  "sizing_pct": }\n}';
  const invalid = {
    ...model.EMPTY_PLAYBOOK_FORM,
    key: "",
    name: "",
    template,
  };
  const validation = model.validatePlaybookForm(invalid, "create");
  assert.equal(validation.errors.form, validation.errors.template);
  assert.equal(validation.errors.key, "请填写 key");
  assert.equal(validation.errors.name, "请填写名称");
  assert.match(
    validation.errors.template ?? "",
    /^template 不是合法 JSON：第 3 行第 17 列/,
  );

  const html = renderSsr(
    createElement(PlaybookFormFields, {
      form: invalid,
      errors: validation.errors,
      isEdit: false,
      onChange() {},
    }),
    { router: false },
  );

  const textareaTag =
    tagsWithAttr(html, "textarea", 'id="playbook-template"')[0] ?? "";
  assert.ok(textareaTag.includes('aria-invalid="true"'));
  assert.ok(textareaTag.includes('aria-describedby="playbook-template-error"'));
  assert.match(
    html,
    /id="playbook-template-error"[^>]*role="alert"[^>]*>template 不是合法 JSON：第 3 行第 17 列/,
  );
  assert.match(
    html,
    /id="playbook-key-error"[^>]*role="alert"[^>]*>请填写 key</,
  );
  // 等宽错误片段：带行号、出错行与 ^ 指向列
  assert.match(html, /<pre[^>]*data-slot="template-error-excerpt"/);
  assert.ok(html.includes("3 |"));
  assert.ok(html.includes("sizing_pct"));
  assert.ok(html.includes("^"));

  // 非对象：只有「必须是 JSON 对象」，没有片段
  const nonObject = model.validatePlaybookForm(
    { ...model.EMPTY_PLAYBOOK_FORM, key: "k", name: "n", template: "[1]" },
    "create",
  ).errors;
  const nonObjectHtml = renderSsr(
    createElement(PlaybookFormFields, {
      form: { ...model.EMPTY_PLAYBOOK_FORM, key: "k", name: "n", template: "[1]" },
      errors: nonObject,
      isEdit: false,
      onChange() {},
    }),
    { router: false },
  );
  assert.match(
    nonObjectHtml,
    /id="playbook-template-error"[^>]*role="alert"[^>]*>template 必须是 JSON 对象</,
  );
  assert.equal(nonObjectHtml.includes("template-error-excerpt"), false);
});

test("StrategyPage SSR：?tab=journal 只读交易日志与统计归因（post_hoc 标注、gap 不当空）", () => {
  const journal = {
    id: 11,
    agent_id: "agent-7",
    user_id: "user-1",
    account_id: null,
    decision: "buy",
    code: "600519",
    name: "贵州茅台",
    sector: null,
    playbook_key: "daban",
    playbook_version: 2,
    setup: null,
    reason: "首板回封",
    hypothesis: null,
    invalidation: null,
    plan_position_pct: null,
    risk_points: null,
    market_snapshot: { status: "unknown" },
    decision_at: "2026-12-01T01:45:00+00:00",
    order_id: null,
    created_at: "2026-12-01T01:46:00+00:00",
    updated_at: "2026-12-01T01:46:00+00:00",
    review_summary: {
      verdict: "wrong",
      error_type: "entry_timing",
      counterfactual_status: "partial",
      reviewed_at: "2026-12-05T00:00:00+00:00",
    },
  };
  const html = renderSsr(createElement(StrategyPage), {
    initialEntries: ["/admin-v2/strategy?tab=journal"],
    queries: [
      [
        qk.strategy.journal(),
        query({
          fact: {
            items: [journal],
            count: 1,
            total: 1,
            limit: 100,
            offset: 0,
            has_more: false,
          },
          gap: null,
          evidence: null,
          as_of: "2026-12-05T00:00:00+00:00",
        }),
      ],
      [
        qk.strategy.journalStats(),
        query({
          fact: {
            by: "setup",
            min_sample: 5,
            total: 1,
            group_count: 0,
            groups: [],
            summary: ["没有达到最低样本量的分组：先继续记录与复盘，不要据此改打法。"],
            notes: [],
          },
          gap: null,
          evidence: null,
          as_of: "2026-12-05T00:00:00+00:00",
        }),
      ],
    ],
  });

  assert.match(html, /<h1[^>]*>策略管理<\/h1>/);
  assert.match(html, /aria-selected="true"[^>]*>交易日志<\/button>/);
  assert.match(html, /首板回封/);
  assert.match(html, /daban@v2/);
  assert.match(html, /错 · 入场时机 · 部分行情/);
  assert.match(
    html,
    /没有达到最低样本量的分组：先继续记录与复盘，不要据此改打法。/
  );
  assert.match(html, /aria-label="查看交易日志「#11」"/);
  assert.equal(html.includes("新建角色"), false);
  assert.equal(html.includes("新建打法"), false);
});

test("strategy-model：template_key 与 evaluation_contract 透传、校验与摘要展示", () => {
  const form = {
    ...model.EMPTY_ROLE_FORM,
    name: "自创角色",
    template_key: " self_created ",
    evaluation_contract: '{"mode":"self_created","min_sample":10}',
  };
  const created = model.buildRoleCreateInput(form);
  assert.equal(created.ok, true);
  if (created.ok) {
    assert.equal(created.input.template_key, "self_created");
    assert.deepEqual(created.input.evaluation_contract, {
      mode: "self_created",
      min_sample: 10,
    });
  }
  const updated = model.buildRoleUpdateInput(form, "自创角色");
  assert.equal(updated.ok, true);
  if (updated.ok) {
    assert.equal(updated.input.template_key, "self_created");
    assert.deepEqual(updated.input.evaluation_contract, {
      mode: "self_created",
      min_sample: 10,
    });
  }

  const bad = model.validateRoleForm({
    ...form,
    evaluation_contract: "{bad",
  });
  assert.ok(bad.evaluation_contract);
  assert.ok(bad.form);

  const role: StrategyRole = {
    ...ROLE_ALPHA,
    template_key: "self_created",
    evaluation_status: "incubating",
    evaluation_contract: { mode: "self_created" },
    seed_files: { "ROLE.md": "abc" },
  };
  const back = model.roleFormFromRole(role);
  assert.equal(back.template_key, "self_created");
  assert.match(back.evaluation_contract, /"mode": "self_created"/);
  assert.equal(model.roleFormIsDirty({ ...back, template_key: "hybrid" }, back), true);

  const html = renderSsr(
    createElement(RoleFormFields, {
      form: back,
      errors: {},
      playbooks: [],
      isEdit: true,
      onChange() {},
      existingRole: role,
    }),
    { router: false },
  );
  assert.match(html, /id="role-template-key"[^>]*value="self_created"/);
  assert.match(html, /孵化中（incubating）/);
  assert.match(html, /ROLE\.md（3 字符）/);
});

// 清理模块桩，避免同进程后续文件受影响（同 config.test.ts 约定）。
test.after(() => {
  clearSsrModuleStubs();
  clearSsrQueries();
  assert.equal(typeof queryKeyId, "function");
});
