/**
 * strategy 域的用户侧类型（后端 `app/strategy/api/routes.py`）。
 *
 * 与 `admin-api.ts` 里的同名类型是两套视图：管理员能指定 `source` / `agent_id`，
 * 用户侧**一律不传**——后端按当前 agent 凭证固定归属（`X-Arena-Agent`，见 `lib/api.ts`）。
 */

export type StrategySource = "preset" | "user" | "agent";
export type StrategyStatus = "active" | "draft";
/** 角色可见性：private 只有创建者可见；public 其他登录用户只读可选。 */
export type StrategyVisibility = "private" | "public";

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
  /** 创建者用户；预设角色为 null。 */
  user_id: number | null;
  /** 来源标记（用户建的角色也会记下经由哪个 agent 创建），不再决定归属。 */
  agent_id: number | null;
  /** 旧分享开关，与 visibility 同步：public ⇔ shared=true。 */
  shared: boolean;
  visibility: StrategyVisibility;
  /** 当前查看者能否编辑/删除（后端按 user 归属算好，前端不自己猜）。 */
  can_edit: boolean;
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
  visibility?: StrategyVisibility;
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
  /**
   * 用户 JWT 创建时必须带自己名下的 agent（后端按它校验归属）。
   * 有选中的 agent 时 `lib/api.ts` 会自动带 `X-Arena-Agent`，此字段可省。
   */
  agent_id?: number | null;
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

/** AI 生成的草稿：角色返回完整 payload，打法返回待创建的表单字段。 */
export interface StrategyAiRoleDraft {
  draft: StrategyRole;
  warnings: string[];
}

export interface StrategyAiPlaybookDraft {
  draft: {
    key: string;
    name: string;
    description: string | null;
    template: Record<string, unknown>;
    status: StrategyStatus;
  };
  warnings: string[];
}
