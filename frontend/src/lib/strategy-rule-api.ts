/**
 * 声明式盘中策略规则 API 薄封装（用户侧，走 `lib/api.ts` 的 JWT + 可选 X-Arena-Agent）。
 *
 * 对应 `backend/app/strategy/api/rule_routes.py` #1–#20；admin-v2 的紧急操作走
 * `lib/admin-api.ts`，不混用这两套凭证。
 */
import { apiGet, apiPost, apiPut } from "@/lib/api";
import type { ToolResult } from "@/lib/types";
import type {
  AccountSwitchListFact,
  CreateRuleFact,
  EnterShadowFact,
  PauseFact,
  ReplayGateFact,
  ReplayGateRunFact,
  ResumeFact,
  RetireFact,
  RuleStatsFact,
  SavedVersionFact,
  ShadowFact,
  SignalDetailFact,
  SignalListFact,
  StrategyHealthFact,
  StrategyRuleDetailFact,
  StrategyRuleListFact,
  StrategyRuleVersion,
} from "@/lib/strategy-rule-types";

type RuleList = ToolResult<StrategyRuleListFact>;
type RuleDetail = ToolResult<StrategyRuleDetailFact>;
type RuleVersionResult = ToolResult<SavedVersionFact>;
type ValidateResult = ToolResult<{ ok: boolean; errors: { code: string; path: string; message: string }[]; warnings?: string[]; spec_hash?: string; validate_report?: Record<string, unknown>; rule?: unknown; version?: StrategyRuleVersion }>;
type GateResult = ToolResult<ReplayGateFact>;
type GateRunResult = ToolResult<ReplayGateRunFact>;
type ShadowResult = ToolResult<ShadowFact>;
type SignalsResult = ToolResult<SignalListFact>;
type SignalDetailResult = ToolResult<SignalDetailFact>;
type StatsResult = ToolResult<RuleStatsFact>;
type HealthResult = ToolResult<StrategyHealthFact>;
type SwitchesResult = ToolResult<AccountSwitchListFact>;

function rulePath(ruleId: number, suffix = ""): string {
  return `/strategy/rules/${ruleId}${suffix}`;
}

function versionPath(ruleId: number, version: number, suffix = ""): string {
  return `/strategy/rules/${ruleId}/versions/${version}${suffix}`;
}

export function listStrategyRules(params?: {
  account_id?: string;
  status?: string;
  limit?: number;
  offset?: number;
}): Promise<RuleList> {
  return apiGet<RuleList>("/strategy/rules", params);
}

export function getStrategyRule(ruleId: number): Promise<RuleDetail> {
  return apiGet<RuleDetail>(rulePath(ruleId));
}

export function createStrategyRule(body: {
  account_id: string;
  name: string;
  rule_key?: string;
  agent_id?: string;
  spec?: Record<string, unknown> | null;
}): Promise<ToolResult<CreateRuleFact>> {
  return apiPost<ToolResult<CreateRuleFact>>("/strategy/rules", body);
}

export function saveStrategyRuleDraft(
  ruleId: number,
  version: number,
  spec: Record<string, unknown> | null,
): Promise<RuleVersionResult & { fact: SavedVersionFact | null; gap: string | null }> {
  return apiPut<RuleVersionResult>(versionPath(ruleId, version), { spec });
}

export function validateStrategyRule(
  ruleId: number,
  version: number,
): Promise<ValidateResult> {
  return apiPost<ValidateResult>(versionPath(ruleId, version, "/validate"));
}

export function createStrategyRuleVersion(
  ruleId: number,
  copyFromVersion?: number,
): Promise<RuleVersionResult> {
  return apiPost<RuleVersionResult>(rulePath(ruleId, "/versions"), {
    copy_from_version: copyFromVersion ?? null,
  });
}

export function runStrategyReplayGate(
  ruleId: number,
  version: number,
  body?: { start_date?: string; end_date?: string },
): Promise<GateRunResult> {
  return apiPost<GateRunResult>(versionPath(ruleId, version, "/replay-gate"), body ?? {});
}

export function getStrategyReplayGate(
  ruleId: number,
  version: number,
): Promise<GateResult> {
  return apiGet<GateResult>(versionPath(ruleId, version, "/replay-gate"));
}

export function enterStrategyShadow(
  ruleId: number,
  version: number,
): Promise<ToolResult<EnterShadowFact>> {
  return apiPost<ToolResult<EnterShadowFact>>(versionPath(ruleId, version, "/shadow"));
}

export function getStrategyShadow(
  ruleId: number,
  version: number,
): Promise<ShadowResult> {
  return apiGet<ShadowResult>(versionPath(ruleId, version, "/shadow"));
}

export function activateStrategyRule(
  ruleId: number,
  version: number,
): Promise<ToolResult<Record<string, unknown>>> {
  return apiPost<ToolResult<Record<string, unknown>>>(versionPath(ruleId, version, "/activate"));
}

export function pauseStrategyRule(
  ruleId: number,
  version: number,
  body: { cancel_open_buys: boolean; reason: string },
): Promise<ToolResult<PauseFact>> {
  return apiPost<ToolResult<PauseFact>>(versionPath(ruleId, version, "/pause"), body);
}

export function resumeStrategyRule(
  ruleId: number,
  version: number,
  body?: { reason?: string },
): Promise<ToolResult<ResumeFact>> {
  return apiPost<ToolResult<ResumeFact>>(versionPath(ruleId, version, "/resume"), body ?? {});
}

export function retireStrategyRule(
  ruleId: number,
  body: { version?: number | null; confirm: boolean; reason?: string },
): Promise<ToolResult<RetireFact>> {
  return apiPost<ToolResult<RetireFact>>(rulePath(ruleId, "/retire"), body);
}

export function listStrategyRuleSignals(
  ruleId: number,
  version: number,
  params?: {
    status?: string;
    mode?: string;
    code?: string;
    trade_date?: string;
    limit?: number;
    offset?: number;
  },
): Promise<SignalsResult> {
  return apiGet<SignalsResult>(versionPath(ruleId, version, "/signals"), params);
}

export function getStrategyRuleSignal(
  ruleId: number,
  version: number,
  signalId: number,
): Promise<SignalDetailResult> {
  return apiGet<SignalDetailResult>(versionPath(ruleId, version, `/signals/${signalId}`));
}

export function getStrategyRuleStats(
  ruleId: number,
  version: number,
  params?: { start_date?: string; end_date?: string },
): Promise<StatsResult> {
  return apiGet<StatsResult>(versionPath(ruleId, version, "/stats"), params);
}

export function getStrategyHealth(): Promise<HealthResult> {
  return apiGet<HealthResult>("/strategy/strategy-health");
}

export function listStrategyAccountSwitches(): Promise<SwitchesResult> {
  return apiGet<SwitchesResult>("/strategy/account-switches");
}

export function setStrategyAccountSwitch(
  accountId: string,
  body: { enabled: boolean; reason?: string },
): Promise<ToolResult<Record<string, unknown>>> {
  return apiPut<ToolResult<Record<string, unknown>>>(
    `/strategy/account-switches/${accountId}`,
    body,
  );
}

/** 列表/详情统一错误文案（含 422 校验错误汇总）。 */
export function strategyRuleErrorMessage(error: unknown): string {
  if (error instanceof Error && error.message) return error.message;
  return "请求失败，请稍后重试";
}
