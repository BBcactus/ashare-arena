export interface PlaybookOption {
  id: number | null;
  key: string;
  name: string;
}

export type AccountPlaybookSource = "account" | "agent_fallback" | null;

export interface AccountPlaybookPresentation {
  name: string;
  sourceLabel: string | null;
  hint: string | null;
}

export function filterAccountPlaybooks(
  items: readonly PlaybookOption[],
  allowed: readonly string[],
): PlaybookOption[] {
  return allowed.length > 0 ? items.filter((item) => allowed.includes(item.key)) : [...items];
}

/**
 * Format the backend's effective account playbook fields for display.
 * The source and key are authoritative; this function never infers them from an agent.
 */
export function formatAccountPlaybook(
  playbookKey: string | null | undefined,
  source: AccountPlaybookSource | undefined,
  items: readonly Pick<PlaybookOption, "key" | "name">[] = [],
): AccountPlaybookPresentation {
  if (playbookKey == null) {
    return source === "account"
      ? {
          name: "未设打法",
          sourceLabel: "本账户设定",
          hint: "原打法已不可用，请重新选择或恢复跟随",
        }
      : {
          name: "未设打法",
          sourceLabel: null,
          hint: "该账户按 agent 主打法/无打法运行（以后端返回为准）",
        };
  }

  const playbook = items.find((item) => item.key === playbookKey);
  return {
    name: playbook?.name ?? playbookKey,
    sourceLabel:
      source === "account"
        ? "本账户设定"
        : source === "agent_fallback"
          ? "跟随 agent 主打法"
          : null,
    hint: null,
  };
}
