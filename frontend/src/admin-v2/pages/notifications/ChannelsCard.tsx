/**
 * 通知通道配置卡（T3.1 / parity #17）：只读展示各通道启用/配置状态。
 *
 * 发送逻辑与通道配置写入不在本页（plan 明确不做）：这里只读 `/admin/notifications/channels`，
 * 启停状态用 `StatusBadge`，启用但没配凭据的通道额外汇总警示，避免把「启用」误读成「能送达」。
 */
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type { AdminNotificationChannel } from "@/lib/admin-api";
import { AsyncContent, type AsyncQuerySnapshot } from "../../ui/async-content";
import { StatusBadge } from "../../ui/status-badge";
import { TableSkeleton } from "../../ui/states";
import { channelSummary } from "./notifications-model";

export interface ChannelsCardProps {
  readonly query: AsyncQuerySnapshot<{ readonly channels: AdminNotificationChannel[] }>;
}

export function ChannelsCard({ query }: ChannelsCardProps) {
  const channels = query.data?.channels ?? [];
  const summary = channelSummary(channels);

  return (
    <Card data-slot="channels-card">
      <CardHeader>
        <CardTitle as="h2" className="flex flex-wrap items-baseline gap-x-1.5">
          <span>通道</span>
          {query.data ? (
            <span
              data-slot="channels-count"
              className="text-xs font-normal text-muted-foreground tabular-nums"
            >
              已启用 {summary.enabled}/{summary.total}
            </span>
          ) : null}
        </CardTitle>
      </CardHeader>
      <CardContent>
        <AsyncContent
          query={query}
          empty={{
            predicate: (data) => data.channels.length === 0,
            message: "还没有通知通道",
          }}
          skeleton={<TableSkeleton rows={4} />}
        >
          {(data) => (
            <ul data-slot="notification-channels" className="divide-y">
              {data.channels.map((channel) => (
                <li
                  key={channel.name}
                  data-slot="notification-channel"
                  className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2 first:pt-0 last:pb-0"
                >
                  <span className="font-mono text-sm">{channel.name}</span>
                  <StatusBadge tone={channel.enabled ? "success" : "neutral"}>
                    {channel.enabled ? "启用" : "未启用"}
                  </StatusBadge>
                  {channel.enabled && !channel.configured ? (
                    <StatusBadge tone="warning">未配置</StatusBadge>
                  ) : null}
                  <span
                    className="min-w-0 flex-1 basis-48 truncate text-xs text-muted-foreground"
                    title={channel.description}
                  >
                    {channel.description}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </AsyncContent>
      </CardContent>
    </Card>
  );
}
