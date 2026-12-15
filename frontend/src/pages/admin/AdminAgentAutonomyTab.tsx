import { adminErrorMessage } from "@/lib/admin-errors";
import type { AgentId } from "@/lib/identity-ids";
import { toast } from "sonner";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { ChevronRight, History, ShieldBan } from "lucide-react";

import { formatRecordTime } from "@/components/agents/agent-record-sheet";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Pagination } from "@/components/ui/pagination";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Separator } from "@/components/ui/separator";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  getAdminAgentAutonomy,
  setAdminAgentAutonomySwitch,
  type AdminAutonomyCategory,
  type AdminAutonomyItem,
  type AdminAutonomySwitch,
} from "@/lib/admin-api";

const PAGE_SIZE = 20;

/** detail 里的值可能是对象/数组：详情抽屉统一按 JSON 展示，不做猜测性渲染。 */
function detailText(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return JSON.stringify(value, null, 2);
}

/**
 * 「自主活动」页：agent 自己干了什么（写记忆 / 排计划 / 复盘 / 联网检索 / 派活 / 申请换角色）。
 *
 * 为什么不是「运行账」的翻版：运行账回答「它被叫醒了多少次」，这一页回答「它醒来之后
 * 自己写下了什么」。两个问题、两份数据，混在一起两边都看不清。
 *
 * 数据来源是**已有**的两条记录（审计 + 节律事件）在后端合并，前端只做展示：
 * 分类口径、摘要文案、禁用开关都在 `backend/app/agent/application/autonomy.py`。
 */
export function AdminAgentAutonomyTab({ agentId }: { agentId: AgentId }) {
  const [category, setCategory] = useState<AdminAutonomyCategory | "">("");
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<AdminAutonomyItem | null>(null);
  const queryClient = useQueryClient();

  const activity = useQuery({
    queryKey: ["admin", "agent", agentId, "autonomy", category, page],
    queryFn: () =>
      getAdminAgentAutonomy(agentId, {
        category: category || null,
        page,
        pageSize: PAGE_SIZE,
      }),
  });

  const save = useMutation({
    mutationFn: (input: { key: AdminAutonomySwitch["key"]; enabled: boolean }) =>
      setAdminAgentAutonomySwitch(agentId, input.key, input.enabled),
    onSuccess: (_data, input) => {
      toast.success(
        input.enabled
          ? `已启用「${input.key}」，下一次唤醒按新状态执行`
          : `已禁用「${input.key}」，相关入口会立即被拦住`
      );
      // 时间线本身也会跟着变（关掉写操作后不再有新行），两个 key 一起失效。
      void queryClient.invalidateQueries({ queryKey: ["admin", "agent"] });
    },
  });

  if (activity.isLoading) return <Skeleton className="h-64 w-full" />;
  if (activity.isError)
    return <ErrorState message={adminErrorMessage(activity.error)} onRetry={() => void activity.refetch()} />;
  const data = activity.data;
  if (!data) return null;

  const unswitchable = data.categories.filter((item) => item.switch_key === null);
  const options = [
    { value: "", label: `全部 ${data.pagination.total}` },
    ...data.categories.map((item) => ({
      value: item.value,
      label: `${item.label} ${item.count}`,
    })),
  ];

  return (
    <div className="space-y-4 text-sm">
      <Card>
        <CardHeaderRow>
          <CardTitle className="flex items-center gap-2 text-sm">
            <ShieldBan className="size-4 text-muted-foreground" />
            禁用入口
            <span className="font-normal text-muted-foreground">
              {data.switches.filter((item) => !item.enabled).length} 项已禁用
            </span>
          </CardTitle>
        </CardHeaderRow>
        <CardContent className="space-y-4">
          {data.switches.map((item) => (
            <div key={item.key} className="flex items-start justify-between gap-4">
              <div className="min-w-0 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <Label htmlFor={`autonomy-switch-${item.key}`}>{item.label}</Label>
                  <Badge
                    variant={item.enabled ? "secondary" : "destructive"}
                    className="font-normal"
                  >
                    {item.enabled ? "开" : "已禁用"}
                  </Badge>
                  <span className="font-mono text-[10px] text-muted-foreground">
                    {item.key}
                  </span>
                </div>
                <p className="text-xs text-muted-foreground">{item.description}</p>
                <p className="text-xs text-muted-foreground">
                  管住{" "}
                  {data.categories
                    .filter((row) => item.categories.includes(row.value))
                    .map((row) => row.label)
                    .join(" / ")}
                </p>
              </div>
              <Switch
                id={`autonomy-switch-${item.key}`}
                checked={item.enabled}
                disabled={save.isPending}
                onCheckedChange={(checked) => save.mutate({ key: item.key, enabled: checked })}
              />
            </div>
          ))}
          {unswitchable.length ? (
            <p className="text-xs text-muted-foreground">
              没有可禁用项：
              {unswitchable.map((item) => `${item.label}（${item.note}）`).join("；")}
            </p>
          ) : null}
          {save.isError ? (
            <p className="text-sm text-destructive">{`保存失败：${adminErrorMessage(save.error)}`}</p>
          ) : null}
        </CardContent>
      </Card>

      <Card>
        <CardHeaderRow>
          <CardTitle className="flex items-center gap-2 text-sm">
            <History className="size-4 text-muted-foreground" />
            时间线
            <span className="font-normal text-muted-foreground">{data.pagination.total}</span>
          </CardTitle>
        </CardHeaderRow>
        <CardContent className="space-y-3">
          <SegmentedControl
            value={category}
            onValueChange={(value) => {
              setCategory(value as AdminAutonomyCategory | "");
              setPage(1);
            }}
            options={options}
          />
          {data.items.length ? (
            <>
              <Table mobileLayout="cards" className="table-fixed min-w-[640px]">
                <TableHeader>
                  <TableRow>
                    <TableHead className="w-[148px]">时间</TableHead>
                    <TableHead className="w-[92px]">类型</TableHead>
                    <TableHead>摘要</TableHead>
                    <TableHead className="w-[56px] text-right">详情</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {data.items.map((item) => (
                    <TableRow
                      key={item.id}
                      className="cursor-pointer"
                      onClick={() => setSelected(item)}
                    >
                      <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
                        {formatRecordTime(item.at)}
                      </TableCell>
                      <TableCell label="类型">
                        <Badge variant="outline" className="text-[10px] font-normal">
                          {data.categories.find((row) => row.value === item.category)?.label ??
                            "其它"}
                        </Badge>
                      </TableCell>
                      <TableCell label="摘要">
                        <p className="line-clamp-2">{item.summary}</p>
                        <p className="mt-0.5 font-mono text-[10px] text-muted-foreground">
                          {item.action}
                          {item.result && item.result !== "success" ? ` · ${item.result}` : ""}
                        </p>
                      </TableCell>
                      <TableCell className="text-right">
                        <Button
                          variant="ghost"
                          size="icon"
                          aria-label={`查看 ${item.summary}`}
                          onClick={() => setSelected(item)}
                        >
                          <ChevronRight />
                        </Button>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
              <Pagination pagination={data.pagination} onChange={setPage} unit="条" />
            </>
          ) : (
            <EmptyState
              message={
                category
                  ? "这一类还没有自主活动"
                  : "这个 agent 还没有自主活动记录"
              }
            />
          )}
        </CardContent>
        {data.gaps.length ? (
          <>
            <Separator />
            <CardContent className="space-y-1 pt-3">
              <p className="text-xs font-medium text-muted-foreground">这条时间线覆盖不到</p>
              <ul className="list-disc space-y-0.5 pl-4 text-xs text-muted-foreground">
                {data.gaps.map((gap) => (
                  <li key={gap}>{gap}</li>
                ))}
              </ul>
            </CardContent>
          </>
        ) : null}
      </Card>

      <Sheet open={selected !== null} onOpenChange={(open) => !open && setSelected(null)}>
        <SheetContent className="flex w-full flex-col sm:max-w-2xl">
          <SheetHeader>
            <SheetTitle className="break-all">{selected?.summary}</SheetTitle>
            <SheetDescription>
              {formatRecordTime(selected?.at)} · {selected?.action_label}
              {selected?.trace_id ? ` · trace ${selected.trace_id}` : ""}
            </SheetDescription>
          </SheetHeader>
          <div className="min-h-0 flex-1 space-y-2 overflow-y-auto py-4">
            {selected
              ? Object.entries(selected.detail).map(([key, value]) => (
                  <div key={key} className="space-y-0.5">
                    <p className="font-mono text-[10px] text-muted-foreground">{key}</p>
                    <pre className="whitespace-pre-wrap break-all text-xs">
                      {detailText(value)}
                    </pre>
                  </div>
                ))
              : null}
          </div>
        </SheetContent>
      </Sheet>
    </div>
  );
}
