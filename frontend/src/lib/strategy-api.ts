/**
 * 用户侧 strategy API：角色 / 打法。
 *
 * 走 `lib/api.ts`（自动带 JWT 与 `X-Arena-Agent`），**不走 `admin-api.ts`**。
 * 角色归属由后端按当前用户落库（同一用户所有 agent 共用）；请求体绝不带
 * `source` / `agent_id`。打法必须挂在自己名下的 agent，用户 JWT 无选中 agent
 * 时需显式传 `agent_id`。
 */
import { apiDelete, apiGet, apiPost, apiPut } from "@/lib/api";
import type {
  StrategyAiPlaybookDraft,
  StrategyAiRoleDraft,
  StrategyListFact,
  StrategyPlaybook,
  StrategyPlaybookCreateBody,
  StrategyPlaybookSummary,
  StrategyPlaybookUpdateBody,
  StrategyPlaybookVersionsFact,
  StrategyRole,
  StrategyRoleCreateBody,
  StrategyRoleUpdateBody,
} from "@/lib/strategy-types";
import type { ToolResult } from "@/lib/types";

type RoleList = ToolResult<StrategyListFact<StrategyRole>>;
type PlaybookList = ToolResult<StrategyListFact<StrategyPlaybookSummary>>;
type RoleFact = ToolResult<{ role: StrategyRole; warnings: string[] }>;
type PlaybookFact = ToolResult<{ playbook: StrategyPlaybook }>;

export function listRoles(params?: {
  status?: string;
  source?: string;
}): Promise<RoleList> {
  return apiGet<RoleList>("/strategy/roles", params);
}

export function getRole(name: string): Promise<RoleFact> {
  return apiGet<RoleFact>(`/strategy/roles/${encodeURIComponent(name)}`);
}

export function createRole(body: StrategyRoleCreateBody): Promise<RoleFact> {
  return apiPost<RoleFact>("/strategy/roles", body);
}

export function updateRole(
  name: string,
  body: StrategyRoleUpdateBody
): Promise<RoleFact> {
  return apiPut<RoleFact>(`/strategy/roles/${encodeURIComponent(name)}`, body);
}

export function deleteRole(name: string): Promise<ToolResult<{ deleted: string }>> {
  return apiDelete<ToolResult<{ deleted: string }>>(
    `/strategy/roles/${encodeURIComponent(name)}`
  );
}

/** 分享 / 撤回自己的角色（预设角色后端回 422 `strategy.share.not_private`）。 */
export function setRoleShared(
  name: string,
  shared: boolean
): Promise<ToolResult<{ role: StrategyRole; changed: boolean }>> {
  return apiPut<ToolResult<{ role: StrategyRole; changed: boolean }>>(
    `/strategy/roles/${encodeURIComponent(name)}/share`,
    { shared }
  );
}

/** 让模型把一句需求扩成完整角色草稿；不落库，用户确认后再 createRole。 */
export function aiDraftRole(prompt: string): Promise<ToolResult<StrategyAiRoleDraft>> {
  return apiPost<ToolResult<StrategyAiRoleDraft>>("/strategy/roles/ai-draft", {
    prompt,
  });
}

/** 让模型把一句需求扩成打法草稿（规则进 template）；不落库。 */
export function aiDraftPlaybook(
  prompt: string
): Promise<ToolResult<StrategyAiPlaybookDraft>> {
  return apiPost<ToolResult<StrategyAiPlaybookDraft>>(
    "/strategy/playbooks/ai-draft",
    { prompt }
  );
}

export function listPlaybooks(params?: {
  status?: string;
  source?: string;
}): Promise<PlaybookList> {
  return apiGet<PlaybookList>("/strategy/playbooks", params);
}

export function getPlaybook(key: string): Promise<PlaybookFact> {
  return apiGet<PlaybookFact>(`/strategy/playbooks/${encodeURIComponent(key)}`);
}

export function createPlaybook(
  body: StrategyPlaybookCreateBody
): Promise<PlaybookFact> {
  return apiPost<PlaybookFact>("/strategy/playbooks", body);
}

export function updatePlaybook(
  key: string,
  body: StrategyPlaybookUpdateBody
): Promise<PlaybookFact> {
  return apiPut<PlaybookFact>(
    `/strategy/playbooks/${encodeURIComponent(key)}`,
    body
  );
}

export function setPlaybookShared(
  key: string,
  shared: boolean
): Promise<ToolResult<{ playbook: StrategyPlaybook; changed: boolean }>> {
  return apiPut<ToolResult<{ playbook: StrategyPlaybook; changed: boolean }>>(
    `/strategy/playbooks/${encodeURIComponent(key)}/share`,
    { shared }
  );
}

export function listPlaybookVersions(
  key: string
): Promise<ToolResult<StrategyPlaybookVersionsFact>> {
  return apiGet<ToolResult<StrategyPlaybookVersionsFact>>(
    `/strategy/playbooks/${encodeURIComponent(key)}/versions`
  );
}

export function deletePlaybook(
  key: string
): Promise<ToolResult<{ deleted: string }>> {
  return apiDelete<ToolResult<{ deleted: string }>>(
    `/strategy/playbooks/${encodeURIComponent(key)}`
  );
}
