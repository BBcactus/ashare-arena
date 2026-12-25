/**
 * 策略规则详情页的纯逻辑：状态 → 可用操作/文案、信号分页状态。
 *
 * 与后端口径一一对应（`docs/design/intraday-strategy-execution.md` §5.2）：
 * - resume（#15）：`paused / standby / auto_stopped → active`，但同规则已有其它 active
 *   版本时本版本回 `standby`（结果提示以响应 `fact.status` 为准）；
 * - pause（#14）：`active / standby → paused`；
 * - 重跑门槛（#9）：`validated / replay_checked / shadow / paused / standby / auto_stopped`
 *   （standby 原地重跑保持原状态，只更新 replay_gate_id）；
 * - activate（#13）：仅 `shadow` 且门槛有效 + 影子达标。
 *
 * 抽成纯函数是为了能用 `node --test` 锁住口径，避免页面条件与后端状态机漂移。
 */

export type RuleActionStatus = string | null | undefined;

/** 可恢复（resume）的状态：暂停 / 待命（被新版本降级）/ 自动停用。 */
const RESUMEABLE_STATUSES: ReadonlySet<string> = new Set([
  "paused",
  "standby",
  "auto_stopped",
]);

/** 可暂停（pause）的状态：运行中 / 待命。 */
const PAUSEABLE_STATUSES: ReadonlySet<string> = new Set(["active", "standby"]);

/** 可重跑回放门槛（#9）的状态；standby 必须在内，否则门槛过期的待命版本无法恢复。 */
const GATE_RERUN_STATUSES: ReadonlySet<string> = new Set([
  "validated",
  "replay_checked",
  "shadow",
  "paused",
  "standby",
  "auto_stopped",
]);

export function canResumeRule(status: RuleActionStatus): boolean {
  return typeof status === "string" && RESUMEABLE_STATUSES.has(status);
}

export function canPauseRule(status: RuleActionStatus): boolean {
  return typeof status === "string" && PAUSEABLE_STATUSES.has(status);
}

export function canRerunGate(status: RuleActionStatus): boolean {
  return typeof status === "string" && GATE_RERUN_STATUSES.has(status);
}

export function canActivateRule(
  status: RuleActionStatus,
  gateValid: boolean,
  qualified: boolean,
): boolean {
  return status === "shadow" && gateValid && qualified;
}

/** 危险区「恢复运行」按钮旁的一句话说明（按状态说清恢复后的效果/前提）。 */
export function resumeHint(status: RuleActionStatus): string | null {
  if (status === "paused") {
    return "已暂停：恢复后重新开始发单，需门槛仍有效且预算/总闸允许。";
  }
  if (status === "standby") {
    return "待命（被同规则新版本让位）：恢复时若已有其它运行中版本仍回待命；门槛过期可先重跑门槛。";
  }
  if (status === "auto_stopped") {
    return "自动停用：停用原因未消除时恢复后会再次被自动停用；门槛过期可先重跑门槛。";
  }
  return null;
}

export function resumeDialogTitle(status: RuleActionStatus): string {
  if (status === "standby") return "恢复待命版本";
  if (status === "auto_stopped") return "恢复自动停用版本";
  return "恢复运行";
}

export function resumeDialogDescription(status: RuleActionStatus): string {
  if (status === "standby") {
    return "恢复需门槛仍有效（过期可先在门槛 tab 重跑）且预算/总闸允许；同规则已有其它运行中版本时本版本回待命。";
  }
  if (status === "auto_stopped") {
    return "自动停用版本恢复需门槛仍有效（过期可先在门槛 tab 重跑）且预算/总闸允许，否则服务端会拒绝。";
  }
  return "恢复需门槛仍在有效期内且预算/总闸允许，否则服务端会拒绝。";
}

export interface SignalPageState {
  versionNo: number;
  offset: number;
}

export const INITIAL_SIGNAL_PAGE: SignalPageState = { versionNo: -1, offset: 0 };

/**
 * 信号分页游标：只对建立它的版本有效；切换版本后自动回到第一页，
 * 避免新版本信号更少时停在空页。
 */
export function signalOffsetForVersion(
  state: SignalPageState,
  versionNo: number,
): number {
  return state.versionNo === versionNo ? state.offset : 0;
}

export function signalPageAt(versionNo: number, offset: number): SignalPageState {
  return { versionNo, offset };
}

// ---------------------------------------------------------------------------
// 列表/管理端/详情页复核修复（PR #474 二轮评审）的纯逻辑口径
// ---------------------------------------------------------------------------

export interface VersionLike {
  version: number;
  status: string;
}

/** 整条规则暂停会影响到的版本：active / standby（后端 pause 按规则维度生效）。 */
export function pausableVersions(versions: readonly VersionLike[]): number[] {
  return versions
    .filter((v) => v.status === "active" || v.status === "standby")
    .map((v) => v.version)
    .sort((a, b) => a - b);
}

export function canPauseVersions(versions: readonly VersionLike[]): boolean {
  return pausableVersions(versions).length > 0;
}

export type AdminPauseTarget =
  | { kind: "none" }
  | { kind: "single"; version: number }
  | { kind: "multiple"; versions: number[] };

/**
 * 管理端紧急暂停必须定位真实 active 版本：只信 `active_versions`（来自版本表），
 * 不信规则行上可能滞后的 `status` 镜像；没有 active 版本时明确 none。
 */
export function adminPauseTarget(
  rule: { active_versions?: readonly number[] | null } | null | undefined,
): AdminPauseTarget {
  const active = [...(rule?.active_versions ?? [])]
    .filter((n) => Number.isInteger(n) && n > 0)
    .sort((a, b) => a - b);
  if (active.length === 0) return { kind: "none" };
  if (active.length === 1) return { kind: "single", version: active[0] as number };
  return { kind: "multiple", versions: active };
}

export function adminPauseCallVersion(target: AdminPauseTarget): number | null {
  if (target.kind === "single") return target.version;
  if (target.kind === "multiple") return target.versions[0] ?? null;
  return null;
}

export function adminPauseVersionText(target: AdminPauseTarget): string {
  if (target.kind === "single") return `v${target.version}`;
  if (target.kind === "multiple") return target.versions.map((v) => `v${v}`).join("、");
  return "";
}

export function adminPauseImpact(target: AdminPauseTarget): string {
  if (target.kind === "none") {
    return "当前没有运行中（active）的版本，无法紧急暂停；待命版本请在用户端暂停，或确认规则是否已暂停/自动停用。";
  }
  return `将暂停运行中版本 ${adminPauseVersionText(target)}（暂停按整条规则生效：同规则 active/standby 版本一并暂停）并撤销其未成交策略买单；已成交持仓保留，恢复需在用户端或 agent 侧重跑门槛后 resume。`;
}

/** 详情抽屉用：从版本列表里取真实 active 版本号。 */
export function activeVersionsForDetail(versions: readonly VersionLike[]): number[] {
  return versions
    .filter((v) => v.status === "active")
    .map((v) => v.version)
    .sort((a, b) => a - b);
}

export interface VersionDetailLike {
  version: number;
}

/**
 * 详情展示的版本：当前版本用完整 `detail.version`（含 spec），其它版本用 `versions` 摘要；
 * 不再回落到 `detail.version` 造成「历史版本显示当前版本的 spec」。
 */
export function pickVersionForDisplay<T extends VersionDetailLike>(
  detail:
    | {
        version: T | null;
        versions: readonly T[];
        current_version: number;
      }
    | null
    | undefined,
  selected: number | null | undefined,
): T | null {
  if (!detail) return null;
  const wanted = selected ?? detail.current_version;
  if (wanted === detail.current_version && detail.version) return detail.version;
  return detail.versions.find((v) => v.version === wanted) ?? null;
}

/**
 * 详情接口只在顶层 `replay_gate` / `shadow` 返回当前版本的快照；
 * 历史版本不得回退使用这两项，避免串版本。仅当选中版本 == 当前版本时才允许兜底。
 */
export function currentVersionFallback<T>(
  selectedVersion: number | null | undefined,
  currentVersion: number | null | undefined,
  fact: T | null | undefined,
): T | null {
  if (selectedVersion == null || currentVersion == null) return null;
  return selectedVersion === currentVersion ? (fact ?? null) : null;
}

export interface ControlOutcomeFact {
  cancelled_orders?: Record<string, number> | null;
  cancel_failures?: readonly string[] | null;
  paused_versions?: readonly VersionLike[] | null;
  retired_versions?: readonly VersionLike[] | null;
}

export interface ControlOutcomeNotice {
  tone: "success" | "warning";
  text: string;
}

function summarizeOutcome(
  fact: ControlOutcomeFact | null | undefined,
  gap: string | null | undefined,
  opts: {
    kind: "pause" | "retire";
    targetVersions: readonly number[];
    cancelRequested: boolean;
  },
): ControlOutcomeNotice {
  const lines: string[] = [];
  const targeted = [...new Set(opts.targetVersions)].sort((a, b) => a - b);
  if (opts.kind === "pause") {
    const paused = (fact?.paused_versions ?? [])
      .map((v) => v.version)
      .sort((a, b) => a - b);
    if (paused.length > 0) lines.push(`已暂停版本：${paused.map((v) => `v${v}`).join("、")}`);
  } else {
    const retired = (fact?.retired_versions ?? [])
      .map((v) => v.version)
      .sort((a, b) => a - b);
    if (retired.length > 0) lines.push(`已退役版本：${retired.map((v) => `v${v}`).join("、")}`);
  }
  const cancelled = fact?.cancelled_orders ?? {};
  const failures = (fact?.cancel_failures ?? []).filter((f) => Boolean(f && f.trim()));
  const missing =
    opts.cancelRequested || opts.kind === "retire"
      ? targeted.filter((v) => !(String(v) in cancelled))
      : [];
  if (opts.cancelRequested || opts.kind === "retire") {
    const total = Object.values(cancelled).reduce(
      (sum, n) => sum + (Number.isFinite(n) ? n : 0),
      0,
    );
    lines.push(`已撤未成交买单：${total} 笔`);
    if (missing.length > 0) {
      lines.push(`未收到版本 ${missing.map((v) => `v${v}`).join("、")} 的撤单回执`);
    }
  }
  if (failures.length > 0) lines.push(`撤单失败：${failures.join("；")}`);
  if (gap && gap.trim()) lines.push(`后端提示：${gap.trim()}`);
  const warning =
    failures.length > 0 ||
    Boolean(gap && gap.trim()) ||
    missing.length > 0 ||
    (opts.kind === "pause" &&
      opts.targetVersions.length > 0 &&
      (fact?.paused_versions ?? []).length === 0);
  return {
    tone: warning ? "warning" : "success",
    text: lines.join("；") || (warning ? "操作已提交，但结果不完整" : "操作已提交"),
  };
}

export function pauseOutcomeNotice(
  fact: ControlOutcomeFact | null | undefined,
  gap: string | null | undefined,
  opts: { targetVersions: readonly number[]; cancelRequested: boolean },
): ControlOutcomeNotice {
  return summarizeOutcome(fact, gap, { kind: "pause", ...opts });
}

export function retireOutcomeNotice(
  fact: ControlOutcomeFact | null | undefined,
  gap: string | null | undefined,
  opts: { targetVersions: readonly number[] },
): ControlOutcomeNotice {
  return summarizeOutcome(fact, gap, {
    kind: "retire",
    targetVersions: opts.targetVersions,
    cancelRequested: true,
  });
}

export interface ResumeOutcomeFact {
  status?: string | null;
  version?: number | null;
  standby?: boolean | null;
}

/**
 * 恢复（#15）结果提示：以响应 `fact.status` 为准。
 * 同规则已有其它 `active` 版本时后端把本版本留在 `standby`（`standby=true`），
 * 不能一律提示「运行中」；`gap` 非空时如实附带并降为 warning。
 */
export function resumeOutcomeNotice(
  fact: ResumeOutcomeFact | null | undefined,
  gap: string | null | undefined,
): ControlOutcomeNotice {
  const status = typeof fact?.status === "string" ? fact.status : "";
  const version = typeof fact?.version === "number" ? `v${fact.version}` : null;
  const lines: string[] = [];
  if (status === "active") {
    lines.push(version ? `已恢复版本 ${version} 运行` : "已恢复运行");
  } else if (status === "standby") {
    lines.push(
      version
        ? `已恢复版本 ${version} 到待命（同规则已有运行中版本）`
        : "已恢复到待命（同规则已有运行中版本）",
    );
  } else if (status) {
    lines.push(version ? `恢复请求已提交，版本 ${version} 当前状态：${status}` : `恢复请求已提交，当前状态：${status}`);
  } else {
    lines.push("恢复请求已提交");
  }
  const trimmedGap = typeof gap === "string" ? gap.trim() : "";
  if (trimmedGap) lines.push(`后端提示：${trimmedGap}`);
  return { tone: trimmedGap ? "warning" : "success", text: lines.join("；") };
}

export interface SwitchDialogCopy {
  title: string;
  description: string;
  confirmLabel: string;
  destructive: boolean;
}

/** 账户策略开关开启（拦截）与关闭（放行）都要二次确认，文案说明各自后果。 */
export function switchDialogCopy(enabled: boolean): SwitchDialogCopy {
  if (enabled) {
    return {
      title: "开启账户策略开关",
      description: "开启后该账户所有策略规则停止发新单（暂停状态），并撤销未成交的策略买单。",
      confirmLabel: "确认开启",
      destructive: true,
    };
  }
  return {
    title: "关闭账户策略开关",
    description: "关闭后该账户的策略规则可恢复发单，仍需规则处于运行中且其它总闸放行。",
    confirmLabel: "确认关闭",
    destructive: false,
  };
}

/** 分页 offset 越界时收回到最后一页，避免停在没有数据的空页。 */
export function clampListOffset(offset: number, total: number, pageSize: number): number {
  if (!Number.isFinite(offset) || offset <= 0 || pageSize <= 0 || total <= 0) return 0;
  if (offset < total) return offset;
  const lastPage = Math.max(0, Math.ceil(total / pageSize) - 1);
  return lastPage * pageSize;
}

export interface ActivationCheck {
  key: string;
  label: string;
  state: "ok" | "blocked" | "unknown";
  detail: string;
}

/**
 * 激活（#13）前置条件清单（只读可见）：影子状态 + 门槛 + 影子达标 + 功能开 + 未熔断 +
 * 账户开关未拦 + 试验预算 active 且绑定一致。后端仍会重新校验总闸与预算。
 */
export function activationChecks(input: {
  status: RuleActionStatus;
  gateValid: boolean;
  qualified: boolean;
  health: { enabled: boolean; kill_switch: boolean } | null | undefined;
  accountSwitchEnabled: boolean | null | undefined;
  budget: { status: string; account_id: string } | null | undefined;
  budgetId: number | null | undefined;
  accountId: string;
}): ActivationCheck[] {
  const checks: ActivationCheck[] = [];
  checks.push({
    key: "shadow",
    label: "版本处于影子观察",
    state: input.status === "shadow" ? "ok" : "blocked",
    detail: input.status === "shadow" ? "当前为 shadow" : `当前状态为 ${input.status ?? "未知"}`,
  });
  checks.push({
    key: "gate",
    label: "回放门槛有效",
    state: input.gateValid ? "ok" : "blocked",
    detail: input.gateValid ? "门槛在有效期内" : "门槛无效或已过期（可先在门槛 tab 重跑）",
  });
  checks.push({
    key: "shadow_qualified",
    label: "影子观察达标",
    state: input.qualified ? "ok" : "blocked",
    detail: input.qualified ? "覆盖与评估达标" : "覆盖/评估未达标",
  });
  if (!input.health) {
    checks.push({
      key: "feature",
      label: "策略执行功能开启",
      state: "unknown",
      detail: "健康状态未取到",
    });
    checks.push({
      key: "kill_switch",
      label: "Kill Switch 未熔断",
      state: "unknown",
      detail: "健康状态未取到",
    });
  } else {
    checks.push({
      key: "feature",
      label: "策略执行功能开启",
      state: input.health.enabled ? "ok" : "blocked",
      detail: input.health.enabled ? "功能已启用" : "策略执行功能未开启",
    });
    checks.push({
      key: "kill_switch",
      label: "Kill Switch 未熔断",
      state: input.health.kill_switch ? "blocked" : "ok",
      detail: input.health.kill_switch ? "Kill Switch 已熔断" : "未熔断",
    });
  }
  if (input.accountSwitchEnabled == null) {
    checks.push({
      key: "account_switch",
      label: "账户策略开关未拦截",
      state: "unknown",
      detail: "账户开关状态未取到",
    });
  } else if (input.accountSwitchEnabled) {
    checks.push({
      key: "account_switch",
      label: "账户策略开关未拦截",
      state: "blocked",
      detail: "账户策略开关已开启（暂停该账户策略交易）",
    });
  } else {
    checks.push({
      key: "account_switch",
      label: "账户策略开关未拦截",
      state: "ok",
      detail: "账户开关未开启",
    });
  }
  if (input.budgetId == null) {
    checks.push({
      key: "budget",
      label: "试验预算 active 且绑定一致",
      state: "blocked",
      detail: "未绑定试验预算",
    });
  } else if (!input.budget) {
    checks.push({
      key: "budget",
      label: "试验预算 active 且绑定一致",
      state: "unknown",
      detail: "试验预算状态未取到",
    });
  } else if (input.budget.account_id !== input.accountId) {
    checks.push({
      key: "budget",
      label: "试验预算 active 且绑定一致",
      state: "blocked",
      detail: "绑定预算与规则账户不一致",
    });
  } else if (input.budget.status !== "active") {
    checks.push({
      key: "budget",
      label: "试验预算 active 且绑定一致",
      state: "blocked",
      detail: `预算状态为 ${input.budget.status}，需 active`,
    });
  } else {
    checks.push({
      key: "budget",
      label: "试验预算 active 且绑定一致",
      state: "ok",
      detail: "预算 active",
    });
  }
  return checks;
}

export function activationBlocked(checks: readonly ActivationCheck[]): boolean {
  return checks.some((c) => c.state === "blocked");
}

export interface SpecEditorState {
  versionId: number | null;
  specHash: string | null;
  text: string;
  dirty: boolean;
}

export interface IncomingSpec {
  versionId: number | null;
  specHash: string | null;
  text: string;
}

/**
 * 草稿编辑器同步规则（防止静默覆盖用户未保存修改）：
 * - 同版本同 spec_hash：保持现状；
 * - 同版本 spec_hash 变化（服务端保存/他人修改）：dirty 时保留用户文本，否则采用服务端文本；
 * - 换版本：dirty 时保留（调用方须先拦截切换或让用户确认），否则采用新版本文本。
 */
export function resolveSpecOnVersionChange(
  state: SpecEditorState,
  incoming: IncomingSpec,
): SpecEditorState {
  if (incoming.versionId == null) return state;
  if (state.versionId === incoming.versionId && state.specHash === incoming.specHash) {
    return state;
  }
  if (state.dirty) return state;
  return {
    versionId: incoming.versionId,
    specHash: incoming.specHash,
    text: incoming.text,
    dirty: false,
  };
}

export function shadowProgressText(
  progress:
    | {
        covered_seconds: number;
        evaluations: number;
        triggers: number;
      }
    | null
    | undefined,
): string {
  if (!progress) return "—";
  return `覆盖 ${progress.covered_seconds}s · 评估 ${progress.evaluations} · 触发 ${progress.triggers}`;
}
