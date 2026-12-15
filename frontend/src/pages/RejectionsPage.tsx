import { useMemo } from "react";
import { ChevronDown, ShieldAlert } from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";

import { PageHeader } from "@/components/layout/page-header";
import {
  EmptyState,
  ErrorState,
  TableSkeleton,
} from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { SegmentedControl } from "@/components/ui/segmented-control";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useMyAccounts } from "@/lib/account-queries";
import { ALL_AGENTS } from "@/lib/activity-feed";
import { formatTradeTime } from "@/lib/format";
import { ORDER_SIDE_LABEL } from "@/lib/labels";
import {
  REJECTION_ORIGIN_LABEL,
  REJECTION_SCOPE_LABEL,
  filterRejections,
  scopeCounts,
  type RejectionScope,
} from "@/lib/rejection-feed";
import { useMyActivity } from "@/lib/user-queries";
import { parseRejectionsView, nextViewParams } from "@/lib/view-params";

type ScopeFilter = RejectionScope | "all";

/**
 * 风控拒单集中视图。
 *
 * 数据源是 `/my/activity` 里 `category=trade` 的唤醒项（用户通道，跨 agent 聚合），
 * 只筛 `trading.order_rejected`；四闸门与 `risk.mandate.*` 都在这类事件的
 * `reason_code` / `scope` 里，提取口径见 `lib/rejection-feed.ts`。
 *
 * 一次取最近 200 条交易唤醒再本地筛选：拒单量小，按页签翻动态流反而更容易翻到空页。
 * 被截断时会明说，避免把「最近没有」误读成「从来没有」。
 */
export function RejectionsPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const view = parseRejectionsView(searchParams);
  const agentId = view.agentId;
  const scope = view.scope;

  function patch(next: Record<string, string | null>) {
    const target = nextViewParams(next);
    if (!target) return;
    setSearchParams(target);
  }

  const accounts = useMyAccounts(true);
  const activity = useMyActivity(null, 1, 200, true, "trade");

  const all = useMemo(
    () => filterRejections(activity.data?.items ?? []),
    [activity.data],
  );
  // 两个筛选维度互相独立：agent 下拉的计数跟着层级走，层级计数跟着 agent 走。
  const byAgent = useMemo(
    () => (scope === "all" ? all : all.filter((row) => row.scope === scope)),
    [all, scope],
  );
  const byScope = useMemo(
    () =>
      agentId === null ? all : all.filter((row) => row.agentId === agentId),
    [all, agentId],
  );
  const rows = byAgent.filter(
    (row) => agentId === null || row.agentId === agentId,
  );
  const counts = scopeCounts(byScope);
  const accountMap = useMemo(
    () => new Map((accounts.data?.items ?? []).map((a) => [a.account_id, a])),
    [accounts.data],
  );
  // 选项从拒单自身取：已删除 agent 的历史拒单也得能筛，不能只列 /my/agents 的当前集合。
  const agentOptions = useMemo(() => {
    const map = new Map<string, { name: string; count: number }>();
    for (const row of byAgent) {
      if (row.agentId === null) continue;
      const option = map.get(row.agentId) ?? {
        name: row.agentName ?? `#${row.agentId.slice(0, 8)}`,
        count: 0,
      };
      option.count += 1;
      map.set(row.agentId, option);
    }
    return [...map.entries()].sort(([, a], [, b]) =>
      a.name.localeCompare(b.name, "zh"),
    );
  }, [byAgent]);
  const agentLabel =
    agentId === null
      ? "全部 agent"
      : (agentOptions.find(([id]) => id === agentId)?.[1].name ??
        `#${agentId.slice(0, 8)}`);

  const scopeOptions: { value: ScopeFilter; label: string }[] = [
    { value: "all", label: `全部 ${byScope.length}` },
    { value: "platform", label: `平台 ${counts.platform}` },
    { value: "broker", label: `券商 ${counts.broker}` },
    { value: "market", label: `市场 ${counts.market}` },
  ];
  const hasFilters = agentId !== null || scope !== "all";
  const clearFilters = () => {
    patch({ agent: null, scope: null });
  };

  return (
    <div className="space-y-4">
      <PageHeader
        title={<>风控拒单</>}
        back={{ to: "/me", label: "返回我的" }}
      />

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                variant="outline"
                size="sm"
                className="h-7 gap-1 px-2.5 text-xs font-normal"
              >
                <span className="max-w-40 truncate">{agentLabel}</span>
                <ChevronDown className="size-3 opacity-60" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" className="max-h-72 overflow-y-auto">
              <DropdownMenuRadioGroup
                value={agentId ?? ALL_AGENTS}
                onValueChange={(next) =>
                  patch({ agent: next === ALL_AGENTS ? null : next })
                }
              >
                <DropdownMenuRadioItem
                  value={ALL_AGENTS}
                  className="gap-2 text-xs"
                >
                  全部 agent
                  <span className="ml-auto tabular-nums text-muted-foreground">
                    {byAgent.length}
                  </span>
                </DropdownMenuRadioItem>
                {agentOptions.map(([id, option]) => (
                  <DropdownMenuRadioItem
                    key={id}
                    value={id}
                    className="gap-2 text-xs"
                  >
                    <span className="max-w-48 truncate">{option.name}</span>
                    <span className="ml-auto tabular-nums text-muted-foreground">
                      {option.count}
                    </span>
                  </DropdownMenuRadioItem>
                ))}
              </DropdownMenuRadioGroup>
            </DropdownMenuContent>
          </DropdownMenu>
          <SegmentedControl
            options={scopeOptions}
            value={scope}
            onValueChange={(next) => patch({ scope: next === "all" ? null : next })}
          />
        </div>
        <span className="text-[11px] text-muted-foreground">
          {rows.length} 条
        </span>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">拒单记录</CardTitle>
        </CardHeader>
        <CardContent>
          {activity.isLoading ? (
            <TableSkeleton rows={5} />
          ) : activity.isError && all.length === 0 ? (
            <ErrorState
              message={`读不到拒单记录：${(activity.error as Error).message}`}
              onRetry={() => void activity.refetch()}
            />
          ) : rows.length === 0 ? (
            <div className="flex flex-col items-center gap-3 text-center">
              <ShieldAlert className="size-6 text-muted-foreground" />
              <EmptyState
                message={all.length === 0 ? "最近没有拒单" : "没有符合条件的拒单"}
                onClear={hasFilters ? clearFilters : undefined}
              />
            </div>
          ) : (
            <div className="-mx-4 -mb-4">
              {activity.isError ? (
                <div className="px-4 pt-3">
                  <ErrorState
                    inline
                    message={`刷新失败，下面仍是上次的结果：${(activity.error as Error).message}`}
                    onRetry={() => void activity.refetch()}
                  />
                </div>
              ) : null}
              <Table mobileLayout="cards" className="table-fixed min-w-[880px]">
                <TableHeader>
                  <TableRow>
                    <TableHead className="w-[120px]">时间</TableHead>
                    <TableHead className="w-[120px]">Agent</TableHead>
                    <TableHead className="w-[140px]">账户</TableHead>
                    <TableHead className="w-[90px]">股票</TableHead>
                    <TableHead className="w-[150px]">委托</TableHead>
                    <TableHead className="w-[110px]">层级</TableHead>
                    <TableHead>拒因</TableHead>
                    <TableHead className="w-[90px]">来源</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {rows.map((row) => {
                    const account =
                      row.accountId === null
                        ? null
                        : (accountMap.get(row.accountId) ?? null);
                    return (
                      <TableRow key={row.key}>
                        <TableCell
                          label="时间"
                          className="whitespace-nowrap tabular-nums text-muted-foreground"
                        >
                          {formatTradeTime(row.at)}
                        </TableCell>
                        <TableCell label="Agent" className="truncate">
                          {row.agentName ??
                            (row.agentId === null
                              ? "—"
                              : `#${row.agentId.slice(0, 8)}`)}
                        </TableCell>
                        <TableCell label="账户" className="truncate">
                          {account !== null ? (
                            <Link
                              to={`/me/accounts/${account.account_id}`}
                              className="hover:underline"
                            >
                              {account.name}
                            </Link>
                          ) : row.accountId !== null ? (
                            <span className="text-muted-foreground">
                              #{row.accountId.slice(0, 8)}
                            </span>
                          ) : (
                            "—"
                          )}
                        </TableCell>
                        <TableCell
                          label="股票"
                          className="whitespace-nowrap tabular-nums"
                        >
                          {row.stockCode}
                        </TableCell>
                        <TableCell
                          label="委托"
                          className="whitespace-nowrap tabular-nums"
                        >
                          {row.side === null
                            ? "—"
                            : `${ORDER_SIDE_LABEL[row.side]} ${row.qty ?? "—"} 股`}
                          {row.price !== null ? ` @ ${row.price}` : ""}
                        </TableCell>
                        <TableCell label="层级" className="whitespace-nowrap">
                          <Badge
                            variant={
                              row.scope === "platform" ? "secondary" : "outline"
                            }
                            className="text-[10px] font-normal"
                          >
                            {REJECTION_SCOPE_LABEL[row.scope]}
                          </Badge>
                        </TableCell>
                        <TableCell label="拒因" className="min-w-0">
                          <div className="flex flex-col gap-0.5">
                            <span className="truncate font-mono text-[11px] text-muted-foreground">
                              {row.reasonCode}
                            </span>
                            <span className="truncate" title={row.message}>
                              {row.message}
                            </span>
                          </div>
                        </TableCell>
                        <TableCell label="来源" className="truncate">
                          {row.origin === null
                            ? "—"
                            : (REJECTION_ORIGIN_LABEL[row.origin] ?? row.origin)}
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            </div>
          )}
          {activity.data?.truncated ? (
            <p className="mt-3 text-[11px] text-muted-foreground">
              只看了最近的交易唤醒，更早的拒单请到动态流里翻。
            </p>
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
