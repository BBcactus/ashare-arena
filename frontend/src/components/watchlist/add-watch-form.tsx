import { useState } from "react";
import { Bot, Loader2, Plus } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { useAddWatch } from "@/lib/agent-queries";
import type { MyAgent } from "@/lib/user-auth";

export interface AddWatchFormProps {
  agents: MyAgent[];
  /** 写进哪个 agent 名下；null = 还没选（有多个 agent 时必须先选，不替用户决定） */
  agentId: number | null;
  onAgentIdChange: (agentId: number) => void;
  disabled?: boolean;
}

/** 加自选：只填代码即可，名称由后端/行情补；重复与上限由后端报 Conflict。 */
export function AddWatchForm({
  agents,
  agentId,
  onAgentIdChange,
  disabled = false,
}: AddWatchFormProps) {
  const [code, setCode] = useState("");
  const [note, setNote] = useState("");
  const add = useAddWatch();

  const target = agents.find((agent) => agent.agent_id === agentId);

  const submit = () => {
    const value = code.trim();
    if (!value || agentId === null) return;
    add.mutate(
      { code: value, note: note.trim(), source: "user", agentId },
      {
        onSuccess: () => {
          setCode("");
          setNote("");
        },
      }
    );
  };

  return (
    <div className="space-y-1.5">
      <div className="flex flex-col gap-2 sm:flex-row">
        <Input
          value={code}
          maxLength={16}
          placeholder="代码 / 拼音，如 600000、pfyh"
          className="sm:max-w-[220px]"
          disabled={disabled}
          onChange={(event) => setCode(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.nativeEvent.isComposing) {
              submit();
            }
          }}
        />
        <Input
          value={note}
          maxLength={200}
          placeholder="备注"
          className="sm:max-w-[320px]"
          disabled={disabled}
          onChange={(event) => setNote(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.nativeEvent.isComposing) {
              submit();
            }
          }}
        />
        {agents.length > 1 ? (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                type="button"
                variant="outline"
                className="justify-start gap-2 sm:max-w-[160px]"
                disabled={disabled}
              >
                <Bot className="size-4 shrink-0" />
                <span className="truncate">{target?.name ?? "选择 agent"}</span>
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" className="w-48">
              <DropdownMenuLabel>加到哪个 agent</DropdownMenuLabel>
              <DropdownMenuSeparator />
              <DropdownMenuRadioGroup
                value={agentId === null ? "" : String(agentId)}
                onValueChange={(value) => onAgentIdChange(Number(value))}
              >
                {agents.map((agent) => (
                  <DropdownMenuRadioItem
                    key={agent.agent_id}
                    value={String(agent.agent_id)}
                  >
                    <span className="truncate">{agent.name}</span>
                  </DropdownMenuRadioItem>
                ))}
              </DropdownMenuRadioGroup>
            </DropdownMenuContent>
          </DropdownMenu>
        ) : null}
        <Button
          type="button"
          disabled={
            disabled || add.isPending || code.trim() === "" || agentId === null
          }
          onClick={submit}
        >
          {add.isPending ? (
            <Loader2 className="size-4 animate-spin" />
          ) : (
            <Plus className="size-4" />
          )}
          加自选
        </Button>
      </div>
      {add.isError ? (
        <p className="text-xs text-destructive">{(add.error as Error).message}</p>
      ) : null}
    </div>
  );
}
