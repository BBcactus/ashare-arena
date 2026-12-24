import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight, Wrench } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { AdminMarkdown as Markdown } from "../../../ui/markdown";
import { SearchInput } from "@/components/ui/search-input";
import { Separator } from "@/components/ui/separator";
import { Switch } from "@/components/ui/switch";
import {
  getAdminAgentTools,
  updateAdminAgentCapabilities,
  type AdminAgentCapabilitiesResult,
  type AdminAgentTool,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatBeijingTime } from "@/lib/time";
import {
  CAP_TRADING_WRITE,
  canTrade,
  planTradingOverride,
} from "@/lib/capabilities";
import { adminInvalidationKeys } from "../../../api/invalidate";
import { qk } from "../../../api/query-keys";
import { useAdminMutation } from "../../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../../ui/data-table";
import { DetailSheet } from "../../../ui/detail-sheet";
import { EmptyState, ErrorState, UpdatingNotice } from "../../../ui/states";
import { StatusBadge } from "../../../ui/status-badge";
import {
  AGENT_TRADING_SWITCH_TOAST,
  agentTradingSwitchFailureMessage,
  toolGroup,
  toolGroupNames,
} from "../agent-model";

const TOOL_EMPTY_MESSAGE = "没有符合条件的工具";
const TOOL_NO_DATA_MESSAGE = "没有工具目录数据";

/**
 * 配置 / 工具（旧 `AdminAgentToolsTab` parity）。
 *
 * - 交易开关：可写 `trading.write` 的覆盖集合；`capabilities_source === "agent"` 时可「恢复跟随角色」；
 * - 工具目录只读：按名称/说明搜索 + 按前缀分组筛选，点开 `DetailSheet` 看完整说明；
 * - 不改工具权限语义：所有 MCP 工具对所有 agent 可见，能不能执行由角色闸门与账户归属判定；
 * - 无 `agent:agent:write` 时只读：隐藏「恢复跟随角色」、禁用开关并标明原因。
 */
export function ToolsTab({
  agentId,
  canWrite = true,
}: {
  readonly agentId: string;
  readonly canWrite?: boolean;
}) {
  const [keyword, setKeyword] = React.useState("");
  const [group, setGroup] = React.useState("");
  const [selected, setSelected] = React.useState<AdminAgentTool | null>(null);
  const [saveError, setSaveError] = React.useState<string | null>(null);

  const query = useQuery({
    queryKey: qk.agents.tools(agentId),
    queryFn: () => getAdminAgentTools(agentId),
    retry: false,
    refetchOnWindowFocus: true,
  });

  const save = useAdminMutation<AdminAgentCapabilitiesResult, boolean | null>({
    mutationFn: (enabled) => {
      const data = query.data;
      if (enabled === null || !data) {
        return updateAdminAgentCapabilities(agentId, null);
      }
      return updateAdminAgentCapabilities(
        agentId,
        planTradingOverride(data.capabilities, data.role_capabilities, enabled),
      );
    },
    invalidates: () =>
      adminInvalidationKeys("agents.updateCapabilities", {
        agentId,
        agentTab: "tools",
      }),
    successToast: AGENT_TRADING_SWITCH_TOAST,
    toastOnError: false,
    onSuccess: () => setSaveError(null),
    onError: (error) => setSaveError(agentTradingSwitchFailureMessage(error)),
  });

  const data = query.data;
  const items = React.useMemo(() => data?.tools ?? [], [data]);
  const localTools = data?.local_tools ?? [];
  const groups = React.useMemo(() => toolGroupNames(items), [items]);
  const trading = data ? canTrade(data.trading_enabled, data.capabilities) : false;

  const trimmedKeyword = keyword.trim().toLowerCase();
  const visible = React.useMemo(
    () =>
      items.filter((tool) => {
        if (group && toolGroup(tool.name) !== group) return false;
        if (trimmedKeyword === "") return true;
        return `${tool.name} ${tool.description}`
          .toLowerCase()
          .includes(trimmedKeyword);
      }),
    [items, group, trimmedKeyword],
  );

  const columns = React.useMemo<readonly DataTableColumn<AdminAgentTool>[]>(
    () => [
      {
        id: "name",
        header: "工具",
        cell: (tool) => (
          <span className="font-mono text-xs font-medium break-all">
            {tool.name}
          </span>
        ),
      },
      {
        id: "description",
        header: "功能说明",
        cell: (tool) => (
          <span className="line-clamp-2 text-muted-foreground">
            {tool.description || "—"}
          </span>
        ),
      },
      {
        id: "group",
        header: "分类",
        cell: (tool) => (
          <Badge variant="outline" className="text-[10px]">
            {toolGroup(tool.name)}
          </Badge>
        ),
      },
      {
        id: "detail",
        header: "详情",
        align: "right",
        cell: (tool) => (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            aria-label={`查看 ${tool.name}`}
            onClick={(event) => {
              event.stopPropagation();
              setSelected(tool);
            }}
          >
            <ChevronRight aria-hidden="true" />
          </Button>
        ),
      },
    ],
    [],
  );

  const staleError = query.error && data ? query.error : null;
  const updating = query.isFetching && Boolean(data);
  const emptyMessage = data ? TOOL_EMPTY_MESSAGE : TOOL_NO_DATA_MESSAGE;

  return (
    <div className="space-y-4" data-slot="agent-tools-tab">
      {data ? (
        <Card>
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex flex-wrap items-center gap-2">
                <Label htmlFor="agent-trading" className="text-sm font-medium">
                  交易开关
                </Label>
                <Badge variant="outline" className="font-mono text-[10px]">
                  {CAP_TRADING_WRITE}
                </Badge>
                {!data.trading_enabled ? (
                  <Badge variant="outline">非交易角色</Badge>
                ) : data.capabilities_source === "agent" ? (
                  <Badge variant="outline">独立配置</Badge>
                ) : (
                  <Badge variant="outline">跟随角色</Badge>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {canWrite && data.capabilities_source === "agent" ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    disabled={save.isPending}
                    onClick={() => {
                      setSaveError(null);
                      save.mutate(null);
                    }}
                  >
                    恢复跟随角色
                  </Button>
                ) : null}
                <Switch
                  id="agent-trading"
                  checked={trading}
                  disabled={save.isPending || !data.trading_enabled || !canWrite}
                  aria-describedby={canWrite ? undefined : "agent-trading-readonly"}
                  onCheckedChange={(checked) => {
                    setSaveError(null);
                    save.mutate(checked);
                  }}
                />
                <span className="text-xs tabular-nums text-muted-foreground">
                  全部 {data.counts.registered} 个工具可见
                </span>
              </div>
            </div>
          </CardHeader>
          <CardContent className="space-y-3">
            {saveError ? <ErrorState inline message={saveError} /> : null}
            <Separator />
            <p className="text-xs text-muted-foreground">
              所有 MCP 工具对所有 agent 可见；能不能执行由角色闸门与账户归属判定，不在工具维度开权限。
            </p>
            <p
              id={canWrite ? undefined : "agent-trading-readonly"}
              className="text-xs text-muted-foreground"
            >
              {trading ? "可交易" : "不可交易"}
              {!canWrite
                ? " · 只读：缺少 agent:agent:write 权限。"
                : data.trading_enabled
                  ? " · 交易角色默认可交易，关掉后这个 agent 不能下单 / 撤单。"
                  : " · 角色 kind 不是交易角色，开关只读。"}
            </p>
          </CardContent>
        </Card>
      ) : null}

      {data ? (
      <Card data-slot="agent-local-tools-card">
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <CardTitle className="flex items-center gap-1.5">
              <Wrench className="size-4" aria-hidden="true" />
              本机自建工具 · 只读
              <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
                {localTools.length}
              </span>
            </CardTitle>
            <span className="text-xs text-muted-foreground">
              {data?.local_tools_reported_at
                ? `listener 上报于 ${formatBeijingTime(data.local_tools_reported_at, { date: true })}`
                : "listener 尚未上报"}
            </span>
          </div>
        </CardHeader>
        <CardContent className="space-y-2">
          <p className="text-xs text-muted-foreground">
            本机 tools/ 目录下的文件名、大小与修改时间；不上传内容、不执行。只读展示，没有编辑入口。
          </p>
          {localTools.length ? (
            <ul className="divide-y" data-slot="agent-local-tools-list">
              {localTools.map((tool) => (
                <li key={tool.name} className="flex flex-wrap items-center justify-between gap-2 py-2">
                  <span className="break-all font-mono text-xs">{tool.name}</span>
                  <span className="text-xs tabular-nums text-muted-foreground">
                    {tool.size} B
                    {tool.updated_at
                      ? ` · ${formatBeijingTime(tool.updated_at, { date: true })}`
                      : ""}
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <EmptyState
              inline
              message={
                data?.local_tools_reported_at
                  ? "本机 tools/ 目录为空"
                  : "listener 尚未上报本机工具（旧版 listener 或尚未心跳）"
              }
            />
          )}
        </CardContent>
      </Card>
      ) : null}

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-1.5">
            <Wrench className="size-4" aria-hidden="true" />
            工具目录
            {data ? (
              <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
                {items.length}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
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
          <div className="flex flex-wrap items-center gap-2">
            <SearchInput
              aria-label="搜索工具"
              placeholder="搜索工具名称 / 描述"
              value={keyword}
              onChange={(event) => setKeyword(event.target.value)}
              onClear={() => setKeyword("")}
              className="w-full sm:w-64"
            />
            <div className="flex flex-wrap gap-1">
              {["", ...groups].map((value) => (
                <Button
                  key={value || "all"}
                  type="button"
                  size="sm"
                  variant={group === value ? "secondary" : "ghost"}
                  aria-pressed={group === value}
                  onClick={() => setGroup(value)}
                >
                  {value || "全部分类"}
                </Button>
              ))}
            </div>
          </div>
          <DataTable<AdminAgentTool>
            columns={columns}
            rows={visible}
            rowKey={(tool) => tool.name}
            isLoading={query.isLoading && !data}
            error={data ? undefined : (query.error ?? undefined)}
            isEmpty={Boolean(data) && visible.length === 0}
            empty={{ message: emptyMessage }}
            onRetry={() => {
              void query.refetch();
            }}
            onRowClick={(tool) => setSelected(tool)}
            getRowAriaLabel={(tool) => `查看 ${tool.name}`}
            caption="工具目录"
            unit="个"
          />
        </CardContent>
      </Card>

      <DetailSheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
        title={selected?.name ?? ""}
        description={selected ? toolGroup(selected.name) : undefined}
        width="lg"
      >
        <DetailSheet.Body>
          <Markdown>{selected?.description || "暂无说明"}</Markdown>
        </DetailSheet.Body>
      </DetailSheet>
    </div>
  );
}
