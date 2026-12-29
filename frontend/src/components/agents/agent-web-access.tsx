import { Globe } from "lucide-react";
import { useEffect, useState } from "react";

import { Switch } from "@/components/ui/switch";
import type { AgentId } from "@/lib/identity-ids";
import { useSetAgentWebAccess } from "@/lib/user-queries";

/**
 * 这个 agent 的联网开关（片 D）。
 *
 * 口径在 `backend/app/agent/domain/web_gate.py`：每个 agent 一行配置（scope=agent id），
 * 新 agent 默认开；关闭只断 WebSearch / WebFetch，本机读写/命令照常。
 *
 * 开关只决定「能不能出网」，**不放宽服务端的目标级 SSRF 检查**（内网 / 云元数据仍拒）
 * 也**不绕过出网审计**——所以这里不写「打开后无限制」之类会让用户误判风险的话。
 */
export function AgentWebAccess({
  agentId,
  allowWeb,
}: {
  agentId: AgentId;
  allowWeb?: boolean;
}) {
  const mutation = useSetAgentWebAccess();
  // 本地草稿让开关随手点随手动；查询失效把服务端值刷回来后清掉。
  const [draft, setDraft] = useState<boolean | null>(null);
  useEffect(() => {
    setDraft(null);
  }, [allowWeb]);
  const on = draft ?? allowWeb === true;

  return (
    <div className="flex items-center justify-between gap-3 rounded-md border p-3">
      <div className="min-w-0">
        <div className="flex items-center gap-2">
          <Globe className="size-4 text-muted-foreground" aria-hidden />
          <span className="text-sm font-medium">联网</span>
        </div>
        <p className="mt-1 text-[11px] text-muted-foreground">
          只放行公网地址；内网与云元数据由服务端拦截，每次出网留审计。
        </p>
      </div>
      <Switch
        checked={on}
        disabled={mutation.isPending}
        onCheckedChange={(next) => {
          setDraft(next);
          mutation.mutate(
            { agentId, allowWeb: next },
            { onError: () => setDraft(null) },
          );
        }}
        aria-label="联网"
      />
    </div>
  );
}
