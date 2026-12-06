import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { AlertTriangle, RefreshCw } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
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
import { Pagination } from "@/components/ui/pagination";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  deleteAdminChannelIdentity,
  fetchAdminChannelApps,
  fetchAdminChannelBindings,
  fetchAdminChannelDeliveries,
  fetchAdminChannelIdentities,
  fetchAdminChannelStatus,
  importAdminChannelAppEnv,
  retryAdminChannelDelivery,
  testAdminChannelApp,
  updateAdminChannelApp,
  updateAdminChannelIdentity,
  type AdminChannelApp,
  type AdminChannelAppWriteBody,
  type AdminChannelDelivery,
  type AdminChannelIdentity,
  type ChannelAppSource,
  type ChannelAppState,
  type ChannelDeliveryStatus,
} from "@/lib/admin-api";
import { formatBeijingTime } from "@/lib/time";

const SOURCE_LABEL: Record<ChannelAppSource, string> = {
  env: "来自 .env",
  database: "已入库",
  none: "未配置",
};

const STATE_LABEL: Record<ChannelAppState, string> = {
  unconfigured: "未配置",
  configured: "已配置",
  enabled: "已启用",
};

const TARGET_KIND_LABEL: Record<string, string> = {
  agent: "Agent",
  room: "群房间",
  user: "用户",
};

const DIRECTION_LABEL: Record<string, string> = {
  inbound: "只接收",
  outbound: "只发送",
  both: "双向",
};

const REPLY_MODE_LABEL: Record<string, string> = {
  mirror: "镜像回复",
  mention_only: "仅被 @ 时",
  off: "不回复",
};

const IDENTITY_SOURCE_LABEL: Record<string, string> = {
  manual: "手工",
  code: "配对码",
  inbound: "入站",
};

const DELIVERY_STATUS_LABEL: Record<ChannelDeliveryStatus, string> = {
  produced: "待调度",
  delivered: "待投递",
  claimed: "投递中",
  consumed: "已消费",
  acked: "已送达",
  skipped: "已跳过",
  failed: "失败",
};

const GATE_LABEL: Record<string, string> = {
  binding_disabled: "绑定停用",
  binding_off: "不回复",
  mention_only: "未被 @",
};

const DELIVERY_PROVIDER_OPTIONS = [
  { value: "", label: "全部渠道" },
  { value: "feishu", label: "飞书" },
  { value: "wecom", label: "企微" },
];

const DELIVERY_STATUS_OPTIONS = [
  { value: "", label: "全部状态" },
  { value: "delivered", label: "待投递" },
  { value: "acked", label: "已送达" },
  { value: "skipped", label: "已跳过" },
  { value: "failed", label: "失败" },
];

function deliveryStatusVariant(status: ChannelDeliveryStatus) {
  if (status === "failed") return "destructive" as const;
  if (status === "acked") return "default" as const;
  if (status === "skipped") return "outline" as const;
  return "secondary" as const;
}

/** 闸门原因（skipped）与最后一次失败原因，二者只可能有一个有值。 */
function deliveryReason(row: AdminChannelDelivery): string | null {
  if (row.gate) return GATE_LABEL[row.gate] ?? row.gate;
  return row.last_error;
}

function shortId(value: string, length = 8): string {
  return value.length > length ? value.slice(0, length) : value;
}

function stateVariant(state: ChannelAppState) {
  if (state === "enabled") return "default" as const;
  if (state === "configured") return "secondary" as const;
  return "outline" as const;
}

function ProviderCard({ app }: { app: AdminChannelApp }) {
  const queryClient = useQueryClient();
  const [editOpen, setEditOpen] = useState(false);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const missing = app.credential_fields
    .filter((field) => field.required && !field.present)
    .map((field) => field.label);

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["admin", "channels"] });
  };

  const save = useMutation({
    mutationFn: (body: AdminChannelAppWriteBody) => updateAdminChannelApp(app.provider, body),
    onSuccess: () => {
      refresh();
      setEditOpen(false);
      toast.success(`${app.label}凭据已保存`);
    },
    onError: (cause) => toast.error((cause as Error).message),
  });

  const importEnv = useMutation({
    mutationFn: () => importAdminChannelAppEnv(app.provider),
    onSuccess: () => {
      refresh();
      toast.success(`${app.label}凭据已从 .env 导入`);
    },
    onError: (cause) => toast.error((cause as Error).message),
  });

  const test = useMutation({
    mutationFn: () => testAdminChannelApp(app.provider),
    onSuccess: (result) => {
      if (result.ok) {
        toast.success(
          `${app.label}连接正常${result.latency_ms == null ? "" : ` · ${result.latency_ms} ms`}`
        );
      } else {
        toast.error(result.message || "连接失败");
      }
    },
    onError: (cause) => toast.error((cause as Error).message),
  });

  const toggle = useMutation({
    mutationFn: (enabled: boolean) => updateAdminChannelApp(app.provider, { enabled }),
    onSuccess: refresh,
    onError: (cause) => toast.error((cause as Error).message),
  });

  // 只提交用户真填了的字段：留空 = 不修改（后端对密文缺省/空串都是保留旧值）
  const changes: AdminChannelAppWriteBody = {};
  for (const [name, value] of Object.entries(draft)) {
    if (value.trim()) {
      Object.assign(changes, { [name]: value.trim() });
    }
  }
  // env 来源时库里没有旧值，少填必填项会写出一行缺凭据的库记录、把 env 顶掉
  const envIncomplete =
    app.source === "env" &&
    app.credential_fields
      .filter((field) => field.required)
      .some((field) => !(draft[field.name] ?? "").trim());

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="flex flex-wrap items-center gap-1.5 text-sm">
          {app.label}
          <Badge variant="outline" className="text-[10px] font-normal">
            {SOURCE_LABEL[app.source]}
          </Badge>
          <Badge variant={stateVariant(app.state)} className="text-[10px] font-normal">
            {STATE_LABEL[app.state]}
          </Badge>
        </CardTitle>
        <div className="flex items-center gap-2">
          <Label htmlFor={`channel-enabled-${app.provider}`} className="text-xs text-muted-foreground">
            启用
          </Label>
          <Switch
            id={`channel-enabled-${app.provider}`}
            checked={app.enabled}
            disabled={app.source !== "database" || toggle.isPending}
            title={
              app.source === "database"
                ? undefined
                : "凭据入库后才能启停（先把 .env 导入或直接编辑凭据）"
            }
            onCheckedChange={(enabled) => toggle.mutate(enabled)}
          />
        </div>
      </CardHeaderRow>
      <CardContent>
        <div className="space-y-2 text-xs">
          <div className="flex items-center justify-between gap-2">
            <span className="text-muted-foreground">App ID</span>
            <span className="font-mono">{app.app_id || "—"}</span>
          </div>
          <div className="flex items-center justify-between gap-2">
            <span className="text-muted-foreground">密钥</span>
            <span className="font-mono">{app.secret_hint ?? "—"}</span>
          </div>
          <div className="flex items-start justify-between gap-2">
            <span className="shrink-0 text-muted-foreground">回调 URL</span>
            <span className="flex min-w-0 items-center gap-1">
              <code className="break-all font-mono text-[11px]">{app.callback_url}</code>
              <CopyButton value={app.callback_url} iconOnly label="复制回调 URL" />
            </span>
          </div>
          {app.callback_url_is_internal ? (
            <p className="flex items-center gap-1 text-amber-600">
              <AlertTriangle className="size-3.5 shrink-0" />
              内网地址，IM 平台回调不进来；先配 PUBLIC_BASE_URL
            </p>
          ) : null}
          {missing.length > 0 ? (
            <p className="text-muted-foreground">缺 {missing.join("、")}</p>
          ) : null}
          <div className="flex flex-wrap items-center gap-2 pt-1">
            <Button
              size="sm"
              variant="outline"
              onClick={() => {
                save.reset();
                setDraft({});
                setEditOpen(true);
              }}
            >
              编辑凭据
            </Button>
            {app.source === "env" ? (
              <Button
                size="sm"
                variant="secondary"
                disabled={importEnv.isPending}
                onClick={() => importEnv.mutate()}
              >
                导入到界面
              </Button>
            ) : null}
            <Button
              size="sm"
              variant="ghost"
              disabled={!app.configured || test.isPending}
              onClick={() => test.mutate()}
            >
              {test.isPending ? "测试中…" : "测试连接"}
            </Button>
          </div>
        </div>
      </CardContent>

      <Dialog open={editOpen} onOpenChange={(open) => (open ? null : setEditOpen(false))}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>编辑 {app.label} 凭据</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            {app.credential_fields.map((field) => (
              <div key={field.name} className="space-y-1.5">
                <Label htmlFor={`channel-cred-${app.provider}-${field.name}`}>
                  {field.label}
                  {field.required ? null : (
                    <span className="text-muted-foreground">（可选）</span>
                  )}
                </Label>
                <Input
                  id={`channel-cred-${app.provider}-${field.name}`}
                  type={field.secret ? "password" : "text"}
                  autoComplete="off"
                  value={draft[field.name] ?? ""}
                  placeholder={
                    field.present
                      ? field.secret
                        ? "已设置，留空不修改"
                        : app.source === "database"
                          ? "留空不修改（当前值已掩码）"
                          : "填写以覆盖 .env 里的值"
                      : `填写 ${field.label}`
                  }
                  onChange={(event) =>
                    setDraft((current) => ({ ...current, [field.name]: event.target.value }))
                  }
                />
              </div>
            ))}
            {envIncomplete ? (
              <p className="text-xs text-amber-600">
                当前凭据来自 .env，写库后以库为准：必填项要一起填全，或点「导入到界面」整体迁移
              </p>
            ) : null}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditOpen(false)}>
              取消
            </Button>
            <Button
              disabled={
                Object.keys(changes).length === 0 || envIncomplete || save.isPending
              }
              onClick={() => save.mutate(changes)}
            >
              {save.isPending ? "保存中…" : "保存"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Card>
  );
}

export function AdminChannelsPage() {
  const queryClient = useQueryClient();
  const [tab, setTab] = useState("bindings");
  const [bindingPage, setBindingPage] = useState(1);
  const [bindingSize, setBindingSize] = useState(20);
  const [identityPage, setIdentityPage] = useState(1);
  const [identitySize, setIdentitySize] = useState(20);
  const [deliveryPage, setDeliveryPage] = useState(1);
  const [deliverySize, setDeliverySize] = useState(20);
  const [deliveryProvider, setDeliveryProvider] = useState("");
  const [deliveryStatus, setDeliveryStatus] = useState("");
  const [pendingUnlink, setPendingUnlink] = useState<AdminChannelIdentity | null>(null);

  const apps = useQuery({
    queryKey: ["admin", "channels", "apps"],
    queryFn: fetchAdminChannelApps,
  });
  const status = useQuery({
    queryKey: ["admin", "channels", "status"],
    queryFn: fetchAdminChannelStatus,
  });
  const bindings = useQuery({
    queryKey: ["admin", "channels", "bindings", bindingPage, bindingSize],
    queryFn: () => fetchAdminChannelBindings({ page: bindingPage, page_size: bindingSize }),
  });
  const identities = useQuery({
    queryKey: ["admin", "channels", "identities", identityPage, identitySize],
    queryFn: () => fetchAdminChannelIdentities({ page: identityPage, page_size: identitySize }),
  });
  const deliveries = useQuery({
    queryKey: [
      "admin",
      "channels",
      "deliveries",
      deliveryProvider,
      deliveryStatus,
      deliveryPage,
      deliverySize,
    ],
    queryFn: () =>
      fetchAdminChannelDeliveries({
        provider: deliveryProvider || undefined,
        status: deliveryStatus || undefined,
        page: deliveryPage,
        page_size: deliverySize,
      }),
  });

  const refreshing = apps.isFetching || status.isFetching;
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["admin", "channels"] });
  };

  const trust = useMutation({
    mutationFn: (row: AdminChannelIdentity) =>
      updateAdminChannelIdentity(row.id, { trusted: !row.trusted }),
    onSuccess: refresh,
  });

  const unlink = useMutation({
    mutationFn: (id: number) => deleteAdminChannelIdentity(id),
    onSuccess: () => {
      setPendingUnlink(null);
      refresh();
    },
  });

  const retryDelivery = useMutation({
    mutationFn: (id: number) => retryAdminChannelDelivery(id),
    onSuccess: refresh,
  });

  return (
    <div className="space-y-4">
      <PageHeader
        title="渠道连接"
        actions={
          <Button size="sm" variant="outline" onClick={refresh} disabled={refreshing}>
            <RefreshCw className="mr-1 h-3.5 w-3.5" />
            刷新
          </Button>
        }
      />

      {apps.error ? (
        <ErrorState
          message={(apps.error as Error).message}
          onRetry={() => void apps.refetch()}
        />
      ) : apps.isLoading ? (
        <TableSkeleton rows={2} />
      ) : (
        <div className="grid gap-3 md:grid-cols-2">
          {(apps.data?.items ?? []).map((app) => (
            <ProviderCard key={app.provider} app={app} />
          ))}
        </div>
      )}

      {status.data ? (
        <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
          <Badge
            variant={status.data.dispatch.mounted ? "secondary" : "outline"}
            className="text-[10px] font-normal"
          >
            {status.data.dispatch.mounted ? "投递任务已挂载" : "投递任务未挂载"}
          </Badge>
          <span>
            最近投递{" "}
            <b className="tabular-nums text-foreground">
              {formatBeijingTime(status.data.last_delivery_at, { date: true })}
            </b>
          </span>
          <span>
            绑定 <b className="tabular-nums text-foreground">{status.data.counts.bindings}</b>
          </span>
          <span>
            身份 <b className="tabular-nums text-foreground">{status.data.counts.identities}</b>
          </span>
        </div>
      ) : null}

      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <TabsTrigger value="bindings">会话绑定</TabsTrigger>
          <TabsTrigger value="identities">外部身份</TabsTrigger>
          <TabsTrigger value="deliveries">投递</TabsTrigger>
        </TabsList>

        <TabsContent value="bindings">
          <Card>
            <CardContent>
              <div className="-mx-4 -mb-4">
                {bindings.isLoading ? (
                  <div className="p-4">
                    <TableSkeleton rows={6} />
                  </div>
                ) : bindings.error ? (
                  <ErrorState
                    message={(bindings.error as Error).message}
                    onRetry={() => void bindings.refetch()}
                  />
                ) : (bindings.data?.items.length ?? 0) === 0 ? (
                  <EmptyState message="还没有会话绑定" />
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>外部会话</TableHead>
                        <TableHead>渠道</TableHead>
                        <TableHead>归属</TableHead>
                        <TableHead>目标</TableHead>
                        <TableHead>方向</TableHead>
                        <TableHead>回复</TableHead>
                        <TableHead>状态</TableHead>
                        <TableHead>创建时间</TableHead>
                        <TableHead className="w-[72px]" />
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {bindings.data?.items.map((row) => (
                        <TableRow key={row.id}>
                          <TableCell className="max-w-[200px] truncate text-xs">
                            {row.external_name || row.external_id}
                          </TableCell>
                          <TableCell className="text-xs text-muted-foreground">
                            {row.provider}
                          </TableCell>
                          <TableCell className="text-xs">
                            {row.owner_username ?? shortId(row.owner_user_id)}
                          </TableCell>
                          <TableCell className="text-xs">
                            {TARGET_KIND_LABEL[row.target_kind] ?? row.target_kind}
                            <span
                              className="ml-1 font-mono text-[11px] text-muted-foreground"
                              title={row.target_id}
                            >
                              {shortId(row.target_id)}
                            </span>
                          </TableCell>
                          <TableCell className="text-xs text-muted-foreground">
                            {DIRECTION_LABEL[row.direction] ?? row.direction}
                          </TableCell>
                          <TableCell className="text-xs text-muted-foreground">
                            {REPLY_MODE_LABEL[row.reply_mode] ?? row.reply_mode}
                          </TableCell>
                          <TableCell>
                            <Badge
                              variant={row.enabled ? "secondary" : "outline"}
                              className="text-[10px] font-normal"
                            >
                              {row.enabled ? "启用" : "停用"}
                            </Badge>
                          </TableCell>
                          <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
                            {formatBeijingTime(row.created_at, { date: true })}
                          </TableCell>
                          <TableCell className="text-right">
                            {row.target_kind === "agent" ? (
                              <Button size="sm" variant="ghost" asChild>
                                <Link to={`/admin/agents/${row.target_id}?tab=channels`}>去配置</Link>
                              </Button>
                            ) : null}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
                <Pagination
                  pagination={bindings.data?.pagination}
                  onChange={setBindingPage}
                  onPageSizeChange={(size) => {
                    setBindingSize(size);
                    setBindingPage(1);
                  }}
                  pageSizeOptions={[20, 50, 100]}
                />
              </div>
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="identities">
          <Card>
            <CardContent>
              <div className="-mx-4 -mb-4">
                {identities.isLoading ? (
                  <div className="p-4">
                    <TableSkeleton rows={6} />
                  </div>
                ) : identities.error ? (
                  <ErrorState
                    message={(identities.error as Error).message}
                    onRetry={() => void identities.refetch()}
                  />
                ) : (identities.data?.items.length ?? 0) === 0 ? (
                  <EmptyState message="还没有外部身份" />
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>外部用户</TableHead>
                        <TableHead>渠道</TableHead>
                        <TableHead>平台账号</TableHead>
                        <TableHead>来源</TableHead>
                        <TableHead>信任</TableHead>
                        <TableHead>绑定时间</TableHead>
                        <TableHead className="w-[132px]" />
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {identities.data?.items.map((row) => (
                        <TableRow key={row.id}>
                          <TableCell className="max-w-[220px] truncate text-xs">
                            {row.external_name || row.external_user_id}
                          </TableCell>
                          <TableCell className="text-xs text-muted-foreground">
                            {row.provider}
                          </TableCell>
                          <TableCell className="text-xs">
                            {row.username ?? shortId(row.user_id)}
                          </TableCell>
                          <TableCell className="text-xs text-muted-foreground">
                            {IDENTITY_SOURCE_LABEL[row.source] ?? row.source}
                          </TableCell>
                          <TableCell>
                            <Badge
                              variant={row.trusted ? "secondary" : "outline"}
                              className="text-[10px] font-normal"
                            >
                              {row.trusted ? "可信" : "未信任"}
                            </Badge>
                          </TableCell>
                          <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
                            {formatBeijingTime(row.created_at, { date: true })}
                          </TableCell>
                          <TableCell className="text-right">
                            <div className="flex justify-end gap-1">
                              <Button
                                size="sm"
                                variant="ghost"
                                disabled={trust.isPending}
                                onClick={() => trust.mutate(row)}
                              >
                                {row.trusted ? "取消信任" : "信任"}
                              </Button>
                              <Button
                                size="sm"
                                variant="ghost"
                                className="text-destructive"
                                onClick={() => setPendingUnlink(row)}
                              >
                                解除
                              </Button>
                            </div>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
                {(trust.error as Error | null) || (unlink.error as Error | null) ? (
                  <p className="px-4 py-2 text-xs text-destructive">
                    {((trust.error ?? unlink.error) as Error).message}
                  </p>
                ) : null}
                <Pagination
                  pagination={identities.data?.pagination}
                  onChange={setIdentityPage}
                  onPageSizeChange={(size) => {
                    setIdentitySize(size);
                    setIdentityPage(1);
                  }}
                  pageSizeOptions={[20, 50, 100]}
                />
              </div>
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="deliveries">
          <Card>
            <CardContent>
              <div className="-mx-4 -mb-4">
                <div className="flex flex-wrap items-center gap-2 px-4 pb-3">
                  <SegmentedControl
                    options={DELIVERY_PROVIDER_OPTIONS}
                    value={deliveryProvider}
                    onValueChange={(value) => {
                      setDeliveryProvider(value);
                      setDeliveryPage(1);
                    }}
                  />
                  <SegmentedControl
                    options={DELIVERY_STATUS_OPTIONS}
                    value={deliveryStatus}
                    onValueChange={(value) => {
                      setDeliveryStatus(value);
                      setDeliveryPage(1);
                    }}
                  />
                </div>
                {deliveries.isLoading ? (
                  <div className="p-4">
                    <TableSkeleton rows={6} />
                  </div>
                ) : deliveries.error ? (
                  <ErrorState
                    message={(deliveries.error as Error).message}
                    onRetry={() => void deliveries.refetch()}
                  />
                ) : (deliveries.data?.items.length ?? 0) === 0 ? (
                  <EmptyState message="还没有投递记录" />
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>事件</TableHead>
                        <TableHead>消费者</TableHead>
                        <TableHead>状态</TableHead>
                        <TableHead>原因</TableHead>
                        <TableHead>尝试</TableHead>
                        <TableHead>时间</TableHead>
                        <TableHead className="w-[72px]" />
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {deliveries.data?.items.map((row) => (
                        <TableRow key={row.id}>
                          <TableCell className="max-w-[200px] text-xs">
                            <div className="truncate">{row.event_type ?? "—"}</div>
                            <span className="font-mono text-[11px] text-muted-foreground">
                              #{row.event_id}
                            </span>
                          </TableCell>
                          <TableCell className="max-w-[220px] text-xs">
                            <div className="text-muted-foreground">{row.provider}</div>
                            <span className="truncate font-mono" title={row.consumer_id}>
                              {row.consumer_id}
                            </span>
                          </TableCell>
                          <TableCell>
                            <Badge
                              variant={deliveryStatusVariant(row.status)}
                              className="text-[10px] font-normal"
                            >
                              {DELIVERY_STATUS_LABEL[row.status] ?? row.status}
                            </Badge>
                          </TableCell>
                          <TableCell className="max-w-[200px] truncate text-xs text-muted-foreground">
                            {deliveryReason(row) ?? "—"}
                          </TableCell>
                          <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
                            {row.attempts}/{row.max_attempts}
                          </TableCell>
                          <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
                            {formatBeijingTime(row.created_at, { date: true, seconds: true })}
                          </TableCell>
                          <TableCell className="text-right">
                            {row.retryable ? (
                              <Button
                                size="sm"
                                variant="outline"
                                disabled={retryDelivery.isPending}
                                onClick={() => retryDelivery.mutate(row.id)}
                              >
                                重投
                              </Button>
                            ) : null}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
                {retryDelivery.error ? (
                  <p className="px-4 py-2 text-xs text-destructive">
                    {(retryDelivery.error as Error).message}
                  </p>
                ) : null}
                <Pagination
                  pagination={deliveries.data?.pagination}
                  onChange={setDeliveryPage}
                  onPageSizeChange={(size) => {
                    setDeliverySize(size);
                    setDeliveryPage(1);
                  }}
                  pageSizeOptions={[20, 50, 100]}
                />
              </div>
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>

      <Dialog open={pendingUnlink !== null} onOpenChange={(open) => !open && setPendingUnlink(null)}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle>解除身份映射</DialogTitle>
            <DialogDescription>
              {pendingUnlink
                ? `${pendingUnlink.external_name || pendingUnlink.external_user_id} 之后发的消息会被拒收，直到重新配对。会话绑定不受影响。`
                : null}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setPendingUnlink(null)}>
              取消
            </Button>
            <Button
              variant="destructive"
              disabled={unlink.isPending}
              onClick={() => pendingUnlink && unlink.mutate(pendingUnlink.id)}
            >
              解除
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
