import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  listAdminAgentApiKeys,
  revokeAdminAgentApiKey,
  type AdminAgentApiKey,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { APIKEY_STATUS_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { adminInvalidationKeys } from "../../../api/invalidate";
import { qk } from "../../../api/query-keys";
import { useAdminMutation } from "../../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../../ui/data-table";
import { ErrorState, UpdatingNotice } from "../../../ui/states";
import { StatusBadge, type StatusTone } from "../../../ui/status-badge";
import {
  agentApiKeyRevokeFailureMessage,
  agentApiKeyRevokedToast,
} from "../agent-model";

function apiKeyStatusTone(status: string): StatusTone {
  if (status === "active") return "success";
  if (status === "expired") return "warning";
  return "neutral";
}

/**
 * 凭据（API key 列表 + 吊销，parity #8）。
 *
 * - 只列名称 / 状态 / 最后使用 / 创建时间，不显示明文 key（敏感串不进前端）；
 * - 吊销是轻量可撤销性低的单步动作（旧页同样无确认框），成功后 toast 并刷新；
 * - 已吊销的行禁用按钮；吊销失败在卡内就地报错（不弹 toast，保留列表）；
 * - 无 `agent:credential:rotate` 时只读：不渲染操作列并标明原因。
 */
export function ApiKeysTab({
  agentId,
  canRevoke = true,
}: {
  readonly agentId: string;
  readonly canRevoke?: boolean;
}) {
  const [revokeError, setRevokeError] = React.useState<string | null>(null);

  const query = useQuery({
    queryKey: qk.agents.apiKeys(agentId),
    queryFn: () => listAdminAgentApiKeys(agentId),
    retry: false,
    refetchOnWindowFocus: true,
  });

  const revoke = useAdminMutation<
    { key_id: number; status: string; changed: boolean },
    { keyId: number }
  >({
    mutationFn: ({ keyId }) => revokeAdminAgentApiKey(agentId, keyId),
    invalidates: () => adminInvalidationKeys("agents.revokeApiKey", { agentId }),
    successToast: (vars) => agentApiKeyRevokedToast(vars.keyId),
    toastOnError: false,
    onSuccess: () => {
      setRevokeError(null);
    },
    onError: (error) => {
      setRevokeError(agentApiKeyRevokeFailureMessage(error));
    },
  });

  const payload = query.data;
  const items = payload?.items ?? [];
  const staleError = query.error && payload ? query.error : null;
  const updating = query.isFetching && Boolean(payload);
  const pendingKeyId = revoke.isPending ? revoke.variables?.keyId : undefined;

  const baseColumns: readonly DataTableColumn<AdminAgentApiKey>[] = [
    {
      id: "name",
      header: "名称",
      cell: (key) => (
        <div className="min-w-0">
          <div className="truncate text-sm font-medium">{key.name}</div>
          <div className="font-mono text-[11px] text-muted-foreground">#{key.id}</div>
        </div>
      ),
    },
    {
      id: "status",
      header: "状态",
      cell: (key) => (
        <StatusBadge tone={apiKeyStatusTone(key.status)}>
          {key.status ? labelOf(APIKEY_STATUS_LABEL, key.status) : "—"}
        </StatusBadge>
      ),
    },
    {
      id: "lastUsed",
      header: "最后使用",
      cell: (key) => (
        <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {key.last_used_at
            ? formatBeijingTime(key.last_used_at, { date: true, fallback: "—" })
            : "从未"}
        </span>
      ),
    },
    {
      id: "created",
      header: "创建",
      cell: (key) => (
        <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {key.created_at
            ? formatBeijingTime(key.created_at, { date: true, fallback: "—" })
            : "—"}
        </span>
      ),
    },
  ];
  const actionColumn: DataTableColumn<AdminAgentApiKey> = {
    id: "actions",
    header: "操作",
    align: "right",
    cell: (key) => {
      const revoked = key.status === "revoked";
      const pending = pendingKeyId === key.id;
      return (
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="text-destructive hover:text-destructive"
          disabled={revoked || revoke.isPending}
          onClick={() => {
            setRevokeError(null);
            revoke.mutate({ keyId: key.id });
          }}
        >
          {pending ? "吊销中…" : "吊销"}
        </Button>
      );
    },
  };
  const columns: readonly DataTableColumn<AdminAgentApiKey>[] = canRevoke
    ? [...baseColumns, actionColumn]
    : baseColumns;

  return (
    <div className="space-y-4" data-slot="agent-apikeys-tab">
      <Card>
        <CardHeader>
          <CardTitle>
            API key
            {payload ? (
              <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
                {payload.count}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {revokeError ? <ErrorState inline message={revokeError} /> : null}
          {canRevoke ? null : (
            <p
              id="agent-apikeys-readonly"
              className="text-xs text-muted-foreground"
            >
              只读：缺少 agent:credential:rotate 权限。
            </p>
          )}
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
          <DataTable<AdminAgentApiKey>
            columns={columns}
            rows={items}
            rowKey={(key) => key.id}
            isLoading={query.isLoading && !payload}
            error={payload ? undefined : (query.error ?? undefined)}
            isEmpty={Boolean(payload) && items.length === 0}
            empty={{ message: "还没有 API key" }}
            onRetry={() => {
              void query.refetch();
            }}
            caption="Agent API key"
            unit="个"
          />
        </CardContent>
      </Card>
    </div>
  );
}
