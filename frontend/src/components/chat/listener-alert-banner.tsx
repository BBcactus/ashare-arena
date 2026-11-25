import { TriangleAlert } from "lucide-react";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import {
  alertHeadline,
  lastSeenLabel,
  recoveryLabel,
  type ListenerAlert,
} from "@/lib/listener-alert";
import { cn } from "@/lib/utils";

export interface ListenerAlertBannerProps {
  alerts: ListenerAlert[];
  className?: string;
}

/**
 * 执行端失联提示条（item 204）：挂在对话页顶部，一条横条，不弹窗、不挡对话。
 *
 * 只陈述三件事——谁、最后心跳、平台做过什么/该不该你动手。恢复后 `alerts` 变空，
 * 组件直接不渲染（状态来自后端巡检，不在这里维护「已读」之类的本地状态）。
 */
export function ListenerAlertBanner({ alerts, className }: ListenerAlertBannerProps) {
  if (alerts.length === 0) return null;
  const [first] = alerts;
  const needManual = alerts.some((alert) => alert.needManual);
  return (
    <Alert
      variant="destructive"
      className={cn("rounded-none border-x-0 border-t-0 py-2", className)}
    >
      <TriangleAlert className="size-4" />
      <AlertTitle className="text-xs">{alertHeadline(alerts)}</AlertTitle>
      <AlertDescription className="text-xs">
        <span className="font-medium">{first.name}</span>
        <span className="text-destructive/80">
          {" · "}
          {lastSeenLabel(first)}
          {"（静默 "}
          {first.silentText}
          {"）"}
        </span>
        <span className="text-destructive/80">
          {" · "}
          {recoveryLabel({ ...first, needManual })}
        </span>
        {alerts.length > 1 ? (
          <span className="text-destructive/80">{` · 另有 ${alerts.length - 1} 个`}</span>
        ) : null}
      </AlertDescription>
    </Alert>
  );
}
