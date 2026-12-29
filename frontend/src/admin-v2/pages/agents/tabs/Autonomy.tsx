import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight, History, ShieldBan } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Separator } from "@/components/ui/separator";
import { Switch } from "@/components/ui/switch";
import {
  getAdminAgentAutonomy,
  setAdminAgentAutonomySwitch,
  type AdminAutonomyItem,
  type AdminAutonomySwitch,
  type AdminAutonomySwitchResult,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { adminInvalidationKeys } from "../../../api/invalidate";
import { qk } from "../../../api/query-keys";
import { useAdminMutation } from "../../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../../ui/data-table";
import { DetailSheet } from "../../../ui/detail-sheet";
import {
  EmptyState,
  ErrorState,
  TableSkeleton,
  UpdatingNotice,
} from "../../../ui/states";
import { StatusBadge } from "../../../ui/status-badge";
import {
  agentRecordTime,
  autonomyDetailText,
  autonomyEmptyMessage,
  autonomySwitchFailureMessage,
  autonomySwitchScopeText,
  autonomySwitchToast,
  autonomyUnswitchableNote,
} from "../agent-model";

const AUTONOMY_PAGE_SIZE = 20;

/**
 * 配置 / 自主活动（旧 `AdminAgentAutonomyTab` parity）。
 *
 * - 禁用入口：每个自治开关一行（label / 状态 / key / 说明 / 管住哪些分类），就地切换并 PATCH；
 *   `switch_key === null` 的分类没有可禁用项，单独说明；无 `agent:agent:write` 时开关只读；
 * - 时间线：全量分类分段筛选 + 服务端分页，行点击用 `DetailSheet` 看 `detail` 全量字段；
 * - `gaps` 明说这条时间线覆盖不到什么，不把「没有」和「没记」混在一起。
 */
export function AutonomyTab({
  agentId,
  canWrite = true,
}: {
  readonly agentId: string;
  readonly canWrite?: boolean;
}) {
  const [category, setCategory] = React.useState("");
  const [page, setPage] = React.useState(1);
  const [selected, setSelected] = React.useState<AdminAutonomyItem | null>(null);
  const [saveError, setSaveError] = React.useState<string | null>(null);

  const query = useQuery({
    queryKey: qk.agents.autonomy(agentId, {
      category: category || undefined,
      page,
      pageSize: AUTONOMY_PAGE_SIZE,
    }),
    queryFn: () =>
      getAdminAgentAutonomy(agentId, {
        category: category || null,
        page,
        pageSize: AUTONOMY_PAGE_SIZE,
      }),
    retry: false,
    refetchOnWindowFocus: true,
  });

  const save = useAdminMutation<
    AdminAutonomySwitchResult,
    { key: AdminAutonomySwitch["key"]; enabled: boolean }
  >({
    mutationFn: ({ key, enabled }) =>
      setAdminAgentAutonomySwitch(agentId, key, enabled),
    invalidates: () =>
      adminInvalidationKeys("agents.setAutonomySwitch", {
        agentId,
        agentTab: "autonomy",
      }),
    successToast: (variables) =>
      autonomySwitchToast(variables.key, variables.enabled),
    toastOnError: false,
    onSuccess: () => setSaveError(null),
    onError: (error) => setSaveError(autonomySwitchFailureMessage(error)),
  });

  const data = query.data;
  const firstLoading = query.isLoading && !data;
  const firstError = !data && query.error;
  const staleError = query.error && data ? query.error : null;
  const updating = query.isFetching && Boolean(data);

  if (firstLoading) {
    return (
      <div className="space-y-4" data-slot="agent-autonomy-tab">
        <TableSkeleton rows={6} />
      </div>
    );
  }

  if (firstError) {
    return (
      <div className="space-y-4" data-slot="agent-autonomy-tab">
        <Card>
          <CardContent>
            <ErrorState
              message={adminErrorMessage(firstError)}
              requestId={asyncErrorRequestId(firstError)}
              onRetry={() => {
                void query.refetch();
              }}
            />
          </CardContent>
        </Card>
      </div>
    );
  }

  if (!data) {
    return (
      <div className="space-y-4" data-slot="agent-autonomy-tab">
        <Card>
          <CardContent>
            <EmptyState inline message="没有自主活动数据" />
          </CardContent>
        </Card>
      </div>
    );
  }

  const disabledCount = data.switches.filter((item) => !item.enabled).length;
  const unswitchableNote = autonomyUnswitchableNote(data.categories);
  const categoryLabel = (value: string): string =>
    data.categories.find((row) => row.value === value)?.label ?? "其它";

  const timelineColumns: readonly DataTableColumn<AdminAutonomyItem>[] = [
    {
      id: "at",
      header: "时间",
      cell: (item) => (
        <span className="whitespace-nowrap text-xs tabular-nums">
          {agentRecordTime(item.at)}
        </span>
      ),
    },
    {
      id: "category",
      header: "类型",
      cell: (item) => (
        <Badge variant="outline" className="text-[10px]">
          {categoryLabel(item.category)}
        </Badge>
      ),
    },
    {
      id: "summary",
      header: "摘要",
      cell: (item) => (
        <div className="min-w-0">
          <div className="line-clamp-2">{item.summary}</div>
          <div className="font-mono text-[11px] text-muted-foreground">
            {item.action}
            {item.result && item.result !== "success" ? ` · ${item.result}` : ""}
          </div>
        </div>
      ),
    },
    {
      id: "detail",
      header: "详情",
      align: "right",
      cell: (item) => (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          aria-label={`查看 ${item.summary}`}
          onClick={(event) => {
            event.stopPropagation();
            setSelected(item);
          }}
        >
          <ChevronRight aria-hidden="true" />
        </Button>
      ),
    },
  ];

  const filterOptions: ReadonlyArray<{ value: string; label: string }> = [
    { value: "", label: `全部 ${data.pagination.total}` },
    ...data.categories.map((row) => ({
      value: row.value as string,
      label: `${row.label} ${row.count}`,
    })),
  ];

  return (
    <div className="space-y-4" data-slot="agent-autonomy-tab">
      {staleError ? (
        <>
          <ErrorState
            inline
            message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(staleError)}`}
            requestId={asyncErrorRequestId(staleError)}
            onRetry={() => {
              void query.refetch();
            }}
          />
          <StatusBadge tone="warning">非最新</StatusBadge>
        </>
      ) : null}
      {updating ? <UpdatingNotice /> : null}

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-1.5">
            <ShieldBan className="size-4" aria-hidden="true" />
            禁用入口
            <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
              {disabledCount} 项已禁用
            </span>
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          {saveError ? <ErrorState inline message={saveError} /> : null}
          {canWrite ? null : (
            <p
              id="agent-autonomy-readonly"
              className="text-xs text-muted-foreground"
            >
              只读：缺少 agent:agent:write 权限。
            </p>
          )}
          {data.switches.map((item) => (
            <div
              key={item.key}
              className="flex flex-wrap items-start justify-between gap-3"
            >
              <div className="min-w-0 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <Label
                    htmlFor={`autonomy-switch-${item.key}`}
                    className="text-sm font-medium"
                  >
                    {item.label}
                  </Label>
                  <Badge variant={item.enabled ? "secondary" : "destructive"}>
                    {item.enabled ? "开" : "已禁用"}
                  </Badge>
                  <span className="font-mono text-[11px] text-muted-foreground">
                    {item.key}
                  </span>
                </div>
                <p className="text-xs text-muted-foreground">
                  {item.description}
                </p>
                <p className="text-[11px] text-muted-foreground">
                  {autonomySwitchScopeText(item, data.categories)}
                </p>
              </div>
              <Switch
                id={`autonomy-switch-${item.key}`}
                checked={item.enabled}
                disabled={save.isPending || !canWrite}
                aria-describedby={canWrite ? undefined : "agent-autonomy-readonly"}
                onCheckedChange={(checked) => {
                  setSaveError(null);
                  save.mutate({ key: item.key, enabled: checked });
                }}
              />
            </div>
          ))}
          {unswitchableNote ? (
            <p className="text-xs text-muted-foreground">
              没有可禁用项：{unswitchableNote}
            </p>
          ) : null}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-1.5">
            <History className="size-4" aria-hidden="true" />
            时间线
            <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
              {data.pagination.total}
            </span>
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <SegmentedControl<string>
            options={filterOptions}
            value={category}
            onValueChange={(next) => {
              setCategory(next);
              setPage(1);
            }}
          />
          <DataTable<AdminAutonomyItem>
            columns={timelineColumns}
            rows={data.items}
            rowKey={(item) => item.id}
            isEmpty={data.items.length === 0}
            empty={{ message: autonomyEmptyMessage(category) }}
            onRowClick={(item) => setSelected(item)}
            getRowAriaLabel={(item) => `查看 ${item.summary}`}
            page={data.pagination.page}
            pageSize={data.pagination.page_size}
            total={data.pagination.total}
            onPageChange={setPage}
            caption="自主活动时间线"
            unit="条"
          />
          {data.gaps.length > 0 ? (
            <>
              <Separator />
              <div className="space-y-1">
                <p className="text-xs text-muted-foreground">
                  这条时间线覆盖不到
                </p>
                <ul className="list-disc space-y-0.5 pl-4 text-xs text-muted-foreground">
                  {data.gaps.map((gap) => (
                    <li key={gap}>{gap}</li>
                  ))}
                </ul>
              </div>
            </>
          ) : null}
        </CardContent>
      </Card>

      <DetailSheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
        title={selected?.summary ?? ""}
        description={
          selected
            ? `${agentRecordTime(selected.at)} · ${selected.action_label}${
                selected.trace_id ? ` · trace ${selected.trace_id}` : ""
              }`
            : undefined
        }
        width="lg"
      >
        <DetailSheet.Body>
          {selected && Object.keys(selected.detail).length === 0 ? (
            <EmptyState inline message="没有更多字段" />
          ) : null}
          {selected
            ? Object.entries(selected.detail).map(([key, value]) => (
                <DetailSheet.Section key={key} title={key}>
                  <pre className="whitespace-pre-wrap break-all font-mono text-xs">
                    {autonomyDetailText(value)}
                  </pre>
                </DetailSheet.Section>
              ))
            : null}
        </DetailSheet.Body>
      </DetailSheet>
    </div>
  );
}
