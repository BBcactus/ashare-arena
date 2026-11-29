import type { AccountId, PrincipalId } from "@/lib/identity-ids";
/** 用户本金池与资金流水（后端 `app/trading/api/capital_routes.py` 的返回结构）。 */

/** 模拟入账额度（单次 / 每日），来自配置；`daily_*` 按北京时间自然日算。 */
export interface DepositLimits {
  max_per_request: number;
  daily_limit: number;
  daily_used: number;
  daily_remaining: number;
}

export interface CapitalPool {
  principal_id: PrincipalId;
  total_capital: number;
  available_capital: number;
  allocated_capital: number;
  accounts: { active: number; limit: number };
  max_account_cash: number;
  /** 只有用户自己的池接口带；agent 视角的池不参与入账，所以缺省。 */
  deposit_limits?: DepositLimits;
}

export type CapitalTransferKind =
  | "allocate"
  | "withdraw"
  | "refund"
  | "admin_grant"
  | "deposit";

export interface CapitalTransfer {
  transfer_id: number;
  principal_id: PrincipalId;
  account_id: AccountId | null;
  kind: CapitalTransferKind;
  amount: number;
  pool_balance_after: number;
  account_balance_after: number | null;
  note: string;
  operator: string;
  created_at: string;
}

export interface CapitalTransferList {
  items: CapitalTransfer[];
  count: number;
}

/** `POST /my/capital/deposit` 的返回：一次模拟入账 + 入账后的池与额度快照。 */
export interface CapitalDepositResult {
  principal_id: PrincipalId;
  transfer_id: number;
  kind: CapitalTransferKind;
  amount: number;
  /** 幂等键命中已有那笔时为 true（没有重复加钱）。 */
  duplicate: boolean;
  note: string;
  created_at: string;
  total_capital: number;
  available_capital: number;
  allocated_capital: number;
  pool_balance_after: number;
  limits: DepositLimits;
}
