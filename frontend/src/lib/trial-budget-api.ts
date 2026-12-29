/**
 * 用户侧策略试验预算 API（后端 `/api/v1/strategy/trial-budgets*`，`docs/trial-budget.md`）。
 *
 * 权限由后端裁决：agent 只能动自己名下账户的预算，用户只能看/管自己账户范围，
 * 管理员走管理端。这里不做前端硬编码权限判断。
 */
import { apiGet, apiPost, apiPut } from "@/lib/api";
import type { ToolResult } from "@/lib/types";
import type {
  TrialBudgetCreateFact,
  TrialBudgetCreateInput,
  TrialBudgetDetailFact,
  TrialBudgetListFact,
  TrialBudgetListParams,
  TrialBudgetTransitionFact,
  TrialBudgetUpdateFact,
  TrialBudgetUpdateInput,
  TrialEvaluationFact,
} from "@/lib/trial-budget-types";

export function listTrialBudgets(
  params?: TrialBudgetListParams
): Promise<ToolResult<TrialBudgetListFact>> {
  return apiGet<ToolResult<TrialBudgetListFact>>(
    "/strategy/trial-budgets",
    params as Record<string, string | number | boolean | undefined>
  );
}

export function getTrialBudget(
  budgetId: number
): Promise<ToolResult<TrialBudgetDetailFact>> {
  return apiGet<ToolResult<TrialBudgetDetailFact>>(
    `/strategy/trial-budgets/${budgetId}`
  );
}

export function createTrialBudget(
  input: TrialBudgetCreateInput
): Promise<ToolResult<TrialBudgetCreateFact>> {
  return apiPost<ToolResult<TrialBudgetCreateFact>>(
    "/strategy/trial-budgets",
    input
  );
}

export function updateTrialBudget(
  budgetId: number,
  input: TrialBudgetUpdateInput
): Promise<ToolResult<TrialBudgetUpdateFact>> {
  return apiPut<ToolResult<TrialBudgetUpdateFact>>(
    `/strategy/trial-budgets/${budgetId}`,
    input
  );
}

export function pauseTrialBudget(
  budgetId: number,
  reason: string
): Promise<ToolResult<TrialBudgetTransitionFact>> {
  return apiPost<ToolResult<TrialBudgetTransitionFact>>(
    `/strategy/trial-budgets/${budgetId}/pause`,
    { reason }
  );
}

export function resumeTrialBudget(
  budgetId: number,
  reason?: string
): Promise<ToolResult<TrialBudgetTransitionFact>> {
  return apiPost<ToolResult<TrialBudgetTransitionFact>>(
    `/strategy/trial-budgets/${budgetId}/resume`,
    reason === undefined ? {} : { reason }
  );
}

export function retireTrialBudget(
  budgetId: number,
  reason: string
): Promise<ToolResult<TrialBudgetTransitionFact>> {
  return apiPost<ToolResult<TrialBudgetTransitionFact>>(
    `/strategy/trial-budgets/${budgetId}/retire`,
    { reason }
  );
}

export function evaluateTrialBudget(
  budgetId: number,
  input?: { include_replay?: boolean; policy?: Record<string, unknown> }
): Promise<ToolResult<TrialEvaluationFact>> {
  return apiPost<ToolResult<TrialEvaluationFact>>(
    `/strategy/trial-budgets/${budgetId}/evaluate`,
    input ?? { include_replay: true }
  );
}
