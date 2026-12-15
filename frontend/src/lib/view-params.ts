/**
 * 高频视图状态的 URL 口径（I19）。
 *
 * 只收「刷新 / 返回 / 分享后仍然成立」的视图状态；临时选中、滚动位置、弹窗开关
 * 和会话语义（`/chat` 的 key 强制重挂载）不进来。默认值不写入 URL，
 * 这样干净地址和默认视图是同一个意思。
 */
import { isIdentityId } from "@/lib/identity-ids";
import { NOTIFICATION_KINDS, type NotificationKind } from "@/lib/notification-types";

export const WATCHLIST_TABS = ["watch", "ask", "manual", "live"] as const;
export type WatchlistTab = (typeof WATCHLIST_TABS)[number];

export const ACCOUNTS_TABS = ["mine", "cross"] as const;
export type AccountsTab = (typeof ACCOUNTS_TABS)[number];

export const REJECTION_SCOPES = ["all", "platform", "broker", "market"] as const;
export type RejectionsScope = (typeof REJECTION_SCOPES)[number];

const NOTIFICATION_KIND_VALUES = NOTIFICATION_KINDS.map((item) => item.value);

/** 只接受白名单里的值；手改 URL 传了别的值就回到默认，不把 400 甩给用户。 */
export function readEnumParam<T extends string>(
  params: URLSearchParams,
  key: string,
  allowed: readonly T[],
  fallback: T,
): T {
  const raw = params.get(key);
  return raw && (allowed as readonly string[]).includes(raw) ? (raw as T) : fallback;
}

/** 页码从 1 开始；0、负数、小数和非数字都当第 1 页。 */
export function readPageParam(params: URLSearchParams, key = "page"): number {
  const raw = params.get(key);
  if (!raw || !/^\d+$/.test(raw)) return 1;
  const page = Number(raw);
  return Number.isSafeInteger(page) && page > 0 ? page : 1;
}

/** 布尔状态只认 `1`，其余（缺省 / 0 / 乱写）都是关闭。 */
export function readFlagParam(params: URLSearchParams, key: string): boolean {
  return params.get(key) === "1";
}

/**
 * 基于当前参数生成下一份参数；`null` / 空串会删键。
 * 调用方负责把「默认值」也传 `null`，保证默认视图不留下噪音参数。
 */
export function patchViewParams(
  current: URLSearchParams,
  patch: Record<string, string | null | undefined>,
): URLSearchParams {
  const next = new URLSearchParams(current);
  for (const [key, value] of Object.entries(patch)) {
    if (!value) next.delete(key);
    else next.set(key, value);
  }
  return next;
}

export interface WatchlistViewState {
  tab: WatchlistTab;
  /** `all` / `user` / agent UUID；其他值回到 `all`。 */
  owner: string;
  /** URL `expired=1` 表示「显示已过期」，默认隐藏。 */
  showExpired: boolean;
}

export function parseWatchlistView(params: URLSearchParams): WatchlistViewState {
  const ownerRaw = params.get("owner");
  const owner =
    !ownerRaw || ownerRaw === "all"
      ? "all"
      : ownerRaw === "user" || isIdentityId(ownerRaw)
        ? ownerRaw
        : "all";
  return {
    tab: readEnumParam(params, "tab", WATCHLIST_TABS, "watch"),
    owner,
    showExpired: readFlagParam(params, "expired"),
  };
}

export interface AccountsViewState {
  tab: AccountsTab;
  includeArchived: boolean;
}

export function parseAccountsView(params: URLSearchParams): AccountsViewState {
  return {
    tab: readEnumParam(params, "tab", ACCOUNTS_TABS, "mine"),
    includeArchived: readFlagParam(params, "archived"),
  };
}

export interface NotificationsViewState {
  page: number;
  unreadOnly: boolean;
  kind: NotificationKind | null;
}

export function parseNotificationsView(params: URLSearchParams): NotificationsViewState {
  const rawKind = params.get("kind");
  return {
    page: readPageParam(params),
    unreadOnly: readFlagParam(params, "unread"),
    kind:
      rawKind && NOTIFICATION_KIND_VALUES.includes(rawKind as NotificationKind)
        ? (rawKind as NotificationKind)
        : null,
  };
}

export interface RejectionsViewState {
  agentId: string | null;
  scope: RejectionsScope;
}

export function parseRejectionsView(params: URLSearchParams): RejectionsViewState {
  const rawAgent = params.get("agent");
  return {
    agentId: rawAgent && isIdentityId(rawAgent) ? rawAgent : null,
    scope: readEnumParam(params, "scope", REJECTION_SCOPES, "all"),
  };
}
