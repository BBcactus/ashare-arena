export interface PlaybookOption {
  id: number | null;
  key: string;
  name: string;
}

export function filterAccountPlaybooks(
  items: readonly PlaybookOption[],
  allowed: readonly string[],
): PlaybookOption[] {
  return allowed.length > 0 ? items.filter((item) => allowed.includes(item.key)) : [...items];
}

export function effectiveAccountPlaybookId(
  accountPlaybookId: number | null | undefined,
  agentPlaybookId: number | null | undefined,
): number | null {
  return accountPlaybookId ?? agentPlaybookId ?? null;
}
