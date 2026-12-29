/**
 * 管理后台 v2 · 配置中心（T1.4，parity #11）。
 *
 * - 分组进 URL `?group=`，关键字 `?q=`（`useUrlListState` 统一序列化，变更重置 page=1）；
 * - 参数列表用 `DataTable`，筛选变化不跨组保留旧数据；
 * - 配置中心不轮询：仅 `refetchOnWindowFocus` + `LastUpdated` 手动刷新，变更后失效立即取新；
 * - 编辑 `FormSheet`（长文本/JSON 等宽）、历史 `DetailSheet` + `AuditTrail`、
 *   回滚 `ConfirmDialog`（写清目标值）、固定规则 `KeyValueList`；
 * - 六态：首屏骨架、刷新中 `UpdatingNotice`、刷新失败保留旧数据与原等价文案、
 *   空态区分筛选排空、首载错 `ErrorState`（含 request_id 与重试）。
 */
import * as React from "react";
import { Link } from "react-router";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Lock } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { SegmentedControl } from "@/components/ui/segmented-control";
import {
  adminMeQueryOptions,
  listAdminConfig,
  type AdminConfigEntry,
  type AdminConfigVersion,
  type AdminConfigList,
} from "@/lib/admin-api";
import { filterConfigEntries } from "@/lib/admin-catalog";
import { CONFIG_LABELS } from "@/lib/config-labels";
import {
  CONFIG_GROUP_LABEL,
  CONFIG_VALUE_TYPE_LABEL,
  labelOf,
} from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { qk } from "../../api/query-keys";
import { can } from "../../api/permissions";
import { useUrlListState } from "../../api/use-url-list-state";
import { v2Path } from "../../paths";
import { asyncErrorRequestId } from "../../ui/async-content";
import {
  DataTable,
  type DataTableColumn,
} from "../../ui/data-table";
import { FilterBar } from "../../ui/filter-bar";
import { KeyValueList } from "../../ui/key-value-list";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import {
  ErrorState,
  TableSkeleton,
  UpdatingNotice,
} from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import {
  ConfigEditSheet,
  type ConfigUpdateVariables,
} from "./ConfigEditSheet";
import { ConfigHistorySheet } from "./ConfigHistorySheet";
import {
  ConfigRollbackDialog,
  type ConfigRollbackTarget,
} from "./ConfigRollbackDialog";
import {
  configEntryName,
  configRefreshFailureMessage,
  configScopeLabel,
  configUpdatedByLabel,
  displayConfigValue,
} from "./config-model";

const CONFIG_COLUMNS: readonly DataTableColumn<AdminConfigEntry>[] = [
  {
    id: "param",
    header: "参数",
    cell: (entry, index) => (
      <div className="min-w-0 space-y-1">
        <div className="text-sm font-medium text-foreground">
          {configEntryName(entry.key)}
        </div>
        <code className="block break-all font-mono text-xs text-muted-foreground">
          {entry.key}
        </code>
        <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
          <span>{configScopeLabel(entry.scope)}</span>
          {entry.editable ? null : (
            <span
              id={`config-readonly-reason-${index}`}
              data-slot="config-readonly-reason"
              className="inline-flex items-center gap-1"
            >
              <Lock className="size-3 shrink-0" aria-hidden="true" />
              <span>{entry.readonly_reason?.trim() || "只读"}</span>
            </span>
          )}
        </div>
      </div>
    ),
  },
  {
    id: "value",
    header: "当前值",
    cell: (entry) => (
      <code className="block whitespace-pre-wrap break-all font-mono text-xs">
        {displayConfigValue(entry)}
      </code>
    ),
  },
  {
    id: "type",
    header: "类型",
    cell: (entry) => (
      <StatusBadge tone="neutral">
        {labelOf(CONFIG_VALUE_TYPE_LABEL, entry.value_type)}
      </StatusBadge>
    ),
  },
  {
    id: "description",
    header: "说明",
    cell: (entry) => {
      const description =
        CONFIG_LABELS[entry.key]?.description ?? entry.description ?? "—";
      return (
        <span className="text-xs text-muted-foreground">{description}</span>
      );
    },
  },
  {
    id: "updatedAt",
    header: "最近更新",
    cell: (entry) => (
      <div className="space-y-0.5">
        <div className="text-xs tabular-nums">
          {formatBeijingTime(entry.updated_at, { date: true, seconds: true })}
        </div>
        <div className="text-xs text-muted-foreground">
          {configUpdatedByLabel(entry.updated_by)}
        </div>
      </div>
    ),
  },
];

export function ConfigPage() {
  const queryClient = useQueryClient();
  const { keyword: q, filters, hasActiveFilters, setKeyword, setFilter, reset } =
    useUrlListState({ keywordParam: "q", filterKeys: ["group"] });
  const group = filters.group ?? "";

  const config = useQuery({
    queryKey: qk.config.list(group || undefined),
    queryFn: () => listAdminConfig(group || undefined),
    retry: false,
    refetchOnWindowFocus: true,
  });
  const me = useQuery(adminMeQueryOptions);
  const canWrite = can(me.data ?? null, "config:param:write");
  const canRollback = can(me.data ?? null, "config:param:rollback");

  const [editing, setEditing] = React.useState<AdminConfigEntry | null>(null);
  const [historyEntry, setHistoryEntry] =
    React.useState<AdminConfigEntry | null>(null);
  const [rollbackTarget, setRollbackTarget] =
    React.useState<ConfigRollbackTarget | null>(null);

  const items = React.useMemo(
    () =>
      filterConfigEntries(
        config.data?.items ?? [],
        q,
        CONFIG_LABELS,
        CONFIG_GROUP_LABEL,
      ),
    [config.data?.items, q],
  );
  const groups = ["", ...(config.data?.groups ?? [])];
  const hardcoded = config.data?.hardcoded ?? [];

  const replaceCachedEntry = React.useCallback(
    (updated: AdminConfigEntry) => {
      queryClient.setQueryData<AdminConfigList>(
        qk.config.list(group || undefined),
        (prev) => {
          if (!prev) return prev;
          return {
            ...prev,
            items: prev.items.map((item) =>
              item.key === updated.key && item.scope === updated.scope
                ? updated
                : item,
            ),
          };
        },
      );
    },
    [queryClient, group],
  );

  const reloadLatest = React.useCallback(
    async (entry: AdminConfigEntry): Promise<AdminConfigEntry | null> => {
      const result = await config.refetch();
      const latest = result?.data ?? config.data;
      return (
        latest?.items.find(
          (item) => item.key === entry.key && item.scope === entry.scope,
        ) ?? null
      );
    },
    [config.refetch, config.data],
  );

  const hasData = config.data !== undefined;
  const isEmpty = items.length === 0;
  const emptyMessage = q.trim()
    ? `没有匹配「${q.trim()}」的配置项`
    : "没有符合条件的配置";
  const isFirstLoading = config.isLoading && !hasData;
  const isUpdating = config.isFetching && hasData;
  const staleError = config.error && hasData ? config.error : null;

  return (
    <div className="space-y-6" data-slot="config-page">
      <PageHeader
        title="配置中心"
        purpose={
          <>
            可调参数与限额：热更新、留痕可回滚。采集端点开关（如竞价过程帧）在{" "}
            <Link
              to={v2Path("datasources")}
              className="font-medium text-foreground underline-offset-2 hover:underline"
            >
              数据接口
            </Link>{" "}
            页打开即时生效。
          </>
        }
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={config.dataUpdatedAt ?? 0}
            isFetching={config.isFetching}
            onRefresh={() => {
              void config.refetch();
            }}
          />
        }
      />

      <FilterBar
        keyword={q}
        onKeywordChange={setKeyword}
        keywordPlaceholder="搜索名称 / key / 说明"
        searchLabel="搜索配置项"
        facets={
          <SegmentedControl
            value={group}
            onValueChange={(value) =>
              setFilter("group", value === "" ? undefined : value)
            }
            options={groups.map((value) => ({
              value,
              label: value ? labelOf(CONFIG_GROUP_LABEL, value) : "全部",
            }))}
          />
        }
        active={hasActiveFilters}
        onReset={reset}
        resetLabel="重置"
      />

      <Card>
        <CardHeader>
          <CardTitle as="h2">
            可调参数
            {config.data ? (
              <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
                {items.length}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {staleError ? (
            <ErrorState
              inline
              message={configRefreshFailureMessage(staleError)}
              requestId={asyncErrorRequestId(staleError)}
              onRetry={() => {
                void config.refetch();
              }}
            />
          ) : null}
          {isUpdating ? <UpdatingNotice /> : null}
          {staleError ? (
            <StatusBadge tone="warning">非最新</StatusBadge>
          ) : null}
          <DataTable<AdminConfigEntry>
            columns={CONFIG_COLUMNS}
            rows={items}
            rowKey={(entry) => `${entry.key}@${entry.scope}`}
            isLoading={isFirstLoading}
            error={hasData ? undefined : (config.error ?? undefined)}
            isEmpty={isEmpty}
            empty={{
              message: emptyMessage,
              actionLabel: "清除搜索",
              onClear: q ? () => setKeyword("") : undefined,
            }}
            onRetry={() => {
              void config.refetch();
            }}
            rowActions={(entry, index) => (
              <>
                {canWrite ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    disabled={!entry.editable}
                    aria-describedby={
                      entry.editable
                        ? undefined
                        : `config-readonly-reason-${index}`
                    }
                    onClick={() => setEditing(entry)}
                  >
                    编辑
                  </Button>
                ) : null}
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  aria-label={`查看「${configEntryName(entry.key)}」的历史`}
                  onClick={() => setHistoryEntry(entry)}
                >
                  历史
                </Button>
              </>
            )}
            actionsHeader="操作"
            mobileLayout="cards"
            caption="配置参数"
          />
        </CardContent>
      </Card>

      {hasData || isFirstLoading ? (
        <Card>
          <CardHeader>
            <CardTitle as="h2">固定规则（只读）</CardTitle>
          </CardHeader>
          <CardContent>
            {config.data === undefined ? (
              <TableSkeleton rows={2} />
            ) : (
              <KeyValueList
                items={hardcoded.map((item) => ({
                  label: item.category,
                  value: (
                    <div className="space-y-1">
                      {item.examples.length > 0 ? (
                        <ul className="list-disc space-y-0.5 pl-4 font-mono text-xs">
                          {item.examples.map((example) => (
                            <li key={example}>{example}</li>
                          ))}
                        </ul>
                      ) : null}
                      {item.note ? (
                        <p className="text-xs text-muted-foreground">
                          {item.note}
                        </p>
                      ) : null}
                    </div>
                  ),
                }))}
                emptyMessage="暂无固定规则"
              />
            )}
          </CardContent>
        </Card>
      ) : null}

      <ConfigEditSheet
        open={editing !== null}
        entry={editing}
        onOpenChange={(open) => {
          if (!open) setEditing(null);
        }}
        onSaved={(updated: AdminConfigEntry, _vars: ConfigUpdateVariables) => {
          replaceCachedEntry(updated);
        }}
        reloadLatest={reloadLatest}
      />

      <ConfigHistorySheet
        open={historyEntry !== null}
        entry={historyEntry}
        onOpenChange={(open) => {
          if (!open) setHistoryEntry(null);
        }}
        canRollback={canRollback}
        onRequestRollback={(entry, version: AdminConfigVersion) => {
          setRollbackTarget({ entry, version });
        }}
      />

      <ConfigRollbackDialog
        target={rollbackTarget}
        onOpenChange={(open) => {
          if (!open) setRollbackTarget(null);
        }}
        onRolledBack={(updated) => {
          replaceCachedEntry(updated);
          setRollbackTarget(null);
          setHistoryEntry(null);
        }}
      />
    </div>
  );
}

export default ConfigPage;
