/**
 * strategy 域的用户侧类型（后端 `app/strategy/api/routes.py`）。
 *
 * 与 `admin-api.ts` 里的同名类型是两套视图：管理员能指定 `source` / `agent_id`，
 * 用户侧**一律不传**——后端按当前 agent 凭证固定归属（`X-Arena-Agent`，见 `lib/api.ts`）。
 */

export type StrategySource = "preset" | "user" | "agent";
export type StrategyStatus = "active" | "draft";

/** 长文本说明的固定 5 区块（后端 `BRIEF_SECTIONS`）；空串视同未填。 */
export interface StrategyBrief {
  persona?: string;
  buy_logic?: string;
  sell_logic?: string;
  risk_discipline?: string;
  notes?: string;
}

/** 角色 mandate：比例都是 0–1（0.2 = 20%），由交易风控执行。 */
export interface StrategyMandate {
  max_position_pct: number;
  max_gross_pct: number;
  max_daily_loss_pct: number;
  max_trades_per_day: number;
}

export interface StrategyRole {
  id: number | null;
  name: string;
  mandate: StrategyMandate;
  allowed_playbooks: string[];
  forbidden: string[];
  tags: string[];
  style: string | null;
  horizon: string | null;
  brief: StrategyBrief | null;
  source: StrategySource;
  agent_id: number | null;
  /** 作者主动分享：别人也能看到并选用，但仍只有作者能改。 */
  shared: boolean;
  status: StrategyStatus;
  created_at: string | null;
  updated_at: string | null;
}

/** 列表行不含 template，编辑时再取 `/strategy/playbooks/{key}` 详情。 */
export interface StrategyPlaybookSummary {
  id: number | null;
  key: string;
  name: string;
  version: number;
  description: string | null;
  source: StrategySource;
  agent_id: number | null;
  shared: boolean;
  status: StrategyStatus;
}

export interface StrategyPlaybook extends StrategyPlaybookSummary {
  template: Record<string, unknown>;
  created_at: string | null;
  updated_at: string | null;
}

/** 新建角色：不带 source / agent_id（后端从凭证取，前端传了也不认）。 */
export interface StrategyRoleCreateBody {
  name: string;
  mandate: StrategyMandate;
  allowed_playbooks?: string[];
  forbidden?: string[];
  tags?: string[];
  style?: string | null;
  horizon?: string | null;
  brief?: StrategyBrief | null;
  status?: StrategyStatus;
}

export type StrategyRoleUpdateBody = Partial<
  Omit<StrategyRoleCreateBody, "name">
> & { name?: string };

export interface StrategyPlaybookCreateBody {
  key: string;
  name: string;
  template: Record<string, unknown>;
  description?: string | null;
  status?: StrategyStatus;
}

export interface StrategyPlaybookUpdateBody {
  template?: Record<string, unknown>;
  description?: string | null;
  name?: string;
  status?: StrategyStatus;
}

export interface StrategyListFact<T> {
  items: T[];
  count: number;
  as_of: string | null;
}
