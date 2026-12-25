/**
 * 策略规则详情页纯逻辑测试：状态 → 可用操作/文案、信号分页版本切换归零。
 *
 * 锁住与后端设计 §5.2 一致的口径：
 * - resume 覆盖 paused / standby / auto_stopped（修复 standby/auto_stopped 无恢复入口）；
 * - 重跑门槛覆盖 standby（修复待命版本门槛过期无法原地重跑的恢复死路）；
 * - 信号分页游标只在同版本有效，切版本回到第一页。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  activationBlocked,
  activationChecks,
  activeVersionsForDetail,
  adminPauseCallVersion,
  adminPauseImpact,
  adminPauseTarget,
  adminPauseVersionText,
  canActivateRule,
  canPauseRule,
  canPauseVersions,
  canRerunGate,
  canResumeRule,
  clampListOffset,
  currentVersionFallback,
  INITIAL_SIGNAL_PAGE,
  pauseOutcomeNotice,
  pausableVersions,
  pickVersionForDisplay,
  resolveSpecOnVersionChange,
  resumeDialogDescription,
  resumeDialogTitle,
  resumeHint,
  resumeOutcomeNotice,
  retireOutcomeNotice,
  shadowProgressText,
  signalOffsetForVersion,
  signalPageAt,
  switchDialogCopy,
} from "./strategy-rule-actions.ts";

test("canResumeRule：paused / standby / auto_stopped 可恢复，其余不可", () => {
  for (const status of ["paused", "standby", "auto_stopped"]) {
    assert.equal(canResumeRule(status), true, `${status} 应可恢复`);
  }
  for (const status of ["draft", "validated", "replay_checked", "shadow", "active", "retired"]) {
    assert.equal(canResumeRule(status), false, `${status} 不可恢复`);
  }
  assert.equal(canResumeRule(null), false);
  assert.equal(canResumeRule(undefined), false);
});

test("canPauseRule：active / standby 可暂停", () => {
  for (const status of ["active", "standby"]) {
    assert.equal(canPauseRule(status), true);
  }
  for (const status of ["draft", "validated", "replay_checked", "shadow", "paused", "auto_stopped", "retired"]) {
    assert.equal(canPauseRule(status), false);
  }
});

test("canRerunGate：含 standby，draft / active / retired 不可重跑", () => {
  for (const status of ["validated", "replay_checked", "shadow", "paused", "standby", "auto_stopped"]) {
    assert.equal(canRerunGate(status), true, `${status} 应可重跑门槛`);
  }
  for (const status of ["draft", "active", "retired"]) {
    assert.equal(canRerunGate(status), false, `${status} 不可重跑门槛`);
  }
  assert.equal(canRerunGate(null), false);
  assert.equal(canRerunGate("unknown"), false);
});

test("canActivateRule：仅 shadow 且门槛有效 + 影子达标", () => {
  assert.equal(canActivateRule("shadow", true, true), true);
  assert.equal(canActivateRule("shadow", false, true), false);
  assert.equal(canActivateRule("shadow", true, false), false);
  for (const status of ["draft", "validated", "replay_checked", "paused", "standby", "auto_stopped", "active", "retired"]) {
    assert.equal(canActivateRule(status, true, true), false);
  }
});

test("恢复相关文案按状态区分，不给无关状态出提示", () => {
  assert.match(resumeHint("paused") ?? "", /已暂停/);
  assert.match(resumeHint("standby") ?? "", /待命/);
  assert.match(resumeHint("auto_stopped") ?? "", /自动停用/);
  assert.equal(resumeHint("active"), null);
  assert.equal(resumeHint("draft"), null);

  assert.equal(resumeDialogTitle("paused"), "恢复运行");
  assert.equal(resumeDialogTitle("standby"), "恢复待命版本");
  assert.equal(resumeDialogTitle("auto_stopped"), "恢复自动停用版本");

  for (const status of ["paused", "standby", "auto_stopped"]) {
    assert.match(resumeDialogDescription(status), /门槛/);
  }
});

test("恢复结果提示以 fact.status 为准：active 显示运行，standby 显示待命，gap 如实附带", () => {
  const active = resumeOutcomeNotice(
    { status: "active", version: 3, standby: false },
    null,
  );
  assert.equal(active.tone, "success");
  assert.equal(active.text, "已恢复版本 v3 运行");
  assert.doesNotMatch(active.text, /待命/);

  const standby = resumeOutcomeNotice(
    { status: "standby", version: 2, standby: true },
    null,
  );
  assert.equal(standby.tone, "success");
  assert.match(standby.text, /已恢复版本 v2 到待命/);
  assert.match(standby.text, /同规则已有运行中版本/);
  assert.doesNotMatch(standby.text, /运行中$/);

  const withGap = resumeOutcomeNotice(
    { status: "active", version: 1, standby: false },
    "  撤单回执缺失：account.busy  ",
  );
  assert.equal(withGap.tone, "warning");
  assert.match(withGap.text, /已恢复版本 v1 运行/);
  assert.match(withGap.text, /后端提示：撤单回执缺失：account\.busy/);

  const standbyGap = resumeOutcomeNotice({ status: "standby", version: 4 }, "影子进度已重置");
  assert.equal(standbyGap.tone, "warning");
  assert.match(standbyGap.text, /到待命/);
  assert.match(standbyGap.text, /后端提示：影子进度已重置/);

  const unknown = resumeOutcomeNotice(null, null);
  assert.equal(unknown.tone, "success");
  assert.equal(unknown.text, "恢复请求已提交");
});

test("信号分页游标：切版本重置为 0，同版本保留偏移", () => {
  assert.equal(signalOffsetForVersion(INITIAL_SIGNAL_PAGE, 1), 0);
  const page = signalPageAt(1, 40);
  assert.equal(signalOffsetForVersion(page, 1), 40);
  assert.equal(signalOffsetForVersion(page, 2), 0);
  const v2 = signalPageAt(2, 20);
  assert.equal(signalOffsetForVersion(v2, 2), 20);
  assert.equal(signalOffsetForVersion(v2, 1), 0);
});

test("整条规则暂停：受影响版本含 active 与 standby，按版本号升序", () => {
  const versions = [
    { version: 3, status: "draft" },
    { version: 1, status: "standby" },
    { version: 2, status: "active" },
    { version: 4, status: "paused" },
    { version: 5, status: "auto_stopped" },
    { version: 6, status: "shadow" },
    { version: 7, status: "retired" },
  ];
  assert.deepEqual(pausableVersions(versions), [1, 2]);
  assert.equal(canPauseVersions(versions), true);
  assert.equal(canPauseVersions(versions.filter((v) => v.status === "paused")), false);
  assert.equal(canPauseVersions([]), false);
});

test("管理端紧急暂停目标只信 active_versions：v1 active + v2 draft 时定位 v1", () => {
  const target = adminPauseTarget({ active_versions: [1] });
  assert.deepEqual(target, { kind: "single", version: 1 });
  assert.equal(adminPauseCallVersion(target), 1);
  assert.equal(adminPauseVersionText(target), "v1");
  assert.match(adminPauseImpact(target), /运行中版本 v1/);
  assert.doesNotMatch(adminPauseImpact(target), /v2/);

  assert.deepEqual(adminPauseTarget({ active_versions: [] }), { kind: "none" });
  assert.equal(adminPauseCallVersion(adminPauseTarget({ active_versions: [] })), null);
  assert.equal(adminPauseVersionText(adminPauseTarget({ active_versions: [] })), "");
  assert.match(adminPauseImpact(adminPauseTarget({ active_versions: [] })), /没有运行中/);

  const multi = adminPauseTarget({ active_versions: [3, 1] });
  assert.deepEqual(multi, { kind: "multiple", versions: [1, 3] });
  assert.equal(adminPauseCallVersion(multi), 1);
  assert.equal(adminPauseVersionText(multi), "v1、v3");
  assert.equal(adminPauseCallVersion(adminPauseTarget(null)), null);
  assert.equal(adminPauseCallVersion(adminPauseTarget({ active_versions: [0, -1] })), null);
});

test("管理端详情 active 版本取自版本列表", () => {
  assert.deepEqual(
    activeVersionsForDetail([
      { version: 2, status: "draft" },
      { version: 1, status: "active" },
      { version: 3, status: "standby" },
    ]),
    [1],
  );
  assert.deepEqual(adminPauseTarget({ active_versions: activeVersionsForDetail([{ version: 2, status: "draft" }]) }), {
    kind: "none",
  });
});

test("详情版本展示：当前版本用完整 payload，历史版本只取摘要，不回落当前版本", () => {
  type DisplayVersion = { version: number; spec?: { full: boolean } };
  const detail: {
    current_version: number;
    version: DisplayVersion | null;
    versions: DisplayVersion[];
  } = {
    current_version: 2,
    version: { version: 2, spec: { full: true } },
    versions: [{ version: 1 }, { version: 2 }],
  };
  const current = pickVersionForDisplay(detail, 2);
  assert.deepEqual(current, { version: 2, spec: { full: true } });
  const historical = pickVersionForDisplay(detail, 1);
  assert.deepEqual(historical, { version: 1 });
  assert.equal(historical?.spec, undefined);
  assert.equal(pickVersionForDisplay(detail, 99), null);
  assert.equal(pickVersionForDisplay(null, 1), null);
});

test("历史版本不回退当前版本的 shadow/gate", () => {
  const fact = { gate_valid: true };
  assert.deepEqual(currentVersionFallback(2, 2, fact), fact);
  assert.equal(currentVersionFallback(1, 2, fact), null);
  assert.equal(currentVersionFallback(2, 2, null), null);
  assert.equal(currentVersionFallback(null, 2, fact), null);
});

test("危险操作结果通知：成功、部分缺回执、失败与 gap 都不谎报成功", () => {
  const ok = pauseOutcomeNotice(
    { paused_versions: [{ version: 1, status: "paused" }], cancelled_orders: { "1": 2 } },
    null,
    { targetVersions: [1], cancelRequested: true },
  );
  assert.equal(ok.tone, "success");
  assert.match(ok.text, /已暂停版本：v1/);
  assert.match(ok.text, /已撤未成交买单：2 笔/);

  const missing = pauseOutcomeNotice(
    { paused_versions: [{ version: 1, status: "paused" }, { version: 2, status: "paused" }], cancelled_orders: { "1": 1 } },
    null,
    { targetVersions: [1, 2], cancelRequested: true },
  );
  assert.equal(missing.tone, "warning");
  assert.match(missing.text, /未收到版本 v2 的撤单回执/);

  const failed = retireOutcomeNotice(
    { retired_versions: [{ version: 1, status: "retired" }], cancelled_orders: { "1": 0 }, cancel_failures: ["v1: 券商超时"] },
    "部分撤单失败",
    { targetVersions: [1] },
  );
  assert.equal(failed.tone, "warning");
  assert.match(failed.text, /撤单失败：v1: 券商超时/);
  assert.match(failed.text, /后端提示：部分撤单失败/);

  const silent = pauseOutcomeNotice(null, null, { targetVersions: [1], cancelRequested: false });
  assert.equal(silent.tone, "warning");
  assert.match(silent.text, /结果不完整/);
});

test("账户开关开启/关闭都要确认且文案区分后果", () => {
  const on = switchDialogCopy(true);
  assert.equal(on.title, "开启账户策略开关");
  assert.equal(on.confirmLabel, "确认开启");
  assert.equal(on.destructive, true);
  const off = switchDialogCopy(false);
  assert.equal(off.title, "关闭账户策略开关");
  assert.equal(off.confirmLabel, "确认关闭");
  assert.equal(off.destructive, false);
  assert.notEqual(on.description, off.description);
});

test("分页 offset 越界收回到最后一页", () => {
  assert.equal(clampListOffset(0, 45, 20), 0);
  assert.equal(clampListOffset(20, 45, 20), 20);
  assert.equal(clampListOffset(40, 45, 20), 40);
  assert.equal(clampListOffset(60, 45, 20), 40);
  assert.equal(clampListOffset(100, 45, 20), 40);
  assert.equal(clampListOffset(20, 0, 20), 0);
  assert.equal(clampListOffset(-5, 45, 20), 0);
});

test("激活前置条件清单：满足/拦截/未知三态与预算绑定", () => {
  const base = {
    status: "shadow",
    gateValid: true,
    qualified: true,
    health: { enabled: true, kill_switch: false },
    accountSwitchEnabled: false,
    budget: { status: "active", account_id: "acc-1" },
    budgetId: 9,
    accountId: "acc-1",
  };
  const okChecks = activationChecks(base);
  assert.equal(activationBlocked(okChecks), false);
  assert.ok(okChecks.every((c) => c.state === "ok"));

  const blocked = activationChecks({ ...base, health: { enabled: true, kill_switch: true } });
  assert.equal(activationBlocked(blocked), true);
  assert.equal(blocked.find((c) => c.key === "kill_switch")?.state, "blocked");

  const switchOn = activationChecks({ ...base, accountSwitchEnabled: true });
  assert.equal(switchOn.find((c) => c.key === "account_switch")?.state, "blocked");

  const noBudget = activationChecks({ ...base, budgetId: null, budget: null });
  assert.equal(noBudget.find((c) => c.key === "budget")?.state, "blocked");
  const mismatch = activationChecks({ ...base, budget: { status: "active", account_id: "other" } });
  assert.equal(mismatch.find((c) => c.key === "budget")?.state, "blocked");
  const inactive = activationChecks({ ...base, budget: { status: "paused", account_id: "acc-1" } });
  assert.equal(inactive.find((c) => c.key === "budget")?.state, "blocked");

  const unknown = activationChecks({ ...base, health: null, accountSwitchEnabled: null, budget: null });
  assert.equal(activationBlocked(unknown), false);
  assert.equal(unknown.find((c) => c.key === "feature")?.state, "unknown");
  assert.equal(unknown.find((c) => c.key === "account_switch")?.state, "unknown");
  assert.equal(unknown.find((c) => c.key === "budget")?.state, "unknown");
});

test("草稿编辑器：脏状态永不静默覆盖，切版本前未保存时保留用户文本", () => {
  const initial = { versionId: 5, specHash: "h1", text: "{bad", dirty: true };
  // 同版本同 hash 且 dirty：保持
  assert.deepEqual(
    resolveSpecOnVersionChange(initial, { versionId: 5, specHash: "h1", text: "{bad" }),
    initial,
  );
  // 同版本 hash 变化（服务端保存后回读）：dirty 时保留用户文本
  assert.deepEqual(
    resolveSpecOnVersionChange(initial, { versionId: 5, specHash: "h2", text: '{"ok":1}' }),
    initial,
  );
  // 换版本：dirty 时保留
  assert.deepEqual(
    resolveSpecOnVersionChange(initial, { versionId: 6, specHash: "h3", text: "{}" }),
    initial,
  );
  // 未脏：采用服务端（同版本保存 / 换版本）
  const clean = { versionId: 5, specHash: "h1", text: "{}", dirty: false };
  assert.deepEqual(resolveSpecOnVersionChange(clean, { versionId: 6, specHash: "h3", text: '{"x":1}' }), {
    versionId: 6,
    specHash: "h3",
    text: '{"x":1}',
    dirty: false,
  });
  // 空当前版本（loading）：保持
  assert.deepEqual(resolveSpecOnVersionChange(initial, { versionId: null, specHash: null, text: "" }), initial);
});

test("列表影子进度文案：缺数据给占位不造假", () => {
  assert.equal(shadowProgressText(null), "—");
  assert.equal(shadowProgressText(undefined), "—");
  assert.equal(
    shadowProgressText({ covered_seconds: 900, evaluations: 8, triggers: 1 }),
    "覆盖 900s · 评估 8 · 触发 1",
  );
});
