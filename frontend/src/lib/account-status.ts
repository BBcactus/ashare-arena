import type { MyAccount } from "@/lib/account-types";

export type AccountStatusKind = "personal" | "contest" | "archived";

export interface AccountStatus {
  kind: AccountStatusKind;
  label: string;
  description: string;
  contestName: string | null;
}

/** Derive the display state from server-owned account fields only. */
export function getAccountStatus(
  account: Pick<MyAccount, "archived" | "source"> & {
    is_contest?: boolean;
    contest_phase?: string | null;
    binding_locked?: boolean;
    binding_lock_reason?: string | null;
    contest_name?: string | null;
    contest?: { name?: string | null } | null;
  },
): AccountStatus {
  const contestName = account.contest_name ?? account.contest?.name ?? null;
  if (account.archived) {
    return {
      kind: "archived",
      label: "已归档",
      description: "已归档账户不可交易",
      contestName,
    };
  }
  if (account.is_contest || account.source === "contest") {
    const phaseLabel =
      account.contest_phase == null
        ? contestName
          ? `比赛（${contestName}，赛期内锁定）`
          : "比赛（赛期内锁定）"
        : account.contest_phase === "applying" ||
            account.contest_phase === "published"
          ? "报名中"
          : account.contest_phase === "finished" ||
              account.contest_phase === "archived"
            ? "已结束·待归档"
            : "比赛中";
    return {
      kind: "contest",
      label:
        account.contest_phase == null
          ? phaseLabel
          : contestName
            ? `${phaseLabel}（${contestName}）`
            : phaseLabel,
      description:
        account.binding_lock_reason ??
        (account.binding_locked
          ? "比赛中·不可解绑"
          : "比赛账户不能自行归档或删除"),
      contestName,
    };
  }
  return {
    kind: "personal",
    label: "个人",
    description: "个人账户",
    contestName,
  };
}

export function accountErrorMessage(
  code: string | undefined,
  fallback?: string,
): string {
  switch (code) {
    case "account.has_open_exposure":
      return "账户有持仓或未成交委托，请先平仓并撤单后再归档。";
    case "account.contest_locked":
      return "比赛账户由赛制统一管理，不能在此归档、解档或删除。";
    case "account.contest_rules":
      return "比赛账户的交易规则由赛制指定，不能单独修改。";
    case "account.not_archived":
      return "账户尚未归档，只能删除已归档账户。";
    case "account.has_records":
      return "账户存在流水记录，只能归档，不能删除。";
    case "account.has_balance":
      return "账户仍有余额，请先归档并退回本金池后再删除。";
    default:
      return fallback || "操作失败，请稍后重试。";
  }
}

/** 与服务端自助归档前置条件一致；在途委托仍由服务端在提交时复核。 */
export function accountArchiveBlockReason(account: {
  source: string;
  is_contest?: boolean;
  position_count?: number;
}): string | null {
  if (account.is_contest || account.source === "contest")
    return "比赛账户不能自行归档，赛后由系统统一处理";
  if ((account.position_count ?? 0) > 0)
    return "账户有持仓，请全部卖出后再归档";
  return null;
}

/** 是否比赛账户：判据与后端 `_is_contest_account` 逐字对齐——`contest_id` 非空 **或**
 *  `source==='contest'`（`ensure_account` 兜底路径会造出 `source='contest'` 但没有
 *  `contest_id` 的 legacy 行，PR #312 评审 P3-v / PR #313 评审 P3）。列表的分类/筛选用它，
 *  与按钮禁用判据保持同一口径，避免 legacy 行「显示个人、按钮却灰」。 */
export function isContestAccount(account: {
  contest_id?: number | null;
  is_contest?: boolean;
  source?: string;
}): boolean {
  return (
    account.is_contest === true ||
    (account.contest_id ?? null) !== null ||
    account.source === "contest"
  );
}

/** 管理端「归档/恢复/改规则/删除」对比赛账户一律禁用：赛制与收口统一管理，
 *  后端同口径拒绝（`account.contest_locked` / `account.contest_rules`，roadmap #29/#30）。
 *
 *  判据见 `isContestAccount`（含 legacy `source='contest'` 无 `contest_id` 的行，PR #312 评审 P3-v）。 */
export function adminContestAccountLocked(account: {
  contest_id?: number | null;
  is_contest?: boolean;
  source?: string;
}): boolean {
  return isContestAccount(account);
}
export function accountDailyPnlTotal(
  accounts: { today_pnl?: number | null; position_count?: number }[],
): number | null {
  if (accounts.some((a) => a.today_pnl == null && a.position_count !== 0))
    return null;
  return accounts.reduce((sum, a) => sum + (a.today_pnl ?? 0), 0);
}
