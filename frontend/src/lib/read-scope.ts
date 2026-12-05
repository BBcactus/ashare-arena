/**
 * 读取范围（与后端 `backend/app/trading/domain/scope.py` 的 `ReadScope` 同一份口径）。
 *
 * S6 跨 agent 只读：读接口（账户/资金/持仓/委托/成交/流水/风控快照）接受 `scope`，
 * `self`（默认）= 只读本 agent 绑定的账户；`owner` = 同 owner 名下**其他 agent** 的账户
 * 也可读，命中他人账户后端落审计 `account.cross_agent_read`，**写路径完全不认这个参数**。
 *
 * 注意语义不是「广泛一点」而是「多读别的 agent 的账户」：`account_id` 指向本 agent 自己的
 * 账户时，`self` 与 `owner` 返回完全相同。所以能给用户看的差别只有一个——`owner` 范围下
 * 别人 agent 的账户会出现在结果里。
 */

/** 默认范围：只本 agent 绑定的账户（不传 `scope` 时后端就是这个）。 */
export const READ_SCOPE_SELF = "self";
/** 同 owner 下跨 agent 只读。 */
export const READ_SCOPE_OWNER = "owner";

export type ReadScope = typeof READ_SCOPE_SELF | typeof READ_SCOPE_OWNER;

export const READ_SCOPE_DEFAULT: ReadScope = READ_SCOPE_SELF;

/**
 * 翻成 URL 查询参数：`self` 一律省略（保持 S6 之前的请求形状，后端默认即 self），
 * `owner` 才显式带上。别反过来「永远带 scope」——老后端不认识这个参数，省略最安全。
 */
export function readScopeParams(scope: ReadScope = READ_SCOPE_DEFAULT): {
  scope?: ReadScope;
} {
  return scope === READ_SCOPE_OWNER ? { scope } : {};
}
