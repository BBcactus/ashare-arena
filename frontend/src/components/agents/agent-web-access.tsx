import { Globe, Lock } from "lucide-react";

import { Badge } from "@/components/ui/badge";

/**
 * 主动 web 访问（出网总闸）：**全局配置**，不是 per-agent 能力，所以这里只读。
 *
 * 口径在 `backend/app/agent/domain/web_gate.py`（`agent.allow_web`，缺省关）：
 * 出网是部署/安全边界，管理员在管理端配置中心统一开关，所有 agent 一起生效。
 * 用户端没有写入口——这里不给假开关，只显示当前值并说明去哪儿改。
 */
export function AgentWebAccess({ allowWeb }: { allowWeb?: boolean }) {
  const known = typeof allowWeb === "boolean";
  const on = allowWeb === true;

  return (
    <div className="space-y-2 rounded-md border p-3">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <Globe className="size-4 text-muted-foreground" aria-hidden />
          <span className="text-sm font-medium">主动 web 访问</span>
          <Badge
            variant={on ? "secondary" : "outline"}
            className="text-[10px] font-normal"
          >
            {known ? (on ? "开" : "关") : "未知"}
          </Badge>
        </div>
        <Lock className="size-4 text-muted-foreground" aria-label="只读" />
      </div>
      <p className="text-[11px] text-muted-foreground">
        {on
          ? "已允许联网（WebSearch / WebFetch）。"
          : "联网已关闭，WebSearch / WebFetch 调不通。"}
        全局开关，由管理员在配置中心统一调整。
      </p>
    </div>
  );
}
