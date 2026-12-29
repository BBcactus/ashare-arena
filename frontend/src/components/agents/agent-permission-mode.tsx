import { ShieldCheck } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Select } from "@/components/ui/select";
import type { AgentId } from "@/lib/identity-ids";
import type { AgentPermissionModeState } from "@/lib/user-auth";
import { useSetAgentPermissionMode } from "@/lib/user-queries";

/**
 * 逐 agent 的 ACP 权限档位。
 *
 * 选项只来自 provider adapter 公开的原生模式（DSH 不广告模式 → 明确「不支持权限档位」）。
 * 服务端只存请求值；实际生效由 adapter 在 session/new|resume 校验并 session/set_mode。
 * 这不是提示词，也不改变服务端交易硬闸。
 */
export function AgentPermissionMode({
  agentId,
  state,
}: {
  agentId: AgentId;
  state?: AgentPermissionModeState;
}) {
  const mutation = useSetAgentPermissionMode();
  if (!state) return null;
  const supported = state.supported && state.options.length > 0;

  return (
    <div className="rounded-md border p-3">
      <div className="flex items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-2">
          <ShieldCheck className="size-4 text-muted-foreground" aria-hidden />
          <span className="text-sm font-medium">权限档位</span>
          {supported ? (
            <Badge variant="outline" className="text-[10px] font-normal">
              {state.provider}
            </Badge>
          ) : null}
          {supported && state.source === "default" ? (
            <Badge variant="secondary" className="text-[10px] font-normal">
              默认 full
            </Badge>
          ) : null}
        </div>
        {supported ? (
          <Select
            aria-label="权限档位"
            className="h-8 w-auto max-w-44"
            value={state.value ?? state.default_mode ?? state.options[0]?.value ?? ""}
            disabled={mutation.isPending}
            onChange={(event) => {
              mutation.mutate({ agentId, mode: event.target.value });
            }}
          >
            {state.options.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </Select>
        ) : (
          <Badge variant="outline" className="text-[10px] font-normal">
            {state.status === "partial" ? "部分权限（逐请求 allow）" : "不支持权限档位"}
          </Badge>
        )}
      </div>
      {supported ? (
        <p className="mt-1 text-[11px] text-muted-foreground">
          {state.options.find((option) => option.value === state.value)
            ?.description ?? state.reason}
        </p>
      ) : (
        <p className="mt-1 text-[11px] text-muted-foreground">{state.reason}</p>
      )}
      {mutation.error ? (
        <p className="mt-1 text-[11px] text-destructive">
          {(mutation.error as Error).message}
        </p>
      ) : null}
    </div>
  );
}
