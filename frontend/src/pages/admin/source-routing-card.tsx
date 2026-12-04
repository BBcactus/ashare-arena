/** 数据源路由卡：模式开关（legacy ⇄ routed，即时生效）+ 源 × 能力优先级/开关。
 *
 * 设计意图（item：后台切换源 / 保持故障自动转移）：
 * - routed 模式下读路径按「源 × 能力」的优先级 + 健康状态自动换源，主源挂了自动漂移、
 *   恢复自动回切；管理员在下面改顺序，5 秒内生效，不需要重启。
 * - legacy 是主源 + 固定兜底链，作为一键回滚的安全档位保留。
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRightLeft, RefreshCw, ShieldCheck } from "lucide-react";

import { EmptyState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  getAdminRouting,
  listAdminSources,
  setAdminRouting,
  updateAdminSourceCapability,
  type AdminRoutingMode,
  type AdminSourceItem,
} from "@/lib/admin-api";

const CAPABILITY_LABEL: Record<string, string> = {
  quote: "个股行情",
  index_quote: "指数实时",
  kline_stock: "个股日线",
  kline_index: "指数日线",
  kline_index_all: "全指数日线",
  daily_kline: "日线回补",
  sector_flow: "板块资金流",
  pool_snapshot: "池子快照",
  sector_list: "板块列表",
  sector_members: "板块成分",
  minute: "分时",
  overseas_kline: "外盘日线",
  auction: "竞价",
  depth: "五档盘口",
  news: "资讯",
  zt_reason: "涨停原因",
  lhb: "龙虎榜",
};

function capabilityLabel(value: string): string {
  return CAPABILITY_LABEL[value] ?? value;
}

function healthOf(source: AdminSourceItem, capability: string) {
  return source.health?.find((row) => row.capability === capability) ?? null;
}

/**
 * 一行一能力：按生效顺序列出可用源，第一列说明「当前走谁」。
 * 每个源都能单独开关、改优先级（数字越小越先被路由到）。
 */
function CapabilityRow({
  capability,
  enabledSources,
  order,
  sources,
  canWrite,
  busy,
  onMoveFirst,
  onToggle,
}: {
  capability: string;
  enabledSources: string[];
  order: string[];
  sources: AdminSourceItem[];
  canWrite: boolean;
  busy: boolean;
  onMoveFirst: (source: string) => void;
  onToggle: (source: string, next: boolean) => void;
}) {
  const active = enabledSources[0] ?? null;
  return (
    <TableRow>
      <TableCell className="whitespace-nowrap">
        <div className="font-medium">{capabilityLabel(capability)}</div>
        <div className="text-[11px] text-muted-foreground">{capability}</div>
      </TableCell>
      <TableCell>
        {active ? (
          <Badge variant="secondary" className="font-normal">
            {active}
          </Badge>
        ) : (
          <span className="text-xs text-muted-foreground">无可用源</span>
        )}
      </TableCell>
      <TableCell>
        <div className="flex flex-wrap gap-1">
          {order.map((name, index) => {
            const source = sources.find((item) => item.name === name);
            const cap = source?.capabilities.find(
              (item) => item.capability === capability
            );
            const health = source ? healthOf(source, capability) : null;
            const on = Boolean(source?.enabled && cap?.enabled);
            return (
              <button
                key={name}
                type="button"
                disabled={!canWrite || busy || !source}
                onClick={() => onToggle(name, !on)}
                title={
                  [
                    `优先级 ${cap?.priority ?? "-"}`,
                    health?.status ? `健康 ${health.status}` : "健康未知",
                    health?.last_error_kind ? `最近错误 ${health.last_error_kind}` : "",
                    cap?.equivalence ? `等价性 ${cap.equivalence}` : "",
                    on ? "点击停用" : "点击启用",
                  ]
                    .filter(Boolean)
                    .join(" · ")
                }
                className={[
                  "rounded border px-1.5 py-0.5 text-[11px] tabular-nums transition",
                  on
                    ? index === 0
                      ? "border-emerald-500/60 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                      : "border-border bg-muted/40"
                    : "border-dashed border-muted-foreground/40 text-muted-foreground line-through",
                  canWrite && !busy ? "cursor-pointer hover:border-foreground/40" : "cursor-default",
                ].join(" ")}
              >
                {name}
                {health?.status === "cooling" ? " ⏸" : ""}
              </button>
            );
          })}
        </div>
      </TableCell>
      <TableCell className="text-right">
        {active && canWrite ? (
          <Button
            size="sm"
            variant="ghost"
            disabled={busy || order[0] === active}
            onClick={() => onMoveFirst(active)}
          >
            设为首选
          </Button>
        ) : null}
      </TableCell>
    </TableRow>
  );
}

export function SourceRoutingCard({ canWrite }: { canWrite: boolean }) {
  const queryClient = useQueryClient();
  const [pending, setPending] = useState<string | null>(null);

  const routing = useQuery({
    queryKey: ["admin", "datasources", "routing"],
    queryFn: getAdminRouting,
    refetchInterval: 30_000,
  });
  const sources = useQuery({
    queryKey: ["admin", "datasources", "sources"],
    queryFn: listAdminSources,
    refetchInterval: 30_000,
  });

  const invalidate = () => {
    setPending(null);
    void queryClient.invalidateQueries({
      queryKey: ["admin", "datasources", "routing"],
    });
    void queryClient.invalidateQueries({
      queryKey: ["admin", "datasources", "sources"],
    });
    void queryClient.invalidateQueries({ queryKey: ["admin", "datasources"] });
  };

  const switchMode = useMutation({
    mutationFn: (mode: AdminRoutingMode) => setAdminRouting(mode),
    onMutate: (mode) => setPending(`mode:${mode}`),
    onSuccess: invalidate,
    onError: () => setPending(null),
  });

  const patchCapability = useMutation({
    mutationFn: (input: {
      source: string;
      capability: string;
      priority?: number;
      enabled?: boolean;
    }) =>
      updateAdminSourceCapability(input.source, input.capability, {
        ...(input.priority === undefined ? {} : { priority: input.priority }),
        ...(input.enabled === undefined ? {} : { enabled: input.enabled }),
      }),
    onMutate: (input) => setPending(`${input.source}:${input.capability}`),
    onSuccess: invalidate,
    onError: () => setPending(null),
  });

  const mode = routing.data?.mode ?? "legacy";
  const routerReady = routing.data?.router_ready ?? false;
  const rows = sources.data?.routes ?? [];
  const items = sources.data?.items ?? [];
  const busy = patchCapability.isPending || switchMode.isPending;

  const setFirst = (capability: string, source: string) => {
    // 优先级 1 = 最优先；其余源不需要动——RouteSelector 每 5 秒按 priority 重排。
    patchCapability.mutate({ source, capability, priority: 1 });
  };

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="text-sm">数据源路由</CardTitle>
        <div className="flex items-center gap-2">
          <Badge variant="outline" className="text-[10px] font-normal">
            模式 {mode}
          </Badge>
          <Button
            size="sm"
            variant="outline"
            disabled={sources.isFetching || routing.isFetching}
            onClick={() => {
              void sources.refetch();
              void routing.refetch();
            }}
          >
            <RefreshCw className="mr-1 h-3.5 w-3.5" />
            刷新
          </Button>
        </div>
      </CardHeaderRow>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          <ShieldCheck className="h-3.5 w-3.5" />
          {routing.data?.note ??
            "routed：健康 + 优先级自动换源；legacy：主源 + 固定兜底链。切换即时生效，无需重启。"}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {(["legacy", "routed"] as const).map((item) => (
            <Button
              key={item}
              size="sm"
              variant={mode === item ? "secondary" : "ghost"}
              disabled={!canWrite || busy || !routerReady || !routing.data}
              onClick={() => switchMode.mutate(item)}
            >
              <ArrowRightLeft className="mr-1 h-3.5 w-3.5" />
              {item === "legacy" ? "固定兜底链（legacy）" : "自动换源（routed）"}
            </Button>
          ))}
          {!routerReady ? (
            <span className="text-[11px] text-amber-600">
              路由器未装配（检查 SOURCE_ROUTED_CAPABILITIES），只能停在当前模式
            </span>
          ) : null}
          {mode === "legacy" ? (
            <span className="text-[11px] text-amber-600">
              当前为 legacy：下面调整的优先级/开关在切到 routed 后才参与选路
            </span>
          ) : null}
        </div>

        {sources.isLoading ? (
          <Skeleton className="h-56 w-full" />
        ) : rows.length === 0 ? (
          <EmptyState inline message="还没有可路由的能力（源目录为空）" />
        ) : (
          <div className="-mx-4 -mb-4">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>能力</TableHead>
                  <TableHead>当前走谁</TableHead>
                  <TableHead>路由顺序（点按开关，⏸=冷却中）</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((row) => (
                  <CapabilityRow
                    key={row.capability}
                    capability={row.capability}
                    enabledSources={row.enabled_sources}
                    order={row.sources}
                    sources={items}
                    canWrite={canWrite}
                    busy={busy}
                    onMoveFirst={(source) => setFirst(row.capability, source)}
                    onToggle={(source, next) =>
                      patchCapability.mutate({
                        source,
                        capability: row.capability,
                        enabled: next,
                      })
                    }
                  />
                ))}
              </TableBody>
            </Table>
          </div>
        )}
        {pending ? (
          <div className="text-[11px] text-muted-foreground">
            正在应用 {pending} …
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}
