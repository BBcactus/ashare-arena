/**
 * T1.4 配置中心页（parity #11）测试。
 *
 * 覆盖验收点：
 * - 纯函数：展示口径（布尔/百分比/笔数/JSON）、scope/更新人/actor 标签、类型校验
 *   （与后端 validate_value 同口径，null 非法）、刷新失败等价文案、toast 文案；
 * - 编辑表单状态机：409 冲突保留草稿与乐观锁旧值，仅 `reload-latest` 才覆盖表单；
 * - SSR：`?group=` 分组进 URL、权限控制编辑按钮、`editable=false` 禁用 + 可见原因、
 *   首载骨架/错误重试、刷新失败保留旧数据等价文案 + 非最新、刷新中 `UpdatingNotice`、
 *   空态区分搜索无匹配、固定规则 `KeyValueList`、编辑 `FormSheet`、
 *   历史 `DetailSheet` + `AuditTrail`、回滚 `ConfirmDialog` 写清目标值；
 * - 隔离门禁由 `isolation.test.ts` 另行覆盖。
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
  AdminConfigEntry,
  AdminConfigList,
  AdminConfigVersion,
  ConfigValueType,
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

uiStub(
  "@/components/ui/popover",
  `
export function Popover({ children }) {
  return h(React.Fragment, null, children);
}
export function PopoverTrigger({ children, asChild }) {
  return asChild && React.isValidElement(children)
    ? children
    : h("span", null, children);
}
export function PopoverContent({ children, ...rest }) {
  const { align, side, sideOffset, alignOffset, ...dom } = rest;
  return h("div", { "data-stub": "popover-content", ...dom }, children);
}
`,
);

const model = await import("../pages/config/config-model.ts");
const editForm = await import("../pages/config/config-edit-form.ts");
const { ConfigPage } = await import("../pages/config/ConfigPage.tsx");
const { ConfigEditSheet } = await import("../pages/config/ConfigEditSheet.tsx");
const { ConfigHistorySheet } =
  await import("../pages/config/ConfigHistorySheet.tsx");
const { ConfigRollbackDialog } =
  await import("../pages/config/ConfigRollbackDialog.tsx");
const { FormSheet } = await import("../ui/form-sheet.tsx");
const { qk } = await import("../api/query-keys.ts");

function entry(
  overrides: Partial<AdminConfigEntry> & Pick<AdminConfigEntry, "key">,
): AdminConfigEntry {
  return {
    scope: "global",
    value: 0,
    value_type: "json",
    description: null,
    group: overrides.key.split(".")[0] ?? "system",
    editable: true,
    readonly_reason: null,
    updated_by: "admin:root",
    updated_at: "2026-12-21T02:00:00+08:00",
    ...overrides,
  };
}

const RISK_PCT = entry({
  key: "risk.kill_switch",
  value: 0.05,
  value_type: "float",
  description: "单笔亏损上限",
  group: "risk",
  updated_by: "admin:root",
});

const AGENT_WEB = entry({
  key: "agent.allow_web",
  value: true,
  value_type: "bool",
  description: "允许联网",
  group: "agent",
  updated_by: "system",
});

const READONLY_MAX = entry({
  key: "risk.max_trades_per_day",
  value: 12,
  value_type: "int",
  description: "每日最多交易笔数",
  group: "risk",
  editable: false,
  readonly_reason: "由赛制托管，需在比赛设置中修改",
  updated_by: "system",
});

function listData(
  items: AdminConfigEntry[],
  overrides: Partial<AdminConfigList> = {},
): AdminConfigList {
  return {
    items,
    groups: ["agent", "risk", "system"],
    hardcoded: [
      {
        category: "交易费用",
        examples: ["佣金 万2.5（最低 5 元）", "印花税 卖出 0.05%"],
        note: "由交易所与券商规则决定，不可配置",
      },
    ],
    as_of: "2026-12-21T02:00:00+08:00",
    ...overrides,
  };
}

function me(permissions: string[]) {
  return {
    admin: { id: 1, username: "root", role: "admin" },
    role: { name: "admin" },
    permissions,
    session_id: "sess-1",
  };
}

test("config-model：展示口径与旧页 parity", () => {
  // boolean → 已开启/已关闭
  assert.equal(model.displayConfigValue(AGENT_WEB), "已开启");
  assert.equal(
    model.displayConfigValue({ ...AGENT_WEB, value: false }),
    "已关闭",
  );
  // 百分比：key 以 _pct 结尾且数值有限
  const maxGross = entry({
    key: "risk.default.max_gross_pct",
    value: 0.8,
    value_type: "float",
  });
  assert.equal(model.displayConfigValue(maxGross), "80%");
  // 笔数：max_trades_per_day 后缀
  assert.equal(model.displayConfigValue(READONLY_MAX), "12 笔");
  // 其他走 formatConfigValue：string 原样，其余 JSON 缩进
  assert.equal(
    model.displayConfigValue(
      entry({ key: "agent.note", value: "hello", value_type: "str" }),
    ),
    "hello",
  );
  assert.equal(
    model.formatConfigValue({ a: 1 }),
    JSON.stringify({ a: 1 }, null, 2),
  );
  // scope / actor / 更新人标签
  assert.equal(model.configScopeLabel("global"), "全局");
  assert.equal(model.configScopeLabel("role"), "角色");
  assert.equal(model.configScopeLabel("env"), "环境");
  assert.equal(model.configScopeLabel("contest.3"), "contest.3");
  assert.equal(model.configUpdatedByLabel("system"), "系统");
  assert.equal(model.configUpdatedByLabel("admin:root"), "管理员：root");
  assert.equal(model.configUpdatedByLabel(null), "—");
  assert.equal(model.configActorLabel("admin"), "管理员");
  assert.equal(model.configActorLabel("system"), "系统");
  // 名称：已知 key 走 CONFIG_LABELS，否则回退 key
  assert.equal(model.configEntryName("risk.kill_switch"), "紧急停止开关");
  assert.equal(model.configEntryName("unknown.key"), "unknown.key");
});

test("config-model：类型校验与后端 validate_value 同口径（null 非法）", () => {
  assert.equal(model.configTypeMatches(1, "int"), true);
  assert.equal(model.configTypeMatches(1.5, "int"), false);
  assert.equal(model.configTypeMatches(1.5, "float"), true);
  assert.equal(model.configTypeMatches(true, "float"), false);
  assert.equal(model.configTypeMatches(true, "bool"), true);
  assert.equal(model.configTypeMatches("x", "str"), true);
  assert.equal(model.configTypeMatches([1], "list"), true);
  assert.equal(model.configTypeMatches({ a: 1 }, "dict"), true);
  assert.equal(model.configTypeMatches([1], "dict"), false);
  assert.equal(model.configTypeMatches([1], "json"), true);
  assert.equal(model.configTypeMatches({ a: 1 }, "json"), true);
  assert.equal(model.configTypeMatches(null, "json"), false);
  assert.equal(model.configTypeMatches(null, "str"), false);

  const ok = model.validateConfigEditValue("0.25", "float");
  assert.deepEqual(ok, { ok: true, value: 0.25 });

  const badJson = model.validateConfigEditValue("{oops", "json");
  assert.equal(badJson.ok, false);
  if (!badJson.ok) assert.match(badJson.message, /^JSON 解析失败：/);

  const mismatch = model.validateConfigEditValue('"abc"', "int");
  assert.equal(mismatch.ok, false);
  if (!mismatch.ok) assert.equal(mismatch.message, "值与类型「整数」不匹配");

  const nullValue = model.validateConfigEditValue("null", "json");
  assert.equal(nullValue.ok, false);
  if (!nullValue.ok) assert.equal(nullValue.message, "值与类型「结构化数据」不匹配");

  // 归一化未知类型回退 json
  const types: ConfigValueType[] = ["int", "float", "bool", "str", "list", "dict", "json"];
  for (const type of types) {
    assert.equal(model.normalizeConfigValueType(type), type);
  }
  assert.equal(model.normalizeConfigValueType("weird"), "json");
});

test("config-model：刷新失败保留旧结果等价文案与 toast 文案", () => {
  const failure = new Error("boom");
  assert.equal(
    model.configRefreshFailureMessage(failure),
    "刷新失败，下面仍是上次的结果：boom",
  );
  assert.equal(
    model.configHistoryFailureMessage(failure),
    "历史记录加载失败：boom",
  );
  assert.equal(model.configSaveFailureMessage(failure), "保存失败：boom");
  assert.equal(model.configRollbackFailureMessage(failure), "回滚失败：boom");
  assert.equal(
    model.configSavedToast("紧急停止开关"),
    "已保存「紧急停止开关」，新值从下一次判断开始生效",
  );
  assert.equal(
    model.configRolledBackToast("紧急停止开关", 3),
    "已把「紧急停止开关」回滚到版本 v3",
  );
});

test("config-edit-form：409 冲突保留草稿，仅 reload-latest 覆盖表单", () => {
  const initial = editForm.configEditFormFromEntry(RISK_PCT);
  assert.equal(initial.valueText, "0.05");
  assert.equal(initial.oldValue, 0.05);
  assert.equal(editForm.configEditFormIsDirty(initial), false);

  let state = editForm.configEditFormReducer(initial, {
    type: "set-value",
    value: "0.09",
  });
  state = editForm.configEditFormReducer(state, {
    type: "set-description",
    value: "改过的说明",
  });
  state = editForm.configEditFormReducer(state, {
    type: "set-reason",
    value: "放宽止损",
  });
  assert.equal(editForm.configEditFormIsDirty(state), true);

  // 409 冲突：只打标记与错误文案，草稿与乐观锁基准原样保留
  const conflicted = editForm.configEditFormReducer(state, {
    type: "conflict",
  });
  assert.equal(conflicted.conflict, true);
  assert.equal(conflicted.error, model.CONFIG_CONFLICT_MESSAGE);
  assert.equal(conflicted.error, "配置已被他人修改，请刷新后重试");
  assert.equal(conflicted.valueText, "0.09");
  assert.equal(conflicted.description, "改过的说明");
  assert.equal(conflicted.reason, "放宽止损");
  assert.equal(conflicted.oldValue, 0.05);

  // 普通失败同样保留输入，只换错误文案
  const failed = editForm.configEditFormReducer(conflicted, {
    type: "failed",
    message: "保存失败：服务暂时不可用，请稍后重试",
  });
  assert.equal(failed.valueText, "0.09");
  assert.equal(failed.error, "保存失败：服务暂时不可用，请稍后重试");

  // 显式重新加载最新值：覆盖表单并把乐观锁基准换成最新值
  const latest = { ...RISK_PCT, value: 0.2, description: "最新服务端说明" };
  const reloaded = editForm.configEditFormReducer(conflicted, {
    type: "reload-latest",
    entry: latest,
  });
  assert.equal(reloaded.valueText, "0.2");
  assert.equal(reloaded.oldValue, 0.2);
  assert.equal(reloaded.description, "最新服务端说明");
  assert.equal(reloaded.reason, "");
  assert.equal(reloaded.error, null);
  assert.equal(reloaded.conflict, false);
  assert.equal(editForm.configEditFormIsDirty(reloaded), false);
});

test("ConfigPage SSR：分组 ?group= 进 URL、权限与只读行禁用原因", () => {
  const withWrite = me([
    "config:param:read",
    "config:param:write",
    "config:param:rollback",
  ]);
  const html = renderSsr(createElement(ConfigPage), {
    initialEntries: ["/admin-v2/config?group=risk"],
    queries: [
      [["admin", "me"], query(withWrite)],
      [qk.config.list("risk"), query(listData([RISK_PCT, READONLY_MAX]))],
    ],
  });

  // 唯一 h1 + 页面说明链接指向 v2 数据接口
  assert.equal((html.match(/<h1/g) ?? []).length, 1);
  assert.match(html, /<h1[^>]*>配置中心<\/h1>/);
  assert.match(html, /作用范围|可调参数与限额/);
  assert.match(html, /href="\/admin-v2\/datasources"/);

  // 分组进 URL：?group=risk 对应分段按钮 aria-pressed=true
  assert.match(html, /aria-pressed="true"[^>]*>风控设置</);
  // 列表显示了当前分组数据（名称、等宽 key、当前值、类型、更新人）
  assert.match(html, /紧急停止开关/);
  assert.match(html, /risk\.kill_switch/);
  assert.match(html, /0\.05/);
  assert.match(html, /小数/);
  assert.match(html, /管理员：root/);
  // 固定规则 KeyValueList 只读展示
  assert.match(html, /固定规则（只读）/);
  assert.match(html, /交易费用/);
  assert.match(html, /佣金 万2\.5（最低 5 元）/);
  assert.match(html, /由交易所与券商规则决定，不可配置/);

  // 可写管理员：可编辑行编辑按钮可用；只读行禁用且 aria-describedby 关联可见原因
  assert.match(html, /<button[^>]*>编辑<\/button>/);
  assert.match(
    html,
    /<button[^>]*disabled=""[^>]*aria-describedby="config-readonly-reason-\d+"[^>]*>编辑<\/button>/,
  );
  assert.match(
    html,
    /id="config-readonly-reason-\d+"[^>]*data-slot="config-readonly-reason"/,
  );
  assert.match(html, /由赛制托管，需在比赛设置中修改/);
  // 历史按钮始终可见
  assert.match(html, /aria-label="查看「紧急停止开关」的历史"/);
});

test("ConfigPage SSR：无写权限时隐藏编辑按钮但保留历史按钮", () => {
  const html = renderSsr(createElement(ConfigPage), {
    queries: [
      [["admin", "me"], query(me(["config:param:read"]))],
      [qk.config.list(undefined), query(listData([RISK_PCT]))],
    ],
  });
  assert.equal(html.includes(">编辑</button>"), false);
  assert.match(html, /aria-label="查看「紧急停止开关」的历史"/);
});

test("ConfigPage SSR：?q= 搜索筛选走 URL，空态区分搜索无匹配", () => {
  const html = renderSsr(createElement(ConfigPage), {
    initialEntries: ["/admin-v2/config?q=zzz"],
    queries: [
      [["admin", "me"], query(me(["config:param:read"]))],
      [qk.config.list(undefined), query(listData([RISK_PCT, AGENT_WEB]))],
    ],
  });
  assert.match(html, /没有匹配「zzz」的配置项/);
  assert.match(html, /清除搜索/);
  // 搜索无匹配时不展示行数据
  assert.equal(html.includes("紧急停止开关"), false);
});

test("ConfigPage SSR：无搜索无数据空态用通用文案", () => {
  const html = renderSsr(createElement(ConfigPage), {
    queries: [
      [["admin", "me"], query(me(["config:param:read"]))],
      [qk.config.list(undefined), query(listData([], { hardcoded: [] }))],
    ],
  });
  assert.match(html, /没有符合条件的配置/);
  assert.match(html, /暂无固定规则/);
});

test("ConfigPage SSR：首载骨架与首载错误（含重试）", () => {
  const loading = renderSsr(createElement(ConfigPage), {
    queries: [
      [["admin", "me"], query(me(["config:param:read"]))],
      [
        qk.config.list(undefined),
        query(undefined, {
          isLoading: true,
          isPending: true,
          isFetching: true,
          status: "pending",
          isSuccess: false,
        }),
      ],
    ],
  });
  assert.match(loading, /尚未更新/);
  assert.equal(loading.includes("紧急停止开关"), false);

  const failed = renderSsr(createElement(ConfigPage), {
    queries: [
      [["admin", "me"], query(me(["config:param:read"]))],
      [
        qk.config.list(undefined),
        query(undefined, {
          error: new Error("boom"),
          isError: true,
          status: "error",
          isSuccess: false,
        }),
      ],
    ],
  });
  assert.match(failed, /role="alert"/);
  assert.match(failed, /boom/);
  assert.match(failed, />重试<\/button>/);
});

test("ConfigPage SSR：刷新失败保留旧数据并给出等价文案；刷新中显示 UpdatingNotice", () => {
  const data = listData([RISK_PCT]);

  const stale = renderSsr(createElement(ConfigPage), {
    queries: [
      [["admin", "me"], query(me(["config:param:read"]))],
      [
        qk.config.list(undefined),
        query(data, {
          error: new Error("boom"),
          isError: true,
          status: "error",
          isFetching: false,
        }),
      ],
    ],
  });
  assert.match(stale, /刷新失败，下面仍是上次的结果：boom/);
  assert.match(stale, /非最新/);
  // 旧数据仍在
  assert.match(stale, /紧急停止开关/);
  assert.match(stale, />重试<\/button>/);

  const updating = renderSsr(createElement(ConfigPage), {
    queries: [
      [["admin", "me"], query(me(["config:param:read"]))],
      [
        qk.config.list(undefined),
        query(data, { isFetching: true, isPlaceholderData: false }),
      ],
    ],
  });
  assert.match(updating, /data-slot="updating-notice"/);
  assert.match(updating, /正在更新…/);
  assert.match(updating, /紧急停止开关/);
});

test("ConfigEditSheet SSR：FormSheet 等宽 JSON、旧值/类型/说明/原因与保存按钮", () => {
  const html = renderSsr(
    createElement(ConfigEditSheet, {
      open: true,
      entry: RISK_PCT,
      onOpenChange: () => {},
      onSaved: () => {},
      reloadLatest: async () => null,
    }),
    { router: true },
  );
  assert.match(html, /紧急停止开关/);
  assert.match(html, /作用范围：全局 · 保存即热更新并写审计/);
  assert.match(html, /id="config-old-value"/);
  assert.match(html, /id="config-value"/);
  assert.match(html, /<textarea[^>]*font-mono/);
  assert.match(html, /id="config-desc"/);
  assert.match(html, /id="config-reason"/);
  assert.match(html, /可留空/);
  assert.match(html, /aria-pressed="true"[^>]*>小数</);
  assert.match(html, /type="submit"[^>]*>保存</);
});

test("FormSheet errorAction：冲突说明与「重新加载最新值」仅在 error 时追加", () => {
  const html = renderSsr(
    createElement(
      FormSheet,
      {
        open: true,
        onOpenChange: () => {},
        title: "紧急停止开关",
        submitLabel: "保存",
        isPending: false,
        error: "配置已被他人修改，请刷新后重试",
        onSubmit: () => {},
        errorAction: createElement(
          "button",
          { type: "button", "data-slot": "reload-latest" },
          "重新加载最新值",
        ),
        children: createElement("p", null, "字段"),
      },
    ),
  );
  assert.match(
    html,
    /data-slot="form-sheet-error"[^>]*role="alert"[^>]*>配置已被他人修改，请刷新后重试.*data-slot="reload-latest"[^>]*>重新加载最新值</,
  );

  const noError = renderSsr(
    createElement(
      FormSheet,
      {
        open: true,
        onOpenChange: () => {},
        title: "紧急停止开关",
        submitLabel: "保存",
        isPending: false,
        error: null,
        onSubmit: () => {},
        errorAction: createElement(
          "button",
          { type: "button", "data-slot": "reload-latest" },
          "重新加载最新值",
        ),
        children: createElement("p", null, "字段"),
      },
    ),
  );
  assert.equal(noError.includes("form-sheet-error"), false);
  assert.equal(noError.includes("重新加载最新值"), false);
});

test("ConfigHistorySheet SSR：DetailSheet + AuditTrail 列版本、原因、回滚入口", () => {
  const version: AdminConfigVersion = {
    version: 3,
    key: "risk.kill_switch",
    scope: "global",
    old_value: 0.05,
    new_value: 0.08,
    value_type: "float",
    description: "单笔亏损上限",
    reason: "收紧止损",
    actor_id: "admin:root",
    actor_type: "admin",
    created_at: "2026-12-21T02:10:00+08:00",
    rollback_from: 1,
  };
  const html = renderSsr(
    createElement(ConfigHistorySheet, {
      open: true,
      entry: RISK_PCT,
      onOpenChange: () => {},
      canRollback: true,
      onRequestRollback: () => {},
    }),
    {
      queries: [
        [
          qk.config.history("risk.kill_switch"),
          query({
            key: "risk.kill_switch",
            scope: "global",
            items: [version],
          }),
        ],
      ],
    },
  );
  assert.match(html, /版本历史（新的在前）· 回滚同样写审计，不删除历史/);
  assert.match(html, /data-slot="audit-trail"/);
  assert.match(html, /v3/);
  assert.match(html, /回滚自 v1/);
  assert.match(html, /原因：收紧止损/);
  assert.match(html, /管理员/);
  assert.match(html, /admin:root/);
  assert.match(html, /aria-label="回滚到 v3"/);
  assert.match(html, />回滚<\/button>/);
  // 新值等宽展示
  assert.match(html, /0\.08/);
});

test("ConfigHistorySheet SSR：无回滚权限/不可编辑时不显示回滚按钮；空历史给空文案", () => {
  const version: AdminConfigVersion = {
    version: 1,
    key: "risk.kill_switch",
    scope: "global",
    old_value: null,
    new_value: 0.05,
    value_type: "float",
    description: null,
    reason: null,
    actor_id: "system",
    actor_type: "system",
    created_at: "2026-12-20T02:10:00+08:00",
    rollback_from: null,
  };
  const locked = renderSsr(
    createElement(ConfigHistorySheet, {
      open: true,
      entry: READONLY_MAX,
      onOpenChange: () => {},
      canRollback: true,
      onRequestRollback: () => {},
    }),
    {
      queries: [
        [
          qk.config.history("risk.max_trades_per_day"),
          query({
            key: "risk.max_trades_per_day",
            scope: "global",
            items: [version],
          }),
        ],
      ],
    },
  );
  assert.equal(locked.includes("aria-label=\"回滚到 v1\""), false);

  const empty = renderSsr(
    createElement(ConfigHistorySheet, {
      open: true,
      entry: RISK_PCT,
      onOpenChange: () => {},
      canRollback: true,
      onRequestRollback: () => {},
    }),
    {
      queries: [
        [
          qk.config.history("risk.kill_switch"),
          query({ key: "risk.kill_switch", scope: "global", items: [] }),
        ],
      ],
    },
  );
  assert.match(empty, /还没有变更记录/);
});

test("ConfigRollbackDialog SSR：ConfirmDialog 写清目标值与失去/保留，原因必填", () => {
  const version: AdminConfigVersion = {
    version: 2,
    key: "risk.kill_switch",
    scope: "global",
    old_value: 0.08,
    new_value: 0.05,
    value_type: "float",
    description: null,
    reason: "恢复默认",
    actor_id: "admin:root",
    actor_type: "admin",
    created_at: "2026-12-21T02:20:00+08:00",
    rollback_from: null,
  };
  const html = renderSsr(
    createElement(ConfigRollbackDialog, {
      target: { entry: RISK_PCT, version },
      onOpenChange: () => {},
      onRolledBack: () => {},
    }),
  );
  assert.match(html, /回滚到 v2/);
  // 写清目标值、影响与历史保留
  assert.match(html, /目标值（v2）/);
  assert.match(html, /0\.05/);
  assert.match(html, /全局/);
  assert.match(html, /历史版本仍保留，可再次回滚/);
  assert.match(html, /回滚原因/);
  assert.match(html, /请填写回滚原因/);
  // 初始原因为空：确认按钮禁用
  assert.match(html, /disabled=""[^>]*>确认回滚</);
  assert.match(html, />取消</);
});

test("ConfigRollbackDialog：target 为 null 时不渲染弹窗", () => {
  const html = renderSsr(
    createElement(ConfigRollbackDialog, {
      target: null,
      onOpenChange: () => {},
      onRolledBack: () => {},
    }),
  );
  assert.equal(html, "");
});

test("ConfigPage SSR：历史查询仅在弹层打开时挂载，主页面不预置历史 key 也能渲染", () => {
  // 假 useQuery 不看 enabled：若主页面对历史做 useQuery 则未预置会直接抛错。
  const data = listData([RISK_PCT]);
  const html = renderSsr(createElement(ConfigPage), {
    queries: [
      [["admin", "me"], query(me(["config:param:read"]))],
      [qk.config.list(undefined), query(data)],
    ],
  });
  assert.match(html, /紧急停止开关/);
});

// 清理模块桩，避免同进程后续文件受影响（同 ui-data-forms.test.ts 约定）。
test.after(() => {
  clearSsrModuleStubs();
  clearSsrQueries();
  assert.equal(typeof queryKeyId, "function");
});
