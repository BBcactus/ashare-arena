import { PageHeader } from "@/components/layout/page-header";
import { EmptyState } from "@/components/market/data-state";
import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Lock } from "lucide-react";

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
  const [group, setGroup] = useState("");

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
  const can = (permission: string) =>
    Boolean(
      me.data &&
        (me.data.permissions.includes("*") ||
          me.data.permissions.includes(permission))
    );
  const canWrite = can("config:param:write");
  const canRollback = can("config:param:rollback");

  const config = useQuery({
    queryKey: ["admin", "config", group],
    queryFn: () => listAdminConfig(group || undefined),
    placeholderData: (prev) => prev,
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
    onSuccess: () => {
      setEditing(null);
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
    onSuccess: () => {
      setRollbackTarget(null);
      setRollbackReason("");
      setHistoryEntry(null);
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

  const items = config.data?.items ?? [];
  const groups = ["", ...(config.data?.groups ?? [])];
  const hardcoded = config.data?.hardcoded ?? [];

  return (
    <div className="space-y-4">
      <PageHeader title="配置中心" />
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1">
          {groups.map((value) => (
            <Button
              key={value || "all"}
              size="sm"
              variant={group === value ? "secondary" : "ghost"}
              onClick={() => setGroup(value)}
            >
              {value || "全部"}
            </Button>
          ))}
        </div>
        <Button
          size="sm"
          variant="outline"
          disabled={config.isFetching}
          onClick={() => void config.refetch()}
        >
          刷新
        </Button>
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
            <div className="p-4">
              <Skeleton className="h-40 w-full" />
            </div>
          ) : config.error ? (
            <p className="p-4 text-sm text-destructive">
              {(config.error as Error).message}
            </p>
          ) : items.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">
              {group
                ? "该分组下没有配置项"
                : "还没有可调参数，模块接入配置服务后会自动出现"}
            </p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>键</TableHead>
                  <TableHead>值</TableHead>
                  <TableHead>类型</TableHead>
                  <TableHead>说明</TableHead>
                  <TableHead>更新</TableHead>
                  <TableHead className="text-right tabular-nums">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((entry) => (
                  <TableRow key={`${entry.key}@${entry.scope}`}>
                    <TableCell className="align-top">
                      <div className="font-mono text-xs">{entry.key}</div>
                      <div className="mt-0.5 flex items-center gap-1 text-[11px] text-muted-foreground">
                        <span>{entry.scope}</span>
                        {entry.editable ? null : (
                          <span className="inline-flex items-center gap-0.5">
                            <Lock className="h-3 w-3" />
                            {entry.readonly_reason ?? "只读"}
                          </span>
                        )}
                      </div>
                    </TableCell>
                    <TableCell className="align-top">
                      <code
                        className="block max-w-[260px] truncate text-xs"
                        title={formatValue(entry.value)}
                      >
                        {formatValue(entry.value)}
                      </code>
                    </TableCell>
                    <TableCell className="align-top">
                      <Badge
                        variant="outline"
                        className="text-[10px] font-normal"
                      >
                        {entry.value_type}
                      </Badge>
                    </TableCell>
                    <TableCell className="max-w-[240px] align-top text-xs text-muted-foreground">
                      {entry.description || "—"}
                    </TableCell>
                    <TableCell className="align-top text-xs text-muted-foreground">
                      <div>{entry.updated_by ?? "—"}</div>
                      <div className="tabular-nums">
                        {entry.updated_at ? formatBeijingTime(entry.updated_at) : ""}
                      </div>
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
                ))}
              </TableBody>
            </Table>
          )}
        </div></CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">写死配置（只读）</CardTitle>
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
              {editing?.key}
            </DialogTitle>
            <DialogDescription>
              scope={editing?.scope} · 保存即热更新并写审计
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
              值与类型 {draftType} 不匹配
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
                  {type}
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
              {(save.error as Error).message}
            </p>
          ) : null}

          <DialogFooter>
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
              {historyEntry?.key}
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
                {(history.error as Error).message}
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
                        · {version.actor_type} {version.actor_id}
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
              {(rollback.error as Error).message}
            </p>
          ) : null}
          <DialogFooter>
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
