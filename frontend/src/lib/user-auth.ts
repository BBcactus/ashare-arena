/**
 * 用户登录态 API 层：JWT + 当前选中的 agent。
 *
 * 身份模型是 **user 1─n agent**：登录后 `/agent/*`、`/chat/*`、`/watchlist` 都带
 * `X-Arena-Agent: <选中的 agent_id>`，后端按归属校验，选到别人的直接 404。
 * 存储部分在 `lib/auth-storage.ts`（给 api.ts 复用，避免循环依赖）。
 */
import { apiGet, apiPost } from "@/lib/api";

export { currentAgentId, currentToken, useAuthStore } from "@/lib/auth-storage";

export interface UserMe {
  id: number;
  principal_id: number;
  username: string;
  display_name: string;
  status: string;
  last_login_at: string | null;
  created_at: string | null;
  agent_count?: number;
}

export interface MyAgentMandate {
  capital: number;
  max_position_pct: number;
  max_gross_pct: number;
  max_daily_loss_pct: number;
  max_trades_per_day: number;
}

export interface MyAgent {
  agent_id: number;
  principal_id: number;
  name: string;
  role: string;
  status: string;
  auto_level: string;
  owner_user_id: number | null;
  mandate: MyAgentMandate;
  /** 在线状态来自 listener 心跳（30s 一次，90s 无心跳算离线） */
  online?: boolean;
  last_seen_at?: string | null;
}

export interface LoginResult {
  access_token: string;
  token_type: string;
  expires_at: string;
  user: UserMe;
}

export function loginUser(username: string, password: string) {
  return apiPost<LoginResult>("/auth/login", { username, password });
}

export function registerUser(
  username: string,
  password: string,
  displayName = ""
) {
  return apiPost<UserMe>("/auth/register", {
    username,
    password,
    display_name: displayName,
  });
}

export function fetchMe() {
  return apiGet<UserMe>("/auth/me");
}

export function fetchMyAgents() {
  return apiGet<{ items: MyAgent[]; count: number }>("/my/agents");
}

export function createMyAgent(input: {
  name: string;
  role?: string;
  capital?: number;
}) {
  return apiPost<MyAgent>("/my/agents", input);
}

// -- 接入配置（切片 Q） -------------------------------------------------------

export interface ConnectAgent {
  agent_id: number;
  name: string;
  role: string;
  status: string;
  memory_namespace: string;
}

export interface ConnectInfo {
  base_url: string;
  agent: ConnectAgent;
  urls: { install_md: string; skill_md: string; stream: string };
  mcp_config: Record<string, unknown>;
  onboarding_prompt: string;
}

export interface PairingCodeResult {
  code: string;
  agent_id: number;
  expires_at: string;
  exchange_url: string;
  onboarding_prompt: string;
  mcp_config: Record<string, unknown>;
  note: string;
}

export interface IssuedKey {
  apikey: string;
  key_id: number;
  agent_id: number;
  expires_at: string | null;
  note: string;
}

export interface ApiKeyItem {
  key_id: number;
  name: string;
  status: string;
  created_at: string | null;
  expires_at: string | null;
  last_used_at: string | null;
}

export function fetchConnect(agentId: number) {
  return apiGet<ConnectInfo>(`/my/agents/${agentId}/connect`);
}

export function issuePairingCode(agentId: number, ttlHours = 24) {
  return apiPost<PairingCodeResult>(`/my/agents/${agentId}/pairing-code`, {
    ttl_hours: ttlHours,
  });
}

export function issueMyKey(agentId: number, name = "default") {
  return apiPost<IssuedKey>(`/my/agents/${agentId}/apikeys`, { name });
}

export function fetchMyKeys(agentId: number) {
  return apiGet<{ items: ApiKeyItem[]; count: number }>(
    `/my/agents/${agentId}/apikeys`
  );
}

export function revokeMyKey(keyId: number) {
  return apiPost<{ key_id: number; status: string }>(
    `/my/apikeys/${keyId}/revoke`
  );
}
