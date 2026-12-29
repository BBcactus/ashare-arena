/**
 * 能力词表（与后端 `backend/app/shared/kernel/capabilities.py` 同一份口径）。
 *
 * 工具全放开（item 436 · S4/S5）之后，能力不再决定「看得见哪些工具」，只剩两处用途：
 * 角色闸门判开仓（`trading.write`）与后台「交易开关」写 `capabilities_override`。
 *
 * **顺序即写回顺序**：后端 `_capabilities` 去重保序，角色能力也按这个顺序展示，
 * 别按字母重排——同一份能力集两种顺序会让「和角色一样」的比较看起来不相等。
 */

/** 通配：拥有它等于拥有全部能力（`strategy.config` 例外，见下）。 */
export const CAP_ALL = "*";
export const CAP_TRADING_WRITE = "trading.write";
/** owner 配置面：`*` 不覆盖它，必须字面写着才生效。 */
export const CAP_STRATEGY_CONFIG = "strategy.config";

/** 已知能力全集（与后端 `CAPABILITIES` 逐项对齐）。 */
export const CAPABILITIES = [
  "market.read",
  "account.read",
  "trading.write",
  "strategy.read",
  "strategy.write",
  "strategy.config",
] as const;

/**
 * `*` 展开成显式能力集（`strategy.config` 例外，`*` 不覆盖它）。
 *
 * 与后端 `expand_capabilities` 同一套算法：带 `*` 的能力集比较前必须先展开，
 * 否则「`*` 与显式列表」会被当成两种不同的权限。
 */
export function expandCapabilities(capabilities: readonly string[]): Set<string> {
  const wanted = new Set<string>();
  if (capabilities.includes(CAP_ALL)) {
    for (const capability of CAPABILITIES) {
      if (capability !== CAP_STRATEGY_CONFIG) wanted.add(capability);
    }
  }
  for (const capability of capabilities) {
    if ((CAPABILITIES as readonly string[]).includes(capability)) wanted.add(capability);
  }
  return wanted;
}

/**
 * 当前是否可交易：角色闸门打开 **且** 有 `trading.write`（`*` 通吃）。
 *
 * 与后端 `can_trade` 同口径——两个字段缺一即拒绝（fail closed），不挑一个放行。
 */
export function canTrade(
  tradingEnabled: boolean,
  capabilities: readonly string[],
): boolean {
  return (
    tradingEnabled &&
    (capabilities.includes(CAP_ALL) || capabilities.includes(CAP_TRADING_WRITE))
  );
}

/**
 * 算出「交易开关」拨到 `enabled` 之后的 `capabilities_override`。
 *
 * 返回 `null` = 回到跟随角色（与角色能力等价，不存多余覆盖）；否则是整份覆盖。
 * 为什么不做「只改一位」：`capabilities_override` 是**整份替换**，只改一位会把
 * owner 已配的其它覆盖丢掉（后端 `plan_strategy_write` 同一套算法）。
 */
export function planTradingOverride(
  capabilities: readonly string[],
  roleCapabilities: readonly string[],
  enabled: boolean,
): string[] | null {
  const wanted = expandCapabilities(capabilities);
  if (enabled) wanted.add(CAP_TRADING_WRITE);
  else wanted.delete(CAP_TRADING_WRITE);
  const roleWanted = expandCapabilities(roleCapabilities);
  const sameAsRole =
    wanted.size === roleWanted.size && [...wanted].every((item) => roleWanted.has(item));
  if (sameAsRole) return null;
  return CAPABILITIES.filter((capability) => wanted.has(capability));
}
