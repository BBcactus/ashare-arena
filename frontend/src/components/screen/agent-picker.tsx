/**
 * 选股弹窗里的 agent 选择器（design §7.2 右下角下拉）。
 *
 * 用 DropdownMenu 而不是 select：`components/ui` 里没有 select（shadcn 的 select 依赖未装），
 * 与 chat / agent 页面用 DropdownMenu 的既有做法一致。
 * 只列当前用户名下、未删除、active 的 agent；在线状态由弹窗另取 `/agent/me`（`online` 是心跳）。
 */
import { Bot, ChevronDown } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { engineLabel, type MyAgent } from "@/lib/user-auth";

export function AgentPicker({
  agents,
  value,
  onChange,
  disabled = false,
}: {
  agents: MyAgent[];
  value: string | null;
  onChange: (agentId: string) => void;
  disabled?: boolean;
}) {
  const selected = agents.find((agent) => agent.agent_id === value);

  if (agents.length === 0) {
    return (
      <Button variant="outline" disabled>
        <Bot className="size-4" />
        没有可用的 agent
      </Button>
    );
  }

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="outline" disabled={disabled} className="max-w-44 justify-between">
          <Bot className="size-4 shrink-0" />
          <span className="truncate">{selected?.name ?? "选择 agent"}</span>
          <ChevronDown className="size-3 shrink-0 opacity-60" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="max-h-72 w-52 overflow-y-auto">
        {agents.map((agent) => (
          <DropdownMenuItem
            key={agent.agent_id}
            onSelect={() => onChange(agent.agent_id)}
            className="flex items-center gap-2"
          >
            <span className="truncate">{agent.name}</span>
            <span className="ml-auto text-[11px] text-muted-foreground">
              {engineLabel(agent.engine)}
            </span>
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
