/**
 * 用户侧 strategy API：角色 / 打法。
 *
 * 走 `lib/api.ts`（自动带 JWT 与 `X-Arena-Agent`），**不走 `admin-api.ts`**。
 * 请求体里绝不带 `source` / `agent_id`：后端按当前 agent 凭证把新建条目固定成
 * 私有（`source=agent`），前端传了反而可能落到公共可见。
 */
import { apiDelete, apiGet, apiPost, apiPut } from "@/lib/api";
import type {
  StrategyListFact,
  StrategyPlaybook,
  StrategyPlaybookCreateBody,
  StrategyPlaybookSummary,
  StrategyPlaybookUpdateBody,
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

export function deletePlaybook(
  key: string
): Promise<ToolResult<{ deleted: string }>> {
  return apiDelete<ToolResult<{ deleted: string }>>(
    `/strategy/playbooks/${encodeURIComponent(key)}`
  );
}
