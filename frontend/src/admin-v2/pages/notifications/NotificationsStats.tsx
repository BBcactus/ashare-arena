/**
 * 通知统计区（T3.1 / parity #17）：总数/未读 KPI + 按类型/级别/通道 BarList。
 *
 * 口径：后端 `/admin/notifications/stats` 只接受 since/until，统计的是该时间范围内
 * 全部收件人/类型/级别/通道的总量，不随列表的收件人/类型/级别/已读/通道筛选变化。
 * 这个口径在每张卡头（KPI hint、BarList 卡 description）写明，不让用户误以为
 * 「按类型」会跟着上面的类别筛选走。
 */
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import type { AdminNotificationStats } from "@/lib/admin-api";
import { AsyncContent, type AsyncQuerySnapshot } from "../../ui/async-content";
import { BarList } from "../../ui/bar-list";
import { KpiCard } from "../../ui/kpi-card";
import { CardSkeleton } from "../../ui/states";
import { kindBarItems, channelBarItems, severityBarItems } from "./notifications-model";

export interface NotificationsStatsProps {
  readonly query: AsyncQuerySnapshot<AdminNotificationStats>;
  /** 由 `statsScopeNote(statsFilter)` 生成：说明是全局还是按所选时间范围。 */
  readonly scopeNote: string;
}

export function NotificationsStats({ query, scopeNote }: NotificationsStatsProps) {
  return (
    <section data-slot="notifications-stats" aria-label="通知统计" className="space-y-3">
      <AsyncContent
        query={query}
        empty={false}
        skeleton={<CardSkeleton cards={5} />}
      >
        {(stats) => (
          <>
            <div
              data-slot="notifications-kpis"
              className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4"
            >
              <KpiCard
                label="通知总数"
                value={stats.total}
                unit="条"
                hint={scopeNote}
              />
              <KpiCard
                label="未读"
                value={stats.unread}
                unit="条"
                hint={scopeNote}
                tone={stats.unread > 0 ? "warning" : null}
              />
            </div>

            <div
              data-slot="notifications-breakdowns"
              className="grid gap-3 md:grid-cols-2 xl:grid-cols-3"
            >
              <Card data-slot="notifications-breakdown-kind">
                <CardHeader>
                  <CardTitle as="h2">按类型</CardTitle>
                  <CardDescription className="text-xs">{scopeNote}</CardDescription>
                </CardHeader>
                <CardContent>
                  <BarList
                    items={kindBarItems(stats.by_kind, stats.kind_labels)}
                    emptyMessage="这段时间没有通知"
                  />
                </CardContent>
              </Card>
              <Card data-slot="notifications-breakdown-severity">
                <CardHeader>
                  <CardTitle as="h2">按级别</CardTitle>
                  <CardDescription className="text-xs">{scopeNote}</CardDescription>
                </CardHeader>
                <CardContent>
                  <BarList
                    items={severityBarItems(stats.by_severity)}
                    emptyMessage="这段时间没有通知"
                  />
                </CardContent>
              </Card>
              <Card data-slot="notifications-breakdown-channel">
                <CardHeader>
                  <CardTitle as="h2">按通道</CardTitle>
                  <CardDescription className="text-xs">{scopeNote}</CardDescription>
                </CardHeader>
                <CardContent>
                  <BarList
                    items={channelBarItems(stats.by_channel)}
                    emptyMessage="这段时间没有通知"
                  />
                </CardContent>
              </Card>
            </div>
          </>
        )}
      </AsyncContent>
    </section>
  );
}
