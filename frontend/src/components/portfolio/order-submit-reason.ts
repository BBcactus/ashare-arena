import type { TradeScope } from "@/lib/account-scope";

export interface OrderDraftState {
  scope: TradeScope | null;
  code: string;
  price: string;
  qty: string;
  pending: boolean;
}

/**
 * 下单按钮不可用的原因。与 `OrderPanel` 的提交条件同一份判断，避免「按钮灰了但不说为什么」。
 *
 * 返回 `null` 表示可以提交；作用域为 null 时也返回 `null`，因为面板里已有
 * 「这个账户还没绑定 agent，不能下单」的作用域说明，按钮用 aria-describedby 指向它，
 * 不再复制一条同义文案。
 */
export function orderSubmitReason({
  scope,
  code,
  price,
  qty,
  pending,
}: OrderDraftState): string | null {
  if (scope === null) return null;
  if (pending) return "正在提交，请稍候";
  if (code.trim() === "") return "请填写 6 位股票代码";
  if (!/^\d{6}$/.test(code.trim())) return "股票代码需为 6 位数字";
  if (!(Number(price) > 0)) return "限价需大于 0";
  if (!(Number(qty) > 0) || !Number.isInteger(Number(qty))) {
    return "数量需为大于 0 的整数";
  }
  return null;
}
