/** 用户本金池与资金流水（后端 `app/trading/api/capital_routes.py` 的返回结构）。 */

export interface CapitalPool {
  principal_id: number;
  total_capital: number;
  available_capital: number;
  allocated_capital: number;
  accounts: { active: number; limit: number };
  max_account_cash: number;
}

export type CapitalTransferKind =
  | "allocate"
  | "withdraw"
  | "refund"
  | "admin_grant";

export interface CapitalTransfer {
  transfer_id: number;
  principal_id: number;
  account_id: number | null;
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
