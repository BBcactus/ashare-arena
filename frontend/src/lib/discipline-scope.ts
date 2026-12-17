/** 纪律作用域：运行链路只认 agent/account，legacy strategy 只能原样保留，不能回传。 */
export function disciplineScopePayload(
  form: { scopeAccount: string; scopeStrategy: string },
  existing?: { scope: Record<string, string> },
): Record<string, string> | undefined {
  const account = form.scopeAccount.trim();
  const strategy = form.scopeStrategy.trim();
  const existingScope = existing?.scope ?? {};
  const existingAccount = existingScope.account ?? "";
  // 编辑旧记录且账户/策略都没动：不传 scope，服务端 replace 时原样保留 legacy 字段。
  if (strategy && strategy === existingScope.strategy && account === existingAccount) {
    return undefined;
  }
  // 清空已有账户作用域时显式发空 scope，否则服务端会保留旧 account。
  if (!account) return existingScope.account ? {} : undefined;
  // 不发送 strategy：后端会以 discipline.unsupported_scope 拒绝，且运行链路不解析。
  return { account };
}
