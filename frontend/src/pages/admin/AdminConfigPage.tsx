import { hasAdminPermission } from "@/lib/admin-permissions";
import { CONFIG_GROUP_LABEL, CONFIG_VALUE_TYPE_LABEL, labelOf } from "@/lib/labels";
import { TableTime } from "@/components/admin/table-presentation";
import { LiveRefreshStatus, liveRefreshOptions } from "@/components/admin/live-refresh";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { SearchInput } from "@/components/ui/search-input";
import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState, TableSkeleton, UpdatingNotice } from "@/components/market/data-state";
import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { Lock, RefreshCw } from "lucide-react";
import { toast } from "sonner";
import { adminErrorMessage } from "@/lib/admin-errors";
import { filterConfigEntries } from "@/lib/admin-catalog";
import { CONFIG_LABELS } from "@/lib/config-labels";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Textarea } from "@/components/ui/textarea";
import {
  adminMeQueryOptions,
  listAdminConfig,
  listAdminConfigHistory,
  rollbackAdminConfig,
  updateAdminConfig,
  type AdminConfigEntry,
  type AdminConfigList,
  type AdminConfigVersion,
  type ConfigValueType,
} from "@/lib/admin-api";
import { formatBeijingTime } from "@/lib/time";

const VALUE_TYPES: ConfigValueType[] = [
  "int",
  "float",
  "bool",
  "str",
  "list",
  "dict",
  "json",
];

function displayConfigValue(entry: AdminConfigEntry) {
  if (typeof entry.value === "boolean") return entry.value ? "已开启" : "已关闭";
  if (entry.key.endsWith("_pct") && Number.isFinite(Number(entry.value))) return `${Number(entry.value) * 100}%`;
  if (entry.key.endsWith("max_trades_per_day")) return `${entry.value} 笔`;
  return formatValue(entry.value);
}
function scopeLabel(scope: string) { return scope === "global" ? "全局" : scope === "role" ? "角色" : scope === "env" ? "环境" : scope; }

type ParseResult =
  | { ok: true; value: unknown }
  | { ok: false; error: string };

function parseJson(text: string): ParseResult {
  try {
    return { ok: true, value: JSON.parse(text) };
  } catch (error) {
    return { ok: false, error: (error as Error).message };
  }
}

/** 与后端 `validate_value` 同口径：`null` 不算合法值。 */
function typeMatches(value: unknown, type: string): boolean {
  switch (type) {
    case "int":
      return typeof value === "number" && Number.isInteger(value);
    case "float":
      return typeof value === "number";
    case "bool":
      return typeof value === "boolean";
    case "str":
      return typeof value === "string";
    case "list":
      return Array.isArray(value);
    case "dict":
      return typeof value === "object" && value !== null && !Array.isArray(value);
    case "json":
      return (
        Array.isArray(value) ||
        (typeof value === "object" && value !== null)
      );
    default:
      return false;
  }
}

function formatValue(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

export function AdminConfigPage() {
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const q = searchParams.get("q") ?? "";
  const focus = searchParams.get("focus") ?? "";
  const [group, setGroup] = useState("");

  const updateQuery = (next: string) => {
    const params = new URLSearchParams(searchParams);
    if (next) params.set("q", next);
    else params.delete("q");
    params.delete("focus");
    setSearchParams(params, { replace: true });
  };

  const [editing, setEditing] = useState<AdminConfigEntry | null>(null);
  const [draftValue, setDraftValue] = useState("");
  const [draftType, setDraftType] = useState<ConfigValueType>("json");
  const [draftDescription, setDraftDescription] = useState("");
  const [draftReason, setDraftReason] = useState("");

  const [historyEntry, setHistoryEntry] = useState<AdminConfigEntry | null>(null);
  const [rollbackTarget, setRollbackTarget] =
    useState<AdminConfigVersion | null>(null);
  const [rollbackReason, setRollbackReason] = useState("");

  const me = useQuery(adminMeQueryOptions);
  const can = (permission: string) => hasAdminPermission(me.data?.permissions, permission);
  const canWrite = can("config:param:write");
  const canRollback = can("config:param:rollback");

  const config = useQuery({
    queryKey: ["admin", "config", group],
    queryFn: () => listAdminConfig(group || undefined),
    placeholderData: (prev) => prev,
    ...liveRefreshOptions(),
  });

  const history = useQuery({
    queryKey: [
      "admin",
      "config",
      "history",
      historyEntry?.key,
      historyEntry?.scope,
    ],
    queryFn: () =>
      listAdminConfigHistory(historyEntry!.key, historyEntry!.scope),
    enabled: historyEntry !== null,
  });

  const parsed = useMemo(() => parseJson(draftValue), [draftValue]);
  const typeOk = parsed.ok && typeMatches(parsed.value, draftType);

  const invalidate = () =>
    queryClient.invalidateQueries({ queryKey: ["admin", "config"] });

  const save = useMutation({
    mutationFn: () => {
      if (!editing || !parsed.ok) throw new Error("值不是合法 JSON");
      return updateAdminConfig(editing.key, {
        value: parsed.value,
        value_type: draftType,
        old_value: editing.value,
        scope: editing.scope,
        description: draftDescription.trim() || undefined,
        reason: draftReason.trim() || undefined,
      });
    },
    onSuccess: (updated) => {
      const name = CONFIG_LABELS[updated.key]?.name ?? updated.key;
      setEditing(null);
      // 立即回显：先替换当前分组缓存里的这一行，再 invalidate 和服务端对账
      queryClient.setQueryData<AdminConfigList>(["admin", "config", group], (prev) =>
        prev
          ? {
              ...prev,
              items: prev.items.map((item) =>
                item.key === updated.key && item.scope === updated.scope
                  ? updated
                  : item
              ),
            }
          : prev
      );
      toast.success(`已保存「${name}」，新值从下一次判断开始生效`);
      void invalidate();
    },
  });

  const rollback = useMutation({
    mutationFn: () => {
      if (!historyEntry || !rollbackTarget) throw new Error("缺少目标版本");
      return rollbackAdminConfig(historyEntry.key, {
        version: rollbackTarget.version,
        old_value: historyEntry.value,
        scope: historyEntry.scope,
        reason: rollbackReason.trim(),
      });
    },
    onSuccess: (updated) => {
      const name =
        CONFIG_LABELS[updated.key]?.name ??
        historyEntry?.key ??
        updated.key;
      const version = rollbackTarget?.version;
      setRollbackTarget(null);
      setRollbackReason("");
      setHistoryEntry(null);
      queryClient.setQueryData<AdminConfigList>(["admin", "config", group], (prev) =>
        prev
          ? {
              ...prev,
              items: prev.items.map((item) =>
                item.key === updated.key && item.scope === updated.scope
                  ? updated
                  : item
              ),
            }
          : prev
      );
      toast.success(`已把「${name}」回滚到版本 v${version}`);
      void invalidate();
    },
  });

  const openEdit = (entry: AdminConfigEntry) => {
    setEditing(entry);
    setDraftValue(JSON.stringify(entry.value, null, 2));
    setDraftType((entry.value_type as ConfigValueType) ?? "json");
    setDraftDescription(entry.description ?? "");
    setDraftReason("");
  };

  const items = useMemo(
    () =>
      filterConfigEntries(
        config.data?.items ?? [],
        q,
        CONFIG_LABELS,
        CONFIG_GROUP_LABEL
      ),
    [config.data?.items, q]
  );
  const groups = ["", ...(config.data?.groups ?? [])];
  const hardcoded = config.data?.hardcoded ?? [];

  const focusRowRef = useRef<HTMLTableRowElement | null>(null);
  useEffect(() => {
    if (!focus) return;
    focusRowRef.current?.scrollIntoView?.({ block: "center" });
  }, [focus, items.length]);

  return (
    <div className="space-y-4">
      <PageHeader
        title="配置中心"
        description={
          <p className="text-xs text-muted-foreground">
            可调参数与限额：热更新、留痕可回滚。采集端点开关（如竞价过程帧）在{" "}
            <Link
              to="/admin/datasources"
              className="font-medium text-foreground underline-offset-2 hover:underline"
            >
              数据接口
            </Link>{" "}
            页打开即时生效。
          </p>
        }
      />
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <SegmentedControl value={group} onValueChange={setGroup} options={groups.map((value) => ({ value, label: value ? labelOf(CONFIG_GROUP_LABEL, value) : "全部" }))} />
          <SearchInput
            value={q}
            onChange={(event) => updateQuery(event.target.value)}
            onClear={() => updateQuery("")}
            placeholder="搜索名称 / key / 说明"
            aria-label="搜索配置项"
            className="w-48 sm:w-60"
          />
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <LiveRefreshStatus
            updatedAt={config.dataUpdatedAt ?? 0}
            isFetching={config.isFetching}
            isError={Boolean(config.error)}
          />
          <Button
            size="sm"
            variant="outline"
            disabled={config.isFetching}
            onClick={() => void config.refetch()}
          >
            <RefreshCw />
            刷新
          </Button>
        </div>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">
            可调参数
            {config.data ? (
              <span className="ml-1.5 font-normal text-muted-foreground tabular-nums">
                {items.length}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent><div className="-mx-4 -mb-4">
          {config.isLoading ? (
            <TableSkeleton rows={6} />
          ) : config.isError && !config.data ? (
            <ErrorState
              message={adminErrorMessage(config.error)}
              onRetry={() => void config.refetch()}
            />
          ) : items.length === 0 ? (
            <>
              {config.error ? (
                <div className="px-4 pt-3">
                  <ErrorState
                    inline
                    message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(config.error)}`}
                    onRetry={() => void config.refetch()}
                  />
                </div>
              ) : null}
              <EmptyState
                message={
                  q.trim()
                    ? `没有匹配「${q.trim()}」的配置项`
                    : "没有符合条件的配置"
                }
                onClear={q ? () => updateQuery("") : undefined}
                actionLabel="清除搜索"
              />
            </>
          ) : (
            <>
            {config.error ? (
              <div className="px-4 pt-3">
                <ErrorState
                  inline
                  message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(config.error)}`}
                  onRetry={() => void config.refetch()}
                />
              </div>
            ) : config.isFetching && config.isPlaceholderData ? (
              <UpdatingNotice className="px-4 pt-2" />
            ) : null}
            <Table mobileLayout="cards" className="table-fixed min-w-[850px]">
              <TableHeader>
                <TableRow>
                  <TableHead className="w-[27%]">参数</TableHead>
                  <TableHead className="w-[90px]">当前值</TableHead>
                  <TableHead className="w-[80px]">类型</TableHead>
                  <TableHead>说明</TableHead>
                  <TableHead className="w-[130px]">最近更新</TableHead>
                  <TableHead className="w-[110px] text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((entry) => {
                  const focused = focus
                    ? entry.key === focus
                    : q.trim() !== "" && items.length === 1;
                  return (
                  <TableRow
                    key={`${entry.key}@${entry.scope}`}
                    ref={focused ? focusRowRef : undefined}
                    className={focused ? "bg-accent/60" : undefined}
                  >
                    <TableCell className="align-top">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-medium text-sm">{CONFIG_LABELS[entry.key]?.name ?? entry.key}</span>
                        {focused ? (
                          <Badge variant="secondary" className="text-[10px] font-normal">
                            已定位
                          </Badge>
                        ) : null}
                      </div>
                      <div className="mt-1 truncate font-mono text-[10px] text-muted-foreground" title={entry.key}>{entry.key}</div>
                      <div className="mt-0.5 flex items-center gap-1 text-[11px] text-muted-foreground">
                        <span>{scopeLabel(entry.scope)}</span>
                        {entry.editable ? null : (
                          <span className="inline-flex items-center gap-0.5">
                            <Lock className="h-3 w-3" />
                            {entry.readonly_reason ?? "只读"}
                          </span>
                        )}
                      </div>
                    </TableCell>
                    <TableCell label="当前值" className={typeof entry.value === "number" ? "text-right tabular-nums" : undefined}>
                      <code
                        className="block max-w-[260px] truncate text-xs"
                        title={formatValue(entry.value)}
                      >
                        {displayConfigValue(entry)}
                      </code>
                    </TableCell>
                    <TableCell label="类型">
                      <Badge
                        variant="outline"
                        className="text-[10px] font-normal"
                      >
                        {labelOf(CONFIG_VALUE_TYPE_LABEL, entry.value_type)}
                      </Badge>
                    </TableCell>
                    <TableCell label="说明" className="text-xs text-muted-foreground">
                      {CONFIG_LABELS[entry.key]?.description ?? entry.description ?? "—"}
                    </TableCell>
                    <TableCell label="最近更新">
                      <TableTime value={entry.updated_at} />
                      <div className="mt-1 truncate text-xs text-muted-foreground">{entry.updated_by === "system" ? "系统" : entry.updated_by?.replace(/^admin:/, "管理员：") ?? "—"}</div>
                    </TableCell>
                    <TableCell className="text-right tabular-nums align-top">
                      <div className="flex justify-end gap-1">
                        {canWrite ? (
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={!entry.editable}
                            title={entry.readonly_reason ?? undefined}
                            onClick={() => openEdit(entry)}
                          >
                            编辑
                          </Button>
                        ) : null}
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => setHistoryEntry(entry)}
                        >
                          历史
                        </Button>
                      </div>
                    </TableCell>
                  </TableRow>
                  );
                })}
              </TableBody>
            </Table>
            </>
          )}
        </div></CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">固定规则（只读）</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-4 sm:grid-cols-2">
          {hardcoded.map((item) => (
            <div key={item.category} className="space-y-1.5">
              <p className="text-sm font-medium">{item.category}</p>
              <ul className="list-inside list-disc space-y-0.5 text-xs text-muted-foreground">
                {item.examples.map((example) => (
                  <li key={example}>{example}</li>
                ))}
              </ul>
              <p className="text-xs text-muted-foreground">{item.note}</p>
            </div>
          ))}
        </CardContent>
      </Card>

      <Dialog
        open={editing !== null}
        onOpenChange={(open) => !open && setEditing(null)}
      >
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle className="font-mono text-base">
              {CONFIG_LABELS[editing?.key ?? ""]?.name ?? editing?.key}
            </DialogTitle>
            <DialogDescription>
              作用范围：{editing ? scopeLabel(editing.scope) : ""} · 保存即热更新并写审计
            </DialogDescription>
          </DialogHeader>

          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label>旧值</Label>
              <pre className="h-32 overflow-auto rounded-md border bg-muted/40 p-2 text-xs">
                {editing ? formatValue(editing.value) : ""}
              </pre>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="config-value">新值（JSON）</Label>
              <Textarea
                id="config-value"
                spellCheck={false}
                value={draftValue}
                onChange={(event) => setDraftValue(event.target.value)}
                className="h-32 resize-none font-mono text-xs"
              />
            </div>
          </div>

          {!parsed.ok ? (
            <p className="text-xs text-destructive">
              JSON 解析失败：{parsed.error}
            </p>
          ) : !typeOk ? (
            <p className="text-xs text-destructive">
              值与类型「{labelOf(CONFIG_VALUE_TYPE_LABEL, draftType)}」不匹配
            </p>
          ) : null}

          <div className="space-y-1.5">
            <Label>类型</Label>
            <div className="flex flex-wrap gap-1">
              {VALUE_TYPES.map((type) => (
                <Button
                  key={type}
                  type="button"
                  size="sm"
                  variant={draftType === type ? "secondary" : "ghost"}
                  onClick={() => setDraftType(type)}
                >
                  {labelOf(CONFIG_VALUE_TYPE_LABEL, type)}
                </Button>
              ))}
            </div>
          </div>

          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor="config-desc">说明</Label>
              <Input
                id="config-desc"
                value={draftDescription}
                maxLength={500}
                onChange={(event) => setDraftDescription(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="config-reason">变更原因</Label>
              <Input
                id="config-reason"
                value={draftReason}
                maxLength={200}
                placeholder="可留空"
                onChange={(event) => setDraftReason(event.target.value)}
              />
            </div>
          </div>

          {save.isError ? (
            <p className="text-xs text-destructive">
              {`保存失败：${adminErrorMessage(save.error)}`}
            </p>
          ) : null}

          <DialogFooter>
            <DialogClose asChild>
              <Button size="sm" variant="outline" disabled={save.isPending}>
                取消
              </Button>
            </DialogClose>
            <Button
              size="sm"
              disabled={!parsed.ok || !typeOk || save.isPending}
              onClick={() => save.mutate()}
            >
              {save.isPending ? "保存中…" : "保存"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={historyEntry !== null}
        onOpenChange={(open) => !open && setHistoryEntry(null)}
      >
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle className="font-mono text-base">
              {CONFIG_LABELS[historyEntry?.key ?? ""]?.name ?? historyEntry?.key}
            </DialogTitle>
            <DialogDescription>
              版本历史（新的在前）· 回滚同样写审计，不删除历史
            </DialogDescription>
          </DialogHeader>

          <div className="max-h-[60vh] space-y-2 overflow-auto">
            {history.isLoading ? (
              <Skeleton className="h-24 w-full" />
            ) : history.error ? (
              <p className="text-sm text-destructive">
                {`历史记录加载失败：${adminErrorMessage(history.error)}`}
              </p>
            ) : (history.data?.items.length ?? 0) === 0 ? (
              <EmptyState message="还没有变更记录" />
            ) : (
              history.data!.items.map((version) => (
                <div
                  key={version.version}
                  className="rounded-md border p-3"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                      <Badge
                        variant="outline"
                        className="text-[10px] font-normal"
                      >
                        v{version.version}
                      </Badge>
                      <span className="tabular-nums">
                        {formatBeijingTime(version.created_at)}
                      </span>
                      <span>
                        · {version.actor_type === "admin" ? "管理员" : version.actor_type === "system" ? "系统" : version.actor_type} {version.actor_id}
                      </span>
                      {version.rollback_from ? (
                        <Badge
                          variant="secondary"
                          className="text-[10px] font-normal"
                        >
                          回滚自 v{version.rollback_from}
                        </Badge>
                      ) : null}
                    </div>
                    {canRollback && historyEntry?.editable ? (
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => {
                          setRollbackTarget(version);
                          setRollbackReason("");
                        }}
                      >
                        回滚
                      </Button>
                    ) : null}
                  </div>
                  {version.reason ? (
                    <p className="mt-1 text-xs text-muted-foreground">
                      原因：{version.reason}
                    </p>
                  ) : null}
                  <pre className="mt-2 max-h-32 overflow-auto rounded bg-muted/40 p-2 text-[11px]">
                    {formatValue(version.new_value)}
                  </pre>
                </div>
              ))
            )}
          </div>
        </DialogContent>
      </Dialog>

      <Dialog
        open={rollbackTarget !== null}
        onOpenChange={(open) => !open && setRollbackTarget(null)}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>回滚到 v{rollbackTarget?.version}</DialogTitle>
            <DialogDescription>
              回滚会把当前值改回该版本，并写一条新的审计记录。
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor="rollback-reason">原因（必填）</Label>
            <Input
              id="rollback-reason"
              value={rollbackReason}
              maxLength={200}
              onChange={(event) => setRollbackReason(event.target.value)}
            />
          </div>
          {rollback.isError ? (
            <p className="text-xs text-destructive">
              {`回滚失败：${adminErrorMessage(rollback.error)}`}
            </p>
          ) : null}
          <DialogFooter>
            <DialogClose asChild>
              <Button size="sm" variant="outline" disabled={rollback.isPending}>
                取消
              </Button>
            </DialogClose>
            <Button
              size="sm"
              variant="destructive"
              disabled={!rollbackReason.trim() || rollback.isPending}
              onClick={() => rollback.mutate()}
            >
              {rollback.isPending ? "回滚中…" : "确认回滚"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
