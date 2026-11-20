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
