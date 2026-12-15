import { isIdentityId } from "@/lib/identity-ids";
import { identityFilterState } from "@/lib/identity-filter";
import { PageHeader } from "@/components/layout/page-header";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw, Send } from "lucide-react";

import {
  EmptyState,
  ErrorState,
  InvalidFilterState,
  TableSkeleton,
  UpdatingNotice,
} from "@/components/market/data-state";
import { toast } from "sonner";
import { adminErrorMessage } from "@/lib/admin-errors";
import { activatableRowClass, rowActivationKeyDown } from "@/lib/table-row-activation";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Pagination } from "@/components/ui/pagination";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  adminMeQueryOptions,
  fetchAdminNotificationChannels,
  fetchAdminNotificationStats,
  listAdminNotifications,
  sendAdminTestNotification,
  type AdminNotification,
  type AdminNotificationChannel,
} from "@/lib/admin-api";
import { SEVERITY_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";

interface Filters {
  recipient: string;
  kind: string;
  severity: number | null;
  read: boolean | null;
  since: string;
  until: string;
}

const EMPTY_FILTERS: Filters = {
  recipient: "",
  kind: "",
  severity: null,
  read: null,
  since: "",
  until: "",
};

const READ_OPTIONS: { value: boolean | null; label: string }[] = [
  { value: null, label: "全部" },
  { value: false, label: "未读" },
  { value: true, label: "已读" },
];

function severityVariant(severity: number) {
  if (severity === 0) return "destructive" as const;
  if (severity === 1) return "secondary" as const;
  return "outline" as const;
}

function parseRecipient(value: string): string | undefined {
  const text = value.trim();
  if (!text) return undefined;
  return text;
}

function ChannelRow({ channel }: { channel: AdminNotificationChannel }) {
  return (
    <div className="flex items-center justify-between gap-3 py-2">
      <div className="flex items-center gap-2">
        <span className="font-mono text-xs">{channel.name}</span>
        <Badge
          variant={channel.enabled ? "secondary" : "outline"}
          className={
            channel.enabled
              ? "text-[10px] font-normal"
              : "text-[10px] font-normal text-muted-foreground opacity-60"
          }
        >
          {channel.enabled ? "启用" : "未启用"}
        </Badge>
        {channel.enabled && !channel.configured ? (
          <Badge variant="outline" className="text-[10px] font-normal">
            未配置
          </Badge>
        ) : null}
      </div>
      <span className="truncate text-xs text-muted-foreground">{channel.description}</span>
    </div>
  );
}

export function AdminNotificationsPage() {
  const queryClient = useQueryClient();
  const [filters, setFilters] = useState<Filters>(EMPTY_FILTERS);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);
  const [selected, setSelected] = useState<AdminNotification | null>(null);
  const [testOpen, setTestOpen] = useState(false);
  const [testRecipient, setTestRecipient] = useState("");
  const [testSeverity, setTestSeverity] = useState(2);
  const [testError, setTestError] = useState<string | null>(null);
  const me = useQuery(adminMeQueryOptions);
  const canWrite = Boolean(
    me.data &&
      (me.data.permissions.includes("*") ||
        me.data.permissions.includes("notification:notification:write"))
  );

  // 列表筛选的收件人必须是完整 UUID；测试通知允许留空（留空 = 发给自己）。
  const recipientFilter = identityFilterState(filters.recipient);
  const testRecipientValid = !testRecipient.trim() || isIdentityId(testRecipient.trim());
  const filtered = JSON.stringify(filters) !== JSON.stringify(EMPTY_FILTERS);

  const update = (patch: Partial<Filters>) => {
    setFilters((current) => ({ ...current, ...patch }));
    setPage(1);
  };
  const resetFilters = () => {
    setFilters(EMPTY_FILTERS);
    setPage(1);
  };

  const list = useQuery({
    queryKey: ["admin", "notifications", filters, page, pageSize],
    enabled: recipientFilter !== "invalid",
    queryFn: () =>
      listAdminNotifications({
        recipient_user_id: parseRecipient(filters.recipient),
        kind: filters.kind || undefined,
        severity: filters.severity ?? undefined,
        read: filters.read ?? undefined,
        since: filters.since || undefined,
        until: filters.until || undefined,
        page,
        page_size: pageSize,
      }),
    placeholderData: recipientFilter !== "invalid" ? (prev) => prev : undefined,
  });

  const stats = useQuery({
    queryKey: ["admin", "notifications", "stats", filters.since, filters.until],
    queryFn: () =>
      fetchAdminNotificationStats({
        since: filters.since || undefined,
        until: filters.until || undefined,
      }),
    placeholderData: (prev) => prev,
  });

  const channels = useQuery({
    queryKey: ["admin", "notifications", "channels"],
    queryFn: fetchAdminNotificationChannels,
    staleTime: 60_000,
  });

  const send = useMutation({
    mutationFn: () =>
      sendAdminTestNotification({
        recipient_user_id: parseRecipient(testRecipient),
        severity: testSeverity,
      }),
    onSuccess: (data) => {
      setTestOpen(false);
      setTestRecipient("");
      setTestSeverity(2);
      setTestError(null);
      toast.success(`已发送测试通知 #${data.id} 给 ${data.recipient_user_id}`);
      void queryClient.invalidateQueries({ queryKey: ["admin", "notifications"] });
    },
    onError: (error) => setTestError(`发送失败：${adminErrorMessage(error)}`),
  });

  const rows = list.data?.items ?? [];
  const fact = stats.data;
  // kind 中文名只认后端（`stats.kind_labels`），前端不抄第二份清单
  const kindLabels = fact?.kind_labels ?? {};

  return (
    <div className="space-y-4">
      <PageHeader title="通知通道" />
      <div className="flex flex-wrap items-center gap-2">
        <div className="flex flex-col gap-1">
          <Input
            className="h-8 w-28"
            autoCapitalize="none"
            value={filters.recipient}
            placeholder="收件人 UUID"
            aria-invalid={recipientFilter === "invalid"}
            aria-describedby={
              recipientFilter === "invalid"
                ? "admin-notifications-recipient-hint"
                : undefined
            }
            aria-label="收件人 ID"
            onChange={(event) => update({ recipient: event.target.value })}
          />
          {recipientFilter === "invalid" ? (
            <p
              id="admin-notifications-recipient-hint"
              role="alert"
              className="max-w-48 text-[11px] text-destructive"
            >
              请填完整的收件人 UUID，或清空后继续。
            </p>
          ) : null}
        </div>
        <div className="flex items-center gap-1">
          <Button
            size="sm"
            variant={filters.kind === "" ? "secondary" : "ghost"}
            onClick={() => update({ kind: "" })}
          >
            全部类型
          </Button>
          {Object.entries(kindLabels).map(([kind, label]) => (
            <Button
              key={kind}
              size="sm"
              title={kind}
              variant={filters.kind === kind ? "secondary" : "ghost"}
              onClick={() => update({ kind })}
            >
              {label}
            </Button>
          ))}
        </div>
        <div className="flex items-center gap-1">
          {Object.entries(SEVERITY_LABEL).map(([key, label]) => {
            const severity = Number(key);
            return (
              <Button
                key={key}
                size="sm"
                variant={filters.severity === severity ? "secondary" : "ghost"}
                onClick={() =>
                  update({ severity: filters.severity === severity ? null : severity })
                }
              >
                {label}
              </Button>
            );
          })}
        </div>
        <div className="flex items-center gap-1">
          {READ_OPTIONS.map((option) => (
            <Button
              key={option.label}
              size="sm"
              variant={filters.read === option.value ? "secondary" : "ghost"}
              onClick={() => update({ read: option.value })}
            >
              {option.label}
            </Button>
          ))}
        </div>
        <Input
          className="h-8 w-44"
          type="datetime-local"
          value={filters.since}
          aria-label="起始时间"
          onChange={(event) => update({ since: event.target.value })}
        />
        <span className="text-xs text-muted-foreground">—</span>
        <Input
          className="h-8 w-44"
          type="datetime-local"
          value={filters.until}
          aria-label="截止时间"
          onChange={(event) => update({ until: event.target.value })}
        />
        {filtered ? (
          <Button size="sm" variant="ghost" onClick={resetFilters}>
            清除筛选
          </Button>
        ) : null}
      </div>

      <div className="grid gap-3 md:grid-cols-3">
        <Card>
          <CardHeader>
            <CardTitle className="text-sm">通知</CardTitle>
          </CardHeader>
          <CardContent className="flex items-end gap-6">
            <div>
              <div className="text-2xl font-semibold tabular-nums">
                {fact ? fact.total : "—"}
              </div>
              <div className="text-[11px] text-muted-foreground">总数</div>
            </div>
            <div>
              <div className="text-2xl font-semibold tabular-nums">
                {fact ? fact.unread : "—"}
              </div>
              <div className="text-[11px] text-muted-foreground">未读</div>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="text-sm">按类型</CardTitle>
          </CardHeader>
          <CardContent className="space-y-1">
            {fact && Object.keys(fact.by_kind).length > 0 ? (
              Object.entries(fact.by_kind).map(([kind, count]) => (
                <div key={kind} className="flex items-center justify-between text-xs">
                  <span className="text-muted-foreground" title={kind}>
                    {kindLabels[kind] ?? kind}
                  </span>
                  <span className="tabular-nums">{count}</span>
                </div>
              ))
            ) : (
              <span className="text-xs text-muted-foreground">—</span>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="text-sm">按级别</CardTitle>
          </CardHeader>
          <CardContent className="space-y-1">
            {fact && Object.keys(fact.by_severity).length > 0 ? (
              Object.entries(fact.by_severity).map(([severity, count]) => (
                <div key={severity} className="flex items-center justify-between text-xs">
                  <span className="text-muted-foreground">
                    {labelOf(SEVERITY_LABEL, severity)}
                  </span>
                  <span className="tabular-nums">{count}</span>
                </div>
              ))
            ) : (
              <span className="text-xs text-muted-foreground">—</span>
            )}
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">
            通道
            {channels.data ? (
              <span className="ml-1.5 font-normal text-muted-foreground tabular-nums">
                {channels.data.channels.filter((channel) => channel.enabled).length}/
                {channels.data.channels.length}
              </span>
            ) : null}
          </CardTitle>
        </CardHeaderRow>
        <CardContent className="divide-y">
          {channels.isLoading ? (
            <TableSkeleton rows={4} />
          ) : channels.error ? (
            <ErrorState
              message={adminErrorMessage(channels.error)}
              onRetry={() => void channels.refetch()}
            />
          ) : (
            channels.data?.channels.map((channel) => (
              <ChannelRow key={channel.name} channel={channel} />
            ))
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">
            通知
            {list.data ? (
              <span className="ml-1.5 font-normal text-muted-foreground tabular-nums">
                {list.data.total}
              </span>
            ) : null}
          </CardTitle>
          <div className="flex items-center gap-1.5">
            <Button
              size="sm"
              variant="outline"
              disabled={list.isFetching}
              onClick={() => {
                void list.refetch();
                void stats.refetch();
              }}
            >
              <RefreshCw className="mr-1 h-3.5 w-3.5" />
              刷新
            </Button>
            <Button
              size="sm"
              disabled={!canWrite}
              onClick={() => {
                setTestError(null);
                setTestOpen(true);
              }}
            >
              <Send className="mr-1 h-3.5 w-3.5" />
              发送测试通知
            </Button>
          </div>
        </CardHeaderRow>
        <CardContent><div className="-mx-4 -mb-4">
          {recipientFilter === "invalid" ? (
            <InvalidFilterState
              message="筛选条件不合法，已暂停加载"
              hint="补全或清空收件人 UUID 后会自动继续。"
            />
          ) : list.isLoading ? (
            <div className="p-4">
              <TableSkeleton rows={8} />
            </div>
          ) : list.error && rows.length === 0 ? (
            <ErrorState
              message={adminErrorMessage(list.error)}
              onRetry={() => void list.refetch()}
            />
          ) : rows.length === 0 ? (
            <EmptyState
              message={filtered ? "这组条件下没有通知" : "还没有通知"}
              onClear={filtered ? resetFilters : undefined}
            />
          ) : (
            <>
            {list.error ? (
              <div className="px-4 pt-3">
                <ErrorState
                  inline
                  message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(list.error)}`}
                  onRetry={() => void list.refetch()}
                />
              </div>
            ) : list.isFetching ? (
              <UpdatingNotice className="px-4 pt-2" />
            ) : null}
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="w-16">ID</TableHead>
                  <TableHead>收件人</TableHead>
                  <TableHead>类型</TableHead>
                  <TableHead>级别</TableHead>
                  <TableHead>通道</TableHead>
                  <TableHead>标题</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead>时间</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((row) => (
                  <TableRow
                    key={row.id}
                    className={activatableRowClass}
                    tabIndex={0}
                    aria-haspopup="dialog"
                    aria-expanded={selected?.id === row.id}
                    onClick={() => setSelected(row)}
                    onKeyDown={rowActivationKeyDown(() => setSelected(row))}
                  >
                    <TableCell className="font-mono text-xs text-muted-foreground">
                      {row.id}
                    </TableCell>
                    <TableCell className="text-xs" title={`user #${row.recipient_user_id}`}>
                      {row.recipient_username ?? `#${row.recipient_user_id}`}
                    </TableCell>
                    <TableCell className="text-xs" title={row.kind}>
                      {row.kind_label}
                    </TableCell>
                    <TableCell>
                      <Badge
                        variant={severityVariant(row.severity)}
                        className="text-[10px] font-normal"
                      >
                        {labelOf(SEVERITY_LABEL, String(row.severity))}
                      </Badge>
                    </TableCell>
                    <TableCell className="text-xs text-muted-foreground">
                      {row.channel}
                    </TableCell>
                    <TableCell className="max-w-[320px] truncate text-xs">
                      {row.title}
                    </TableCell>
                    <TableCell className="text-xs">
                      {row.read_at ? (
                        <span className="text-muted-foreground">已读</span>
                      ) : (
                        <span className="font-medium">未读</span>
                      )}
                    </TableCell>
                    <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
                      {formatBeijingTime(row.created_at)}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            </>
          )}
          <Pagination
            pagination={
              list.data
                ? {
                    page: list.data.page,
                    page_size: list.data.page_size,
                    total: list.data.total,
                    total_pages: list.data.total_pages,
                  }
                : undefined
            }
            onChange={setPage}
            onPageSizeChange={(size) => {
              setPageSize(size);
              setPage(1);
            }}
            pageSizeOptions={[20, 50, 100]}
          />
        </div></CardContent>
      </Card>

      <Sheet open={selected !== null} onOpenChange={(open) => !open && setSelected(null)}>
        <SheetContent className="w-full overflow-y-auto sm:max-w-xl">
          {selected ? (
            <>
              <SheetHeader>
                <SheetTitle className="pr-6 text-base">{selected.title}</SheetTitle>
              </SheetHeader>
              <div className="mt-3 flex flex-wrap items-center gap-1.5">
                <Badge
                  variant="outline"
                  className="text-[10px] font-normal"
                  title={selected.kind}
                >
                  {selected.kind_label}
                </Badge>
                <Badge
                  variant={severityVariant(selected.severity)}
                  className="text-[10px] font-normal"
                >
                  {labelOf(SEVERITY_LABEL, String(selected.severity))}
                </Badge>
                <Badge variant="outline" className="text-[10px] font-normal">
                  {selected.channel}
                </Badge>
                <span className="text-[11px] text-muted-foreground">
                  {formatBeijingTime(selected.created_at)}
                </span>
              </div>

              <div className="mt-4 whitespace-pre-wrap text-sm leading-relaxed">
                {selected.body}
              </div>

              <div className="mt-6 space-y-1 text-[11px] text-muted-foreground">
                <div className="flex justify-between">
                  <span>通知 ID</span>
                  <span className="tabular-nums">{selected.id}</span>
                </div>
                <div className="flex justify-between">
                  <span>收件人</span>
                  <span className="tabular-nums">
                    {selected.recipient_username ?? "—"} (#{selected.recipient_user_id})
                  </span>
                </div>
                <div className="flex justify-between">
                  <span>来源事件</span>
                  <span className="tabular-nums">{selected.event_id ?? "—"}</span>
                </div>
                <div className="flex justify-between">
                  <span>已读时间</span>
                  <span className="tabular-nums">{formatBeijingTime(selected.read_at)}</span>
                </div>
              </div>

              <div className="mt-4">
                <pre className="max-h-64 overflow-auto rounded-md bg-background/60 p-2 text-[11px]">
                  {JSON.stringify(selected.payload ?? {}, null, 2)}
                </pre>
              </div>
            </>
          ) : null}
        </SheetContent>
      </Sheet>

      <Dialog
        open={testOpen}
        onOpenChange={(open) => {
          setTestOpen(open);
          if (!open) {
            setTestError(null);
            send.reset();
          }
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>发送测试通知</DialogTitle>
            <DialogDescription>
              写入一条 kind=test 的站内信；不填收件人则发给自己（按管理员用户名匹配用户账号）。
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <Input
              autoCapitalize="none"
              value={testRecipient}
              placeholder="收件人 UUID（默认自己）"
              aria-invalid={!testRecipientValid}
              aria-describedby={
                !testRecipientValid
                  ? "admin-notifications-test-recipient-hint"
                  : testError
                    ? "admin-notifications-test-error"
                    : undefined
              }
              aria-label="收件人 ID"
              onChange={(event) => setTestRecipient(event.target.value)}
            />
            <div className="flex items-center gap-1">
              {Object.entries(SEVERITY_LABEL).map(([key, label]) => (
                <Button
                  key={key}
                  size="sm"
                  variant={testSeverity === Number(key) ? "secondary" : "ghost"}
                  onClick={() => setTestSeverity(Number(key))}
                >
                  {label}
                </Button>
              ))}
            </div>
          </div>
          {!testRecipientValid ? (
            <p
              id="admin-notifications-test-recipient-hint"
              role="alert"
              className="text-sm text-destructive"
            >
              请输入完整的收件人 UUID。
            </p>
          ) : null}
          {testError ? (
            <p
              id="admin-notifications-test-error"
              role="alert"
              className="text-sm text-destructive"
            >
              {testError}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setTestOpen(false)}>
              取消
            </Button>
            <Button disabled={send.isPending || !testRecipientValid} onClick={() => send.mutate()}>
              {send.isPending ? "发送中…" : "发送"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
