export function accountDisplayName(account: {
  name: string;
  source?: string;
}): string {
  return /^账户 #[0-9a-f]{8}-[0-9a-f-]{27}$/i.test(account.name)
    ? account.source === "contest"
      ? "比赛账户"
      : "未命名账户"
    : account.name;
}
