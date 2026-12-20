import { ArrowRightLeft, RefreshCw, ShieldCheck } from "lucide-react";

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
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  getAdminRouting,
  listAdminSources,
  setAdminRouting,
  updateAdminSourceCapability,
  type AdminRoutingInfo,
  type AdminRoutingMode,
  type AdminSourceItem,
  type AdminSourceList,
} from "@/lib/admin-api";
import { cn } from "@/lib/utils";
import { adminErrorMessage } from "@/lib/admin-errors";
import { adminInvalidationKeys } from "../../api/invalidate";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { useLiveQuery } from "../../api/use-live-query";
import { EmptyState } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";

/**
 * 数据源路由卡（v2 重写，行为对齐旧 `pages/admin/source-routing-card.tsx`）。
 *
 * - `routed`：读路径按「源 × 能力」的优先级 + 健康自动换源；`legacy`：主源 + 固定兜底链；
 * - 切换模式 / 改优先级 / 开关「源 × 能力」都即时生效，不需要重启；
 * - 旧页用原生 `title` 解释各源健康与优先级，这里统一换成 Tooltip。
 */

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

export function capabilityLabel(value: string): string {
  return CAPABILITY_LABEL[value] ?? value;
}

function healthOf(source: AdminSourceItem, capability: string) {
  return source.health?.find((row) => row.capability === capability) ?? null;
}

function chipTooltip(input: {
  capability: string;
  source: AdminSourceItem | undefined;
  priority: number | undefined;
  healthStatus: string | undefined;
  lastErrorKind: string | null | undefined;
  equivalence: string | undefined;
  on: boolean;
}): string {
  const parts = [
    `优先级 ${input.priority ?? "-"}`,
    input.healthStatus ? `健康 ${input.healthStatus}` : "健康未知",
    input.lastErrorKind ? `最近错误 ${input.lastErrorKind}` : "",
    input.equivalence ? `等价性 ${input.equivalence}` : "",
    input.source ? (input.on ? "点击停用" : "点击启用") : "该源未登记",
  ].filter(Boolean);
  return `${capabilityLabel(input.capability)} · ${parts.join(" · ")}`;
}

interface CapabilityRowProps {
  readonly capability: string;
  readonly enabledSources: readonly string[];
  readonly order: readonly string[];
  readonly sources: readonly AdminSourceItem[];
  readonly canWrite: boolean;
  readonly busy: boolean;
  readonly onMoveFirst: (source: string) => void;
  readonly onToggle: (source: string, next: boolean) => void;
}

function CapabilityRow({
  capability,
  enabledSources,
  order,
  sources,
  canWrite,
  busy,
  onMoveFirst,
  onToggle,
}: CapabilityRowProps) {
  const active = enabledSources[0] ?? null;
  return (
    <TableRow>
      <TableCell className="whitespace-nowrap align-top">
        <div className="font-medium">{capabilityLabel(capability)}</div>
        <div className="font-mono text-[11px] text-muted-foreground">{capability}</div>
      </TableCell>
      <TableCell className="align-top">
        {active ? (
          <StatusBadge tone="info">{active}</StatusBadge>
        ) : (
          <span className="text-xs text-muted-foreground">无可用源</span>
        )}
      </TableCell>
      <TableCell className="align-top">
        <div className="flex flex-wrap gap-1">
          {order.map((name, index) => {
            const source = sources.find((item) => item.name === name);
            const cap = source?.capabilities.find((item) => item.capability === capability);
            const health = source ? healthOf(source, capability) : null;
            const on = Boolean(source?.enabled && cap?.enabled);
            const cooling = health?.status === "cooling";
            return (
              <Tooltip key={name}>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    size="sm"
                    variant={on ? (index === 0 ? "default" : "outline") : "ghost"}
                    disabled={!canWrite || busy || !source}
                    aria-pressed={on}
                    aria-label={`${capabilityLabel(capability)} ${name} ${
                      on ? "已启用，点击停用" : "已停用，点击启用"
                    }${cooling ? "（冷却中）" : ""}`}
                    className={cn(
                      "h-6 px-1.5 text-[11px] tabular-nums",
                      !on && "border-dashed text-muted-foreground line-through",
                    )}
                    onClick={() => onToggle(name, !on)}
                  >
                    {name}
                    {cooling ? " ⏸" : ""}
                  </Button>
                </TooltipTrigger>
                <TooltipContent>
                  {chipTooltip({
                    capability,
                    source,
                    priority: cap?.priority,
                    healthStatus: health?.status,
                    lastErrorKind: health?.last_error_kind,
                    equivalence: cap?.equivalence,
                    on,
                  })}
                </TooltipContent>
              </Tooltip>
            );
          })}
        </div>
      </TableCell>
      <TableCell className="text-right align-top">
        {active && canWrite ? (
          <Button
            type="button"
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
  const routing = useLiveQuery<AdminRoutingInfo>({
    queryKey: qk.datasources.routing(),
    queryFn: getAdminRouting,
  });
  const sources = useLiveQuery<AdminSourceList>({
    queryKey: qk.datasources.sources(),
    queryFn: listAdminSources,
  });

  const switchMode = useAdminMutation<
    { mode: AdminRoutingMode; capabilities: string[]; as_of: string },
    AdminRoutingMode
  >({
    mutationFn: (mode) => setAdminRouting(mode),
    invalidates: () => adminInvalidationKeys("datasources.setRouting"),
    successToast: (mode) => `已切换为 ${mode} 路由模式`,
  });

  const patchCapability = useAdminMutation<
    unknown,
    { source: string; capability: string; priority?: number; enabled?: boolean }
  >({
    mutationFn: (input) =>
      updateAdminSourceCapability(input.source, input.capability, {
        ...(input.priority === undefined ? {} : { priority: input.priority }),
        ...(input.enabled === undefined ? {} : { enabled: input.enabled }),
      }),
    invalidates: () => adminInvalidationKeys("datasources.updateSourceCapability"),
    successToast: (input) =>
      input.priority !== undefined
        ? `已将 ${input.source} 设为 ${capabilityLabel(input.capability)} 首选`
        : `${capabilityLabel(input.capability)} 的 ${input.source} 已${
            input.enabled ? "启用" : "停用"
          }`,
  });

  const mode: AdminRoutingMode = routing.data?.mode ?? "legacy";
  const routerReady = routing.data?.router_ready ?? false;
  const rows = sources.data?.routes ?? [];
  const items = sources.data?.items ?? [];
  const busy = patchCapability.isPending || switchMode.isPending;
  const pending = patchCapability.isPending
    ? `${patchCapability.variables?.source ?? ""}:${
        patchCapability.variables?.capability ?? ""
      }`
    : switchMode.isPending
      ? `mode:${switchMode.variables ?? ""}`
      : null;

  const setFirst = (capability: string, source: string) => {
    patchCapability.mutate({ source, capability, priority: 1 });
  };

  const refresh = () => {
    void routing.refetch();
    void sources.refetch();
  };

  const loading = sources.isLoading && !sources.data;
  const staleError = sources.error && sources.data ? sources.error : null;

  return (
    <Card data-slot="source-routing-card">
      <CardHeaderRow>
        <CardTitle as="h2" className="text-sm">
          数据源路由
        </CardTitle>
        <div className="flex flex-wrap items-center gap-2">
          <StatusBadge tone={mode === "routed" ? "success" : "neutral"}>
            模式 {mode}
          </StatusBadge>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={sources.isFetching || routing.isFetching}
            onClick={refresh}
          >
            <RefreshCw
              className={cn(
                "mr-1 size-3.5",
                (sources.isFetching || routing.isFetching) && "animate-spin",
              )}
              aria-hidden="true"
            />
            刷新
          </Button>
        </div>
      </CardHeaderRow>
      <CardContent className="space-y-3">
        <p className="flex items-start gap-2 text-xs text-muted-foreground">
          <ShieldCheck className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
          <span>
            {routing.data?.note ??
              "routed：健康 + 优先级自动换源；legacy：主源 + 固定兜底链。切换即时生效，无需重启。"}
          </span>
        </p>

        <div className="flex flex-wrap items-center gap-2">
          {(["legacy", "routed"] as const).map((item) => (
            <Button
              key={item}
              type="button"
              size="sm"
              variant={mode === item ? "secondary" : "ghost"}
              aria-pressed={mode === item}
              disabled={!canWrite || busy || !routerReady || !routing.data}
              onClick={() => switchMode.mutate(item)}
            >
              <ArrowRightLeft className="mr-1 size-3.5" aria-hidden="true" />
              {item === "legacy" ? "固定兜底链（legacy）" : "自动换源（routed）"}
            </Button>
          ))}
          {!routerReady ? (
            <StatusBadge tone="warning">
              路由器未装配（检查 SOURCE_ROUTED_CAPABILITIES），只能停在当前模式
            </StatusBadge>
          ) : null}
          {mode === "legacy" ? (
            <StatusBadge tone="warning">
              当前为 legacy：下面调整的优先级/开关在切到 routed 后才参与选路
            </StatusBadge>
          ) : null}
        </div>

        {staleError ? (
          <p role="alert" className="text-xs text-destructive">
            {adminErrorMessage(staleError)}
          </p>
        ) : null}

        {loading ? (
          <div role="status" aria-live="polite" aria-busy="true" className="space-y-2">
            <span className="sr-only">正在加载数据源路由</span>
            <Skeleton className="h-56 w-full" aria-hidden="true" />
          </div>
        ) : rows.length === 0 ? (
          <EmptyState inline message="还没有可路由的能力（源目录为空）" />
        ) : (
          <div className="overflow-x-auto rounded-md border">
            <Table className="min-w-[640px] text-sm">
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
          <div className="text-[11px] text-muted-foreground" role="status">
            正在应用 {pending} …
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}
